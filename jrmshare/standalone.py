"""Run the single-container deployment, keeping internal ports off the network."""

import fcntl
import http.client
import ipaddress
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

DATA = Path("/data")
RUNTIME = Path("/run/jrm")
PG = Path("/usr/lib/postgresql/17/bin")
PGUSER = ("setpriv", "--reuid=postgres", "--regid=postgres", "--init-groups", "--reset-env")
APPUSER = ("setpriv", "--reuid=jrm", "--regid=jrm", "--init-groups", "--reset-env")
CADDYUSER = ("setpriv", "--reuid=www-data", "--regid=www-data", "--init-groups", "--reset-env")
CLIENTUSER = ("setpriv", "--reuid=jrm", "--regid=jrm", "--init-groups", "--no-new-privs")
UVICORN = (sys.executable, "-m", "uvicorn")
STOP = False
NATIVE = os.environ.get("JRM_WORKER_MODE") == "native"


def address(value):
    try:
        parsed = ipaddress.ip_address(value)
        if parsed.is_unspecified or getattr(parsed, "scope_id", None):
            raise ValueError
        return f"[{parsed}]" if parsed.version == 6 else str(parsed)
    except ValueError:
        labels = value.split(".")
        if len(value) <= 253 and all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", x) for x in labels):
            if not all(x.isdecimal() for x in labels):
                return value.lower()
        raise ValueError("JRM_ADDRESS 必须是用于访问容器的 IP 或域名，且不包含协议和端口") from None


def prepare_directory(path, user, mode=0o700):
    path.mkdir(exist_ok=True)
    shutil.chown(path, user, user)
    path.chmod(mode)


def connect_health(port, host):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        client.request("GET", "/health", headers={"Host": host})
        with client.getresponse() as response:
            if response.status != 200:
                raise RuntimeError("Web 服务健康检查失败")
    finally:
        client.close()


def health(side):
    connect_health(8080, "localhost")
    if side == "client":
        return
    tls = ssl.create_default_context(cafile=str(DATA / "jrm-root-ca.crt"))
    public_host = address(os.environ["JRM_ADDRESS"].strip()).strip("[]")
    with socket.create_connection(("127.0.0.1", 8443), timeout=2) as connection:
        with tls.wrap_socket(connection, server_hostname=public_host):
            pass
    if not NATIVE and time.time() - Path("/tmp/jrm-worker-health").stat().st_mtime > 45:
        raise RuntimeError("GPU Worker 心跳已超时")


class Services:
    def __init__(self):
        self.processes = []

    def start(self, name, *args, env=None):
        child = subprocess.Popen(args, env=env)
        self.processes.append((name, child))
        return child

    def check(self):
        if STOP:
            raise InterruptedError
        for name, child in self.processes:
            if (code := child.poll()) is not None:
                raise RuntimeError(f"{name} 已退出（状态 {code}）")

    def wait(self, ready, message, timeout=90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.check()
            try:
                if ready():
                    return
            except OSError:
                pass
            time.sleep(0.25)
        raise RuntimeError(message)

    def close(self):
        for name, child in reversed(self.processes):
            if child.poll() is not None:
                continue
            child.send_signal(signal.SIGINT if name == "PostgreSQL" else signal.SIGTERM)
            try:
                child.wait(timeout=20 if name == "Worker" else 5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def start_database(services):
    data = DATA / "postgres"
    if not data.exists():
        staged = DATA / ".postgres-init"
        if staged.exists():
            shutil.rmtree(staged)
        prepare_directory(staged, "postgres")
        subprocess.run((*PGUSER, PG / "initdb", "-D", staged, "--encoding=UTF8", "--locale=C.UTF-8",
                        "--auth-local=peer", "--auth-host=reject"), check=True)
        staged.rename(data)

    socket_dir = RUNTIME / "postgres"
    prepare_directory(socket_dir, "postgres", 0o755)
    hba = RUNTIME / "pg_hba.conf"
    hba.write_text("local all postgres peer\nlocal postgres jrm_server,jrm_worker peer map=jrm_local\n")
    ident = RUNTIME / "pg_ident.conf"
    ident.write_text("jrm_local jrm jrm_server\njrm_local jrm jrm_worker\n")
    services.start("PostgreSQL", *PGUSER, PG / "postgres", "-D", data, "-k", socket_dir,
                   "-c", "listen_addresses=", "-c", f"hba_file={hba}", "-c", f"ident_file={ident}")
    services.wait(lambda: subprocess.run((*PGUSER, PG / "pg_isready", "-q", "-h", socket_dir, "-d", "postgres"),
                                         check=False).returncode == 0, "PostgreSQL 未就绪")
    subprocess.run((*PGUSER, PG / "psql", "-X", "-q", "-h", socket_dir, "-d", "postgres",
                    "-v", "ON_ERROR_STOP=1"), check=True, text=True, input="""
BEGIN;
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='jrm_server') THEN
        CREATE ROLE jrm_server LOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='jrm_worker') THEN
        CREATE ROLE jrm_worker LOGIN;
    END IF;
END $$;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO jrm_server;
GRANT USAGE ON SCHEMA public TO jrm_worker;
COMMIT;
""")
    os.environ["JRM_DATABASE"] = f"host={socket_dir} dbname=postgres user=jrm_server"
    os.environ["JRM_WORKER_DATABASE"] = f"host={socket_dir} dbname=postgres user=jrm_worker"


def start_web(services):
    # setpriv --reset-env strips application variables. Pass only the DB role for this process.
    native = ()
    if NATIVE:
        native = ("JRM_WORKER_MODE=native", "JRM_WORKER_SOCKET=" + os.environ["JRM_WORKER_SOCKET"],
                  "JRM_NATIVE_UID=" + os.environ["JRM_NATIVE_UID"])
    services.start("Web", *APPUSER, "env", *native, f"JRM_DATABASE={os.environ['JRM_DATABASE']}",
                   "JRM_WORK=/data/work", "JRM_WEB=/app/web/dist", "PYTHONUNBUFFERED=1", *UVICORN,
                   "jrmshare.server:app", "--host", "127.0.0.1", "--port", "8080",
                   "--forwarded-allow-ips", "127.0.0.1", "--timeout-keep-alive", "75", "--no-access-log")
    services.wait(web_ready, "Web 服务未就绪")


def web_ready():
    connect_health(8080, "localhost")
    return True


def start_tls(services, host):
    config = RUNTIME / "Caddyfile"
    config.write_text(f"""{{
    admin off
    skip_install_trust
    auto_https disable_redirects
    default_sni {host.strip("[]")}
    servers {{
        protocols h1 h2
    }}
}}
https://{host}:8443 {{
    tls internal
    @large_upload {{
        method PUT
        path /api/v1/jobs/*/upload/segments/* /api/v1/network/upload
    }}
    request_body @large_upload {{
        max_size 134217728
    }}
    @legacy_upload method PATCH
    request_body @legacy_upload {{
        max_size 4194304
    }}
    header Strict-Transport-Security "max-age=31536000"
    reverse_proxy 127.0.0.1:8080 {{
        flush_interval -1
    }}
}}
""")
    caddy_data = DATA / "caddy"
    prepare_directory(caddy_data, "www-data")
    services.start("HTTPS", *CADDYUSER, "env", f"XDG_DATA_HOME={caddy_data}", f"XDG_CONFIG_HOME={caddy_data}",
                   "caddy", "run", "--config", config, "--adapter", "caddyfile")
    ca = caddy_data / "caddy/pki/authorities/local/root.crt"
    services.wait(ca.is_file, "HTTPS 根证书未生成")
    published = DATA / ".jrm-root-ca.crt.tmp"
    shutil.copyfile(ca, published)
    published.chmod(0o644)
    published.replace(DATA / "jrm-root-ca.crt")
    print("JRM HTTPS 根证书 / Root CA (jrm-root-ca.crt):\n" + ca.read_text().rstrip(), flush=True)


def stop(*_):
    global STOP
    STOP = True


def run_client():
    if os.geteuid() == 0:
        prepare_directory(DATA, "jrm")
        os.environ["HOME"] = "/home/jrm"
        os.execvp(CLIENTUSER[0], (*CLIENTUSER, sys.executable, "-m", "jrmshare.standalone", "client"))
    os.execl(sys.executable, *UVICORN, "jrmshare.client:app", "--host", "0.0.0.0", "--port", "8080",
             "--no-proxy-headers", "--no-access-log")


def run_server():
    raw_host = os.environ.get("JRM_ADDRESS", "").strip()
    host = address(raw_host)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    services = Services()
    guard = None
    try:
        RUNTIME.mkdir(exist_ok=True)
        DATA.chmod(0o755)
        guard = (DATA / ".server.lock").open("a")
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("另一个服务端容器正在使用此 /data 目录") from None
        prepare_directory(DATA / "work", "jrm", 0o2770 if NATIVE else 0o700)
        prepare_directory(DATA / "work" / ".execution-logs", "jrm", 0o2770 if NATIVE else 0o700)
        start_database(services)
        Path("/tmp/jrm-worker-health").unlink(missing_ok=True)
        start_web(services)
        # Preserve GPU runtime and Jasna environment when dropping the worker UID.
        if not NATIVE:
            services.start("Worker", "setpriv", "--reuid=jrm", "--regid=jrm", "--init-groups",
                           "env", "HOME=/home/jrm", sys.executable, "-m", "jrmshare.worker")
        start_tls(services, host)
        while True:
            services.check()
            time.sleep(0.5)
    except InterruptedError:
        pass
    finally:
        services.close()
        if guard is not None:
            guard.close()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[2] == "health":
        health(sys.argv[1])
    elif sys.argv[1] == "client":
        run_client()
    else:
        run_server()
