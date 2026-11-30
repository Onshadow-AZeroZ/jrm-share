"""Exercise the deployed HTTPS API and its real Jasna Worker with an authorized video."""
import argparse
import getpass
import hashlib
import os
import ssl
import time
import uuid
from pathlib import Path

import httpx

from jrmshare import media
from jrmshare.common import CHUNK, fsync_dir


def sha256(fd):
    return media.digest(fd)


def data(res):
    res.raise_for_status()
    return res.json()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("server", help="HTTPS 服务地址")
    parser.add_argument("source", type=Path, help="管理员有权处理的验收视频")
    parser.add_argument("destination", type=Path, help="尚不存在的 .mp4 或 .mkv 成果路径")
    parser.add_argument("--ca", type=Path, help="私有网关的可信根 CA")
    parser.add_argument("--wait", type=int, default=7200)
    args = parser.parse_args()
    url = httpx.URL(args.server)
    extension = args.destination.suffix.lower().lstrip(".")
    if (url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment or
            url.path not in ("", "/") or extension not in ("mp4", "mkv", "mov") or args.destination.exists()):
        parser.error("需要 HTTPS 根地址和不存在的 .mp4、.mkv 或 .mov 目标路径")
    verify = ssl.create_default_context()
    if args.ca:
        verify.load_verify_locations(cafile=str(args.ca))
    with media.regular_at(None, args.source) as fd, httpx.Client(
        base_url=str(url).rstrip("/") + "/api/v1/",
        headers={"Authorization": "Bearer " + getpass.getpass("受邀账户令牌："), "Accept-Encoding": "identity"},
        timeout=25, verify=verify, follow_redirects=False,
    ) as client:
        info = data(client.get("server-info"))
        if info["api"] != 1 or not info["online"] or not info["gpu"]:
            raise SystemExit("服务器 API、Worker 或 GPU 未就绪")
        profile = data(client.get("capabilities"))["profile"]
        if not profile:
            raise SystemExit("当前没有可用的 Jasna 能力定义")
        original = media.identity(os.fstat(fd))
        sha = sha256(fd)
        job = data(client.post("jobs", headers={"Idempotency-Key": uuid.uuid4().hex}, json={
            "name": args.source.name, "size": original["size"], "sha256": sha,
            "capability": profile["version"], "params": {"output-container": extension}}))
        path = "jobs/" + job["id"]
        deadline, prior = time.monotonic() + args.wait, None
        while time.monotonic() < deadline:
            job = data(client.get(path))
            state = job["state"]
            if state != prior:
                print(job["id"], state, flush=True)
                prior = state
            if state in {"FAILED", "CANCELED", "EXPIRED"}:
                raise SystemExit(job["error"] or state)
            if state in {"UPLOAD_AUTHORIZED", "UPLOADING"}:
                offset = data(client.get(path + "/upload"))["offset"]
                if not media.matches(original, media.identity(os.fstat(fd))):
                    data(client.post(path + "/cancel"))
                    raise SystemExit("原文件变化，已提交取消")
                quota = info["user"]["quotas"].get("upload_rate")
                size = min(CHUNK, quota * 3) if quota else CHUNK
                payload = os.pread(fd, size, offset)
                data(client.patch(path + "/upload", headers={"Upload-Offset": str(offset)}, content=payload))
            elif state == "RESULT_READY":
                break
            else:
                time.sleep(2)
        else:
            raise SystemExit("超过验收等待时间，可在管理后台查看任务")
        result = data(client.get(path + "/result"))
        size, digest = result["size"], result["sha256"]
        temp = args.destination.with_name("." + args.destination.name + "." + job["id"] + ".part")
        check = hashlib.sha256()
        with temp.open("xb") as target, client.stream("GET", path + "/download") as download:
            download.raise_for_status()
            for block in download.iter_bytes(CHUNK):
                check.update(block)
                target.write(block)
            target.flush()
            os.fsync(target.fileno())
            actual = target.tell()
        if actual != size or check.hexdigest() != digest:
            raise SystemExit(f"校验失败，远程成果仍保留，部分下载文件位于 {temp}")
        os.link(temp, args.destination)
        temp.unlink()
        fsync_dir(args.destination.parent)
        data(client.post(path + "/acknowledge", json={"size": size, "sha256": digest}))
        for _ in range(30):
            state = data(client.get(path))["state"]
            if state == "CLEANED":
                print(f"实际 GPU 处理、完整性校验与临时文件清理完成。SHA-256 {digest}")
                return
            time.sleep(1)
        raise SystemExit("成果已校验并确认，服务端清理仍在等待或需要检查")


if __name__ == "__main__":
    main()
