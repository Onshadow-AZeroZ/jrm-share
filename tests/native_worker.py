"""Run the native IPC worker as a distinct Linux UID without PostgreSQL access.

Docker supplies disposable Linux accounts and filesystems for this test.
The worker runs directly on its Python entrypoint, without Jasna in Server.
"""
import hashlib
import http.cookiejar
import json
import os
import re
import ssl
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, HTTPSHandler, ProxyHandler, Request, build_opener

from standalone import docker, until

VERSION = os.environ.get("JRM_TEST_VERSION", "1.5.0")
SERVER_IMAGE = f"jrm-share-standalone:{VERSION}"
WORKER_IMAGE = f"jrm-share-worker:{VERSION}"


def main():
    project = "jrm-native-test-" + uuid.uuid4().hex[:8]
    data, workspace, ipc = [project + "-" + suffix for suffix in ("data", "work", "ipc")]
    server, worker = project + "-server", project + "-worker"
    fixtures = str(Path(__file__).resolve().parent / "fixtures")
    try:
        for volume in (data, workspace, ipc):
            docker("volume", "create", volume)
        docker("run", "--rm", "--network", "none", "-v", ipc + ":/ipc", "--entrypoint",
               "install", SERVER_IMAGE, "-d", "-o", "10001", "-g", "10001", "-m", "2770", "/ipc")
        docker("run", "-d", "--name", server, "-p", "127.0.0.1::8443", "-v", data + ":/data",
               "-v", workspace + ":/data/work", "-v", ipc + ":/worker-ipc",
               "-e", "JRM_ADDRESS=127.0.0.1", "-e", "JRM_WORKER_MODE=native",
               "-e", "JRM_WORKER_SOCKET=/worker-ipc/worker.sock", "-e", "JRM_NATIVE_UID=10002", SERVER_IMAGE)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = root / "ca.pem"
            until(lambda: docker("cp", f"{server}:/data/jrm-root-ca.crt", str(ca)))
            trust = ssl.create_default_context(cafile=str(ca))
            manager = build_opener(ProxyHandler({}), HTTPSHandler(context=trust), HTTPCookieProcessor(http.cookiejar.CookieJar()))
            port = docker("port", server, "8443").rsplit(":", 1)[1]

            def call(path, body=None, headers=None, method=None, expected=200):
                data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
                req = Request(f"https://127.0.0.1:{port}/api/v1/{path}", data,
                              headers={"Content-Type": "application/json", **(headers or {})}, method=method)
                try:
                    response = manager.open(req, timeout=10)
                except HTTPError as exc:
                    response = exc
                with response:
                    raw = response.read()
                    assert response.code == expected, (path, response.code, raw[:1000])
                    return json.loads(raw) if response.headers.get_content_type() == "application/json" else raw

            logs = docker("logs", server)
            code = re.search(r"Setup code: ([A-Za-z0-9_-]+)", logs)[1]
            setup = call("admin/setup", {"username": "admin", "password": "fixture native worker password",
                                        "code": code}, expected=201)
            csrf = {"X-CSRF-Token": setup["csrf"]}
            assert not call("admin/overview")["worker"]["online"]
            args = ("--network", "none", "-v", workspace + ":/work", "-v", ipc + ":/worker-ipc",
                    "-v", fixtures + ":/fixtures:ro", "-e", "PATH=/fixtures:/usr/local/bin:/usr/bin:/bin",
                    "-e", "JRM_WORKER_SOCKET=/worker-ipc/worker.sock", "-e", "JRM_JASNA_BIN=/fixtures/jasna")
            rejected = subprocess.run(("docker", "run", "--rm", "--user", "10003:10001", *args, "--entrypoint",
                                       "python", WORKER_IMAGE, "-m", "jrmshare.worker", "--check-ipc"),
                                      capture_output=True, timeout=20)
            assert rejected.returncode != 0
            docker("run", "--rm", "--user", "10002:10001", *args, "--entrypoint", "python", WORKER_IMAGE,
                   "-m", "jrmshare.worker", "--check-ipc")
            docker("run", "-d", "--name", worker, "--user", "10002:10001", *args, WORKER_IMAGE)

            def ready():
                state = call("admin/overview")["worker"]
                if not state["online"]:
                    raise ValueError("waiting for native Worker")
                assert state["mode"] == "native" and state["protocol"] == 1
                return state

            until(ready)
            tokens = []
            for username in ("native-a", "native-b"):
                user = call("admin/users", {"name": username}, csrf, expected=201)
                token = call(f"admin/users/{user['id']}/tokens", {"name": "fixture"}, csrf)["token"]
                tokens.append({"Authorization": "Bearer " + token})
            owner, other = tokens
            docker("exec", worker, "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                   "color=size=160x96:rate=12:duration=1.4", "-threads", "1", "-c:v", "libx264", "/tmp/fixture.mp4")
            video = root / "sample.mp4"
            docker("cp", f"{worker}:/tmp/fixture.mp4", str(video))
            payload = video.read_bytes()
            profile = call("capabilities", headers=owner)["profile"]
            template = {"name": "sample.mp4", "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
                        "capability": profile["version"], "params": {"cq": 50, "output-container": "mp4"}}
            item = call("jobs", template, owner | {"Idempotency-Key": uuid.uuid4().hex}, expected=201)
            route = "jobs/" + item["id"]

            def phase(wanted):
                row = call(route, headers=owner)
                if row["state"] != wanted:
                    raise ValueError((wanted, row["state"], row.get("error")))
                return row

            until(lambda: phase("UPLOAD_AUTHORIZED"))
            call(route + "/upload", payload, owner | {"Upload-Offset": "0"}, "PATCH")
            failed = until(lambda: phase("FAILED"))
            assert failed["retained_until"] > time.time()
            details = call(route + "/execution-log", headers=owner)
            assert details["returncode"] == 17 and "fixture failure" in json.dumps(details)
            assert "private-test-secret" not in json.dumps(details) and "/home/operator" not in json.dumps(details)
            assert {entry["stream"] for entry in details["entries"]} == {"stdout", "stderr"}
            assert not call(route + "/execution-log?cursor=" + str(details["cursor"]), headers=owner)["entries"]
            call(route + "/execution-log", headers=other, expected=404)
            retry_headers = owner | {"Idempotency-Key": uuid.uuid4().hex}
            params = {"params": {"cq": 20, "output-container": "mp4"}}
            assert call(route + "/retry", params, retry_headers, expected=201)["id"] == item["id"]
            assert call(route + "/retry", params, retry_headers, expected=201)["id"] == item["id"]
            result = until(lambda: phase("RESULT_READY"))
            assert result["execution_id"] != failed["execution_id"]
            assert call(route + "/execution-log?execution=" + failed["execution_id"], headers=owner)["returncode"] == 17
            assert len(call("admin/" + route + "/attempts")) == 2
            # Leave A's result unacknowledged and observe B executing while C has an upload permit.
            second_profile = call("capabilities", headers=other)["profile"]
            second_template = {**template, "capability": second_profile["version"],
                               "params": {"cq": 22, "output-container": "mp4"}}
            second = call("jobs", second_template, other | {"Idempotency-Key": uuid.uuid4().hex}, expected=201)
            second_route = "jobs/" + second["id"]

            def second_phase(wanted):
                seen = call(second_route, headers=other)
                if seen["state"] != wanted:
                    raise ValueError(seen["state"])
                return seen

            until(lambda: second_phase("UPLOAD_AUTHORIZED"))
            call(second_route + "/upload", payload, other | {"Upload-Offset": "0"}, "PATCH")
            running = until(lambda: second_phase("RUNNING"))
            third = call("jobs", template, owner | {"Idempotency-Key": uuid.uuid4().hex}, expected=201)
            third_route = "jobs/" + third["id"]
            until(lambda: phase("RESULT_READY"))

            def overlap():
                states = {j["id"]: j["state"] for j in call("admin/overview")["pipeline"]}
                if states.get(third["id"]) != "UPLOAD_AUTHORIZED":
                    raise ValueError(states)
                assert states[second["id"]] == "RUNNING" and states[item["id"]] == "RESULT_READY"

            until(overlap, timeout=20)
            call(third_route + "/cancel", {}, owner)
            docker("restart", "-t", "25", server)
            port = docker("port", server, "8443").rsplit(":", 1)[1]
            until(lambda: manager.open(f"https://127.0.0.1:{port}/health", timeout=3).close() or True)
            after_restart = until(lambda: second_phase("RESULT_READY"))
            assert after_restart["execution_id"] == running["execution_id"]
            assert len(call("admin/" + second_route + "/attempts")) == 1
            print("PASS: pipeline upload permit, running GPU and pending result overlap; restart preserves execution ID", flush=True)
            result_bytes = call(route + "/download", headers=owner)
            assert hashlib.sha256(result_bytes).hexdigest() == result["result_sha"]
            print("PASS: native UID authentication, real child streams, redaction, exit code, cursor, input reuse and result hash", flush=True)
    finally:
        for name in (worker, server):
            subprocess.run(("docker", "rm", "-fv", name), capture_output=True, timeout=25)
        for volume in (data, workspace, ipc):
            subprocess.run(("docker", "volume", "rm", volume), capture_output=True, timeout=25)


if __name__ == "__main__":
    main()
