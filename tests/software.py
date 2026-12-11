"""PostgreSQL, HTTPS, worker process and client workflow integration."""
import concurrent.futures
import hashlib
import os
import socket
import ssl
import subprocess
import time
import uuid
from pathlib import Path

import httpx

REMOTE = "https://gateway/api/v1"
LOCAL = "http://127.0.0.1:8080/api/v1/local"
CA = Path("/tmp/jrm-software-ca.pem")
VERIFY = ssl.create_default_context(cafile=str(CA))
MEDIA = Path("/media/videos")


def checked(response, status=None):
    if status is None:
        assert response.is_success, (response.request.method, response.request.url, response.status_code, response.text)
    else:
        assert response.status_code == status, (response.request.method, response.request.url, response.status_code, response.text)
    return response.json() if response.content and response.headers.get("content-type", "").startswith("application/json") else response


def wait(action, accept=lambda value: value):
    cutoff = time.monotonic() + 100
    value = None
    while time.monotonic() < cutoff:
        try:
            value = action()
            if accept(value):
                return value
        except httpx.TransportError:
            pass
        time.sleep(0.55)
    raise AssertionError(f"timed out with {value!r}")


def login(client, username):
    session = checked(client.post("login", json={"username": username, "password": "fixture-password-123456"}))
    client.headers["X-CSRF-Token"] = session["csrf"]



def test_segments(owner, other, template, video):
    import struct

    mib = 2**20
    length = 64 * mib
    padding = length - len(video)
    # A valid MP4 free box contains incompressible data without changing media.
    source = video + struct.pack(">I4s", padding, b"free") + os.urandom(padding - 8)
    path = "jobs/" + checked(owner.post("jobs", json=dict(template, size=length,
                            sha256=hashlib.sha256(source).hexdigest()),
                            headers={"Idempotency-Key": uuid.uuid4().hex}))["id"]
    wait(lambda: checked(owner.get(path)), lambda j: j["state"] == "UPLOAD_AUTHORIZED")
    plan = {"segment_size": 8 * mib}
    assert checked(owner.post(path + "/upload/session", json=plan))["committed"] == []
    checked(other.post(path + "/upload/session", json=plan), 404)
    step = plan["segment_size"]

    traces = []
    def trace(event, info):
        if event.endswith(("connect_tcp.complete", "start_tls.complete")):
            traces.append(event)
    def put(i, digest=None, content=None):
        data = source[i*step:(i+1)*step]
        body = (data[j:j+2**19] for j in range(0, len(data), 2**19))
        return owner.put(f"{path}/upload/segments/{i}", content=body if content is None else content,
                         extensions={"trace": trace}, headers={"Content-Length": str(len(data)), "Segment-Sha256": digest or hashlib.sha256(data).hexdigest()})

    checked(put(7, "0" * 64), 422)
    checked(put(7))
    checked(put(7, "1" * 64), 409)
    checked(put(7))  # Simulates a lost result following a durable commit.
    checked(owner.post(path + "/upload/complete"), 409)
    assert checked(owner.post(path + "/upload/session", json=plan))["committed"] == [7]
    if os.environ.get("JRM_TEST_V2_RESTART") == "1":
        Path("/tmp/jrm-software-v2-ready").touch()
        wait(lambda: Path("/tmp/jrm-software-v2-resume").exists())
    assert checked(owner.post(path + "/upload/session", json=plan))["committed"] == [7]
    traces.clear()
    began = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for index, reply in enumerate(pool.map(put, range(7))):
            assert checked(reply)["committed"] == index
    throughput = 56 / (time.monotonic() - began)
    handshakes = sum(event.endswith("start_tls.complete") for event in traces)
    assert handshakes <= 4, traces
    checked(owner.post(path + "/upload/complete"))
    wait(lambda: checked(owner.get(path)), lambda j: j["state"] == "RESULT_READY")
    meta = checked(owner.get(path + "/result"))
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        def get(i):
            start, end = i * meta["size"] // 4, (i+1) * meta["size"] // 4 - 1
            return checked(owner.get(path + "/download", headers={"Range": f"bytes={start}-{end}",
                                                                  "If-Range": meta["etag"]}), 206).content
        assert hashlib.sha256(b"".join(pool.map(get, range(4)))).hexdigest() == meta["sha256"]
    checked(owner.post(path + "/acknowledge", json={"size": meta["size"], "sha256": meta["sha256"]}))
    wait(lambda: checked(owner.get(path)), lambda j: j["state"] == "CLEANED")
    print(f"PASS: v2 upload 64 MiB, checksum/conflict/ownership, durable checkpoints, four-way Range; "
          f"56 MiB four-way upload {throughput:.2f} MiB/s; {handshakes} new TLS handshakes / 7 requests", flush=True)

def main():
    no_sni = ssl.create_default_context(cafile=str(CA))
    no_sni.check_hostname = False
    with socket.create_connection(("gateway", 443), timeout=5) as conn, no_sni.wrap_socket(conn) as tls:
        assert ("DNS", "gateway") in tls.getpeercert()["subjectAltName"]
    print("PASS: TLS certificate selection without SNI", flush=True)
    ff = MEDIA / "clip.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "testsrc=size=160x90:rate=12:duration=1.4", "-threads", "1",
                    "-pix_fmt", "yuv420p", "-c:v", "libx264", str(ff)], check=True)
    payload = ff.read_bytes()
    manual = lambda token: httpx.Client(base_url=REMOTE + "/", verify=VERIFY, timeout=httpx.Timeout(65, connect=10),
                                      headers={"Authorization": "Bearer " + token})
    with (httpx.Client(base_url=REMOTE + "/admin/", verify=VERIFY) as admin,
          httpx.Client(base_url=LOCAL + "/") as client):
        wait(lambda: client.get("session").status_code in (200, 401))
        login(admin, "admin")
        login(client, "local")
        cfg = checked(admin.get("settings"))
        updated = checked(admin.put("settings", json=dict(cfg, monitoring_enabled=False, monitoring_interval=10)), 200)
        assert updated["monitoring_interval"] == 10
        assert checked(admin.get("overview"))["system"] == {}
        checked(admin.put("settings", json=cfg), 200)
        user_a = checked(admin.post("users", json={"name": "alpha", "quotas": {"input_bytes": 10**6}}))
        user_b = checked(admin.post("users", json={"name": "bravo"}))
        a_token = checked(admin.post(f"users/{user_a['id']}/tokens", json={"name": "a"}))
        b_token = checked(admin.post(f"users/{user_b['id']}/tokens", json={"name": "b"}))
        checked(admin.get(f"users/{user_a['id']}/tokens"))
        try:
            httpx.get(REMOTE + "/server-info", timeout=3)
        except httpx.ConnectError:
            pass
        else:
            raise AssertionError("untrusted TLS certificate was accepted")
        with manual(a_token["token"]) as alpha, manual(b_token["token"]) as bravo:
            checked(alpha.get("admin/overview"), 401)
            p = wait(lambda: checked(alpha.get("capabilities"))["profile"])
            models = checked(admin.get("model-options"))["models"]["options"]
            assert len(models) == 6 and p["parameters"]["restoration-model-name"]["options"] == models
            limited = {"name": "bravo", "quotas": {"models": ["ltx-4step"], "upscale_models": []}}
            checked(admin.put(f"users/{user_b['id']}", json=limited))
            restricted = checked(bravo.get("capabilities"))["profile"]
            assert restricted["parameters"]["restoration-model-name"]["options"] == ["ltx-4step"]
            assert restricted["parameters"]["upscale"]["options"] == ["none"]
            assert "ltx-auto-split" not in restricted["parameters"]
            create = {"name": ff.name, "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
                      "capability": p["version"], "params": {"codec": "h264", "output-container": "mp4"}}
            checked(bravo.post("jobs", headers={"Idempotency-Key": uuid.uuid4().hex}, json=create), 409)
            checked(bravo.post("jobs", headers={"Idempotency-Key": uuid.uuid4().hex},
                               json=dict(create, capability=restricted["version"],
                                         params={"restoration-model-name": "basicvsrpp"})), 422)
            bravo_create = dict(create, capability=restricted["version"],
                                params=dict(create["params"], **{"ltx-overlap": 33, "ltx-seed": 0,
                                                                  "ltx-large-canvas": False}))
            checked(alpha.post("jobs", headers={"Idempotency-Key": uuid.uuid4().hex},
                               json=dict(create, params={"working-directory": "/tmp"})), 422)
            checked(alpha.post("jobs", headers={"Idempotency-Key": uuid.uuid4().hex},
                               json=dict(create, size=10**6 + 1)), 422)
            key = uuid.uuid4().hex
            key_b = uuid.uuid4().hex
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                alpha_future = pool.submit(alpha.post, "jobs", headers={"Idempotency-Key": key}, json=create)
                bravo_future = pool.submit(bravo.post, "jobs", headers={"Idempotency-Key": key_b}, json=bravo_create)
                job_a = checked(alpha_future.result())
                job_b = checked(bravo_future.result())
            jid = job_a["id"]
            bid = job_b["id"]
            assert checked(alpha.post("jobs", headers={"Idempotency-Key": key}, json=create))["id"] == jid
            checked(alpha.post("jobs", headers={"Idempotency-Key": key}, json=dict(create, name="other.mp4")), 409)
            for resource in ("", "/upload", "/result", "/download"):
                checked(bravo.get(f"jobs/{jid}{resource}"), 404)
            checked(bravo.patch(f"jobs/{jid}/upload", content=b"x", headers={"Upload-Offset": "0"}), 404)
            checked(bravo.post(f"jobs/{jid}/acknowledge", json={"size": 1, "sha256": "0" * 64}), 404)
            with bravo.stream("GET", "events") as events:
                event = next(line for line in events.iter_lines() if line.startswith("data:"))
                assert jid not in event and bid in event
            a_path, b_path = f"jobs/{jid}", f"jobs/{bid}"
            def both():
                return checked(alpha.get(a_path)), checked(bravo.get(b_path))
            first, second = wait(both, lambda rows: any(r["state"] == "UPLOAD_AUTHORIZED" for r in rows))
            assert sum(row["state"] == "UPLOAD_AUTHORIZED" for row in (first, second)) == 1
            ordered = [(alpha, a_path), (bravo, b_path)] if first["state"] == "UPLOAD_AUTHORIZED" else [(bravo, b_path), (alpha, a_path)]
            for index, (owner, path) in enumerate(ordered):
                wait(lambda: checked(owner.get(path)), lambda r: r["state"] == "UPLOAD_AUTHORIZED")
                half = len(payload) // 2
                checked(owner.patch(path + "/upload", content=b"x" * (len(payload) + 1), headers={"Upload-Offset": "0"}), 413)
                checked(owner.patch(path + "/upload", content=payload[:half], headers={"Upload-Offset": "0"}))
                checked(owner.patch(path + "/upload", content=payload[:half], headers={"Upload-Offset": "0"}), 409)
                assert checked(owner.get(path + "/upload"))["offset"] == half
                if index == 0 and os.environ.get("JRM_TEST_RESTART") == "1":
                    Path("/tmp/jrm-software-upload-ready").touch()
                    wait(lambda: Path("/tmp/jrm-software-upload-resume").exists())
                    assert checked(owner.get(path + "/upload"))["offset"] == half
                checked(owner.patch(path + "/upload", content=payload[half:], headers={"Upload-Offset": str(half)}))
                wait(lambda: checked(owner.get(path)), lambda r: r["state"] == "RESULT_READY")
                meta = checked(owner.get(path + "/result"))
                end = meta["size"] - 1
                piece = checked(owner.get(path + "/download", headers={"Range": "bytes=0-19"}), 206)
                rest = checked(owner.get(path + "/download", headers={"Range": f"bytes=20-{end}",
                                                                      "If-Range": meta["etag"]}), 206)
                assert hashlib.sha256(piece.content + rest.content).hexdigest() == meta["sha256"]
                checked(owner.post(path + "/acknowledge", json={"size": meta["size"], "sha256": "0" * 64}), 409)
                receipt = {"size": meta["size"], "sha256": meta["sha256"]}
                checked(owner.post(path + "/acknowledge", json=receipt))
                checked(owner.post(path + "/acknowledge", json=receipt))
                wait(lambda: checked(owner.get(path)), lambda r: r["state"] == "CLEANED")
            if (checked(bravo.get("server-info")).get("transfer") or {}).get("versions") == [1, 2]:
                test_segments(bravo, alpha, bravo_create, payload)
            checked(admin.delete(f"users/{user_b['id']}/tokens/{b_token['id']}"))
            checked(bravo.get("me"), 401)
            checked(admin.get("usage"))
            checked(admin.get("usage?format=csv"))
        print("PASS: remote authentication, fairness, Range transfer and cleanup", flush=True)
        root = checked(client.post("roots", json={"name": "Software test", "mount": "videos", "writable": True}))
        (MEDIA / "escape.mp4").symlink_to("/etc/passwd")
        checked(client.get(f"roots/{root['id']}/metadata", params={"path": "escape.mp4"}), 422)
        checked(client.get(f"roots/{root['id']}/metadata", params={"path": "../clip.mp4"}), 422)
        assert checked(client.get(f"roots/{root['id']}/files"))["total"] == 1
        source_preview = checked(client.post("previews", params={"rid": root["id"], "path": ff.name}))
        wait(lambda: checked(client.get(f"previews/{source_preview['id']}")), lambda r: r["state"] == "ready")
        checked(client.get(f"previews/{source_preview['id']}/video", headers={"Range": "bytes=0-20"}), 206)
        connection = checked(client.post("connections", json={"name": "Test server", "url": "https://gateway",
                             "token": a_token["token"], "ca": CA.read_text()}))
        assert "token" not in connection and "ca" not in connection
        connection = checked(client.post(f"connections/{connection['id']}/test"))
        endpoint = f"connections/{connection['id']}/network"
        if (connection["info"].get("transfer") or {}).get("diagnostics") and client.get(endpoint).status_code != 404:
            checked(client.post(endpoint, json={"size_mib": 16, "connections": 4, "route": "direct"}))
            diag = wait(lambda: checked(client.get(endpoint)), lambda r: not r["running"])
            assert diag["history"] and not diag["error"], diag
            report = diag["history"][0]
            for direction in ("upload", "download"):
                assert report[direction]["bytes"] == 16 * 2**20 and len(report[direction]["streams"]) == 4
            print(f"PASS: authenticated 16 MiB x2 diagnostics over HTTPS, upload "
                  f"{report['upload']['speed']/2**20:.2f} MiB/s, download {report['download']['speed']/2**20:.2f} MiB/s",
                  flush=True)

        cases = {"replace": ff, "beside": ff.with_name("clip_beside.mp4"),
                 "directory": ff.with_name("clip_directory.mp4")}
        for mode, source in cases.items():
            if source != ff:
                source.write_bytes(payload)
        created = checked(client.post("batches", json={"name": "Batch workflow", "connection_id": connection["id"],
                          "capability": connection["capabilities"]["profile"]["version"], "params": create["params"],
                          "files": [{"root_id": root["id"], "path": source.name} for source in cases.values()]}))
        assert created["total"] == 3
        def states():
            return checked(client.get("jobs", params={"batch": created["id"]}))
        jobs = wait(states, lambda rows: len(rows) == 3 and all(r["state"] == "AWAITING_REVIEW" for r in rows))
        jobs = {r["path"]: r for r in jobs}
        jids = [r["id"] for r in jobs.values()]
        checked(client.post("review", json={"jobs": jids, "decision": "approved"}), 409)
        for j in jobs.values():
            checked(client.get(f"attempts/{j['aid']}/video", headers={"Range": "bytes=0-31"}), 206)
        checked(client.post("review", json={"jobs": jids, "decision": "approved"}))
        for mode, source in cases.items():
            j = jobs[source.name]
            save = {"mode": mode}
            if mode == "directory":
                save.update(root_id=root["id"], directory="approved")
            target = checked(client.post(f"jobs/{j['id']}/save", json=save))["destination"]
            detail = wait(lambda: checked(client.get(f"jobs/{j['id']}")),
                          lambda r: r["job"]["state"] == "COMPLETED" and r["saves"][0]["stage"] == "cleaned")
            assert (MEDIA / target).is_file() and (MEDIA / target).read_bytes() != payload
            assert detail["reviews"][0]["decision"] == "approved"
        assert not list(MEDIA.glob(".jrm-*"))
        result = wait(states, lambda rows: all(row["acknowledged"] for row in rows))
        assert len(result) == 3
        checked(client.post("logout"))
        checked(client.get("jobs"), 401)
    print("PASS: TLS, tenant boundaries, two-user scheduling, resumable transfer, checksum, cleanup, batch review and 3 save modes")


if __name__ == "__main__":
    main()
