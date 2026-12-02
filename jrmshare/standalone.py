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
    use_tls = side == "server" or bool(os.environ.get("JRM_ADDRESS"))
    host = "localhost" if use_tls else os.environ.get("JRM_CLIENT_HOSTS", "localhost").split(",")[0]
    connect_health(8080, host)
    if use_tls:
        tls = ssl.create_default_context(cafile=str(DATA / "jrm-root-ca.crt"))
        public_host = address(os.environ["JRM_ADDRESS"].strip()).strip("[]")
        with socket.create_connection(("127.0.0.1", 8443), timeout=2) as connection:
            with tls.wrap_socket(connection, server_hostname=public_host):
                pass
    if side == "server" and time.time() - Path("/tmp/jrm-worker-health").stat().st_mtime > 45:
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


def start_web(services, side, use_tls):
    args = (*UVICORN, f"jrmshare.{side}:app", "--host", "127.0.0.1" if use_tls else "0.0.0.0",
            "--port", "8080", "--forwarded-allow-ips",
            "127.0.0.1" if use_tls else os.environ.get("JRM_TRUSTED_PROXIES", "127.0.0.1"), "--no-access-log")
    if side == "server":
        # setpriv --reset-env strips application variables. Pass only the DB role for this process.
        services.start("Web", *APPUSER, "env", f"JRM_DATABASE={os.environ['JRM_DATABASE']}",
                       "JRM_WORK=/data/work", "JRM_WEB=/app/web/dist", "PYTHONUNBUFFERED=1", *args)
    else:
        services.start("Web", *args)
    services.wait(web_ready, "Web 服务未就绪")


def web_ready():
    connect_health(8080, "localhost")
    return True


def start_tls(services, side, host):
    config = RUNTIME / "Caddyfile" if side == "server" else DATA / "Caddyfile"
    upstream_host = "\n        header_up Host localhost" if side == "client" and host.startswith("[") else ""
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
    request_body {{
        max_size 4194304
    }}
    header Strict-Transport-Security "max-age=31536000"
    reverse_proxy 127.0.0.1:8080 {{{upstream_host}
        flush_interval -1
    }}
}}
""")
    caddy_data = DATA / "caddy"
    if side == "server":
        prepare_directory(caddy_data, "www-data")
    prefix = (*CADDYUSER, "env") if side == "server" else ("env",)
    services.start("HTTPS", *prefix, f"XDG_DATA_HOME={caddy_data}", f"XDG_CONFIG_HOME={caddy_data}",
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


def run(side):
    if side == "client" and os.geteuid() == 0:
        prepare_directory(DATA, "jrm")
        os.environ["HOME"] = "/home/jrm"
        os.execvp(CLIENTUSER[0], (*CLIENTUSER, sys.executable, "-m", "jrmshare.standalone", "client"))
    raw_host = os.environ.get("JRM_ADDRESS", "").strip()
    if side == "client" and not raw_host:
        os.execl(sys.executable, *UVICORN, "jrmshare.client:app", "--host", "0.0.0.0", "--port", "8080",
                 "--forwarded-allow-ips", os.environ.get("JRM_TRUSTED_PROXIES", "127.0.0.1"), "--no-access-log")
    host = address(raw_host)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    services = Services()
    guard = None
    try:
        if side == "server":
            RUNTIME.mkdir(exist_ok=True)
            DATA.chmod(0o755)
            guard = (DATA / ".server.lock").open("a")
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("另一个服务端容器正在使用此 /data 目录") from None
            prepare_directory(DATA / "work", "jrm")
            start_database(services)
            Path("/tmp/jrm-worker-health").unlink(missing_ok=True)
        else:
            os.environ["JRM_CLIENT_HOSTS"] = f"{host},localhost,127.0.0.1"
            os.environ["JRM_CLIENT_TLS"] = "1"
        start_web(services, side, True)
        if side == "server":
            # Preserve GPU runtime and Jasna environment when dropping the worker UID.
            services.start("Worker", "setpriv", "--reuid=jrm", "--regid=jrm", "--init-groups",
                           "env", "HOME=/home/jrm", sys.executable, "-m", "jrmshare.worker")
        start_tls(services, side, host)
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
    else:
        run(sys.argv[1])
