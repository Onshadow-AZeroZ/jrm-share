import concurrent.futures
import hashlib
import json
import logging
import os
import random
import re
import shutil
import threading
import time
import weakref
from pathlib import Path

import httpx

from . import media
from .common import API, CHUNK, ID, document, fsync_dir
from .db import DATA, local
from .transport import Pools, Split, read_blocks, schedule
from .wire import BUFFER, CONNECTIONS, MAX_SEGMENT, MIB, write_at

LOG = logging.getLogger("jrmshare.transfers")
ARTIFACTS = DATA / "artifacts"
END = ("FAILED", "CANCELED", "EXPIRED", "REJECTED", "COMPLETED")
RETRY_REMOTE = {"RATE_LIMIT", "QUEUE_FULL", "QUEUE_PAUSED", "GPU_QUOTA", "UPLOAD_QUOTA", "DOWNLOAD_QUOTA",
                "UPLOAD_OFFSET", "UPLOAD_NOT_AUTHORIZED", "RESULT_UNAVAILABLE", "DISK_LOW", "DISK_WRITE", "CHUNK_TIMEOUT", "DOWNLOAD_INTERRUPTED"}
FIELDS = """SELECT j.*,a.id AS aid,a.remote_id,a.retry_remote_id,a.state AS astate,a.remote_status,a.result_sha,a.result_size,
            a.result_ext,a.acknowledged,a.retries,a.next_try,a.offset_bytes,a.submitted,a.viewed,a.speed,a.error AS transfer_error,b.connection_id,b.capability,b.paused,
            r.name AS root_name,r.mount,r.writable FROM jobs j JOIN attempts a ON a.id=j.active
            JOIN batches b ON b.id=j.batch_id JOIN roots r ON r.id=j.root_id"""

POOLS = Pools()
DATA_POOL = None
STOP = None
ACTIVE = {}
ACTIVE_LOCK = threading.Lock()
PROGRESS = {}
IDENTITIES = weakref.WeakKeyDictionary()
IDENTITY_LOCK = threading.Lock()


class RemoteError(Exception):
    def __init__(self, code, message, retry=False):
        super().__init__(message)
        self.code = code
        self.retry = retry


def http(connection, proxy=None, *, data=False, direction="upload"):
    config = json.loads(dict(connection).get("transfer_settings", "{}"))
    return POOLS.borrow(connection, proxy, data, config.get(direction + "_inherit", False) and not proxy)


def response(res):
    if res.is_success:
        return res
    try:
        detail = res.json()["detail"]
        code, message = detail["code"], detail["message"]
    except (ValueError, KeyError, TypeError, httpx.ResponseNotRead):
        code, message = "HTTP_" + str(res.status_code), "远程服务器返回 HTTP " + str(res.status_code)
    raise RemoteError(code, message, code in RETRY_REMOTE or res.status_code in (408, 429, 502, 503, 504))


def remote_id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise RemoteError("INVALID_RESPONSE", "远程服务器返回无效任务标识")
    return value


def test_connection(connection):
    try:
        profiles = []
        info = None
        for direction in ("upload", "download"):
            with http(connection, connection[direction + "_proxy"], direction=direction) as client:
                test = response(client.get("server-info")).json()
                if test.get("api") != 1:
                    raise RemoteError("API_VERSION", "服务器 API 版本不兼容")
                if info and (info["server_id"], info["user"]["id"]) != (test["server_id"], test["user"]["id"]):
                    raise RemoteError("SERVER_IDENTITY", "代理返回了不同的服务器或账户")
                info = test
                profiles.append(response(client.get("capabilities")).json())
        return info, next(iter(profiles))
    except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
        raise RemoteError("CONNECTION", "无法通过已配置代理和 TLS 证书连接服务器", True) from exc


def update(row, state=None, **values):
    if state:
        values["state"] = state
    values["next_try"] = values.get("next_try", 0)
    if not values["next_try"]:
        values["retries"] = 0
    with local() as db:
        db.execute("UPDATE attempts SET " + ",".join(f"{k}=%s" for k in values) + " WHERE id=%s",
                   (*values.values(), row["aid"]))
        if state:
            db.execute("""UPDATE jobs SET state=%s,error=%s,updated=%s
                       WHERE id=%s AND active=%s""", (state, values.get("error"), time.time(), row["id"], row["aid"]))


def artifact(aid, extension):
    if not ID.fullmatch(aid) or extension not in {"mkv", "mp4", "mov", "part"}:
        raise ValueError("invalid artifact identifier")
    return ARTIFACTS / (aid + "." + extension)


def mount(row):
    return {"mount": row["mount"], "writable": bool(row["writable"])}


def media_source(row, require_match=True):
    from contextlib import contextmanager

    @contextmanager
    def open_source():
        with media.source_file(mount(row), row["path"]) as fd:
            if require_match:
                verify_source(row, fd)
            yield fd

    return open_source()


def verify_source(row, fd):
    if not media.matches(json.loads(row["source"]), media.identity(os.fstat(fd))):
        raise RemoteError("SOURCE_CHANGED", "原视频自选取后发生变化，请重新创建任务")


def binding(row, client, db_connection, fresh=False):
    with IDENTITY_LOCK:
        cached = IDENTITIES.get(client)
    if not fresh and cached and cached[0] > time.monotonic():
        info = cached[1]
    else:
        info = response(client.get("server-info")).json()
        with IDENTITY_LOCK:
            IDENTITIES[client] = time.monotonic() + 15, info
    if info.get("api") != 1 or (info.get("server_id"), (info.get("user") or {}).get("id")) != (
            db_connection["server_id"], db_connection["remote_user"]):
        raise RemoteError("SERVER_IDENTITY", "服务器或远程账户身份与任务绑定不一致")
    return info


def create_remote(row, client):
    if not row["sha"]:
        with media_source(row) as fd:
            sha = media.digest(fd)
            metadata = media.probe(media.fd_path(fd))
            verify_source(row, fd)
        with local() as db:
            db.execute("UPDATE jobs SET sha=%s,metadata=%s WHERE id=%s", (sha, document(metadata), row["id"]))
        row.update(sha=sha, metadata=document(metadata))
    body = {"name": Path(row["path"]).name, "size": json.loads(row["source"])["size"],
            "sha256": row["sha"], "metadata": json.loads(row["metadata"]), "params": json.loads(row["params"]),
            "capability": row["capability"]}
    update(row, submitted=1)
    headers = {"Idempotency-Key": row["aid"]}
    if row["retry_remote_id"]:
        res = client.post("jobs/" + remote_id(row["retry_remote_id"]) + "/retry",
                          json={"params": body["params"]}, headers=headers)
        if res.status_code == 404:
            res = client.post("jobs", json=body, headers=headers)
    else:
        res = client.post("jobs", json=body, headers=headers)
    remote = response(res).json()
    update(row, "REMOTE_QUEUED", remote_id=remote_id(remote["id"]), remote_status=document(remote), error=None)
    return remote


def upload_one(row, client, job_url, info, check=lambda: None):
    status = response(client.get(job_url + "/upload")).json()
    offset, size = status["offset"], status["size"]
    if not 0 <= offset <= size or size != json.loads(row["source"])["size"]:
        raise RemoteError("UPLOAD_OFFSET", "服务器报告了不匹配的上传大小")
    bandwidth = (info["user"]["quotas"] or {}).get("upload_rate")
    bound = min(CHUNK, max(1024, int(bandwidth * 3))) if bandwidth else CHUNK
    with media_source(row) as fd:
        while offset < size:
            check()
            started = time.monotonic()
            data = os.pread(fd, min(bound, size - offset), offset)
            verify_source(row, fd)
            if not data:
                raise RemoteError("SOURCE_CHANGED", "原视频在传输期间发生变化")
            result = response(client.patch(job_url + "/upload", content=data,
                                           headers={"Upload-Offset": str(offset)})).json()
            if result["offset"] != offset + len(data):
                raise RemoteError("UPLOAD_OFFSET", "服务器报告了不匹配的上传偏移")
            offset = result["offset"]
            update(row, "UPLOADING", offset_bytes=offset, speed=len(data) / max(0.001, time.monotonic() - started),
                   error=None)
            verify_source(row, fd)


def valid_artifact(path, size, sha):
    try:
        with media.regular_at(None, path) as fd:
            return os.fstat(fd).st_size == size and media.digest(fd) == sha
    except (OSError, ValueError):
        return False


def download(row, client, job_url, info, connection, check):
    res = response(client.get(job_url + "/result")).json()
    size, sha, ext, etag = res["size"], res["sha256"], res["extension"], res["etag"]
    if (type(size) is not int or size <= 0 or not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha)
            or etag != '"' + sha + '"' or ext not in {"mkv", "mp4", "mov"}):
        raise RemoteError("INVALID_RESULT", "服务器未提供匹配的成果校验信息")
    final, partial = artifact(row["aid"], ext), artifact(row["aid"], "part")
    reset = (row["result_sha"], row["result_size"], row["result_ext"]) != (sha, size, ext)
    if reset:
        partial.unlink(missing_ok=True)
        with local() as db:
            db.execute("DELETE FROM download_segments WHERE attempt_id=%s", (row["aid"],))
            db.execute("UPDATE attempts SET download_segment_size=NULL WHERE id=%s", (row["aid"],))
        update(row, "DOWNLOADING", result_sha=sha, result_size=size, result_ext=ext, offset_bytes=0, error=None)
    if not valid_artifact(final, size, sha):
        if not partial.exists():
            with local() as db:
                db.execute("DELETE FROM download_segments WHERE attempt_id=%s", (row["aid"],))
                db.execute("UPDATE attempts SET download_segment_size=NULL WHERE id=%s", (row["aid"],))
        fd = os.open(partial, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            if os.fstat(fd).st_size > size:
                os.ftruncate(fd, size)
            download_ranges(row, client, job_url, info, connection, check, fd, size, etag)
        finally:
            os.close(fd)
        check()
        update(row, "VERIFYING_RESULT", offset_bytes=size, speed=None)
        if not valid_artifact(partial, size, sha):
            partial.unlink()
            raise RemoteError("RESULT_HASH", "下载成果校验失败。服务端成果仍保留，可重试下载", True)
        os.replace(partial, final)
        fsync_dir(ARTIFACTS)
    with local() as db:
        db.execute("DELETE FROM download_segments WHERE attempt_id=%s", (row["aid"],))
    update(row, "AWAITING_REVIEW", result_sha=sha, result_size=size, result_ext=ext, speed=None, error=None,
           offset_bytes=size)


def reconcile(row):
    if row["cancel"] and not row["remote_id"] and not row["submitted"]:
        update(row, "CANCELED", error=None)
        return
    with local() as db:
        connection = db.execute("SELECT * FROM connections WHERE id=%s", (row["connection_id"],)).fetchone()
    if not connection or not connection["server_id"]:
        raise RemoteError("CONNECTION_UNVERIFIED", "请先测试服务器连接", True)
    with ACTIVE_LOCK:
        active = row["aid"] in ACTIVE
    if active:
        if row["cancel"] and row["remote_id"]:
            with http(connection, connection["upload_proxy"]) as client:
                binding(row, client, connection)
                remote = response(client.get(f"jobs/{remote_id(row['remote_id'])}")).json()
                if remote["state"] not in ("CANCELED", "RESULT_READY", "CLEANED", "ACKNOWLEDGED"):
                    response(client.post(f"jobs/{row['remote_id']}/cancel"))
        return
    received = row["result_sha"] and row["astate"] in ("AWAITING_REVIEW", "APPROVED", "REJECTED", "SAVING", "COMPLETED")
    direction = "download" if received or row["state"] in ("WAITING_DOWNLOAD", "DOWNLOADING", "VERIFYING_RESULT") else "upload"
    with http(connection, connection[direction + "_proxy"], direction=direction) as client:
        info = binding(row, client, connection)
        jid = row["remote_id"]
        if received:
            if not row["acknowledged"]:
                response(client.post(f"jobs/{remote_id(jid)}/acknowledge",
                                     json={"sha256": row["result_sha"], "size": row["result_size"]}))
                update(row, acknowledged=1, error=None)
            return
        if not jid:
            if row["paused"] and not row["submitted"]:
                return
            remote = create_remote(row, client)
            jid = remote["id"]
        else:
            remote = response(client.get(f"jobs/{remote_id(jid)}")).json()
        job_url = "jobs/" + jid
        if row["cancel"] and remote["state"] not in ("RESULT_READY", "ACKNOWLEDGED", "CLEANED"):
            remote = response(client.post(job_url + "/cancel")).json()
        state = remote["state"]
        mapped = {"WAITING_RESOURCES": "WAITING_UPLOAD_PERMISSION", "UPLOAD_AUTHORIZED": "UPLOADING",
                  "UPLOADING": "UPLOADING", "VERIFYING_INPUT": "VERIFYING_INPUT", "QUEUED": "WAITING_GPU",
                  "RUNNING": "PROCESSING", "VERIFYING_OUTPUT": "VERIFYING_OUTPUT", "RESULT_READY": "WAITING_DOWNLOAD",
                  "ACKNOWLEDGED": "EXPIRED", "CLEANED": "EXPIRED", "FAILED": "FAILED",
                  "CANCELED": "CANCELED", "EXPIRED": "EXPIRED"}.get(state)
        if not mapped:
            raise RemoteError("UNKNOWN_STATE", "远程任务状态不受此客户端支持")
        offset = row["offset_bytes"] if state == "RESULT_READY" and row["result_sha"] else remote.get("offset_bytes", 0)
        if state == "RESULT_READY" and row["state"] in ("DOWNLOADING", "VERIFYING_RESULT"):
            mapped = row["state"]
        update(row, mapped, remote_status=document(remote), offset_bytes=offset, error=remote.get("error"))
        if state == "RESULT_READY" and row["cancel"]:
            update(row, "CANCELED", error=None)
        elif not row["paused"] and state in ("UPLOAD_AUTHORIZED", "UPLOADING", "RESULT_READY"):
            with ACTIVE_LOCK:
                if len(ACTIVE) < 4 and row["aid"] not in ACTIVE:
                    ACTIVE[row["aid"]] = DATA_POOL.submit(run_data, row, dict(connection), job_url,
                                                       "download" if state == "RESULT_READY" else "upload")


def run_data(row, connection, url, direction):
    started = time.monotonic()
    try:
        proxy = connection[direction + "_proxy"]
        check = guard(row, connection)
        check()
        with http(connection, proxy, direction=direction) as controller:
            info = binding(row, controller, connection, fresh=True)
            with http(connection, proxy, direction=direction, data=True) as client:
                if direction == "upload":
                    try:
                        upload_segmented(row, client, url, info, connection, check)
                    except RemoteError as exc:
                        if exc.code == "SOURCE_CHANGED":
                            response(controller.post(url + "/cancel"))
                        raise
                else:
                    download(row, client, url, info, connection, check)
        column = "upload_seconds" if direction == "upload" else "download_seconds"
        with local() as db:
            db.execute(f"UPDATE attempts SET {column}=%s WHERE id=%s",
                       (time.monotonic() - started, row["aid"]))
    except Suspended:
        pass
    except Exception as exc:
        record_error(row, exc)
    finally:
        PROGRESS.pop(row["aid"], None)
        with ACTIVE_LOCK:
            ACTIVE.pop(row["aid"], None)


def handle(row):
    try:
        reconcile(row)
    except Exception as exc:
        record_error(row, exc)


def record_error(row, exc):
    if isinstance(exc, RemoteError):
        message = str(exc)
        retry = exc.retry or exc.code in {"TOKEN_INVALID", "TOKEN_REQUIRED"}
        if row["astate"] in ("AWAITING_REVIEW", "APPROVED", "REJECTED", "SAVING", "COMPLETED"):
            if exc.code == "RESULT_UNAVAILABLE":
                update(row, acknowledged=1, error="远程成果已清理或到期")
                return
            retry = True
    elif isinstance(exc, httpx.HTTPError):
        message, retry = network_error(exc), True
    elif isinstance(exc, OSError):
        message, retry = "本地文件不可用或写入失败", True
    elif isinstance(exc, (EOFError, media.Invalid, ValueError, KeyError)):
        message, retry = "视频文件、TLS 配置或远程响应无效", False
    else:
        LOG.warning("transfer failed (%s)", type(exc).__name__)
        message, retry = "传输状态暂时不可用", True
    next_try = time.time() + min(120, 2 ** min(row["retries"] + 1, 7)) + random.random()
    if retry:
        update(row, error=message, next_try=next_try, retries=row["retries"] + 1)
    else:
        update(row, "FAILED", error=message)


def network_error(exc):
    import socket
    import ssl
    if isinstance(exc, httpx.ProxyError):
        return "代理连接失败，请检查代理设置"
    if isinstance(exc, httpx.ConnectTimeout):
        return "建立连接超时"
    if isinstance(exc, httpx.ReadTimeout):
        return "连接读取超时，未收到数据"
    if isinstance(exc, httpx.WriteTimeout):
        return "连接写入超时"
    if isinstance(exc, httpx.ConnectError):
        cause = exc
        while cause:
            if isinstance(cause, ssl.SSLError):
                return "TLS 握手或证书验证失败"
            if isinstance(cause, socket.gaierror):
                return "DNS 解析失败"
            cause = cause.__cause__
        return "TCP 连接失败"
    return "数据连接中断，稍后从检查点恢复"


def loop(stop):
    global DATA_POOL, STOP
    STOP = stop
    ARTIFACTS.mkdir(mode=0o700, parents=True, exist_ok=True)
    running = {}
    with (concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool,
          concurrent.futures.ThreadPoolExecutor(max_workers=4) as DATA_POOL):
        while not stop.is_set():
            try:
                running = {aid: future for aid, future in running.items() if not future.done()}
                with local() as db:
                    rows = db.execute(FIELDS + """
                        WHERE a.next_try<=%s AND
                        ((a.result_sha IS NOT NULL AND a.acknowledged=0 AND
                          a.state IN ('AWAITING_REVIEW','APPROVED','REJECTED','SAVING','COMPLETED'))
                         OR (j.state NOT IN ('FAILED','CANCELED','EXPIRED','REJECTED','COMPLETED',
                                            'AWAITING_REVIEW','APPROVED','SAVING')
                             AND (b.paused=0 OR a.remote_id IS NOT NULL OR j.cancel=1)))
                        ORDER BY j.updated LIMIT 20""", (time.time(),)).fetchall()
                    pending_receipts = db.execute(FIELDS.replace("a.id=j.active", "a.job_id=j.id") + """
                        WHERE a.id<>j.active AND a.next_try<=%s AND a.result_sha IS NOT NULL AND a.acknowledged=0
                        AND a.state IN ('AWAITING_REVIEW','APPROVED','REJECTED','SAVING','COMPLETED')
                        ORDER BY a.created LIMIT 4""", (time.time(),)).fetchall()
                    rows = [*pending_receipts, *rows]
                for item in rows:
                    row = dict(item)
                    if len(running) >= 4:
                        break
                    if row["aid"] not in running:
                        running[row["aid"]] = pool.submit(handle, row)
            except Exception as exc:
                LOG.warning("transfer queue query failed (%s)", type(exc).__name__)
            stop.wait(1)
    POOLS.close()


def data_settings(connection, direction, info):
    settings = json.loads(connection["transfer_settings"])
    cap = info.get("transfer") or {}
    mode = settings.get(direction + "_mode", "auto")
    limit = min(settings.get(direction + "_connections", 8), cap.get(direction + "_connections", 1), CONNECTIONS)
    if info["user"]["quotas"].get(direction + "_rate"):
        limit = 1
    step = min(settings.get("segment_mib", 32) * MIB, cap.get("max_segment", MAX_SEGMENT))
    return mode, max(1, limit), step


def retryable(exc):
    return isinstance(exc, httpx.HTTPError) or isinstance(exc, RemoteError) and exc.retry


def guard(row, connection):
    lock = threading.Lock()
    last = 0.0
    def check():
        nonlocal last
        if STOP is not None and STOP.is_set():
            raise Suspended()
        with lock:
            if time.monotonic() - last < 0.5:
                return
            with local() as db:
                live = db.execute("""SELECT j.cancel,j.active,b.paused,c.url,c.token,c.ca,c.upload_proxy,c.download_proxy,
                                  c.transfer_settings,c.timeout FROM jobs j JOIN batches b ON b.id=j.batch_id
                                  JOIN connections c ON c.id=b.connection_id WHERE j.id=%s""", (row["id"],)).fetchone()
            if not live or live["cancel"] or live["paused"] or live["active"] != row["aid"] or any(
                    live[k] != connection[k] for k in ("url", "token", "ca", "upload_proxy", "download_proxy",
                                                       "transfer_settings", "timeout")):
                raise Suspended()
            last = time.monotonic()
    return check


def upload_segmented(row, client, url, info, connection, check):
    mode, limit, step = data_settings(connection, "upload", info)
    if 2 not in (info.get("transfer") or {}).get("versions", ()):
        return upload_one(row, client, url, info, check)
    plan = response(client.post(url + "/upload/session", json={"segment_size": step})).json()
    if plan["protocol"] == 1:
        return upload_one(row, client, url, info, check)
    size = json.loads(row["source"])["size"]
    step = plan["segment_size"]
    if plan["size"] != size or plan["sha256"] != row["sha"] or type(step) is not int or not CHUNK <= step <= MAX_SEGMENT:
        raise RemoteError("UPLOAD_OFFSET", "分段计划与本地文件不一致")
    count = (size + step - 1) // step
    committed = set(plan["committed"])
    if count > 65536 or any(type(i) is not int or not 0 <= i < count for i in committed):
        raise RemoteError("INVALID_RESPONSE", "无效的分段清单")
    progress = Progress(row, "UPLOADING", size, sum(min(step, size - i * step) for i in committed), len(committed),
                        proxy_route(connection, "upload"))
    with media_source(row) as fd:
        def send(index):
            progress.begin(str(index + 1))
            try:
                start = index * step
                length = min(step, size - start)
                sha = hashlib.sha256()
                for block in read_blocks(fd, start, length, check):
                    sha.update(block)
                verify_source(row, fd)

                def content():
                    for block in read_blocks(fd, start, length, check):
                        progress.wire(len(block))
                        yield block

                result = response(client.put(f"{url}/upload/segments/{index}", content=content(),
                                             headers={"Content-Length": str(length), "Segment-Sha256": sha.hexdigest()})).json()
                if result.get("committed") != index:
                    raise RemoteError("INVALID_RESPONSE", "服务器未正确确认上传分段")
                verify_source(row, fd)
                progress.commit(length)
                return length
            except Exception:
                progress.failed()
                raise
            finally:
                progress.end()
        schedule((i for i in range(count) if i not in committed), send, mode, limit, retryable, progress.target)
    check()
    response(client.post(url + "/upload/complete"))


def download_ranges(row, client, url, info, connection, check, fd, size, etag):
    mode, limit, step = data_settings(connection, "download", info)
    aid = row["aid"]
    with local() as db:
        stored = db.execute("SELECT download_segment_size FROM attempts WHERE id=%s", (aid,)).fetchone()[0]
        if stored is None:
            # Upgrade from the sequential implementation. Re-sync its known
            # prefix before promoting it to a checkpoint, with final SHA validation.
            step = max(step, (size + 65535) // 65536)
            # A single connection uses open-ended streaming with periodic durable
            # checkpoints. The same range manifest can also resume in parallel.
            prefix = min(size, os.fstat(fd).st_size)
            os.fdatasync(fd)
            if prefix:
                db.execute("INSERT INTO download_segments VALUES (%s,0,%s)", (aid, prefix))
            db.execute("UPDATE attempts SET download_segment_size=%s WHERE id=%s", (step, aid))
        else:
            step = stored
        done = [(r["start"], r["end"]) for r in db.execute(
            "SELECT start,end FROM download_segments WHERE attempt_id=%s ORDER BY start", (aid,))]
    missing = []
    position = 0
    for start, end in [*done, (size, size)]:
        if not position <= start <= end <= size:
            raise RemoteError("LOCAL_CHECKPOINT", "本地下载检查点无效")
        while position < start:
            next_position = min(start, position + step)
            missing.append((position, next_position))
            position = next_position
        position = end
    confirmed = sum(end - start for start, end in done)
    if shutil.disk_usage(ARTIFACTS).free < size - confirmed + 16 * MIB:
        raise RemoteError("LOCAL_DISK", "客户端成果目录空间不足", True)
    progress = Progress(row, "DOWNLOADING", size, confirmed, len(done), proxy_route(connection, "download"))

    def request_range(start, finish, checkpoint, can_split=False):
        progress.begin(f"{start}–{finish-1}")
        started = time.monotonic()
        try:
            check()
            with client.stream("GET", url + "/download",
                               headers={"Range": f"bytes={start}-{finish-1}", "If-Range": etag}) as stream:
                if not stream.is_success:
                    stream.read()
                    response(stream)
                if (stream.status_code != 206 or stream.headers.get("etag") != etag or
                        stream.headers.get("content-range") != f"bytes {start}-{finish-1}/{size}"):
                    raise RemoteError("RESULT_RANGE", "远程成果已改变或响应范围不匹配")
                position, persisted = start, start
                for block in stream.iter_bytes(chunk_size=BUFFER):
                    check()
                    if position + len(block) > finish:
                        raise RemoteError("RESULT_RANGE", "收到超过声明范围的数据")
                    write_at(fd, block, position)
                    position += len(block)
                    progress.wire(len(block))
                    elapsed = time.monotonic() - started
                    split = can_split and finish - position >= 8 * MIB and progress.is_slow(
                        (position - start) / max(0.001, elapsed), elapsed)
                    if position - persisted >= checkpoint or position == finish or split:
                        os.fdatasync(fd)
                        with local() as db:
                            db.execute("INSERT INTO download_segments VALUES (%s,%s,%s)", (aid, persisted, position))
                        progress.commit(position - persisted)
                        persisted = position
                    if split:
                        middle = (position + finish) // 2
                        return Split(position - start, [(position, middle, False), (middle, finish, False)])
                if position != finish:
                    raise RemoteError("DOWNLOAD_INTERRUPTED", "下载中断，稍后从已确认范围恢复", True)
            progress.observe((finish-start)/max(0.001, time.monotonic()-started))
            return finish - start
        except Exception:
            progress.failed()
            raise
        finally:
            progress.end()

    if limit == 1 or mode == "single":
        # Group adjacent gaps into a single stream while retaining checkpoints.
        merged = []
        for start, end in missing:
            if merged and merged[-1][1] == start:
                merged[-1] = (merged[-1][0], end)
            else:
                merged.append((start, end))
        for start, end in merged:
            progress.target(1)
            request_range(start, end, step)
    else:
        schedule(((start, end, True) for start, end in missing),
                 lambda bounds: request_range(bounds[0], bounds[1], size + 1, bounds[2]),
                 mode, limit, retryable, progress.target)


class Suspended(Exception):
    pass


def proxy_route(connection, direction):
    if connection[direction + "_proxy"]:
        return "已配置代理"
    return "继承代理环境" if json.loads(connection["transfer_settings"]).get(direction + "_inherit") else "直连"


class Progress:
    def __init__(self, row, state, total, done, segments, route):
        self.row, self.state, self.total, self.done, self.segments = row, state, total, done, segments
        self.lock = threading.Lock()
        self.start = self.last = time.monotonic()
        self.active = self.connections = self.errors = self.network = self.last_wire = 0
        self.initial = done
        self.route = route
        self.streams = {}
        self.rolling = self.reference = 0.0
        self.refresh()
    def refresh(self):
        elapsed = max(0.01, time.monotonic() - self.start)
        PROGRESS[self.row["aid"]] = {"state": self.state, "confirmed": self.done, "size": self.total,
            "segments": self.segments, "active_connections": self.active, "target_connections": self.connections,
            "network_bytes": self.network, "recent_speed": self.rolling, "average_speed": (self.done-self.initial)/elapsed,
            "retry_events": self.errors, "route": self.route,
            "streams": [{"range": item["range"], "bytes": item["bytes"],
                         "speed": item["bytes"]/max(.01,time.monotonic()-item["start"])}
                        for item in self.streams.values()],
            "eta": (self.total-self.done)/self.rolling if self.rolling else None}
    def wire(self, length):
        with self.lock:
            self.network += length
            stream = self.streams.get(threading.get_ident())
            if stream:
                stream["bytes"] += length
            now = time.monotonic()
            if now - self.last >= 1:
                self.rolling = (self.network - self.last_wire) / (now - self.last)
                self.last, self.last_wire = now, self.network
                self.refresh()
    def commit(self, length):
        with self.lock:
            self.done += length
            self.segments += 1
            update(self.row, self.state, offset_bytes=self.done,
                   speed=(self.done-self.initial)/max(0.01,time.monotonic()-self.start), error=None)
            self.refresh()
    def begin(self, region):
        with self.lock:
            self.active += 1
            self.streams[threading.get_ident()] = {"range": region, "bytes": 0, "start": time.monotonic()}
            self.refresh()
    def end(self):
        with self.lock:
            self.active -= 1
            self.streams.pop(threading.get_ident(), None)
            self.refresh()
    def failed(self):
        with self.lock:
            self.errors += 1
            self.refresh()
    def observe(self, rate):
        with self.lock:
            self.reference = rate if not self.reference else self.reference * .7 + rate * .3
    def is_slow(self, rate, elapsed):
        with self.lock:
            return (elapsed >= 45 and 1 <= self.active < self.connections and self.segments >= 2
                    and self.reference and rate < self.reference * .25)
    def target(self, value):
        with self.lock:
            self.connections = value
            self.refresh()
