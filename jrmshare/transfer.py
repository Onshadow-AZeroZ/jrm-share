import concurrent.futures
import json
import logging
import os
import random
import re
import shutil
import ssl
import time
from pathlib import Path

import httpx

from . import media
from .common import API, CHUNK, ID, document, fsync_dir
from .db import DATA, local

LOG = logging.getLogger("jrmshare.transfers")
ARTIFACTS = DATA / "artifacts"
END = ("FAILED", "CANCELED", "EXPIRED", "REJECTED", "COMPLETED")
RETRY_REMOTE = {"RATE_LIMIT", "QUEUE_FULL", "QUEUE_PAUSED", "GPU_QUOTA", "UPLOAD_QUOTA", "DOWNLOAD_QUOTA",
                "UPLOAD_OFFSET", "UPLOAD_NOT_AUTHORIZED", "RESULT_UNAVAILABLE", "DISK_LOW", "DISK_WRITE", "CHUNK_TIMEOUT"}
FIELDS = """SELECT j.*,a.id AS aid,a.remote_id,a.state AS astate,a.remote_status,a.result_sha,a.result_size,
            a.result_ext,a.acknowledged,a.retries,a.next_try,a.offset_bytes,a.submitted,a.viewed,a.speed,a.error AS transfer_error,b.connection_id,b.capability,b.paused,
            r.name AS root_name,r.mount,r.writable FROM jobs j JOIN attempts a ON a.id=j.active
            JOIN batches b ON b.id=j.batch_id JOIN roots r ON r.id=j.root_id"""


class RemoteError(Exception):
    def __init__(self, code, message, retry=False):
        super().__init__(message)
        self.code = code
        self.retry = retry


def http(connection, proxy=None):
    verify = ssl.create_default_context()
    if connection["ca"]:
        verify.load_verify_locations(cadata=connection["ca"])
    return httpx.Client(base_url=connection["url"].rstrip("/") + API + "/",
                        headers={"Authorization": "Bearer " + connection["token"], "Accept-Encoding": "identity"},
                        proxy=proxy or None, verify=verify, timeout=connection["timeout"], follow_redirects=False)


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
        for proxy in set((connection["upload_proxy"], connection["download_proxy"])):
            with http(connection, proxy) as client:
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


def binding(row, client, db_connection):
    info = response(client.get("server-info")).json()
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
    remote = response(client.post("jobs", json=body, headers={"Idempotency-Key": row["aid"]})).json()
    update(row, "REMOTE_QUEUED", remote_id=remote_id(remote["id"]), remote_status=document(remote), error=None)
    return remote


def upload_one(row, client, job_url, info):
    status = response(client.get(job_url + "/upload")).json()
    offset, size = status["offset"], status["size"]
    if not 0 <= offset <= size or size != json.loads(row["source"])["size"]:
        raise RemoteError("UPLOAD_OFFSET", "服务器报告了不匹配的上传大小")
    bandwidth = (info["user"]["quotas"] or {}).get("upload_rate")
    bound = min(CHUNK, max(1024, int(bandwidth * 3))) if bandwidth else CHUNK
    with media_source(row) as fd:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and offset < size:
            with local() as db:
                if db.execute("SELECT cancel FROM jobs WHERE id=%s", (row["id"],)).fetchone()["cancel"]:
                    return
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


def download(row, client, job_url, bandwidth):
    res = response(client.get(job_url + "/result")).json()
    size, sha, ext, etag = res["size"], res["sha256"], res["extension"], res["etag"]
    if (type(size) is not int or size <= 0 or not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha)
            or etag != '"' + sha + '"' or ext not in {"mkv", "mp4", "mov"}):
        raise RemoteError("INVALID_RESULT", "服务器未提供匹配的成果校验信息")
    final, partial = artifact(row["aid"], ext), artifact(row["aid"], "part")
    if (row["result_sha"], row["result_size"], row["result_ext"]) != (sha, size, ext):
        partial.unlink(missing_ok=True)
        update(row, "DOWNLOADING", result_sha=sha, result_size=size, result_ext=ext, offset_bytes=0, error=None)
    if not valid_artifact(final, size, sha):
        with os.fdopen(os.open(partial, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+b") as local_file:
            offset = os.fstat(local_file.fileno()).st_size
            if offset > size:
                local_file.truncate(0)
                offset = 0
            if shutil.disk_usage(ARTIFACTS).free < size - offset + 16 * 2**20:
                raise RemoteError("LOCAL_DISK", "客户端成果目录空间不足", True)
            if offset < size:
                length = min(16 * CHUNK, int(bandwidth * 8)) if bandwidth else 16 * CHUNK
                final_byte = min(size - 1, offset + length - 1)
                local_file.seek(offset)
                started = time.monotonic()
                with client.stream("GET", job_url + "/download",
                                   headers={"Range": f"bytes={offset}-{final_byte}", "If-Range": etag}) as stream:
                    if not stream.is_success:
                        stream.read()
                        response(stream)
                    if (stream.status_code != 206 or stream.headers.get("etag") != etag or
                            stream.headers.get("content-range") != f"bytes {offset}-{final_byte}/{size}"):
                        raise RemoteError("RESULT_RANGE", "服务器断点范围或成果标识不匹配")
                    position, last = offset, offset
                    checkpoint = time.monotonic()
                    for block in stream.iter_bytes():
                        position += len(block)
                        if position > final_byte + 1:
                            raise RemoteError("RESULT_RANGE", "收到超过声明范围的数据")
                        local_file.write(block)
                        local_file.flush()
                        elapsed = time.monotonic() - started
                        if position == final_byte + 1 or position - last >= CHUNK or time.monotonic() - checkpoint > 2:
                            last, checkpoint = position, time.monotonic()
                            update(row, "DOWNLOADING", offset_bytes=position, speed=(position - offset) / max(0.001, elapsed),
                                   error=None)
                    if position != final_byte + 1:
                        raise RemoteError("DOWNLOAD_INTERRUPTED", "下载未完成，稍后从断点恢复", True)
            local_file.flush()
            os.fsync(local_file.fileno())
        if partial.stat().st_size != size:
            return
        update(row, "VERIFYING_RESULT", offset_bytes=size, speed=None)
        if not valid_artifact(partial, size, sha):
            partial.unlink()
            raise RemoteError("RESULT_HASH", "下载成果校验失败。服务端成果仍保留，可重试下载", True)
        os.replace(partial, final)
        fsync_dir(ARTIFACTS)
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
    received = row["result_sha"] and row["astate"] in ("AWAITING_REVIEW", "APPROVED", "REJECTED", "SAVING", "COMPLETED")
    with http(connection, connection["download_proxy"] if received or row["state"] in
              ("WAITING_DOWNLOAD", "DOWNLOADING", "VERIFYING_RESULT") else connection["upload_proxy"]) as client:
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
        if state in ("UPLOAD_AUTHORIZED", "UPLOADING"):
            try:
                upload_one(row, client, job_url, info)
            except RemoteError as exc:
                if exc.code == "SOURCE_CHANGED":
                    response(client.post(job_url + "/cancel"))
                raise
        if state == "RESULT_READY":
            with http(connection, connection["download_proxy"]) as downloader:
                download_info = binding(row, downloader, connection)
                bandwidth = download_info["user"]["quotas"].get("download_rate")
                download(row, downloader, job_url, bandwidth)


def handle(row):
    try:
        reconcile(row)
    except (RemoteError, httpx.HTTPError, media.Invalid, OSError, ValueError, KeyError) as exc:
        if isinstance(exc, RemoteError):
            message = str(exc)
            retry = exc.retry or exc.code in {"TOKEN_INVALID", "TOKEN_REQUIRED"}
            if row["astate"] in ("AWAITING_REVIEW", "APPROVED", "REJECTED", "SAVING", "COMPLETED"):
                if exc.code == "RESULT_UNAVAILABLE":
                    update(row, acknowledged=1, error="远程成果已清理或到期")
                    return
                retry = True
        elif isinstance(exc, httpx.HTTPError):
            message, retry = "网络暂时不可用，等待恢复。", True
        elif isinstance(exc, OSError):
            message, retry = "本地文件不可用或写入失败", isinstance(exc, BlockingIOError)
        else:
            message, retry = "视频文件、TLS 配置或远程响应无效", False
        next_try = time.time() + min(120, 2 ** min(row["retries"] + 1, 7)) + random.random()
        if retry:
            update(row, error=message, next_try=next_try, retries=row["retries"] + 1)
        else:
            update(row, "FAILED", error=message)
    except Exception as exc:
        LOG.warning("transfer failed (%s)", type(exc).__name__)
        update(row, error="传输状态暂时不可用", next_try=time.time() + 15, retries=row["retries"] + 1)


def loop(stop):
    ARTIFACTS.mkdir(mode=0o700, parents=True, exist_ok=True)
    running = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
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
