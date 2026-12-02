"""Exercise both direct Docker deployments without a Compose project or a GPU."""

import argparse
import http.cookiejar
import json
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


def exercise(image, side):
    name = docker("run", "-d", "-e", "JRM_ADDRESS=127.0.0.1", "-p", "127.0.0.1::8443", image)
    try:
        port = docker("port", name, "8443").rsplit(":", 1)[1]
        url = f"https://127.0.0.1:{port}"
        prefix = "/api/v1/" + ("admin" if side == "server" else "local")
        page = "/admin/" if side == "server" else "/"
        with tempfile.TemporaryDirectory() as tmp:
            crt = Path(tmp) / "root.crt"
            until(lambda: docker("cp", f"{name}:/data/jrm-root-ca.crt", str(crt)))
            verify = HTTPSHandler(context=ssl.create_default_context(cafile=str(crt)))
            browser = build_opener(ProxyHandler({}), verify, HTTPCookieProcessor(http.cookiejar.CookieJar()))

            def request(path, body=None, expected=200):
                data = json.dumps(body).encode() if body is not None else None
                req = Request(url + path, data, {"Content-Type": "application/json"})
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
            assert len(code) == 1
            login = {"username": "first-admin", "password": "a long setup test password"}
            request(prefix + "/setup", login | {"code": "invalid"}, 403)
            assert json.loads(request(prefix + "/setup", login | {"code": code[0]}, 201))["username"] == login["username"]
            assert json.loads(request(prefix + "/session"))["username"] == login["username"]
            request(prefix + "/setup", login | {"username": "second", "code": code[0]}, 409)
            docker("restart", "-t", "35", name)
            port = docker("port", name, "8443").rsplit(":", 1)[1]
            url = f"https://127.0.0.1:{port}"
            until(lambda: request("/health"))
            assert json.loads(request(prefix + "/setup")) == {"required": False}
            assert docker("logs", name).count("Setup code:") == 1
            assert json.loads(request(prefix + "/login", login))["username"] == login["username"]
        print(f"{side}: HTTPS, first-web-visit setup, login and restart passed")
    except Exception:
        logs = docker("logs", name)
        print(re.sub(r"(Setup code: )\S+", r"\1[redacted]", logs), file=sys.stderr)
        raise
    finally:
        docker("rm", "-fv", name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--server")
    parser.add_argument("--client")
    args = parser.parse_args()
    if not (args.server or args.client):
        parser.error("pass at least one image with --server or --client")
    if args.server:
        exercise(args.server, "server")
    if args.client:
        exercise(args.client, "client")
