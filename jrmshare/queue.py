import os
import shutil
import stat
import time
from typing import Literal
from pathlib import Path

from pydantic import Field

from .common import ID, Input
from .db import WORK

WAITING = ("WAITING_RESOURCES", "UPLOAD_AUTHORIZED", "UPLOADING", "VERIFYING_INPUT", "QUEUED")
OCCUPIED = ("UPLOAD_AUTHORIZED", "UPLOADING", "VERIFYING_INPUT", "QUEUED",
            "RUNNING", "VERIFYING_OUTPUT", "RESULT_READY", "ACKNOWLEDGED")
TERMINAL = ("ACKNOWLEDGED", "CLEANED", "FAILED", "CANCELED", "EXPIRED")
ACTIVE_GPU = ("RUNNING", "VERIFYING_OUTPUT")
EXTENSIONS = ("mkv", "mp4", "mov")
GiB = 2**30


class Quotas(Input):
    daily_gpu: int | None = Field(None, ge=1, le=86400)
    total_gpu: int | None = Field(None, ge=1, le=10**12)
    daily_jobs: int | None = Field(None, ge=1, le=10**8)
    total_jobs: int | None = Field(None, ge=1, le=10**8)
    queue: int | None = Field(None, ge=1, le=100000)
    input_bytes: int | None = Field(None, ge=1, le=10**15)
    storage_bytes: int | None = Field(None, ge=1, le=10**15)
    upload_bytes: int | None = Field(None, ge=1, le=10**15)
    download_bytes: int | None = Field(None, ge=1, le=10**15)
    upload_rate: int | None = Field(None, ge=1024, le=10**10)
    download_rate: int | None = Field(None, ge=1024, le=10**10)
    features: list[str] | None = Field(None, max_length=30)
    models: list[str] | None = Field(None, max_length=30)
    detection_models: list[str] | None = Field(None, max_length=30)
    secondary_models: list[str] | None = Field(None, max_length=30)
    upscale_models: list[str] | None = Field(None, max_length=30)
    frame_models: list[str] | None = Field(None, max_length=30)


class Config(Input):
    name: str = Field("JRM Share", min_length=1, max_length=100)
    maintenance: bool = False
    message: str = Field("", max_length=1000)
    drain: bool = True
    paused: bool = False
    minimum_free: int = Field(2 * GiB, ge=64 * 2**20, le=10**15)
    storage_factor: float = Field(4, ge=2, le=32)
    pipeline_mode: Literal["serial", "pipeline", "auto"] = "auto"
    workspaces: int = Field(4, ge=1, le=20)
    active_uploads: int = Field(1, ge=1, le=20)
    ready_jobs: int = Field(1, ge=1, le=20)
    active_downloads: int = Field(1, ge=1, le=20)
    user_prefetch: int = Field(2, ge=1, le=20)
    result_storage_limit: int | None = Field(None, ge=1, le=10**15)
    failed_input_ttl: int = Field(86400, ge=0, le=30 * 86400)
    queue_limit: int = Field(600, ge=1, le=100000)
    max_input: int = Field(60 * GiB, ge=1, le=10**15)
    upload_lease: int = Field(300, ge=30, le=86400)
    result_ttl: int = Field(24 * 3600, ge=60, le=30 * 86400)
    queued_ttl: int = Field(14 * 86400, ge=60, le=365 * 86400)
    execution_timeout: int = Field(12 * 3600, ge=10, le=48 * 3600)
    diagnostics_enabled: bool = True
    monitoring_enabled: bool = True
    monitoring_interval: int = Field(5, ge=2, le=120)
    audit_days: int = Field(90, ge=1, le=3650)
    gpu_hour_price: float = Field(0, ge=0, le=10**9)
    network_gib_price: float = Field(0, ge=0, le=10**9)
    enabled_parameters: list[str] | None = Field(None, max_length=100)
    defaults: dict[str, str | int | float | bool | None] = Field(default_factory=dict, max_length=100)


def jsonb(obj):
    from psycopg.types.json import Jsonb
    return Jsonb(obj)


def settings(db):
    stored = db.execute("SELECT value FROM config WHERE id=1").fetchone()["value"]
    defaults = Config().model_dump()
    if "pipeline_mode" not in stored and stored.get("workspaces") == 1:
        defaults["pipeline_mode"] = "serial"
    return {**defaults, **stored}


def lock(db):
    db.execute("SELECT pg_advisory_xact_lock(1908721301)")


SHARED = os.environ.get("JRM_WORKER_MODE") == "native"
WORK_FILE_MODE = 0o660 if SHARED else 0o600


def workspace(jid, create=False):
    if not ID.fullmatch(jid):
        raise ValueError("invalid workspace ID")
    path = WORK / jid
    if create:
        path.mkdir(mode=0o2770 if SHARED else 0o700, exist_ok=True)
        if SHARED and not path.is_symlink():
            path.chmod(0o2770)
    mode = path.lstat().st_mode
    if not stat.S_ISDIR(mode):
        raise ValueError("invalid workspace")
    return path


def delete_workspace(jid):
    try:
        path = workspace(jid)
    except FileNotFoundError:
        return
    shutil.rmtree(path)


def allocation(db):
    counts = db.execute("""SELECT state,count(*) AS jobs,coalesce(sum(reserved),0) AS reserved,
                                  coalesce(sum(offset_bytes + coalesce(result_size,0)),0) AS materialized,
                                  coalesce(sum(result_size),0) AS result_bytes
                           FROM jobs WHERE state=ANY(%s) OR reserved>0 GROUP BY state""",
                        (list(OCCUPIED),)).fetchall()
    disk = shutil.disk_usage(WORK)
    return {"slots": sum(r["jobs"] for r in counts if r["state"] in OCCUPIED),
            "reserved": sum(int(r["reserved"]) for r in counts),
            "unwritten": sum(max(0, int(r["reserved"])-int(r["materialized"])) for r in counts),
            "free": disk.free, "used": disk.used, "total": disk.total,
            "phases": {r["state"]: {"jobs": r["jobs"], "reserved": int(r["reserved"]),
                                     "materialized": int(r["materialized"]),
                                     "results": int(r["result_bytes"])} for r in counts}}


def audit(db, actor, action, target):
    db.execute("INSERT INTO audit(occurred,actor,action,target) VALUES (%s,%s,%s,%s)",
               (time.time(), actor, action, target))


def usage(db, uid):
    return db.execute("""SELECT coalesce(sum(gpu),0) AS total_gpu,
                      coalesce(sum(gpu) FILTER (WHERE day=(now() AT TIME ZONE 'UTC')::date),0) AS daily_gpu,
                      coalesce(sum(started),0) AS total_jobs,
                      coalesce(sum(started) FILTER (WHERE day=(now() AT TIME ZONE 'UTC')::date),0) AS daily_jobs,
                      coalesce(sum(uploaded),0) AS upload_bytes, coalesce(sum(downloaded),0) AS download_bytes
                      FROM usage WHERE user_id=%s""", (uid,)).fetchone()


def increment(db, uid, **changes):
    columns = tuple(changes)
    assert set(columns) <= {"started", "succeeded", "failed", "gpu", "uploaded", "downloaded"}
    assignments = ",".join(f"{c}=usage.{c}+EXCLUDED.{c}" for c in columns)
    db.execute(f"""INSERT INTO usage(user_id,day,{','.join(columns)}) VALUES
               (%s,(now() AT TIME ZONE 'UTC')::date,{','.join(['%s'] * len(columns))})
               ON CONFLICT(user_id,day) DO UPDATE SET {assignments}""", (uid, *changes.values()))


def available(quota, used, key, amount=1):
    return quota.get(key) is None or used[key] + amount <= quota[key]


def eligible(candidates):
    # At most two priority slots of advantage; every served user moves behind the clock.
    return sorted(candidates, key=lambda row: (row["last"] - row["user_priority"] * 2,
                                               -row["priority"], row["created"], row["id"]))


def candidates(db, state, kind, now, cutoff=0):
    return db.execute("""SELECT j.*,u.quotas,u.priority AS user_priority,
                      coalesce(f.served,0) AS last
                      FROM jobs j JOIN users u ON u.id=j.user_id
                      LEFT JOIN fairness f ON f.user_id=u.id AND f.kind=%s
                      WHERE j.state=%s AND NOT j.cancel AND j.seen>=%s AND u.enabled AND NOT u.paused
                        AND (u.expires IS NULL OR u.expires>%s)
                      ORDER BY j.created""", (kind, state, cutoff, now)).fetchall()


def served(db, kind, uid):
    db.execute("""INSERT INTO fairness(kind,user_id,served) VALUES (%s,%s,nextval('fair_order'))
               ON CONFLICT(kind,user_id) DO UPDATE SET served=EXCLUDED.served""", (kind, uid))


def grant(db, cfg, now):
    if cfg["maintenance"] or cfg["paused"]:
        return
    disk = allocation(db)
    phases = disk["phases"]
    serial = cfg["pipeline_mode"] == "serial"
    count = lambda *states: sum(phases.get(state, {}).get("jobs", 0) for state in states)
    uploads = count("UPLOAD_AUTHORIZED", "UPLOADING")
    ready = count("QUEUED", "VERIFYING_INPUT")
    slots = min((1 if serial else cfg["workspaces"]) - disk["slots"],
                cfg["active_uploads"] - uploads, cfg["ready_jobs"] - ready - uploads)
    budget = disk["free"] - cfg["minimum_free"] - disk["unwritten"]
    result_limit = cfg["result_storage_limit"]
    if result_limit and phases.get("RESULT_READY", {}).get("results", 0) >= result_limit:
        return
    if slots <= 0 or budget <= 0:
        return
    active = db.execute("SELECT progress FROM jobs WHERE state='RUNNING'").fetchone()
    gpu_eta = (active["progress"] or {}).get("gpu_eta") if active else None
    for row in eligible(candidates(db, "WAITING_RESOURCES", "upload", now, now - 22)):
        size = int(row["size"] * cfg["storage_factor"])
        quotas, uid = row["quotas"], row["user_id"]
        used = usage(db, uid)
        owned = db.execute("""SELECT coalesce(sum(reserved),0) AS v,
                                    count(*) FILTER (WHERE state=ANY(%s)) AS prefetch
                             FROM jobs WHERE user_id=%s""",
                           (["UPLOAD_AUTHORIZED", "UPLOADING", "VERIFYING_INPUT", "QUEUED"], uid)).fetchone()
        used["storage_bytes"] = owned["v"]
        if not serial and owned["prefetch"] >= cfg["user_prefetch"]:
            continue
        # With low headroom, defer speculative uploads if this user's measured
        # rate suggests the next input can arrive before the current GPU task ends.
        if cfg["pipeline_mode"] == "auto" and gpu_eta and not ready and budget < size * 2:
            observed = db.execute("""SELECT size / greatest(upload_seconds,1) AS speed
                                      FROM jobs WHERE user_id=%s AND upload_seconds IS NOT NULL
                                      ORDER BY updated DESC LIMIT 1""", (uid,)).fetchone()
            if observed and gpu_eta > 2 * row["size"] / max(1, observed["speed"]):
                continue
        if size > budget or not available(quotas, used, "storage_bytes", size):
            continue
        if not available(quotas, used, "upload_bytes", row["size"]):
            db.execute("""UPDATE jobs SET error='UPLOAD_QUOTA',updated=%s WHERE id=%s AND error IS DISTINCT FROM 'UPLOAD_QUOTA'""",
                       (now, row["id"]))
            continue
        if db.execute("""UPDATE jobs SET state='UPLOAD_AUTHORIZED', lease=%s, reserved=%s,error=NULL,updated=%s
                      WHERE id=%s AND state='WAITING_RESOURCES' AND NOT cancel""",
                      (now + cfg["upload_lease"], size, now, row["id"])).rowcount:
            served(db, "upload", uid)
            slots -= 1
            budget -= size
        if slots <= 0:
            break


def cancel_job(db, jid, now):
    db.execute("""UPDATE jobs SET cancel=true,updated=%s,
               state=CASE WHEN state=ANY(%s) THEN state ELSE 'CANCELED' END,
               finished=CASE WHEN state=ANY(%s) THEN finished ELSE %s END
               WHERE id=%s AND state<>ALL(%s) AND state<>'RESULT_READY'""",
               (now, list(ACTIVE_GPU), list(ACTIVE_GPU), now, jid, list(TERMINAL)))


def worker_status(db):
    row = db.execute("SELECT * FROM worker WHERE id=1").fetchone()
    if not row:
        return {"online": False, "profile": None}
    return dict(row["data"], online=row["heartbeat"] >= time.time() - 30, heartbeat=row["heartbeat"])


def current_profile(db, cfg=None, quotas=None):
    from .capabilities import restrict
    raw = worker_status(db).get("profile")
    cfg = cfg or settings(db)
    return restrict(raw, cfg["enabled_parameters"], cfg["defaults"], quotas)
