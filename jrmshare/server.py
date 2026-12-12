import asyncio
import csv
import hashlib
import io
import logging
import os
import re
import shutil
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

import psutil
import yaml
from fastapi import Header, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from . import execution_log, media, worker, worker_ipc
from .auth import Sessions, fingerprint, secret
from .capabilities import MODEL_LIMITS, PARAMETERS, validated
from .common import API, CHUNK, ID, SHA, Input, application, document, event_response, fail, frontend, fsync_dir, rate
from .db import WORK, migrate, postgres
from .server_range import byte_range
from .wire import BUFFER, CONNECTIONS, MAX_SEGMENT, SEGMENT, Slots, write_at
from .queue import (ACTIVE_GPU, OCCUPIED, TERMINAL, WORK_FILE_MODE, Config, Quotas, allocation, audit, available,
                    cancel_job, current_profile, delete_workspace, grant, increment, jsonb, lock,
                    settings, usage, worker_status, workspace)

ADMIN = API + "/admin"
LOG = logging.getLogger("jrmshare.server")
UPLOAD = ("UPLOAD_AUTHORIZED", "UPLOADING")
ORIGIN_ID = os.environ.get("JRM_SERVER_ID")
SYSTEM = {}
TRANSFERS = Slots()


def initialize():
    migrate("server")
    WORK.mkdir(parents=True, exist_ok=True)
    cfg = Config()
    path = os.environ.get("JRM_SERVER_CONFIG")
    if path:
        cfg = Config.model_validate(yaml.safe_load(Path(path).read_text()) or {})
    with postgres() as db:
        value = cfg.model_dump()
        value["server_id"] = ORIGIN_ID or uuid.uuid4().hex
        db.execute("INSERT INTO config VALUES (1,%s) ON CONFLICT DO NOTHING", (jsonb(value),))
    sessions.announce_setup()


def maintain(stop):
    previous_time, previous_net = 0.0, None
    previous_sample, next_prune = time.monotonic(), 0
    while not stop.is_set():
        try:
            now = time.time()
            with postgres() as db:
                lock(db)
                cfg = settings(db)
                db.execute("""UPDATE jobs SET state='EXPIRED', finished=%s,updated=%s,error='QUEUE_EXPIRED'
                           WHERE state='WAITING_RESOURCES' AND created<%s""", (now, now, now - cfg["queued_ttl"]))
                db.execute("""UPDATE jobs SET state='EXPIRED',finished=%s,updated=%s,error='RESULT_EXPIRED'
                           WHERE state='RESULT_READY' AND finished<%s AND coalesce(download_until,0)<extract(epoch from now())""", (now, now, now - cfg["result_ttl"]))
                db.execute("""UPDATE jobs SET state='EXPIRED',finished=%s,updated=%s,error='WORKSPACE_MISSING'
                           WHERE state='RESULT_READY' AND result_size IS NULL""", (now, now))
                grant(db, cfg, now)
                sampled = time.monotonic()
                gpu_used = db.execute("""SELECT state,count(*) AS n FROM jobs WHERE state=ANY(%s)
                                       GROUP BY state""",
                                      (list(ACTIVE_GPU) + ["WAITING_RESOURCES","QUEUED","UPLOADING","UPLOAD_AUTHORIZED"],)).fetchall()
                states = {row["state"] for row in gpu_used}
                if not worker_status(db)["online"]:
                    reason = "worker_offline"
                elif states.intersection(ACTIVE_GPU):
                    reason = "executing"
                elif states.intersection(UPLOAD):
                    reason = "waiting_upload"
                elif (cfg["paused"] or cfg["maintenance"] or "QUEUED" in states):
                    reason = "waiting_scheduler"
                elif "WAITING_RESOURCES" in states and shutil.disk_usage(WORK).free <= cfg["minimum_free"]:
                    reason = "disk_low"
                else:
                    reason = "idle"
                db.execute("""INSERT INTO gpu_time VALUES ((now() AT TIME ZONE 'UTC')::date,%s,%s)
                              ON CONFLICT (day,reason) DO UPDATE SET seconds=gpu_time.seconds+excluded.seconds""",
                           (reason, min(5, sampled - previous_sample)))
                previous_sample = sampled
                db.execute("DELETE FROM audit WHERE occurred<%s", (now - cfg["audit_days"] * 86400,))
            if not cfg["monitoring_enabled"]:
                SYSTEM.clear()
                previous_time, previous_net = 0.0, None
            elif (moment := time.monotonic()) - previous_time >= cfg["monitoring_interval"]:
                network = psutil.net_io_counters()
                period = moment - previous_time
                memory = psutil.virtual_memory()
                SYSTEM.update(cpu=psutil.cpu_percent(interval=None), used=memory.used, memory=memory.total,
                              down=max(0, (network.bytes_recv - previous_net.bytes_recv) / period)
                              if network and previous_net else None,
                              up=max(0, (network.bytes_sent - previous_net.bytes_sent) / period)
                              if network and previous_net else None)
                previous_net, previous_time = network, moment
            with postgres() as db:
                rows = db.execute("""SELECT id,state FROM jobs WHERE ((state=ANY(%s) AND lease<%s)
                                  OR (state=ANY(%s) AND NOT cleaned))
                                  AND coalesce(cleanup_after,0)<%s AND coalesce(retained_until,0)<%s
                                  ORDER BY updated LIMIT 12 FOR UPDATE SKIP LOCKED""",
                                  (list(UPLOAD), now, list(TERMINAL), now, now)).fetchall()
                for row in rows:
                    try:
                        delete_workspace(row["id"])
                        fsync_dir(WORK)
                    except (OSError, ValueError):
                        LOG.warning("workspace cleanup failed for job %s", row["id"])
                        db.execute("UPDATE jobs SET cleanup_error='WORKSPACE_CLEANUP',cleanup_after=%s WHERE id=%s",
                                   (now + 60, row["id"]))
                        continue
                    db.execute("DELETE FROM upload_sessions WHERE job_id=%s", (row["id"],))
                    if row["state"] in UPLOAD:
                        db.execute("""UPDATE jobs SET state='WAITING_RESOURCES',seen=0,offset_bytes=0,lease=NULL,upload_protocol=NULL,upload_started=NULL,
                                   reserved=0,error='UPLOAD_LEASE_EXPIRED',cleanup_error=NULL,cleanup_after=NULL,updated=%s WHERE id=%s""", (now, row["id"]))
                    elif row["state"] != "CLEANED":
                        next_state = "CLEANED" if row["state"] == "ACKNOWLEDGED" else row["state"]
                        db.execute("UPDATE jobs SET state=%s,reserved=0,cleaned=true,cleanup_error=NULL,cleanup_after=NULL,retained_until=NULL,updated=%s WHERE id=%s",
                                   (next_state, now, row["id"]))
                        audit(db, "system", "cleanup", row["id"])
            if now >= next_prune:
                execution_log.prune()
                next_prune = now + 3600
        except Exception as exc:
            LOG.warning("maintenance cycle failed (%s)", type(exc).__name__)
        stop.wait(2)


def verify_uploads(stop):
    while not stop.is_set():
        try:
            with postgres() as db:
                row = db.execute("""SELECT id,size,sha FROM jobs WHERE state='VERIFYING_INPUT'
                                    ORDER BY updated LIMIT 1""").fetchone()
            if row:
                error = worker.check_input(row)
                with postgres() as db:
                    now = time.time()
                    db.execute("""UPDATE jobs SET state=%s,error=%s,updated=%s,finished=%s,lease=NULL
                                  WHERE id=%s AND state='VERIFYING_INPUT'""",
                               ("FAILED" if error else "QUEUED", error, now, now if error else None, row["id"]))
                continue
        except Exception as exc:
            LOG.warning("input verification cycle failed (%s)", type(exc).__name__)
        stop.wait(0.5)


@asynccontextmanager
async def lifespan(_):
    await run_in_threadpool(initialize)
    stop = threading.Event()
    listener = listener_thread = None
    if os.environ.get("JRM_WORKER_MODE") == "native":
        listener = worker_ipc.Listener(os.environ["JRM_WORKER_SOCKET"], int(os.environ["JRM_NATIVE_UID"]), worker.OPERATIONS)
        listener_thread = threading.Thread(target=listener.serve_forever, daemon=True)
        listener_thread.start()
    thread = threading.Thread(target=maintain, args=(stop,), daemon=True)
    verifier = threading.Thread(target=verify_uploads, args=(stop,), daemon=True)
    thread.start()
    verifier.start()
    try:
        yield
    finally:
        stop.set()
        if listener:
            await run_in_threadpool(listener.shutdown)
            listener.server_close()
            listener_thread.join()
        await run_in_threadpool(thread.join, 5)
        await run_in_threadpool(verifier.join, 2)


app = application("JRM Share Server", lifespan)
sessions = Sessions(postgres, "__Host-jrm-admin", True, audit, "LOCK TABLE accounts IN SHARE ROW EXCLUSIVE MODE")
sessions.routes(app, ADMIN)
frontend(app, "/admin")


class Create(Input):
    name: str = Field(min_length=1, max_length=255, pattern=r"^[^/\\\x00-\x1f\x7f]+$")
    size: int = Field(gt=0, le=10**15)
    sha256: str = Field(pattern=SHA)
    metadata: dict = Field(default_factory=dict, max_length=24)
    params: dict[str, str | int | float | bool | None] = Field(max_length=100)
    capability: str = Field(min_length=24, max_length=24)


class Receipt(Input):
    sha256: str = Field(pattern=SHA)
    size: int = Field(gt=0, le=10**15)


class User(Input):
    name: str = Field(min_length=1, max_length=80)
    note: str = Field("", max_length=1000)
    enabled: bool = True
    paused: bool = False
    expires: float | None = Field(None, ge=0)
    priority: int = Field(0, ge=-1, le=1)
    quotas: Quotas = Field(default_factory=Quotas)


class Token(Input):
    name: str = Field(min_length=1, max_length=80)
    expires: float | None = Field(None, ge=0)


class JobControl(Input):
    priority: int = Field(ge=-100, le=100)


def user(db, authorization, touch=False):
    if not authorization or not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", authorization):
        fail(401, "TOKEN_REQUIRED", "需要有效的访问令牌")
    hashed = fingerprint(authorization[7:])
    now = time.time()
    row = db.execute("""SELECT u.*,t.id AS token_id,t.last_seen AS token_seen
                     FROM tokens t JOIN users u ON u.id=t.user_id
                     WHERE t.digest=%s AND NOT t.revoked AND u.enabled
                     AND (t.expires IS NULL OR t.expires>%s) AND (u.expires IS NULL OR u.expires>%s)""",
                     (hashed, now, now)).fetchone()
    if not row:
        fail(401, "TOKEN_INVALID", "访问令牌或账户已失效")
    if touch and (row["token_seen"] is None or now - row["token_seen"] > 60):
        db.execute("UPDATE tokens SET last_seen=%s WHERE id=%s", (now, row["token_id"]))
        db.execute("UPDATE users SET last_seen=%s WHERE id=%s", (now, row["id"]))
    return row


def owned(db, jid, uid, update=False):
    if not ID.fullmatch(jid):
        fail(404, "JOB_NOT_FOUND", "任务不存在")
    row = db.execute("SELECT * FROM jobs WHERE id=%s AND user_id=%s" + (" FOR UPDATE" if update else ""),
                     (jid, uid)).fetchone()
    if not row:
        fail(404, "JOB_NOT_FOUND", "任务不存在")
    return row


def view(row, position=None):
    keys = ("id", "name", "state", "created", "updated", "params", "capability", "progress", "error",
            "result_size", "result_sha", "result_meta", "offset_bytes", "size", "lease", "finished", "cleaned",
            "acknowledged", "download_until", "execution_id", "retained_until")
    return {**{k: row.get(k) for k in keys}, "position": position}


def user_view(row):
    return {k: row[k] for k in ("id", "name", "note", "enabled", "paused", "expires", "priority", "quotas", "last_seen")}


def bearer(request, touch=False):
    value = request.headers.get("authorization")
    if touch:
        peer = request.client.host if request.client else "unknown"
        rate.check("api-ip", peer, 3600, 60)
        if value and len(value) < 100:
            rate.check("api-token", fingerprint(value), 1000, 60)
    return value


@app.get("/health")
def health():
    with postgres() as db:
        db.execute("SELECT 1")
    return {"ok": True}


@app.get(API + "/server/info", include_in_schema=False)
@app.get(API + "/server/status", include_in_schema=False)
@app.get(API + "/server-info")
def info(request: Request):
    with postgres() as db:
        current = user(db, bearer(request, True), True)
        cfg = settings(db)
        worker = worker_status(db)
        return {"api": 1, "server_id": cfg["server_id"], "name": cfg["name"],
                "jasna": (worker.get("profile") or {}).get("jasna"), "gpu": worker.get("gpu"),
                "online": worker["online"], "maintenance": cfg["maintenance"], "message": cfg["message"],
                "pipeline_mode": cfg["pipeline_mode"],
                "queue": db.execute("SELECT count(*) AS v FROM jobs WHERE state=ANY(%s)",
                                    (list(OCCUPIED) + ["WAITING_RESOURCES"],)).fetchone()["v"],
                "user": user_view(current), "usage": usage(db, current["id"]),
                "transfer": {"versions": [1, 2], "max_segment": MAX_SEGMENT, "upload_connections": CONNECTIONS,
                             "download_connections": CONNECTIONS, "diagnostics": settings(db).get("diagnostics_enabled", True)}}


@app.get(API + "/server/capabilities", include_in_schema=False)
@app.get(API + "/capabilities")
def capabilities(request: Request):
    with postgres() as db:
        current = user(db, bearer(request, True), True)
        return {"profile": current_profile(db, quotas=current["quotas"]), "quotas": current["quotas"]}


@app.get(API + "/account/me", include_in_schema=False)
@app.get(API + "/account/usage", include_in_schema=False)
@app.get(API + "/account/quota", include_in_schema=False)
@app.get(API + "/me")
def me(request: Request):
    with postgres() as db:
        current = user(db, bearer(request, True), True)
        return {"user": user_view(current), "usage": usage(db, current["id"]),
                "transfer": {"versions": [1, 2], "max_segment": MAX_SEGMENT, "upload_connections": CONNECTIONS,
                             "download_connections": CONNECTIONS, "diagnostics": settings(db).get("diagnostics_enabled", True)}}


@app.post(API + "/jobs", status_code=201)
def create(body: Create, request: Request, idempotency_key: str = Header(pattern=r"^[a-zA-Z0-9_-]{16,100}$")):
    hashed = hashlib.sha256(document(body.model_dump()).encode()).hexdigest()
    with postgres() as db:
        lock(db)
        current = user(db, bearer(request, True), True)
        uid, quotas = current["id"], current["quotas"]
        prior = db.execute("SELECT * FROM jobs WHERE user_id=%s AND request_key=%s", (uid, idempotency_key)).fetchone()
        if prior:
            if prior["request_hash"] != hashed:
                fail(409, "IDEMPOTENCY_CONFLICT", "相同幂等键已用于其他内容")
            return view(prior)
        cfg = settings(db)
        if cfg["maintenance"] or current["paused"]:
            fail(503, "QUEUE_PAUSED", "暂时停止接收任务")
        if Path(body.name).suffix.lower() not in media.VIDEO:
            fail(422, "VIDEO_TYPE", "文件扩展名不受支持")
        if len(document(body.metadata).encode()) > 12000:
            fail(422, "METADATA_LIMIT", "视频元信息超出限制")
        if body.size > min(cfg["max_input"], quotas["input_bytes"] or cfg["max_input"]):
            fail(422, "INPUT_SIZE", "文件超过大小上限")
        if quotas["storage_bytes"] is not None and int(body.size * cfg["storage_factor"]) > quotas["storage_bytes"]:
            fail(422, "STORAGE_QUOTA", "单项空间预约超过账户配额")
        counts = db.execute("""SELECT count(*) AS total,count(*) FILTER (WHERE user_id=%s) AS own
                            FROM jobs WHERE state<>ALL(%s)""", (uid, list(TERMINAL))).fetchone()
        if counts["total"] >= cfg["queue_limit"] or (quotas["queue"] is not None and counts["own"] >= quotas["queue"]):
            fail(429, "QUEUE_FULL", "排队任务数量已达上限")
        used = usage(db, uid)
        if not all(available(quotas, used, k) for k in ("daily_gpu", "total_gpu", "daily_jobs", "total_jobs")):
            fail(429, "GPU_QUOTA", "GPU 用时或处理数量已达配额")
        if not available(quotas, used, "upload_bytes", body.size):
            fail(429, "UPLOAD_QUOTA", "上传流量配额不足")
        profile = current_profile(db, cfg, quotas)
        if not profile or profile["version"] != body.capability:
            fail(409, "CAPABILITY_CHANGED", "服务器能力版本变化，请重新配置")
        try:
            params = validated(profile, body.params, quotas)
        except ValueError as exc:
            fail(422, "PARAMETERS", str(exc))
        now = time.time()
        row = db.execute("""INSERT INTO jobs(id,user_id,request_key,request_hash,name,size,sha,metadata,params,
                         capability,profile,state,created,updated,seen)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'WAITING_RESOURCES',%s,%s,%s) RETURNING *""",
                         (uuid.uuid4().hex, uid, idempotency_key, hashed, body.name, body.size, body.sha256,
                          jsonb(body.metadata), jsonb(params), profile["version"], jsonb(profile), now, now, now)).fetchone()
        return view(row)


@app.get(API + "/jobs")
def jobs(request: Request, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
    with postgres() as db:
        current = user(db, bearer(request, True), True)
        return [view(r) for r in db.execute("""SELECT * FROM jobs WHERE user_id=%s ORDER BY created DESC,id
                                           LIMIT %s OFFSET %s""", (current["id"], limit, offset)).fetchall()]


@app.get(API + "/jobs/{jid}")
def job(jid: str, request: Request):
    with postgres() as db:
        current = user(db, bearer(request, True), True)
        row = owned(db, jid, current["id"])
        position = None
        if row["state"] == "WAITING_RESOURCES":
            now = time.time()
            if row["seen"] < now - 5:
                db.execute("UPDATE jobs SET seen=%s WHERE id=%s AND state='WAITING_RESOURCES'", (now, jid))
            position = db.execute("SELECT count(*) AS v FROM jobs WHERE state=%s AND created<%s",
                                  (row["state"], row["created"])).fetchone()["v"] + 1
        return view(row, position)


@app.post(API + "/jobs/{jid}/cancel")
def cancel(jid: str, request: Request):
    with postgres() as db:
        current = user(db, bearer(request, True), True)
        owned(db, jid, current["id"], True)
        cancel_job(db, jid, time.time())
        return view(owned(db, jid, current["id"]))


class Retry(Input):
    params: dict[str, str | int | float | bool | None] | None = None


@app.post(API + "/jobs/{jid}/retry", status_code=201)
def retry(jid: str, request: Request, idempotency_key: str = Header(pattern=r"^[a-zA-Z0-9_-]{16,100}$"),
          body: Retry | None = None):
    with postgres() as db:
        lock(db)
        account = user(db, bearer(request, True))
        uid, quotas = account["id"], account["quotas"]
        prior = owned(db, jid, uid, True)
        if prior["retry_key"] == idempotency_key:
            return view(prior)
        if prior["state"] not in ("FAILED", "CANCELED", "EXPIRED") or idempotency_key == prior["request_key"]:
            fail(409, "RETRY_STATE", "只能重新执行失败、取消或过期的任务")
        cfg = settings(db)
        if cfg["maintenance"] or account["paused"]:
            fail(503, "QUEUE_PAUSED", "暂时停止接收任务")
        profile = current_profile(db, cfg, quotas)
        if not profile:
            fail(409, "CAPABILITY_CHANGED", "服务端能力暂不可用")
        try:
            params = validated(profile, prior["params"] if not body or body.params is None else body.params, quotas)
        except ValueError as exc:
            fail(422, "PARAMETERS", str(exc))
        now = time.time()
        disk = allocation(db)
        used = usage(db, uid)
        if not all(available(quotas, used, key) for key in ("daily_gpu", "total_gpu")):
            fail(429, "GPU_QUOTA", "GPU 用时已达配额")
        reservation = int(prior["size"] * cfg["storage_factor"])
        used["storage_bytes"] = db.execute("SELECT coalesce(sum(reserved),0) AS n FROM jobs WHERE user_id=%s",
                                           (uid,)).fetchone()["n"]
        if prior["state"] == "FAILED" and (prior["retained_until"] or 0) > now:
            if disk["free"] - disk["unwritten"] - cfg["minimum_free"] < reservation - prior["size"]:
                fail(507, "DISK_LOW", "工作区没有足够空间保留重试预约")
            if not available(quotas, used, "storage_bytes", reservation - prior["reserved"]):
                fail(429, "STORAGE_QUOTA", "重试预约超过存储配额")
            # Retry uses the same workspace. The worker rechecks the input before starting Jasna.
            db.execute("""UPDATE jobs SET state='QUEUED',retry_key=%s,params=%s,profile=%s,capability=%s,
                          reserved=%s,retained_until=NULL,error=NULL,progress=NULL,finished=NULL,
                          execution_id=NULL,cancel=false,updated=%s WHERE id=%s""",
                       (idempotency_key, jsonb(params), jsonb(profile), profile["version"], reservation, now, jid))
            return view(owned(db, jid, uid))
    return create(Create(name=prior["name"], size=prior["size"], sha256=prior["sha"],
                         metadata=prior["metadata"], params=params, capability=profile["version"]),
                  request, idempotency_key)


def execution_log_response(db, row, execution, cursor):
    attempt = (db.execute("SELECT id,outcome,elapsed,details FROM attempts WHERE id=%s AND job_id=%s",
                          (execution, row["id"])).fetchone() if execution else
               db.execute("""SELECT id,outcome,elapsed,details FROM attempts WHERE job_id=%s
                             ORDER BY started DESC LIMIT 1""", (row["id"],)).fetchone())
    if not attempt:
        return {"execution_id": None, "entries": [], "cursor": 0, "available": False}
    batch = execution_log.read(attempt["id"], cursor)
    return batch | {"outcome": attempt["outcome"], "elapsed": attempt["elapsed"],
                    "returncode": attempt["details"].get("returncode"), "signal": attempt["details"].get("signal")}


@app.get(API + "/jobs/{jid}/execution-log")
def job_execution_log(jid: str, request: Request, execution: str | None = Query(None, pattern=r"^[a-f0-9]{32}$"),
                      cursor: int = Query(0, ge=0, le=execution_log.LIMIT)):
    with postgres() as db:
        account = user(db, bearer(request, True))
        return execution_log_response(db, owned(db, jid, account["id"]), execution, cursor)


@app.get(ADMIN + "/jobs/{jid}/execution-log")
def admin_execution_log(jid: str, request: Request,
                        execution: str | None = Query(None, pattern=r"^[a-f0-9]{32}$"),
                        cursor: int = Query(0, ge=0, le=execution_log.LIMIT)):
    with sessions.authenticated(request) as (db, _):
        row = db.execute("SELECT id FROM jobs WHERE id=%s", (jid,)).fetchone()
        if not row:
            fail(404, "JOB_NOT_FOUND", "任务不存在")
        return execution_log_response(db, row, execution, cursor)


@app.post(API + "/jobs/{jid}/upload")
@app.get(API + "/jobs/{jid}/upload")
def upload_status(jid: str, request: Request):
    with postgres() as db:
        current = user(db, bearer(request, True), True)
        row = owned(db, jid, current["id"])
        return {"offset": row["offset_bytes"], "size": row["size"], "lease": row["lease"], "state": row["state"]}


def throttle(db, uid, direction, amount, speed, allow_wait):
    if not speed:
        return 0
    now = time.time()
    row = db.execute("SELECT occupied_until FROM transfer_clock WHERE user_id=%s AND direction=%s FOR UPDATE",
                     (uid, direction)).fetchone()
    start = max(now, row["occupied_until"]) if row else now
    if start - now > (15 if allow_wait else 0.25):
        fail(429, "RATE_LIMIT", "账户传输速率已达上限")
    delay = amount / speed
    if delay > (15 if allow_wait else 10):
        fail(429, "RATE_LIMIT", "分块过大，请减小分块以满足账户传输速率")
    end = start + delay
    db.execute("""INSERT INTO transfer_clock VALUES (%s,%s,%s) ON CONFLICT(user_id,direction)
               DO UPDATE SET occupied_until=excluded.occupied_until""", (uid, direction, end))
    return end - now


def open_upload_file(jid):
    folder = workspace(jid, True)
    file = folder / "input.video"
    try:
        fd = os.open(file, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, WORK_FILE_MODE)
    except FileExistsError:
        return os.open(file, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if WORK_FILE_MODE == 0o660:
            os.fchmod(fd, WORK_FILE_MODE)
        fsync_dir(folder)
        fsync_dir(WORK)
    except OSError:
        os.close(fd)
        raise
    return fd


def verify_upload_inode(jid, fd):
    if not os.path.samestat(os.fstat(fd), (workspace(jid) / "input.video").stat()):
        fail(409, "UPLOAD_NOT_AUTHORIZED", "上传工作区已变更")


def upload_credit(jid, authorization, uid, count, kind, fd):
    with postgres() as db:
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,13))", (uid,))
        current, row, cfg = live_upload(db, jid, authorization, True)
        if row["upload_protocol"] != kind:
            fail(409, "UPLOAD_NOT_AUTHORIZED", "上传会话已失效")
        if fd is not None:
            verify_upload_inode(jid, fd)
        account_data(db, uid, "up", count, current["quotas"])
        now = time.time()
        db.execute("UPDATE jobs SET lease=%s,state='UPLOADING',updated=%s,upload_started=coalesce(upload_started,%s) WHERE id=%s",
                   (now + cfg["upload_lease"], now, now, jid))
        speed = current["quotas"]["upload_rate"]
        return throttle(db, uid, "up", count, speed, True)


@app.patch(API + "/jobs/{jid}/upload")
async def upload(jid: str, request: Request, upload_offset: int = Header(ge=0, le=10**15)):
    authorization = bearer(request, True)
    content_length = request.headers.get("content-length")
    declared = int(content_length) if content_length is not None else None

    def owner():
        with postgres() as db:
            current, _, _ = live_upload(db, jid, authorization)
            return current["id"], current["quotas"]["upload_rate"]

    uid, bandwidth = await run_in_threadpool(owner)
    with TRANSFERS.take(uid, "up", jid, -1) as admitted:
        if not admitted:
            fail(429, "RATE_LIMIT", "已有顺序分块正在上传")

        def prepare():
            with postgres() as db:
                _, row, cfg = live_upload(db, jid, authorization, True)
                if row["upload_protocol"] == 2:
                    fail(409, "UPLOAD_PROTOCOL", "此任务正在使用分段上传")
                if upload_offset != row["offset_bytes"]:
                    fail(409, "UPLOAD_OFFSET", "上传偏移已变更，请重新查询")
                limit = min(CHUNK, row["size"] - upload_offset)
                if declared is not None and declared > limit:
                    fail(413, "UPLOAD_SIZE", "分块超过声明大小")
                if shutil.disk_usage(WORK).free - (declared or limit) < cfg["minimum_free"]:
                    fail(507, "DISK_LOW", "工作区可用空间不足")
                db.execute("UPDATE jobs SET upload_protocol=1 WHERE id=%s", (jid,))
                fd = open_upload_file(jid)
                try:
                    if os.fstat(fd).st_size < upload_offset:
                        fail(409, "WORKSPACE_MISSING", "上传文件缺失，请取消并重新创建任务")
                    os.ftruncate(fd, upload_offset)
                except BaseException:
                    os.close(fd)
                    raise
                return fd, limit

        def commit():
            began = time.monotonic()
            os.fdatasync(fd)
            elapsed = time.monotonic() - began
            with postgres() as db:
                _, row, cfg = live_upload(db, jid, authorization, True)
                verify_upload_inode(jid, fd)
                if row["offset_bytes"] != upload_offset or row["upload_protocol"] != 1:
                    fail(409, "UPLOAD_OFFSET", "上传偏移已变更")
                now = time.time()
                state = "VERIFYING_INPUT" if position == row["size"] else "UPLOADING"
                db.execute("UPDATE jobs SET offset_bytes=%s,state=%s,lease=%s,updated=%s WHERE id=%s",
                           (position, state, now + cfg["upload_lease"], now, jid))
                if state == "VERIFYING_INPUT":
                    db.execute("UPDATE jobs SET upload_seconds=greatest(0,%s-upload_started) WHERE id=%s", (now, jid))
            TRANSFERS.record(uid, "up", jid, 0, elapsed)
            return {"offset": position, "state": state}

        try:
            fd, limit = await run_in_threadpool(prepare)
        except OSError:
            fail(507, "DISK_WRITE", "工作区写入失败")

        position, pending, last = upload_offset, 0, time.monotonic()
        async def flush():
            nonlocal pending, last
            amount, pending = pending, 0
            if not amount:
                return
            delay = await run_in_threadpool(upload_credit, jid, authorization, uid, amount, 1, fd)
            TRANSFERS.record(uid, "up", jid, amount)
            last = time.monotonic()
            if delay:
                await asyncio.sleep(delay)
        try:
            async for block in stream_blocks(request, declared if declared is not None else limit,
                                            min(BUFFER, bandwidth) if bandwidth else BUFFER,
                                            exact=declared is not None):
                pending += len(block)
                if bandwidth or time.monotonic() - last >= 3:
                    await flush()
                await run_in_threadpool(write_at, fd, block, position)
                position += len(block)
            await flush()
            if position == upload_offset:
                fail(422, "EMPTY_CHUNK", "上传分块为空")
            return await run_in_threadpool(commit)
        except OSError:
            fail(507, "DISK_WRITE", "工作区写入或同步失败")
        finally:
            try:
                try:
                    await flush()
                except Exception:
                    pass
            finally:
                os.close(fd)


def result_row(db, jid, authorization):
    current = user(db, authorization)
    row = owned(db, jid, current["id"])
    if row["state"] != "RESULT_READY":
        fail(409, "RESULT_UNAVAILABLE", "成果尚未就绪、已确认或已过期")
    if row["params"].get("output-container") not in {"mkv", "mp4", "mov"}:
        fail(409, "RESULT_UNAVAILABLE", "远程成果的容器标识无效")
    return current, row


@app.get(API + "/jobs/{jid}/result/metadata", include_in_schema=False)
@app.get(API + "/jobs/{jid}/result")
def result(jid: str, request: Request):
    with postgres() as db:
        _, row = result_row(db, jid, bearer(request, True))
        return {"size": row["result_size"], "sha256": row["result_sha"], "etag": '"' + row["result_sha"] + '"',
                "extension": row["params"]["output-container"], "metadata": row["result_meta"],
                "expires": max(row["finished"] + settings(db)["result_ttl"], row["download_until"] or 0)}


@app.get(API + "/jobs/{jid}/download", operation_id="download_result")
@app.head(API + "/jobs/{jid}/download", operation_id="download_result_head")
def download(jid: str, request: Request):
    authorization = bearer(request, True)
    with postgres() as db:
        current, row = result_row(db, jid, authorization)
        size, sha = row["result_size"], row["result_sha"]
        ext = row["params"]["output-container"]
        uid = current["id"]
    etag = '"' + sha + '"'
    headers = {"ETag": etag, "Accept-Ranges": "bytes", "Cache-Control": "private, no-store",
               "Content-Disposition": f'attachment; filename="result.{ext}"'}
    raw_range = request.headers.get("range")
    if request.headers.get("if-range", etag) != etag:
        raw_range = None
    region = byte_range(raw_range, size)
    if region is None:
        return Response(status_code=416, headers=dict(headers, **{"Content-Range": f"bytes */{size}"}))
    start, end = region
    length = end - start + 1
    status = 206 if raw_range else 200
    headers["Content-Length"] = str(length)
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    try:
        path = workspace(jid) / ("result." + ext)
        with media.regular_at(None, path) as fd:
            if os.fstat(fd).st_size != size:
                raise OSError
    except (OSError, ValueError):
        with postgres() as db:
            db.execute("""UPDATE jobs SET state='EXPIRED',error='WORKSPACE_MISSING',updated=%s
                       WHERE id=%s AND state='RESULT_READY'""", (time.time(), jid))
        fail(410, "WORKSPACE_MISSING", "服务器临时成果已丢失")
    if request.method == "HEAD":
        return Response(status_code=status, headers=headers, media_type="application/octet-stream")
    with postgres() as db:
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,13))", (uid,))
        account, live = result_row(db, jid, authorization)
        quota = account["quotas"]
        now = time.time()
        db.execute("SELECT pg_advisory_xact_lock(1908721304)")
        if account["paused"]:
            fail(409, "RESULT_UNAVAILABLE", "账户传输已暂停")
        global_count = db.execute("SELECT coalesce(sum(download_active),0) AS n FROM jobs WHERE download_until>%s",
                                  (now,)).fetchone()["n"]
        if global_count >= 64:
            fail(429, "RATE_LIMIT", "服务器达到并行下载上限")
        if not available(quota, usage(db, uid), "download_bytes", length):
            fail(429, "DOWNLOAD_QUOTA", "下载流量超过账户配额")
        active_count = db.execute("""SELECT coalesce(sum(download_active),0) AS n FROM jobs
                                      WHERE user_id=%s AND download_until>%s""", (uid, now)).fetchone()["n"]
        if active_count >= CONNECTIONS:
            fail(429, "RATE_LIMIT", "此账户达到并行下载上限")
        if not live["download_active"] or (live["download_until"] or 0) < now:
            cfg = settings(db)
            active_jobs = db.execute("""SELECT count(*) AS n FROM jobs WHERE download_until>%s AND download_active>0""",
                                     (now,)).fetchone()["n"]
            if active_jobs >= cfg["active_downloads"]:
                fail(429, "RATE_LIMIT", "下载任务并发已满")
        if (live["download_until"] or 0) < now:
            db.execute("UPDATE jobs SET download_active=0 WHERE id=%s", (jid,))
        elif live["download_active"] >= CONNECTIONS:
            fail(429, "RATE_LIMIT", "此成果达到并行下载上限")
        db.execute("UPDATE jobs SET download_active=download_active+1,download_until=%s WHERE id=%s",
                   (now + 90, jid))

    def stream():
        try:
            with media.regular_at(None, path) as fd:
                position = start
                while position <= end:
                    bandwidth = quota["download_rate"]
                    window = min(CHUNK, end - position + 1)
                    if bandwidth:
                        window = min(window, bandwidth, BUFFER)
                    try:
                        with postgres() as db:
                            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,13))", (uid,))
                            account, _ = result_row(db, jid, authorization)
                            if account["paused"]:
                                return
                            quota.update(account["quotas"])
                            if quota["download_rate"]:
                                window = min(window, quota["download_rate"], BUFFER)
                            if quota["download_bytes"] is not None and not available(
                                    quota, usage(db, uid), "download_bytes", window):
                                return
                            delay = throttle(db, uid, "down", window, quota["download_rate"], True)
                            db.execute("UPDATE jobs SET download_until=%s WHERE id=%s", (time.time() + 90, jid))
                            increment(db, uid, downloaded=window)
                    except Exception:
                        return
                    if delay:
                        time.sleep(delay)
                    remaining = window
                    while remaining:
                        payload = os.pread(fd, min(BUFFER, remaining), position)
                        if not payload:
                            return
                        yield payload
                        TRANSFERS.record(uid, "down", jid, len(payload))
                        position += len(payload)
                        remaining -= len(payload)
        finally:
            try:
                with postgres() as db:
                    db.execute("""UPDATE jobs SET download_active=greatest(download_active-1,0) WHERE id=%s""", (jid,))
            except Exception:
                LOG.warning("download lease release failed for job %s", jid)

    return StreamingResponse(stream(), status_code=status, headers=headers, media_type="application/octet-stream")


@app.post(API + "/jobs/{jid}/acknowledge")
def acknowledge(jid: str, body: Receipt, request: Request):
    with postgres() as db:
        current = user(db, bearer(request, True), True)
        row = owned(db, jid, current["id"], True)
        if row["state"] not in ("RESULT_READY", "ACKNOWLEDGED", "CLEANED"):
            fail(409, "RESULT_UNAVAILABLE", "没有可确认的成果")
        if (row["result_size"], row["result_sha"]) != (body.size, body.sha256):
            fail(409, "RESULT_MISMATCH", "成果校验信息不匹配")
        if not row["acknowledged"]:
            now = time.time()
            db.execute("UPDATE jobs SET state='ACKNOWLEDGED',acknowledged=%s,updated=%s WHERE id=%s", (now, now, jid))
        return {"ok": True}


@app.get(API + "/events")
def events(request: Request):
    authorization = bearer(request, True)
    with postgres() as db:
        user(db, authorization, True)

    def snapshot():
        with postgres() as db:
            uid = user(db, authorization)["id"]
            rows = db.execute("SELECT * FROM jobs WHERE user_id=%s ORDER BY updated DESC LIMIT 80", (uid,)).fetchall()
            return [view(row) for row in rows]
    return event_response(request, snapshot)


@app.get(ADMIN + "/openapi.json", include_in_schema=False)
def openapi(request: Request):
    with sessions.authenticated(request):
        return app.openapi()


@app.get(ADMIN + "/overview")
def overview(request: Request):
    with sessions.authenticated(request) as (db, _):
        now = time.time()
        counts = db.execute("SELECT state,count(*) AS total FROM jobs GROUP BY state").fetchall()
        active = db.execute("SELECT * FROM jobs WHERE state=ANY(%s)", (list(ACTIVE_GPU),)).fetchone()
        recent = db.execute("SELECT count(*) AS v FROM users WHERE last_seen>%s", (now - 300,)).fetchone()["v"]
        cfg = settings(db)
        pipeline = db.execute("""SELECT j.id,j.name,j.state,j.size,j.offset_bytes,j.progress,j.retained_until,
                                         j.result_size,j.download_active,j.updated,u.name AS username
                                  FROM jobs j JOIN users u ON u.id=j.user_id
                                  WHERE j.state=ANY(%s) ORDER BY j.updated DESC LIMIT 80""",
                              (list(OCCUPIED) + ["WAITING_RESOURCES"],)).fetchall()
        utilization = db.execute("""SELECT reason,sum(seconds) AS seconds FROM gpu_time
                                     WHERE day=(now() AT TIME ZONE 'UTC')::date GROUP BY reason""").fetchall()
        return {"storage": allocation(db), "worker": worker_status(db), "states": counts,
                "pipeline": pipeline, "gpu_time": utilization, "transfers": TRANSFERS.report()["recent"],
                "active": view(active) if active else None, "recent": recent, "settings": cfg,
                "capability": current_profile(db, cfg), "system": dict(SYSTEM) if cfg["monitoring_enabled"] else {}}


@app.get(ADMIN + "/model-options")
def model_options(request: Request):
    with sessions.authenticated(request):
        return {permission: {"label": PARAMETERS[key]["label"],
                             "options": [v for v in PARAMETERS[key]["options"] if v != "none"]}
                for key, permission in MODEL_LIMITS.items()}


@app.get(ADMIN + "/users")
def users(request: Request, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200)):
    with sessions.authenticated(request) as (db, _):
        return [user_view(row) for row in db.execute("SELECT * FROM users ORDER BY name LIMIT %s OFFSET %s",
                                                    (limit, offset)).fetchall()]


@app.post(ADMIN + "/users", status_code=201)
def add_user(body: User, request: Request):
    with sessions.authenticated(request) as (db, admin):
        row = db.execute("""INSERT INTO users(id,name,note,enabled,paused,expires,priority,quotas)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (name) DO NOTHING RETURNING *""",
                         (uuid.uuid4().hex, body.name, body.note, body.enabled, body.paused, body.expires,
                          body.priority, jsonb(body.quotas.model_dump()))).fetchone()
        if not row:
            fail(409, "USER_EXISTS", "账户名称已存在")
        audit(db, admin["username"], "user.create", row["id"])
        return user_view(row)


def get_user(db, uid):
    row = db.execute("SELECT * FROM users WHERE id=%s", (uid,)).fetchone()
    if not row:
        fail(404, "USER_NOT_FOUND", "账户不存在")
    return row


@app.put(ADMIN + "/users/{uid}")
def update_user(uid: str, body: User, request: Request):
    with sessions.authenticated(request) as (db, admin):
        lock(db)
        get_user(db, uid)
        if db.execute("SELECT 1 FROM users WHERE name=%s AND id<>%s", (body.name, uid)).fetchone():
            fail(409, "USER_EXISTS", "账户名称已存在")
        row = db.execute("""UPDATE users SET name=%s,note=%s,enabled=%s,paused=%s,expires=%s,priority=%s,quotas=%s
                         WHERE id=%s RETURNING *""",
                         (body.name, body.note, body.enabled, body.paused, body.expires, body.priority,
                          jsonb(body.quotas.model_dump()), uid)).fetchone()
        audit(db, admin["username"], "user.update", uid)
        return user_view(row)


@app.delete(ADMIN + "/users/{uid}")
def delete_user(uid: str, request: Request):
    with sessions.authenticated(request) as (db, admin):
        lock(db)
        get_user(db, uid)
        if db.execute("SELECT 1 FROM jobs WHERE user_id=%s AND (state<>ALL(%s) OR NOT cleaned)",
                      (uid, list(TERMINAL))).fetchone():
            fail(409, "USER_HAS_WORK", "请先取消未完成任务，等待成果到期或由用户确认接收，并等待清理完成")
        # Preserve referential integrity for historical statistics and remove identifying fields.
        db.execute("DELETE FROM tokens WHERE user_id=%s", (uid,))
        db.execute("UPDATE users SET name=%s,note='',enabled=false,paused=true,expires=0 WHERE id=%s",
                   ("deleted-" + uid, uid))
        audit(db, admin["username"], "user.delete", uid)
        return {"ok": True}


@app.get(ADMIN + "/users/{uid}/tokens")
def tokens(uid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        get_user(db, uid)
        return db.execute("""SELECT id,name,created,expires,last_seen,revoked FROM tokens
                          WHERE user_id=%s ORDER BY created DESC""", (uid,)).fetchall()


@app.post(ADMIN + "/users/{uid}/tokens")
def add_token(uid: str, body: Token, request: Request):
    with sessions.authenticated(request) as (db, admin):
        lock(db)
        get_user(db, uid)
        value, tid = secret(), uuid.uuid4().hex
        db.execute("INSERT INTO tokens(id,user_id,name,digest,created,expires) VALUES (%s,%s,%s,%s,%s,%s)",
                   (tid, uid, body.name, fingerprint(value), time.time(), body.expires))
        audit(db, admin["username"], "token.create", tid)
        return {"id": tid, "token": value}


@app.delete(ADMIN + "/users/{uid}/tokens")
@app.delete(ADMIN + "/users/{uid}/tokens/{tid}")
def revoke(uid: str, request: Request, tid: str | None = None):
    with sessions.authenticated(request) as (db, admin):
        get_user(db, uid)
        if tid is None:
            db.execute("UPDATE tokens SET revoked=true WHERE user_id=%s", (uid,))
        else:
            db.execute("UPDATE tokens SET revoked=true WHERE user_id=%s AND id=%s", (uid, tid))
        audit(db, admin["username"], "token.revoke", tid or uid)
        return {"ok": True}


@app.get(ADMIN + "/jobs")
def admin_jobs(request: Request, uid: str = "", state: str = "", offset: int = Query(0, ge=0),
               limit: int = Query(100, ge=1, le=200)):
    with sessions.authenticated(request) as (db, _):
        rows = db.execute("""SELECT j.*,u.name AS owner FROM jobs j JOIN users u ON j.user_id=u.id
                          WHERE (%s='' OR j.user_id=%s) AND (%s='' OR j.state=%s)
                          ORDER BY j.created DESC,j.id LIMIT %s OFFSET %s""",
                          (uid, uid, state, state, limit, offset)).fetchall()
        return [dict(view(row), owner=row["owner"], priority=row["priority"], reserved=row["reserved"]) for row in rows]


@app.get(ADMIN + "/jobs/{jid}/attempts")
def admin_attempts(jid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        return db.execute("SELECT * FROM attempts WHERE job_id=%s ORDER BY started DESC", (jid,)).fetchall()


@app.post(ADMIN + "/jobs/{jid}/cancel")
def admin_cancel(jid: str, request: Request):
    with sessions.authenticated(request) as (db, admin):
        cancel_job(db, jid, time.time())
        audit(db, admin["username"], "job.cancel", jid)
        return {"ok": True}


@app.put(ADMIN + "/jobs/{jid}/priority")
def admin_priority(jid: str, body: JobControl, request: Request):
    with sessions.authenticated(request) as (db, admin):
        if not db.execute("UPDATE jobs SET priority=%s WHERE id=%s", (body.priority, jid)).rowcount:
            fail(404, "JOB_NOT_FOUND", "任务不存在")
        audit(db, admin["username"], "job.priority", jid)
        return {"ok": True}


@app.get(ADMIN + "/settings")
def export_config(request: Request):
    with sessions.authenticated(request) as (db, _):
        full = settings(db)
        return {key: full[key] for key in Config.model_fields}


@app.put(ADMIN + "/settings")
def save_config(body: Config, request: Request):
    if set(body.enabled_parameters or []) - set(PARAMETERS) or set(body.defaults) - set(PARAMETERS):
        fail(422, "CAPABILITY_SETTINGS", "能力定义包含未知参数")
    with sessions.authenticated(request) as (db, admin):
        lock(db)
        old = settings(db)
        value = dict(old, **body.model_dump())
        actual = current_profile(db, value)
        if body.defaults and not actual:
            fail(409, "WORKER_PROFILE", "配置默认参数前，请先接入可识别的 Jasna 环境")
        if actual:
            try:
                if set(body.defaults) - set(actual["parameters"]):
                    raise ValueError("默认参数必须由当前能力定义启用")
                validated(actual, body.defaults)
            except ValueError as exc:
                fail(422, "CAPABILITY_SETTINGS", str(exc))
        db.execute("UPDATE config SET value=%s WHERE id=1", (jsonb(value),))
        if value["maintenance"] and not value["drain"]:
            for row in db.execute("SELECT id FROM jobs WHERE state=ANY(%s)",
                                  (list(OCCUPIED[:-2]),)).fetchall():
                cancel_job(db, row["id"], time.time())
        audit(db, admin["username"], "settings.update", "server")
        return body


@app.post(ADMIN + "/environment/check")
def check_environment(request: Request):
    with sessions.authenticated(request) as (db, admin):
        lock(db)
        cfg = settings(db)
        cfg["check_at"] = time.time()
        db.execute("UPDATE config SET value=%s WHERE id=1", (jsonb(cfg),))
        audit(db, admin["username"], "environment.check", "worker")
        return {"queued": True}


@app.get(ADMIN + "/audit")
def audit_log(request: Request, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200)):
    with sessions.authenticated(request) as (db, _):
        return db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT %s OFFSET %s", (limit, offset)).fetchall()


@app.get(ADMIN + "/usage")
def stats(request: Request, start: date | None = None, end: date | None = None, uid: str = "",
          format: str = Query("json", pattern="^(json|csv)$")):
    if start and end and start > end:
        fail(422, "DATE_RANGE", "结束日期早于开始日期")
    with sessions.authenticated(request) as (db, _):
        rows = db.execute("""SELECT u.id,u.name,coalesce(sum(s.started),0) AS videos,
                          coalesce(sum(s.succeeded),0) AS succeeded,coalesce(sum(s.failed),0) AS failed,
                          coalesce(sum(s.gpu),0) AS gpu,coalesce(sum(s.uploaded),0) AS uploaded,
                          coalesce(sum(s.downloaded),0) AS downloaded,
                          (SELECT coalesce(sum(reserved),0) FROM jobs WHERE user_id=u.id) AS storage,
                          (SELECT max(created) FROM jobs WHERE user_id=u.id) AS latest
                          FROM users u LEFT JOIN usage s ON u.id=s.user_id
                          AND (%s::date IS NULL OR s.day >= %s) AND (%s::date IS NULL OR s.day <= %s)
                          WHERE (%s='' OR u.id=%s) GROUP BY u.id,u.name ORDER BY u.name""",
                          (start, start, end, end, uid, uid)).fetchall()
        cfg = settings(db)
        for row in rows:
            for key in ("videos", "succeeded", "failed", "uploaded", "downloaded", "storage"):
                row[key] = int(row[key])
            row["estimated_cost"] = round(row["gpu"] / 3600 * cfg["gpu_hour_price"] +
                                          (row["uploaded"] + row["downloaded"]) / 2**30 * cfg["network_gib_price"], 4)
        if format == "csv":
            output = io.StringIO()
            writer = csv.writer(output)
            keys = ["id", "name", "videos", "succeeded", "failed", "gpu", "uploaded", "downloaded",
                    "storage", "latest", "estimated_cost"]
            writer.writerow(keys)
            for row in rows:
                name = row["name"]
                if name.lstrip().startswith(("=", "+", "-", "@")) or name.startswith(("\t", "\r", "\n")):
                    name = "'" + name
                writer.writerow([name if k == "name" else row[k] for k in keys])
            return Response(output.getvalue(), media_type="text/csv",
                            headers={"Content-Disposition": 'attachment; filename="jrm-share-usage.csv"'})
        totals = {key: sum(row[key] for row in rows) for key in
                  ("videos", "succeeded", "failed", "gpu", "uploaded", "downloaded", "storage", "estimated_cost")}
        return {"users": rows, "total": totals}


class Discard(Input):
    reason: str = Field(min_length=1, max_length=500)


@app.get(ADMIN + "/storage")
def storage(request: Request):
    with sessions.authenticated(request) as (db, _):
        disk = allocation(db)
        active = []
        orphans = []
        with os.scandir(WORK) as entries:
            for item in entries:
                if not ID.fullmatch(item.name) or not item.is_dir(follow_symlinks=False):
                    continue
                row = db.execute("SELECT id,state,reserved,cleanup_error,cleaned FROM jobs WHERE id=%s",
                                 (item.name,)).fetchone()
                if not row or row["cleaned"]:
                    if len(orphans) < 1000:
                        orphans.append(item.name)
                elif len(active) < 1000:
                    active.append(row)
        errors = db.execute("""SELECT id,state,cleanup_error,cleanup_after FROM jobs WHERE cleanup_error IS NOT NULL
                            ORDER BY cleanup_after LIMIT 200""").fetchall()
        return {"disk": disk, "active": active, "orphans": orphans, "errors": errors}


@app.post(ADMIN + "/storage/{jid}/retry")
def retry_cleanup(jid: str, request: Request):
    with sessions.authenticated(request) as (db, admin):
        row = db.execute("SELECT id,state,cleanup_error FROM jobs WHERE id=%s FOR UPDATE", (jid,)).fetchone()
        if not row or not row["cleanup_error"]:
            fail(409, "CLEANUP_STATE", "没有需要重试的清理记录")
        db.execute("UPDATE jobs SET cleanup_after=NULL WHERE id=%s", (jid,))
        audit(db, admin["username"], "cleanup.retry", jid)
    return {"ok": True}


@app.post(ADMIN + "/storage/{jid}/discard")
def discard(jid: str, body: Discard, request: Request):
    with sessions.authenticated(request) as (db, admin):
        lock(db)
        row = db.execute("SELECT state FROM jobs WHERE id=%s FOR UPDATE", (jid,)).fetchone()
        if not row or row["state"] != "RESULT_READY":
            fail(409, "DISCARD_STATE", "只能删除仍在等待用户接收的成果")
        db.execute("""UPDATE jobs SET state='EXPIRED',finished=%s,updated=%s,error='RESULT_DISCARDED',progress=%s
                   WHERE id=%s""", (time.time(), time.time(), jsonb({"discard_reason": body.reason}), jid))
        audit(db, admin["username"], "result.discard", jid)
    return {"ok": True}


@app.delete(ADMIN + "/storage/orphans/{jid}")
def remove_orphan(jid: str, request: Request):
    if not ID.fullmatch(jid):
        fail(404, "WORKSPACE_NOT_FOUND", "工作区不存在")
    with sessions.authenticated(request) as (db, admin):
        lock(db)
        row = db.execute("SELECT state,cleaned FROM jobs WHERE id=%s FOR UPDATE", (jid,)).fetchone()
        if row and not row["cleaned"]:
            fail(409, "WORKSPACE_ACTIVE", "工作区仍绑定有效任务")
        try:
            delete_workspace(jid)
            fsync_dir(WORK)
        except (OSError, ValueError):
            fail(507, "WORKSPACE_CLEANUP", "文件系统拒绝清理")
        audit(db, admin["username"], "cleanup.orphan", jid)
    return {"ok": True}


class UploadPlan(Input):
    segment_size: int = Field(default=SEGMENT, ge=CHUNK, le=MAX_SEGMENT)


def live_upload(db, jid, authorization, update=False):
    current = user(db, authorization)
    row = owned(db, jid, current["id"], update)
    cfg = settings(db)
    if (row["state"] not in UPLOAD or row["lease"] <= time.time() or row["cancel"]
            or not row["reserved"] or current["paused"] or (cfg["maintenance"] and not cfg["drain"])):
        fail(409, "UPLOAD_NOT_AUTHORIZED", "上传许可已失效或暂停")
    return current, row, cfg


@app.post(API + "/jobs/{jid}/upload/session")
def upload_session(jid: str, body: UploadPlan, request: Request):
    with postgres() as db:
        _, row, _ = live_upload(db, jid, bearer(request, True), True)
        session = db.execute("SELECT segment_size FROM upload_sessions WHERE job_id=%s", (jid,)).fetchone()
        if session is None:
            if row["offset_bytes"] or row["upload_protocol"] == 1:
                return {"protocol": 1}
            # A bounded manifest keeps even unusually large jobs cheap to resume.
            step = max(body.segment_size, (row["size"] + 65535) // 65536)
            if step > MAX_SEGMENT:
                return {"protocol": 1}
            db.execute("INSERT INTO upload_sessions VALUES (%s,%s)", (jid, step))
            db.execute("UPDATE jobs SET upload_protocol=2 WHERE id=%s", (jid,))
        else:
            step = session["segment_size"]
        completed = db.execute("SELECT idx FROM upload_segments WHERE job_id=%s ORDER BY idx", (jid,)).fetchall()
        return {"protocol": 2, "segment_size": step, "size": row["size"],
                "sha256": row["sha"], "committed": [item["idx"] for item in completed]}


def account_data(db, uid, direction, count, quotas):
    key = "upload_bytes" if direction == "up" else "download_bytes"
    if quotas.get(key) is not None and not available(quotas, usage(db, uid), key, count):
        fail(429, "UPLOAD_QUOTA" if direction == "up" else "DOWNLOAD_QUOTA", "传输流量超过账户配额")
    increment(db, uid, **{"uploaded" if direction == "up" else "downloaded": count})


async def stream_blocks(request, size, block_size=BUFFER, exact=True):
    source = request.stream().__aiter__()
    received = 0
    while True:
        try:
            block = await asyncio.wait_for(anext(source), timeout=60)
        except StopAsyncIteration:
            break
        except TimeoutError:
            fail(408, "CHUNK_TIMEOUT", "连接 60 秒内未收到上传数据")
        received += len(block)
        if received > size:
            fail(413, "UPLOAD_SIZE", "请求超出声明的长度")
        if block:
            for offset in range(0, len(block), block_size):
                yield memoryview(block)[offset:offset + block_size]
    if exact and received != size:
        fail(422, "SEGMENT_LENGTH", "实际长度与声明长度不一致")


@app.put(API + "/jobs/{jid}/upload/segments/{idx}")
async def upload_segment(jid: str, idx: int, request: Request,
                         content_length: int = Header(ge=1, le=MAX_SEGMENT),
                         segment_sha256: str = Header(pattern=SHA)):
    authorization = bearer(request, True)

    def prepare():
        with postgres() as db:
            current, row, _ = live_upload(db, jid, authorization)
            session = db.execute("SELECT segment_size FROM upload_sessions WHERE job_id=%s", (jid,)).fetchone()
            if not session or not 0 <= idx < (row["size"] + session["segment_size"] - 1) // session["segment_size"]:
                fail(404, "SEGMENT_RANGE", "分段不存在")
            start = idx * session["segment_size"]
            if min(session["segment_size"], row["size"] - start) != content_length:
                fail(422, "SEGMENT_LENGTH", "分段长度无效")
            return current["id"], start, current["quotas"]["upload_rate"]

    uid, start, bandwidth = await run_in_threadpool(prepare)
    with TRANSFERS.take(uid, "up", jid, idx) as admitted:
        if not admitted:
            fail(429, "RATE_LIMIT", "分段已在上传或达到连接上限")

        def open_input():
            with postgres() as db:
                _, row, cfg = live_upload(db, jid, authorization, True)
                if row["upload_protocol"] != 2 or not db.execute(
                        "SELECT 1 FROM upload_sessions WHERE job_id=%s", (jid,)).fetchone():
                    fail(409, "UPLOAD_NOT_AUTHORIZED", "上传会话已失效")
                old = db.execute("SELECT sha FROM upload_segments WHERE job_id=%s AND idx=%s", (jid, idx)).fetchone()
                if old:
                    if old["sha"] != segment_sha256:
                        fail(409, "SEGMENT_CONFLICT", "已确认分段的校验值不一致")
                    return None
                if shutil.disk_usage(WORK).free - content_length < cfg["minimum_free"]:
                    fail(507, "DISK_LOW", "工作区可用空间不足")
                return open_upload_file(jid)

        def commit(fd):
            started = time.monotonic()
            os.fdatasync(fd)
            elapsed = time.monotonic() - started
            with postgres() as db:
                _, row, cfg = live_upload(db, jid, authorization, True)
                # A canceled or expired session can be cleaned and re-granted. Never
                # publish a checkpoint for an unlinked file from the previous grant.
                verify_upload_inode(jid, fd)
                db.execute("INSERT INTO upload_segments VALUES (%s,%s,%s,%s,%s)",
                           (jid, idx, content_length, segment_sha256, time.time()))
                total = row["offset_bytes"] + content_length
                db.execute("UPDATE jobs SET offset_bytes=%s,updated=%s,lease=%s WHERE id=%s",
                           (total, time.time(), time.time() + cfg["upload_lease"], jid))
            TRANSFERS.record(uid, "up", jid, 0, elapsed)

        try:
            fd = await run_in_threadpool(open_input)
        except OSError:
            fail(507, "DISK_WRITE", "工作区写入失败")
        pending = 0
        def renew(count):
            return upload_credit(jid, authorization, uid, count, 2, fd)

        try:
            sha = hashlib.sha256()
            position, last = start, time.monotonic()
            async for block in stream_blocks(request, content_length, min(BUFFER, bandwidth) if bandwidth else BUFFER):
                pending += len(block)
                if bandwidth or pending >= 4 * CHUNK or time.monotonic() - last >= 3:
                    # A limited account receives smaller writes. The sleeping client
                    # holds no transaction or row lock.
                    amount, pending = pending, 0
                    delay = await run_in_threadpool(renew, amount)
                    TRANSFERS.record(uid, "up", jid, amount)
                    last = time.monotonic()
                    if delay:
                        await asyncio.sleep(delay)
                sha.update(block)
                if fd is not None:
                    await run_in_threadpool(write_at, fd, block, position)
                position += len(block)
            if pending:
                amount, pending = pending, 0
                await run_in_threadpool(renew, amount)
                TRANSFERS.record(uid, "up", jid, amount)
            if sha.hexdigest() != segment_sha256:
                fail(422, "SEGMENT_HASH", "上传分段校验失败")
            if fd is not None:
                await run_in_threadpool(commit, fd)
        except OSError:
            fail(507, "DISK_WRITE", "工作区写入或同步失败")
        finally:
            try:
                if pending:
                    # Count the tail received before a disconnect. It was never made durable.
                    try:
                        await run_in_threadpool(renew, pending)
                    except Exception:
                        pass
            finally:
                if fd is not None:
                    os.close(fd)
        return {"committed": idx}


@app.post(API + "/jobs/{jid}/upload/complete")
def complete_upload(jid: str, request: Request):
    authorization = bearer(request, True)
    with postgres() as db:
        current = user(db, authorization)
        row = owned(db, jid, current["id"], True)
        if row["offset_bytes"] == row["size"] and row["state"] not in (*UPLOAD, "WAITING_RESOURCES"):
            return {"state": row["state"]}
        _, row, _ = live_upload(db, jid, authorization)
        session = db.execute("SELECT segment_size FROM upload_sessions WHERE job_id=%s", (jid,)).fetchone()
        if not session:
            fail(409, "UPLOAD_OFFSET", "分段会话不存在")
        counts = db.execute("SELECT count(*) AS n,coalesce(sum(length),0) AS size FROM upload_segments WHERE job_id=%s",
                            (jid,)).fetchone()
        if (counts["n"] != (row["size"] + session["segment_size"] - 1) // session["segment_size"]
                or counts["size"] != row["size"] or row["offset_bytes"] != row["size"]):
            fail(409, "UPLOAD_OFFSET", "仍有分段未确认")
        # The existing Worker verifies length and whole-file SHA-256 before QUEUED.
        now = time.time()
        db.execute("""UPDATE jobs SET state='VERIFYING_INPUT',updated=%s,
                      upload_seconds=greatest(0,%s-upload_started) WHERE id=%s""", (now, now, jid))
    return {"state": "VERIFYING_INPUT"}


class NetworkRun(Input):
    size: int = Field(16 * 2**20, ge=1, le=2 * MAX_SEGMENT)
    connections: int = Field(1, ge=1, le=CONNECTIONS)


NETWORK = {}
NETWORK_LOCK = threading.Lock()
NETWORK_BLOCK = os.urandom(BUFFER)


def network_namespace():
    try:
        return Path("/proc/sys/net/ipv4/tcp_congestion_control").read_text().strip()
    except OSError:
        return None


def network_user(db, authorization):
    current = user(db, authorization)
    if current["paused"] or not settings(db)["diagnostics_enabled"]:
        fail(403, "DIAGNOSTICS_DISABLED", "此账户的网络测速不可用")
    return current


@app.post(API + "/network")
def create_network_run(body: NetworkRun, request: Request):
    with postgres() as db:
        uid = network_user(db, bearer(request, True))["id"]
    now = time.monotonic()
    with NETWORK_LOCK:
        for key, run in list(NETWORK.items()):
            if run["expires"] <= now:
                NETWORK.pop(key)
        if len(NETWORK) >= 64 or any(r["uid"] == uid for r in NETWORK.values()):
            fail(429, "DIAGNOSTICS_RATE", "测速频率过高，请稍后再试")
        ticket = uuid.uuid4().hex
        NETWORK[ticket] = {"uid": uid, "expires": now + 300, "cancelled": False,
                           "limit": body.connections, "up": body.size, "down": body.size}
    return {"ticket": ticket, "namespace_congestion": network_namespace()}


@app.delete(API + "/network/{ticket}")
def stop_network_run(ticket: str, request: Request):
    with postgres() as db:
        uid = user(db, bearer(request, True))["id"]
    with NETWORK_LOCK:
        run = NETWORK.get(ticket)
        if run and run["uid"] == uid:
            run["cancelled"] = True
            run["expires"] = min(run["expires"], time.monotonic() + 10)
    return {"ok": True}


@app.get(API + "/network")
def network_latency(request: Request):
    with postgres() as db:
        network_user(db, bearer(request, True))
    return {"namespace_congestion": network_namespace()}


def network_credit(ticket, direction, length, authorization, *, initial):
    with postgres() as db:
        current = network_user(db, authorization)
        uid = current["id"]
        with NETWORK_LOCK:
            run = NETWORK.get(ticket)
            if not run or run["uid"] != uid or run["cancelled"] or time.monotonic() >= run["expires"]:
                fail(409, "DIAGNOSTICS_EXPIRED", "测速已取消或超时")
            if initial:
                if length > run[direction]:
                    fail(429, "DIAGNOSTICS_BUDGET", "超过本次测速的流量上限")
                run[direction] -= length
                return uid, run["limit"], current["quotas"]["upload_rate" if direction == "up" else "download_rate"]
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,13))", (uid,))
        account_data(db, uid, direction, length, current["quotas"])
        speed = current["quotas"]["upload_rate" if direction == "up" else "download_rate"]
        return throttle(db, uid, direction, length, speed, True)


@app.put(API + "/network/upload")
async def network_upload(request: Request, network_ticket: str = Header(pattern=r"^[a-f0-9]{32}$"),
                         content_length: int = Header(gt=0, le=MAX_SEGMENT)):
    authorization = bearer(request, True)
    uid, limit, speed = await run_in_threadpool(
        lambda: network_credit(network_ticket, "up", content_length, authorization, initial=True))
    with TRANSFERS.take(uid, "diag-up", network_ticket, uuid.uuid4().hex, limit) as admitted:
        if not admitted:
            fail(429, "RATE_LIMIT", "超过测速并发限制")
        pending = 0

        async def credit(amount):
            delay = await run_in_threadpool(
                lambda: network_credit(network_ticket, "up", amount, authorization, initial=False))
            TRANSFERS.record(uid, "diag-up", network_ticket, amount)
            if delay:
                await asyncio.sleep(delay)

        try:
            async for block in stream_blocks(request, content_length, min(BUFFER, speed) if speed else BUFFER):
                pending += len(block)
                if speed or pending >= CHUNK:
                    amount, pending = pending, 0
                    await credit(amount)
        finally:
            if pending:
                await credit(pending)
    return {"received": content_length}


@app.get(API + "/network/download")
def network_download(request: Request, size: int = Query(gt=0, le=MAX_SEGMENT),
                     network_ticket: str = Header(pattern=r"^[a-f0-9]{32}$")):
    authorization = bearer(request, True)
    uid, limit, speed = network_credit(network_ticket, "down", size, authorization, initial=True)

    def content():
        with TRANSFERS.take(uid, "diag-down", network_ticket, uuid.uuid4().hex, limit) as admitted:
            if not admitted:
                return
            remaining = size
            while remaining:
                window = min(remaining, CHUNK, speed or CHUNK)
                try:
                    delay = network_credit(network_ticket, "down", window, authorization, initial=False)
                except Exception:
                    return
                if delay:
                    time.sleep(delay)
                for offset in range(0, window, BUFFER):
                    block = NETWORK_BLOCK[:min(BUFFER, window-offset)]
                    yield block
                    TRANSFERS.record(uid, "diag-down", network_ticket, len(block))
                remaining -= window

    return StreamingResponse(content(), media_type="application/octet-stream", headers={"Content-Length": str(size)})


@app.get(ADMIN + "/network")
def admin_network(request: Request):
    with sessions.authenticated(request) as (db, _):
        limits = db.execute("""SELECT id,name,quotas->'upload_rate' AS upload_rate,quotas->'download_rate' AS download_rate
                              FROM users WHERE enabled ORDER BY last_seen DESC NULLS LAST LIMIT 100""").fetchall()
        downloads = db.execute("""SELECT id,user_id,download_active FROM jobs
                                 WHERE download_active>0 AND download_until>%s LIMIT 64""", (time.time(),)).fetchall()
    return {**TRANSFERS.report(), "limits": limits, "downloads": downloads,
            "namespace_congestion": network_namespace(), "socket_congestion": None}
