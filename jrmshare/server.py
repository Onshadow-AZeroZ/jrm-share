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

from . import media
from .auth import Sessions, fingerprint, secret
from .capabilities import MODEL_LIMITS, PARAMETERS, validated
from .common import API, CHUNK, ID, SHA, Input, application, document, event_response, fail, frontend, fsync_dir, rate
from .db import WORK, migrate, postgres
from .server_range import byte_range
from .queue import (ACTIVE_GPU, OCCUPIED, TERMINAL, Config, Quotas, allocation, audit, available,
                    cancel_job, current_profile, delete_workspace, grant, increment, jsonb, lock,
                    settings, usage, worker_status, workspace)

ADMIN = API + "/admin"
LOG = logging.getLogger("jrmshare.server")
UPLOAD = ("UPLOAD_AUTHORIZED", "UPLOADING")
ORIGIN_ID = os.environ.get("JRM_SERVER_ID")
SYSTEM = {}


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
                                  AND coalesce(cleanup_after,0)<%s ORDER BY updated LIMIT 12 FOR UPDATE SKIP LOCKED""",
                                  (list(UPLOAD), now, list(TERMINAL), now)).fetchall()
                for row in rows:
                    try:
                        delete_workspace(row["id"])
                        fsync_dir(WORK)
                    except (OSError, ValueError):
                        LOG.warning("workspace cleanup failed for job %s", row["id"])
                        db.execute("UPDATE jobs SET cleanup_error='WORKSPACE_CLEANUP',cleanup_after=%s WHERE id=%s",
                                   (now + 60, row["id"]))
                        continue
                    if row["state"] in UPLOAD:
                        db.execute("""UPDATE jobs SET state='WAITING_RESOURCES',seen=0,offset_bytes=0,lease=NULL,
                                   reserved=0,error='UPLOAD_LEASE_EXPIRED',cleanup_error=NULL,cleanup_after=NULL,updated=%s WHERE id=%s""", (now, row["id"]))
                    elif row["state"] != "CLEANED":
                        next_state = "CLEANED" if row["state"] == "ACKNOWLEDGED" else row["state"]
                        db.execute("UPDATE jobs SET state=%s,reserved=0,cleaned=true,cleanup_error=NULL,cleanup_after=NULL,updated=%s WHERE id=%s",
                                   (next_state, now, row["id"]))
                        audit(db, "system", "cleanup", row["id"])
        except Exception as exc:
            LOG.warning("maintenance cycle failed (%s)", type(exc).__name__)
        stop.wait(2)


@asynccontextmanager
async def lifespan(_):
    await run_in_threadpool(initialize)
    stop = threading.Event()
    thread = threading.Thread(target=maintain, args=(stop,), daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        await run_in_threadpool(thread.join, 5)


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
            "acknowledged", "download_until")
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
                "queue": db.execute("SELECT count(*) AS v FROM jobs WHERE state=ANY(%s)",
                                    (list(OCCUPIED) + ["WAITING_RESOURCES"],)).fetchone()["v"],
                "user": user_view(current), "usage": usage(db, current["id"])}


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
        return {"user": user_view(current), "usage": usage(db, current["id"])}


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


@app.post(API + "/jobs/{jid}/retry", status_code=201)
def retry(jid: str, request: Request, idempotency_key: str = Header(pattern=r"^[a-zA-Z0-9_-]{16,100}$")):
    with postgres() as db:
        current = user(db, bearer(request), False)
        prior = owned(db, jid, current["id"])
        if prior["state"] not in ("FAILED", "CANCELED", "EXPIRED") or idempotency_key == prior["request_key"]:
            fail(409, "RETRY_STATE", "只能为失败、取消或过期的任务创建新的执行尝试")
    return create(Create(name=prior["name"], size=prior["size"], sha256=prior["sha"],
                         metadata=prior["metadata"], params=prior["params"], capability=prior["capability"]),
                  request, idempotency_key)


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


def write_chunk(jid, authorization, offset, payload):
    started = time.monotonic()
    with postgres() as db:
        lock(db)
        current = user(db, authorization)
        row = owned(db, jid, current["id"], True)
        now = time.time()
        if row["state"] not in UPLOAD or row["lease"] <= now or row["cancel"]:
            fail(409, "UPLOAD_NOT_AUTHORIZED", "上传许可已失效或校验已开始")
        if offset != row["offset_bytes"]:
            fail(409, "UPLOAD_OFFSET", "上传偏移已变更，请重新查询")
        if offset + len(payload) > row["size"]:
            fail(413, "UPLOAD_SIZE", "分块超过声明大小")
        cfg = settings(db)
        if shutil.disk_usage(WORK).free - len(payload) < cfg["minimum_free"]:
            fail(507, "DISK_LOW", "工作区可用空间不足")
        quotas = current["quotas"]
        if not available(quotas, usage(db, current["id"]), "upload_bytes", len(payload)):
            fail(429, "UPLOAD_QUOTA", "上传流量超过账户配额")
        delay = throttle(db, current["id"], "up", len(payload), quotas["upload_rate"], False)
        try:
            folder = workspace(jid, True)
            fsync_dir(WORK)
            fd = os.open(folder / "input.video", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            with os.fdopen(fd, "r+b", buffering=0) as output:
                actual = os.fstat(fd).st_size
                if actual < offset:
                    fail(409, "WORKSPACE_MISSING", "上传文件缺失，请取消并重新创建任务")
                output.truncate(offset)
                output.seek(offset)
                view_bytes = memoryview(payload)
                while view_bytes:
                    wrote = output.write(view_bytes)
                    if not wrote:
                        raise OSError("short disk write")
                    view_bytes = view_bytes[wrote:]
                os.fsync(fd)
            fsync_dir(folder)
        except OSError:
            fail(507, "DISK_WRITE", "工作区写入失败，可稍后重试")
        end = offset + len(payload)
        next_state = "VERIFYING_INPUT" if end == row["size"] else "UPLOADING"
        db.execute("UPDATE jobs SET offset_bytes=%s,state=%s,lease=%s,updated=%s WHERE id=%s",
                   (end, next_state, now + cfg["upload_lease"], now, jid))
        increment(db, current["id"], uploaded=len(payload))
    if delay:
        time.sleep(max(0, delay - (time.monotonic() - started)))
    return {"offset": end, "state": next_state}


@app.patch(API + "/jobs/{jid}/upload")
async def upload(jid: str, request: Request, upload_offset: int = Header(ge=0, le=10**15)):
    authorization = bearer(request, True)

    def preflight():
        with postgres() as db:
            row = owned(db, jid, user(db, authorization)["id"])
            if row["state"] not in UPLOAD or row["lease"] <= time.time():
                fail(409, "UPLOAD_NOT_AUTHORIZED", "上传许可已失效或校验已开始")

    await run_in_threadpool(preflight)
    payload = bytearray()
    try:
        async with asyncio.timeout(120):
            async for chunk in request.stream():
                if len(payload) + len(chunk) > CHUNK:
                    fail(413, "CHUNK_LIMIT", "单分块不能超过 4 MiB")
                payload.extend(chunk)
    except TimeoutError:
        fail(408, "CHUNK_TIMEOUT", "上传分块超时，请减小分块")
    if not payload:
        fail(422, "EMPTY_CHUNK", "上传分块为空")
    return await run_in_threadpool(write_chunk, jid, authorization, upload_offset, payload)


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
        _, live = result_row(db, jid, authorization)
        quota = user(db, authorization)["quotas"]
        now = time.time()
        if not available(quota, usage(db, uid), "download_bytes", length):
            fail(429, "DOWNLOAD_QUOTA", "下载流量超过账户配额")
        if (live["download_until"] or 0) < now:
            db.execute("UPDATE jobs SET download_active=0 WHERE id=%s", (jid,))
        elif live["download_active"] >= 3:
            fail(429, "RATE_LIMIT", "此成果达到并行下载上限")
        db.execute("UPDATE jobs SET download_active=download_active+1,download_until=%s WHERE id=%s",
                   (now + 90, jid))

    def stream():
        try:
            with media.regular_at(None, path) as fd:
                position = start
                while position <= end:
                    timer = time.monotonic()
                    bandwidth = quota["download_rate"]
                    bound = min(CHUNK, bandwidth * 3) if bandwidth else CHUNK
                    payload = os.pread(fd, min(bound, end - position + 1), position)
                    if not payload:
                        return
                    try:
                        with postgres() as db:
                            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,13))", (uid,))
                            account, _ = result_row(db, jid, authorization)
                            quotas = account["quotas"]
                            if not available(quotas, usage(db, uid), "download_bytes", len(payload)):
                                return
                            delay = throttle(db, uid, "down", len(payload), quotas["download_rate"], True)
                            db.execute("UPDATE jobs SET download_until=%s WHERE id=%s", (time.time() + 90, jid))
                            increment(db, uid, downloaded=len(payload))
                    except Exception:
                        return
                    if delay:
                        time.sleep(max(0, delay - (time.monotonic() - timer)))
                    yield payload
                    position += len(payload)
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
        return {"storage": allocation(db), "worker": worker_status(db), "states": counts,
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
