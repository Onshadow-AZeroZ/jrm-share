"""Exercise both direct Docker deployments without a Compose project or a GPU."""

import argparse
import http.cookiejar
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, HTTPSHandler, ProxyHandler, Request, build_opener


def docker(*args):
    return subprocess.check_output(("docker", *args), text=True, stderr=subprocess.STDOUT).strip()


def until(attempt, timeout=125):
    deadline = time.monotonic() + timeout
    while True:
        try:
            return attempt()
        except (OSError, ValueError, subprocess.CalledProcessError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)


def exercise(image, side, docker_args=(), expected_data=None):
    server = side == "server"
    container_port = "8443" if server else "8080"
    protocol = "https" if server else "http"
    environment = ("-e", "JRM_ADDRESS=127.0.0.1") if server else ()
    name = docker("run", "-d", *environment, *docker_args, "-p", f"127.0.0.1::{container_port}", image)
    try:
        port = docker("port", name, container_port).rsplit(":", 1)[1]
        url = f"{protocol}://127.0.0.1:{port}"
        prefix = "/api/v1/" + ("admin" if server else "local")
        page = "/admin/" if server else "/"
        with tempfile.TemporaryDirectory() as tmp:
            handlers = [ProxyHandler({}), HTTPCookieProcessor(http.cookiejar.CookieJar())]
            if server:
                crt = Path(tmp) / "root.crt"
                until(lambda: docker("cp", f"{name}:/data/jrm-root-ca.crt", str(crt)))
                handlers.append(HTTPSHandler(context=ssl.create_default_context(cafile=str(crt))))
            browser = build_opener(*handlers)

            def request(path, body=None, expected=200, headers=None):
                data = json.dumps(body).encode() if body is not None else None
                req = Request(url + path, data, {"Content-Type": "application/json"} | (headers or {}))
                try:
                    response = browser.open(req, timeout=5)
                except HTTPError as exc:
                    response = exc
                with response:
                    assert response.status == expected, (path, response.status, expected)
                    return response.read()

            until(lambda: request("/health"))
            until(lambda: docker("exec", name, "python", "-m", "jrmshare.standalone", side, "health"))
            assert b'id="root"' in request(page)
            assert json.loads(request(prefix + "/setup")) == {"required": True}
            code = re.findall(r"Setup code: ([A-Za-z0-9_-]+)", docker("logs", name))
            login = {"username": "first-admin", "password": "a long setup test password"}
            if server:
                assert len(code) == 1
                request(prefix + "/setup", login | {"code": "invalid"}, 403)
                setup = login | {"code": code[0]}
            else:
                assert not code
                assert b'id="root"' in request(page, headers={"Host": "192.168.1.50:9080"})
                request(page, expected=400, headers={"Host": "unexpected.example.com"})
                request(prefix + "/setup", login, 403, headers={"Sec-Fetch-Site": "cross-site"})
                setup = login
            assert json.loads(request(prefix + "/setup", setup, 201))["username"] == login["username"]
            assert json.loads(request(prefix + "/session"))["username"] == login["username"]
            request(prefix + "/setup", setup | {"username": "second"}, 409)
            docker("restart", "-t", "35", name)
            port = docker("port", name, container_port).rsplit(":", 1)[1]
            url = f"{protocol}://127.0.0.1:{port}"
            until(lambda: request("/health"))
            assert json.loads(request(prefix + "/setup")) == {"required": False}
            assert docker("logs", name).count("Setup code:") == len(code)
            assert json.loads(request(prefix + "/login", login))["username"] == login["username"]
        if expected_data:
            actual_data = docker("exec", name, "stat", "-c", "%u:%g:%a", "/data")
            assert actual_data == expected_data, (actual_data, expected_data)
        print(f"{side}: {protocol.upper()}, first-web-visit setup, login and restart passed"
              + (f"; existing /data kept {expected_data}" if expected_data else ""))
    except Exception:
        logs = docker("logs", name)
        print(re.sub(r"(Setup code: )\S+", r"\1[redacted]", logs), file=sys.stderr)
        raise
    finally:
        docker("rm", "-fv", name)


def exercise_data_permissions(image):
    with tempfile.TemporaryDirectory() as host:
        mode = "750"
        os.chmod(host, int(mode, 8))
        mount = ("--mount", f"type=bind,source={host},target=/data")
        try:
            exercise(image, "client", mount, f"{os.getuid()}:{os.getgid()}:{mode}")
        finally:
            docker("run", "--rm", *mount, "--entrypoint", "python", image, "-c",
                   "import os, shutil; shutil.rmtree('/data/artifacts', ignore_errors=True); "
                   "shutil.rmtree('/data/previews', ignore_errors=True); os.chmod('/data', 0o750)")
    # Test a private directory from the old image and a UID chosen on another host.
    for account, mode, extra in (
        ("10001:10001", "700", ("--cap-drop=ALL", "--cap-add=DAC_OVERRIDE", "--cap-add=FOWNER")),
        ("23456:23456", "750", ()),
        ("23456:23456", "750", ("--user=23456:23456",)),
    ):
        volume = docker("volume", "create")
        try:
            # Keep Docker's empty-volume initialization from restoring image metadata.
            mount = ("--mount", f"type=volume,source={volume},target=/data,volume-nocopy")
            docker("run", "--rm", *mount, "--entrypoint", "install", image,
                   "-d", "-o", account.split(":")[0], "-g", account.split(":")[1], "-m", mode, "/data")
            exercise(image, "client", (*mount, *extra), f"{account}:{mode}")
        finally:
            docker("volume", "rm", volume)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--server")
    parser.add_argument("--client")
    parser.add_argument("--client-data-permissions", action="store_true")
    args = parser.parse_args()
    if not (args.server or args.client):
        parser.error("pass at least one image with --server or --client")
    if args.server:
        exercise(args.server, "server")
    if args.client:
        exercise(args.client, "client")
        if args.client_data_permissions:
            exercise_data_permissions(args.client)
