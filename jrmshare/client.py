import httpx
from typing import Literal

from . import batch_eta, diagnostics
import fcntl
import hashlib
import ipaddress
import json
import mimetypes
import os
import stat
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from fastapi import Query, Request
from fastapi.responses import PlainTextResponse, Response, StreamingResponse
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from . import media, preview, replacement, transfer
from .auth import Sessions
from .capabilities import merge_params, validated
from .common import API, CHUNK, ID, Input, application, document, event_response, fail, frontend
from .db import DATA, local, migrate
from .server_range import byte_range

LOCAL = API + "/local"
PENDING = ("LOCAL_PENDING", "REMOTE_QUEUED", "WAITING_UPLOAD_PERMISSION", "UPLOADING", "VERIFYING_INPUT",
           "WAITING_GPU", "PROCESSING", "VERIFYING_OUTPUT", "WAITING_DOWNLOAD", "DOWNLOADING", "VERIFYING_RESULT")


class LocalConfig(Input):
    preview_bytes: int = Field(8 * 2**30, ge=256 * 2**20, le=10**14)
    preview_ttl: int = Field(7 * 86400, ge=60, le=365 * 86400)


def initialize():
    os.umask(0o077)
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    stream = (DATA / ".client.lock").open("a")
    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        migrate("client")
        with local() as db:
            db.execute("INSERT OR IGNORE INTO settings VALUES (1,%s)", (document(LocalConfig().model_dump()),))
    except BaseException:
        stream.close()
        raise
    return stream


@asynccontextmanager
async def lifespan(_):
    guard = await run_in_threadpool(initialize)
    stop = threading.Event()
    threads = [threading.Thread(target=target, args=(stop,), daemon=True) for target in
               (transfer.loop, replacement.loop, preview.loop)]
    for thread in threads:
        thread.start()
    try:
        yield
    finally:
        stop.set()
        diagnostics.stop_all()
        for thread in threads:
            await run_in_threadpool(thread.join, 2)
        if not any(thread.is_alive() for thread in threads):
            guard.close()
        else:
            def release():
                for thread in threads:
                    thread.join()
                guard.close()
            threading.Thread(target=release, daemon=True).start()


app = application("JRM Share Client", lifespan)
LOCAL_HOSTS = {"localhost"} | {
    value.strip().lower() for value in os.environ.get("JRM_CLIENT_HOSTS", "").split(",") if value.strip()
}


@app.middleware("http")
async def local_host(request: Request, call_next):
    # IP access works without configuration while arbitrary DNS names cannot rebind to the client.
    host = request.headers.get("host", "")
    allowed = False
    try:
        parsed = urlsplit("//" + host)
        if parsed.netloc == host and parsed.username is None:
            allowed = parsed.hostname in LOCAL_HOSTS or bool(ipaddress.ip_address(parsed.hostname))
    except ValueError:
        pass
    if allowed:
        return await call_next(request)
    return PlainTextResponse("请使用设备的 IP 地址访问 JRM Share", status_code=400)


sessions = Sessions(local, "jrm-client", False, setup_lock="BEGIN IMMEDIATE", setup_requires_code=False)
sessions.routes(app, LOCAL)
frontend(app)


class TransferSettings(Input):
    upload_mode: Literal["auto", "single", "parallel"] = "auto"
    download_mode: Literal["auto", "single", "parallel"] = "auto"
    upload_connections: int = Field(8, ge=1, le=16)
    download_connections: int = Field(8, ge=1, le=16)
    segment_mib: int = Field(32, ge=4, le=128)
    upload_inherit: bool = False
    download_inherit: bool = False


class Connection(Input):
    name: str = Field(min_length=1, max_length=100)
    url: str = Field(min_length=8, max_length=500)
    token: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{43}$")
    timeout: float = Field(25, ge=3, le=300)
    upload_proxy: str | None = Field(None, max_length=500)
    download_proxy: str | None = Field(None, max_length=500)
    ca: str | None = Field(None, max_length=50000)
    transfer_settings: TransferSettings | None = None


class Root(Input):
    name: str = Field(min_length=1, max_length=100)
    mount: str = Field(min_length=1, max_length=300)
    writable: bool = False


Params = dict[str, str | int | float | bool | None]


class Selection(Input):
    root_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    path: str = Field(min_length=1, max_length=4096)
    recursive: bool = False
    override: Params = Field(default_factory=dict, max_length=100)


class Batch(Input):
    name: str = Field(min_length=1, max_length=100)
    connection_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    capability: str = Field(min_length=24, max_length=24)
    params: Params = Field(max_length=100)
    files: list[Selection] = Field(min_length=1, max_length=1000)


class Preset(Input):
    name: str = Field(min_length=1, max_length=100)
    params: Params = Field(max_length=100)
    capability: str = Field(min_length=24, max_length=24)


class BatchControl(Input):
    paused: bool | None = None
    archived: bool | None = None


class Review(Input):
    decision: str = Field(pattern="^(approved|rejected)$")
    note: str = Field("", max_length=2000)
    jobs: list[str] = Field(min_length=1, max_length=100)


class Save(Input):
    mode: str = Field("replace", pattern="^(replace|beside|directory)$")
    root_id: str | None = None
    directory: str = Field("", max_length=4096)
    filename: str | None = Field(None, max_length=255)


def decoded(row, fields):
    if not row:
        return None
    return {k: json.loads(v) if k in fields and v is not None else v for k, v in dict(row).items()}


def lookup(db, table, ident):
    assert table in {"connections", "roots", "batches", "jobs", "attempts", "presets", "replacements", "previews"}
    row = db.execute(f"SELECT * FROM {table} WHERE id=%s", (ident,)).fetchone()
    if not row:
        fail(404, "NOT_FOUND", "所请求的记录不存在")
    return row


def media_error(exc):
    fail(422, "MEDIA_PATH", str(exc) if isinstance(exc, media.Invalid) else "媒体路径无效、不可访问或发生变化")


def local_user(request):
    with sessions.authenticated(request):
        pass


@app.get("/health")
def health():
    with local() as db:
        db.execute("SELECT 1")
    return {"ok": True}


@app.get(LOCAL + "/openapi.json", include_in_schema=False)
def openapi(request: Request):
    local_user(request)
    return app.openapi()


def connection_view(row):
    result = decoded(row, ("capabilities", "info", "transfer_settings"))
    return {k: v for k, v in result.items() if k not in ("token", "upload_proxy", "download_proxy", "ca")} | {
        "has_upload_proxy": bool(row["upload_proxy"]), "has_download_proxy": bool(row["download_proxy"]),
        "has_ca": bool(row["ca"])}


def check_url(value, proxy=False):
    if not value and proxy:
        return
    try:
        url = urlsplit(value)
        options = {"http", "https", "socks5", "socks5h"} if proxy else {"https"}
        if (url.scheme not in options or not url.hostname or url.query or url.fragment or url.path not in ("", "/")
                or (not proxy and (url.username is not None or url.password is not None))
                or url.port == 0 or any(c.isspace() or ord(c) < 32 for c in value) or "\\" in value):
            raise ValueError
    except ValueError:
        fail(422, "URL", "代理 URL 无效" if proxy else "请输入只包含 HTTPS 主机名及可选端口的地址")


@app.get(LOCAL + "/connections")
def connections(request: Request):
    with sessions.authenticated(request) as (db, _):
        return [connection_view(row) for row in db.execute("SELECT * FROM connections ORDER BY name").fetchall()]


@app.post(LOCAL + "/connections")
@app.put(LOCAL + "/connections/{cid}")
def save_connection(body: Connection, request: Request, cid: str | None = None):
    check_url(body.url)
    values = body.model_dump(exclude_unset=True)
    with sessions.authenticated(request) as (db, _):
        db.execute("BEGIN IMMEDIATE")
        old = lookup(db, "connections", cid) if cid else None
        token = body.token or (old["token"] if old else None)
        if not token:
            fail(422, "TOKEN_REQUIRED", "需要填写服务器访问令牌")
        for key in ("upload_proxy", "download_proxy"):
            check_url(values.get(key), True)
        if old:
            if body.url.rstrip("/") != old["url"] and not body.token:
                fail(422, "TOKEN_REQUIRED", "更改 HTTPS 地址时，请重新输入访问令牌")
            extra = {k: values[k] if k in values else old[k] for k in ("upload_proxy", "download_proxy", "ca")}
            db.execute("""UPDATE connections SET name=%s,url=%s,token=%s,timeout=%s,upload_proxy=%s,
                       download_proxy=%s,ca=%s,status=NULL WHERE id=%s""",
                       (body.name, body.url.rstrip("/"), token, body.timeout, *extra.values(), cid))
            db.execute("""UPDATE attempts SET next_try=0,retries=0 WHERE job_id IN
                       (SELECT j.id FROM jobs j JOIN batches b ON b.id=j.batch_id WHERE b.connection_id=%s)""", (cid,))
        else:
            cid = uuid.uuid4().hex
            db.execute("""INSERT INTO connections(id,name,url,token,timeout,upload_proxy,download_proxy,ca)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                       (cid, body.name, body.url.rstrip("/"), token, body.timeout, body.upload_proxy,
                        body.download_proxy, body.ca))
        if body.transfer_settings is not None:
            db.execute("UPDATE connections SET transfer_settings=%s WHERE id=%s",
                       (document(body.transfer_settings.model_dump()), cid))
        return connection_view(lookup(db, "connections", cid))


@app.post(LOCAL + "/connections/{cid}/test")
def test_server(cid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        row = dict(lookup(db, "connections", cid))
    try:
        info, profile = transfer.test_connection(row)
    except transfer.RemoteError as exc:
        with local() as db:
            db.execute("UPDATE connections SET status=%s WHERE id=%s AND url=%s", (exc.code, cid, row["url"]))
        fail(409, exc.code, str(exc))
    with local() as db:
        db.execute("BEGIN IMMEDIATE")
        current = lookup(db, "connections", cid)
        if any(current[k] != row[k] for k in ("url", "token", "upload_proxy", "download_proxy", "ca")):
            fail(409, "CONNECTION_CHANGED", "连接配置已经修改，请重新测试")
        if row["server_id"] and (row["server_id"], row["remote_user"]) != (info["server_id"], info["user"]["id"]):
            if db.execute("SELECT 1 FROM batches WHERE connection_id=%s LIMIT 1", (cid,)).fetchone():
                fail(409, "SERVER_IDENTITY", "现有任务绑定了不同服务器或账户，请添加新连接")
        db.execute("""UPDATE connections SET server_id=%s,remote_user=%s,status='online',info=%s,capabilities=%s
                   WHERE id=%s""", (info["server_id"], info["user"]["id"], document(info), document(profile), cid))
        return connection_view(lookup(db, "connections", cid))


@app.delete(LOCAL + "/connections/{cid}")
def delete_connection(cid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM batches WHERE connection_id=%s", (cid,)).fetchone():
            fail(409, "CONNECTION_IN_USE", "有历史批次引用此连接")
        db.execute("DELETE FROM connections WHERE id=%s", (cid,))
    return {"ok": True}


@app.get(LOCAL + "/roots")
def roots(request: Request):
    with sessions.authenticated(request) as (db, _):
        return [dict(row) for row in db.execute("SELECT * FROM roots ORDER BY name").fetchall()]


@app.get(LOCAL + "/mounts")
def mounts(request: Request):
    local_user(request)
    try:
        with media.directory(media.MEDIA) as fd:
            return sorted(name for name in os.listdir(fd) if (st := media.stat_at(fd, name)) and
                          stat.S_ISDIR(st.st_mode) and not name.startswith("."))
    except OSError:
        return []


@app.post(LOCAL + "/roots")
@app.put(LOCAL + "/roots/{rid}")
def save_root(body: Root, request: Request, rid: str | None = None):
    try:
        with media.root_dir(body.model_dump()):
            pass
    except (media.Invalid, OSError) as exc:
        media_error(exc)
    with sessions.authenticated(request) as (db, _):
        db.execute("BEGIN IMMEDIATE")
        if rid:
            old = lookup(db, "roots", rid)
            if old["mount"] != body.mount:
                fail(422, "IMMUTABLE_MOUNT", "请为新的挂载路径添加独立媒体根目录")
            if not body.writable and db.execute("""SELECT 1 FROM replacements WHERE root_id=%s AND
                                                   stage NOT IN ('committed','cleaned')""", (rid,)).fetchone():
                fail(409, "ROOT_BUSY", "该目录有未完成的保存事务")
        else:
            if db.execute("SELECT 1 FROM roots WHERE mount=%s", (body.mount,)).fetchone():
                fail(409, "ROOT_EXISTS", "该媒体根目录已配置")
            rid = uuid.uuid4().hex
        db.execute("""INSERT INTO roots VALUES (%s,%s,%s,%s) ON CONFLICT(id) DO UPDATE
                   SET name=excluded.name,writable=excluded.writable""", (rid, body.name, body.mount, int(body.writable)))
        return dict(lookup(db, "roots", rid))


@app.delete(LOCAL + "/roots/{rid}")
def delete_root(rid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        db.execute("BEGIN IMMEDIATE")
        if any(db.execute(f"SELECT 1 FROM {table} WHERE root_id=%s LIMIT 1", (rid,)).fetchone()
               for table in ("jobs", "replacements")):
            fail(409, "ROOT_IN_USE", "媒体根目录正在被任务历史引用")
        db.execute("DELETE FROM roots WHERE id=%s", (rid,))
    return {"ok": True}


@app.get(LOCAL + "/roots/{rid}/files")
def files(rid: str, request: Request, path: str = "", recursive: bool = False, q: str = "",
          extension: str = "", state: str = "", order: str = "name", offset: int = Query(0, ge=0),
          limit: int = Query(150, ge=1, le=300)):
    with sessions.authenticated(request) as (db, _):
        root = lookup(db, "roots", rid)
        states = {}
        for j in db.execute("SELECT path,state FROM jobs WHERE root_id=%s ORDER BY created DESC", (rid,)):
            states.setdefault(j["path"], j["state"])
    try:
        result = media.scan(root, path, recursive, q, extension, None, None, None, None, 100000, 0,
                            lambda p, _: states.get(p, ""), lambda _: True)
    except (OSError, media.Invalid) as exc:
        media_error(exc)
    entries = [item for item in result["entries"] if state == "" or item["kind"] == "directory"
               or item.get("processing") == state or (state == "UNPROCESSED" and not item.get("processing"))]
    entries.sort(key=lambda item: (item["kind"] != "directory", -item.get("size", 0) if order == "size" else 0,
                                   -item.get("modified", 0) if order == "modified" else 0, item["name"].casefold()))
    return {"entries": entries[offset:offset + limit], "total": len(entries),
            "next": offset + limit if offset + limit < len(entries) else None}


@app.get(LOCAL + "/roots/{rid}/metadata")
def metadata(rid: str, path: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        root = lookup(db, "roots", rid)
    try:
        with media.source_file(root, path) as fd:
            return {"path": path, "file": media.identity(os.fstat(fd)), "video": media.probe(media.fd_path(fd))}
    except (OSError, media.Invalid) as exc:
        media_error(exc)


def range_file(request, fd, name):
    resource = os.fdopen(os.dup(fd), "rb", buffering=0)
    size = os.fstat(resource.fileno()).st_size
    raw = request.headers.get("range")
    region = byte_range(raw, size) if size else None
    if region is None:
        resource.close()
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    start, end = region
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1),
               "Cache-Control": "private, no-cache"}
    kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
    if raw:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    if request.method == "HEAD":
        resource.close()
        return Response(status_code=206 if raw else 200, media_type=kind, headers=headers)

    def stream():
        try:
            position = start
            while position <= end:
                block = os.pread(resource.fileno(), min(CHUNK, end - position + 1), position)
                if not block:
                    break
                position += len(block)
                yield block
        finally:
            resource.close()

    return StreamingResponse(stream(), status_code=206 if raw else 200, media_type=kind, headers=headers)


@app.get(LOCAL + "/roots/{rid}/video", operation_id="play_source")
@app.head(LOCAL + "/roots/{rid}/video", operation_id="play_source_head")
def file_play(rid: str, path: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        root = lookup(db, "roots", rid)
    try:
        with media.source_file(root, path) as fd:
            return range_file(request, fd, path)
    except (OSError, media.Invalid) as exc:
        media_error(exc)


@app.get(LOCAL + "/attempts/{aid}/video", operation_id="play_artifact")
@app.head(LOCAL + "/attempts/{aid}/video", operation_id="play_artifact_head")
def result_play(aid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        row = lookup(db, "attempts", aid)
    if not row["result_ext"] or row["state"] in ("DOWNLOADING", "VERIFYING_RESULT"):
        fail(409, "RESULT_UNAVAILABLE", "客户端成果尚未通过校验")
    try:
        path = transfer.artifact(aid, row["result_ext"])
        with media.regular_at(None, path) as fd:
            if request.method == "GET":
                with local() as db:
                    db.execute("UPDATE attempts SET viewed=%s WHERE id=%s AND viewed IS NULL", (time.time(), aid))
            return range_file(request, fd, path.name)
    except (OSError, ValueError) as exc:
        media_error(exc)


@app.post(LOCAL + "/previews")
def create_preview(request: Request, rid: str | None = None, path: str | None = None, aid: str | None = None):
    if not ((rid and path and not aid) or (aid and not rid and not path)):
        fail(422, "PREVIEW_SOURCE", "请选择一个预览源")
    with sessions.authenticated(request) as (db, _):
        db.execute("BEGIN IMMEDIATE")
        try:
            with preview.source(db, {"root_id": rid, "path": path, "attempt_id": aid}) as fd:
                ident = document(media.identity(os.fstat(fd)))
        except (OSError, media.Invalid) as exc:
            media_error(exc)
        pid = hashlib.sha256(document([rid, path, aid, ident]).encode()).hexdigest()[:32]
        queued = db.execute("SELECT count(*) AS n FROM previews WHERE state IN ('working','queued')").fetchone()["n"]
        if queued >= 25:
            fail(429, "PREVIEW_QUEUE_FULL", "预览转码队列已满")
        db.execute("""INSERT INTO previews(id,root_id,path,attempt_id,identity,state,touched)
                   VALUES (%s,%s,%s,%s,%s,'queued',%s) ON CONFLICT(id) DO UPDATE SET
                   state=CASE WHEN previews.state='failed' THEN 'queued' ELSE previews.state END,
                   error=NULL,touched=excluded.touched""", (pid, rid, path, aid, ident, time.time()))
        return dict(lookup(db, "previews", pid))


@app.get(LOCAL + "/previews/{pid}")
def preview_status(pid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        return dict(lookup(db, "previews", pid))


@app.get(LOCAL + "/previews/{pid}/video", operation_id="play_preview")
@app.head(LOCAL + "/previews/{pid}/video", operation_id="play_preview_head")
def preview_play(pid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        row = lookup(db, "previews", pid)
        if row["state"] != "ready" or not ID.fullmatch(pid):
            fail(409, "PREVIEW_UNAVAILABLE", "预览尚未就绪")
        db.execute("UPDATE previews SET touched=%s WHERE id=%s", (time.time(), pid))
    try:
        with media.regular_at(None, preview.CACHE / (pid + ".mp4")) as fd:
            if row["attempt_id"] and request.method == "GET":
                with local() as db:
                    db.execute("UPDATE attempts SET viewed=%s WHERE id=%s AND viewed IS NULL",
                               (time.time(), row["attempt_id"]))
            return range_file(request, fd, "preview.mp4")
    except OSError as exc:
        media_error(exc)


@app.delete(LOCAL + "/previews")
def clear_preview(request: Request):
    with sessions.authenticated(request) as (db, _):
        db.execute("BEGIN IMMEDIATE")
        preview.clean(db, 0, 0)
    return {"ok": True}


@app.get(LOCAL + "/settings")
def settings(request: Request):
    with sessions.authenticated(request) as (db, _):
        return json.loads(db.execute("SELECT value FROM settings WHERE id=1").fetchone()["value"])


@app.put(LOCAL + "/settings")
def settings_update(body: LocalConfig, request: Request):
    with sessions.authenticated(request) as (db, _):
        db.execute("UPDATE settings SET value=%s WHERE id=1", (document(body.model_dump()),))
    return body


def all_selected(db, selected):
    by_file = {}
    for item in selected:
        root = lookup(db, "roots", item.root_id)
        try:
            if item.recursive:
                entries = media.scan(root, item.path, True, "", "", None, None, None, None, 1001, 0,
                                     lambda *_: "", lambda _: True)["entries"]
                paths = [entry["path"] for entry in entries if entry["kind"] == "video"]
            else:
                paths = [item.path]
            for path in paths:
                key = item.root_id, path
                if item.recursive and key in by_file:
                    continue
                with media.source_file(root, path) as fd:
                    by_file[key] = (media.identity(os.fstat(fd)), item.override)
                if len(by_file) > 1000:
                    fail(422, "BATCH_LIMIT", "每批最多选择 1000 个文件")
        except (OSError, media.Invalid) as exc:
            media_error(exc)
    if not by_file:
        fail(422, "NO_VIDEOS", "没有选中可处理的视频")
    return by_file


@app.post(LOCAL + "/batches", status_code=201)
def add_batch(body: Batch, request: Request):
    with sessions.authenticated(request) as (db, _):
        connection = lookup(db, "connections", body.connection_id)
        capability = json.loads(connection["capabilities"] or "{}")
        profile = capability.get("profile")
        if connection["status"] != "online" or not profile or body.capability != profile["version"]:
            fail(409, "CAPABILITY_CHANGED", "请测试连接并载入当前服务器能力定义")
        choices = all_selected(db, body.files)
        created, bid = time.time(), uuid.uuid4().hex
        try:
            validated(profile, body.params, capability.get("quotas"))
            rows = [(rid, path, source, validated(profile, merge_params(profile, body.params, override), capability.get("quotas")))
                    for (rid, path), (source, override) in choices.items()]
        except (ValueError, TypeError) as exc:
            fail(422, "PARAMETERS", str(exc))
        db.execute("""INSERT INTO batches(id,connection_id,name,params,capability,created)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                   (bid, body.connection_id, body.name, document(body.params), body.capability, created))
        for rid, path, source, params in rows:
            jid, aid = uuid.uuid4().hex, uuid.uuid4().hex
            db.execute("""INSERT INTO jobs(id,batch_id,root_id,path,source,params,state,active,created,updated)
                       VALUES (%s,%s,%s,%s,%s,%s,'LOCAL_PENDING',%s,%s,%s)""",
                       (jid, bid, rid, path, document(source), document(params), aid, created, created))
            db.execute("INSERT INTO attempts(id,job_id,created,state) VALUES (%s,%s,%s,'LOCAL_PENDING')",
                       (aid, jid, created))
    return {"id": bid, "total": len(choices)}


@app.get(LOCAL + "/batches")
def batches(request: Request, archived: bool = False, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200)):
    with sessions.authenticated(request) as (db, _):
        rows = db.execute("""SELECT b.*,c.name AS server FROM batches b JOIN connections c ON c.id=b.connection_id
                          WHERE b.archived=%s ORDER BY b.created DESC LIMIT %s OFFSET %s""",
                          (int(archived), limit, offset)).fetchall()
        results = []
        for row in rows:
            counts = db.execute("SELECT state,count(*) AS n FROM jobs WHERE batch_id=%s GROUP BY state",
                                (row["id"],)).fetchall()
            results.append(dict(decoded(row, ("params",)), counts={r["state"]: r["n"] for r in counts}))
        return results


@app.get(LOCAL + "/batches/{bid}/estimate")
def batch_estimate(bid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        batch = dict(lookup(db, "batches", bid))
    return {"seconds": batch_eta.estimate(batch, transfer.PROGRESS.copy())}


@app.put(LOCAL + "/batches/{bid}")
def control_batch(bid: str, body: BatchControl, request: Request):
    with sessions.authenticated(request) as (db, _):
        row = lookup(db, "batches", bid)
        db.execute("UPDATE batches SET paused=%s,archived=%s WHERE id=%s",
                   (int(body.paused) if body.paused is not None else row["paused"],
                    int(body.archived) if body.archived is not None else row["archived"], bid))
    return {"ok": True}


@app.delete(LOCAL + "/batches/{bid}")
def delete_batch(bid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        db.execute("BEGIN IMMEDIATE")
        lookup(db, "batches", bid)
        if db.execute("""SELECT 1 FROM jobs j JOIN attempts a ON a.job_id=j.id WHERE j.batch_id=%s AND
                      (j.state NOT IN ('COMPLETED','REJECTED','FAILED','CANCELED','EXPIRED')
                       OR (a.result_sha IS NOT NULL AND a.acknowledged=0 AND a.state IN
                       ('AWAITING_REVIEW','APPROVED','REJECTED','SAVING','COMPLETED')))""", (bid,)).fetchone():
            fail(409, "BATCH_ACTIVE", "批次中还有未完成任务或远程确认")
        if db.execute("""SELECT 1 FROM replacements r JOIN jobs j ON j.id=r.job_id
                      WHERE j.batch_id=%s AND r.stage<>'cleaned'""", (bid,)).fetchone():
            fail(409, "RECOVERY_REQUIRED", "请先处理媒体保存事务")
        db.execute("DELETE FROM batches WHERE id=%s", (bid,))
    return {"ok": True}


def job_view(row):
    result = decoded(row, ("source", "metadata", "params", "remote_status"))
    result["error"] = result.pop("transfer_error") or result["error"]
    result["transfer"] = transfer.PROGRESS.get(row["aid"])
    return {k: v for k, v in result.items() if k not in ("mount", "next_try", "retries")}


@app.get(LOCAL + "/jobs")
def jobs(request: Request, batch: str = "", state: str = "", offset: int = Query(0, ge=0),
         limit: int = Query(150, ge=1, le=200)):
    with sessions.authenticated(request) as (db, _):
        rows = db.execute(transfer.FIELDS + """ WHERE (%s='' OR j.batch_id=%s) AND (%s='' OR j.state=%s)
                           ORDER BY j.created DESC,j.id LIMIT %s OFFSET %s""",
                          (batch, batch, state, state, limit, offset)).fetchall()
        return [job_view(row) for row in rows]


@app.get(LOCAL + "/jobs/{jid}")
def job_detail(jid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        row = db.execute(transfer.FIELDS + " WHERE j.id=%s", (jid,)).fetchone()
        if not row:
            fail(404, "NOT_FOUND", "找不到任务")
        attempts = db.execute("SELECT * FROM attempts WHERE job_id=%s ORDER BY created DESC", (jid,)).fetchall()
        reviews = db.execute("""SELECT r.* FROM reviews r JOIN attempts a ON a.id=r.attempt_id
                             WHERE a.job_id=%s ORDER BY reviewed DESC""", (jid,)).fetchall()
        saves = db.execute("SELECT * FROM replacements WHERE job_id=%s ORDER BY updated DESC", (jid,)).fetchall()
        return {"job": {**job_view(row), "transfer": transfer.PROGRESS.get(row["aid"])}, "attempts": [decoded(a, ("remote_status",)) for a in attempts],
                "reviews": list(map(dict, reviews)), "saves": list(map(dict, saves))}


@app.get(LOCAL + "/jobs/{jid}/execution-log")
def execution_log(jid: str, request: Request, attempt: str | None = None, execution: str | None = None,
                  cursor: int = Query(0, ge=0, le=2 * 1024 * 1024)):
    with sessions.authenticated(request) as (db, _):
        row = db.execute("""SELECT c.*, a.remote_id FROM attempts a JOIN jobs j ON j.id=a.job_id
                            JOIN batches b ON b.id=j.batch_id JOIN connections c ON c.id=b.connection_id
                            WHERE j.id=%s AND a.id=coalesce(%s,j.active)""", (jid, attempt)).fetchone()
        if not row or not row["remote_id"]:
            return {"execution_id": None, "entries": [], "cursor": 0, "available": False}
        connection = dict(row)
    try:
        with transfer.http(connection, connection["upload_proxy"]) as http:
            transfer.binding(None, http, connection)
            params = {"cursor": cursor}
            if execution:
                params["execution"] = execution
            result = http.get("jobs/" + transfer.remote_id(row["remote_id"]) + "/execution-log", params=params)
            if result.status_code == 404:
                return {"execution_id": None, "entries": [], "cursor": 0, "available": False}
            return transfer.response(result).json()
    except transfer.RemoteError as exc:
        fail(502, exc.code, str(exc))
    except (OSError, httpx.HTTPError):
        fail(502, "LOG_CONNECTION", "暂时无法获取运行日志")


@app.get(LOCAL + "/history")
def file_history(rid: str, path: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        rows = db.execute(transfer.FIELDS + " WHERE j.root_id=%s AND j.path=%s ORDER BY j.created DESC LIMIT 100",
                          (rid, path)).fetchall()
        return [job_view(row) for row in rows]


@app.post(LOCAL + "/jobs/{jid}/cancel")
def cancel(jid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        db.execute("BEGIN IMMEDIATE")
        row = lookup(db, "jobs", jid)
        if row["state"] in PENDING:
            db.execute("UPDATE jobs SET cancel=1,updated=%s WHERE id=%s", (time.time(), jid))
            db.execute("UPDATE attempts SET next_try=0 WHERE id=%s", (row["active"],))
        elif row["state"] != "CANCELED":
            fail(409, "JOB_HAD_RESULT", "成果已进入本地流程，请使用验收操作")
    return {"ok": True}


class RetryOptions(Input):
    params: dict[str, str | int | float | bool | None] | None = None


@app.post(LOCAL + "/jobs/{jid}/retry")
def retry(jid: str, request: Request, body: RetryOptions | None = None):
    with sessions.authenticated(request) as (db, _):
        db.execute("BEGIN IMMEDIATE")
        row = lookup(db, "jobs", jid)
        if row["state"] not in ("FAILED", "EXPIRED", "CANCELED", "REJECTED"):
            fail(409, "RETRY_STATE", "当前状态不能创建新尝试")
        attempt = uuid.uuid4().hex
        now = time.time()
        previous = lookup(db, "attempts", row["active"])
        if body and body.params is not None:
            batch = lookup(db, "batches", row["batch_id"])
            connection = lookup(db, "connections", batch["connection_id"])
            profile = (json.loads(connection["capabilities"] or "{}").get("profile") or {})
            try:
                params = validated(profile, body.params)
            except (ValueError, KeyError) as exc:
                fail(422, "PARAMETERS", str(exc) if isinstance(exc, ValueError) else "请先测试服务器连接")
            db.execute("UPDATE jobs SET params=%s WHERE id=%s", (document(params), jid))
        db.execute("""INSERT INTO attempts(id,job_id,created,state,retry_remote_id)
                      VALUES (%s,%s,%s,'LOCAL_PENDING',%s)""",
                   (attempt, jid, now, previous["remote_id"] if row["state"] == "FAILED" else None))
        db.execute("UPDATE jobs SET active=%s,state='LOCAL_PENDING',cancel=0,error=NULL,updated=%s WHERE id=%s",
                   (attempt, now, jid))
    return {"id": attempt}


@app.post(LOCAL + "/review")
def review(body: Review, request: Request):
    with sessions.authenticated(request) as (db, _):
        db.execute("BEGIN IMMEDIATE")
        for jid in dict.fromkeys(body.jobs):
            row = lookup(db, "jobs", jid)
            a = lookup(db, "attempts", row["active"])
            if row["state"] != "AWAITING_REVIEW":
                fail(409, "REVIEW_STATE", "任务没有等待验收")
            if not a["viewed"]:
                fail(409, "REVIEW_UNVIEWED", "请先打开每个待验收成果")
            if not a["result_ext"]:
                fail(409, "RESULT_UNAVAILABLE", "成果不可用")
            path = transfer.artifact(a["id"], a["result_ext"])
            if not path.is_file() or path.stat().st_size != a["result_size"]:
                fail(409, "RESULT_UNAVAILABLE", "本地成果缺失")
            state = body.decision.upper()
            db.execute("INSERT INTO reviews VALUES (%s,%s,%s,%s,%s)",
                       (uuid.uuid4().hex, a["id"], body.decision, body.note, time.time()))
            db.execute("UPDATE jobs SET state=%s,updated=%s WHERE id=%s", (state, time.time(), jid))
            db.execute("UPDATE attempts SET state=%s WHERE id=%s", (state, a["id"]))
    return {"ok": True}


@app.post(LOCAL + "/jobs/{jid}/save")
def save(jid: str, body: Save, request: Request):
    with sessions.authenticated(request) as (db, _):
        db.execute("BEGIN IMMEDIATE")
        row = lookup(db, "jobs", jid)
        if row["state"] != "APPROVED":
            fail(409, "SAVE_STATE", "成果必须先通过人工验收")
        attempt = lookup(db, "attempts", row["active"])
        source = PurePosixPath(row["path"])
        ext = "." + attempt["result_ext"]
        rid = body.root_id if body.mode == "directory" else row["root_id"]
        root = lookup(db, "roots", rid)
        if not root["writable"]:
            fail(403, "READ_ONLY", "目标媒体根目录未授权写入")
        try:
            if body.mode == "replace":
                if body.filename:
                    raise media.Invalid("原位替换按原视频名称生成目标")
                name = (source.with_suffix(ext).name if source.suffix.lower() != ext else source.name)
            else:
                name = body.filename or (source.stem + "_jasna" + ext if body.mode == "beside" else source.with_suffix(ext).name)
            if len(media.parts(name)) != 1 or PurePosixPath(name).suffix.lower() != ext or name.startswith(".jrm-"):
                raise media.Invalid("目标文件名或容器扩展名不匹配")
            prefix = (media.parts(body.directory, True) if body.mode == "directory" else media.parts(row["path"])[:-1])
            destination = "/".join((*prefix, name))
        except media.Invalid as exc:
            media_error(exc)
        ident = uuid.uuid4().hex
        db.execute("""INSERT INTO replacements(id,job_id,root_id,destination,mode,stage,original,original_sha,updated)
                   VALUES (%s,%s,%s,%s,%s,'planned',%s,%s,%s)""",
                   (ident, jid, rid, destination, body.mode, row["source"], row["sha"], time.time()))
        db.execute("UPDATE jobs SET state='SAVING',error=NULL,updated=%s WHERE id=%s", (time.time(), jid))
    return {"id": ident, "destination": destination}


@app.post(LOCAL + "/replacements/{tid}/resume")
def resume_save(tid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        lookup(db, "replacements", tid)
        db.execute("UPDATE replacements SET error=NULL,updated=%s WHERE id=%s AND stage<>'cleaned'",
                   (time.time(), tid))
    return {"ok": True}


@app.get(LOCAL + "/presets")
def presets(request: Request):
    with sessions.authenticated(request) as (db, _):
        return [decoded(row, ("params",)) for row in db.execute("SELECT * FROM presets ORDER BY name").fetchall()]


@app.post(LOCAL + "/presets")
@app.put(LOCAL + "/presets/{pid}")
def save_preset(body: Preset, request: Request, pid: str | None = None):
    with sessions.authenticated(request) as (db, _):
        db.execute("BEGIN IMMEDIATE")
        pid = pid or uuid.uuid4().hex
        if db.execute("SELECT 1 FROM presets WHERE name=%s AND id<>%s", (body.name, pid)).fetchone():
            fail(409, "PRESET_EXISTS", "预设名称已存在")
        db.execute("""INSERT INTO presets VALUES (%s,%s,%s,%s,%s) ON CONFLICT(id)
                   DO UPDATE SET name=excluded.name,params=excluded.params,capability=excluded.capability""",
                   (pid, body.name, document(body.params), body.capability, time.time()))
        return decoded(lookup(db, "presets", pid), ("params",))


@app.delete(LOCAL + "/presets/{pid}")
def delete_preset(pid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        db.execute("DELETE FROM presets WHERE id=%s", (pid,))
    return {"ok": True}


@app.get(LOCAL + "/events")
async def events(request: Request):
    await run_in_threadpool(local_user, request)

    def snapshot():
        with sessions.authenticated(request) as (db, _):
            rows = db.execute("""SELECT j.id,j.state,j.updated,a.offset_bytes,a.error,a.acknowledged
                              FROM jobs j JOIN attempts a ON a.id=j.active ORDER BY j.updated DESC LIMIT 150""").fetchall()
            return list(map(dict, rows))
    return event_response(request, snapshot)

class NetworkTest(Input):
    size_mib: Literal[16, 64, 256] = 16
    connections: int = Field(1, ge=1, le=16)
    route: Literal["configured", "direct"] = "configured"


@app.get(LOCAL + "/connections/{cid}/network")
def network_report(cid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        lookup(db, "connections", cid)
    return diagnostics.report(cid)


@app.post(LOCAL + "/connections/{cid}/network")
def network_start(cid: str, body: NetworkTest, request: Request):
    with sessions.authenticated(request) as (db, _):
        connection = dict(lookup(db, "connections", cid))
    if not connection["server_id"]:
        fail(409, "CONNECTION_UNVERIFIED", "请先测试服务器连接")
    if not diagnostics.start(connection, body.size_mib * 2**20, body.connections, body.route):
        fail(429, "DIAGNOSTICS_RATE", "已有测速运行")
    return {"running": True}


@app.delete(LOCAL + "/connections/{cid}/network")
def network_stop(cid: str, request: Request):
    with sessions.authenticated(request) as (db, _):
        lookup(db, "connections", cid)
    diagnostics.cancel(cid)
    return {"ok": True}
