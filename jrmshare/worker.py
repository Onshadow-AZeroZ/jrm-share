import argparse
import ctypes
import fcntl
import json
import logging
import os
import pwd
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from . import capabilities, execution_log, execution_progress, media, worker_ipc
from .common import ID, fsync_dir
from .db import WORK, postgres
from .queue import (ACTIVE_GPU, available, candidates, eligible, increment, jsonb, lock,
                    served, settings, usage, workspace)

LOG = logging.getLogger("jrmshare.worker")
BINARY = Path(os.environ.get("JRM_JASNA_BIN", "/opt/jasna/jasna"))
STOP = threading.Event()
SOCKET = os.environ.get("JRM_WORKER_SOCKET")
MODE = "native" if SOCKET else "docker"
HEALTH = Path("/tmp/jrm-worker-health")


def worker_db():
    return postgres(worker=os.environ.get("JRM_WORKER_MODE") != "native")


def operation(name, *args):
    if SOCKET:
        return worker_ipc.request(SOCKET, name, args)
    return OPERATIONS[name](*args)


def health_touch():
    if not SOCKET:
        HEALTH.write_text(str(time.time()))


def runtime_account():
    uid = os.geteuid()
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def jasna_env(tmp=None):
    allowed = ("PATH", "HOME", "LANG", "LD_LIBRARY_PATH", "CUDA_VISIBLE_DEVICES",
               "NVIDIA_VISIBLE_DEVICES", "NVIDIA_DRIVER_CAPABILITIES", "SSL_CERT_FILE", "SSL_CERT_DIR",
               "XDG_CACHE_HOME", "CUDA_CACHE_PATH", "TORCH_HOME", "TRITON_CACHE_DIR",
               "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env["XDG_CONFIG_HOME"] = os.environ.get("XDG_CONFIG_HOME", "/run/jasna-config")
    env["PYTHONUNBUFFERED"] = "1"
    if tmp:
        env["TMPDIR"] = str(tmp)
    return env


def diagnostic(args, timeout=15, jasna=False, report=None, key=None):
    started = time.monotonic()
    output = ""
    returncode = None
    try:
        run = subprocess.run(args, cwd=BINARY.parent if jasna else None, env=jasna_env(),
                             capture_output=True, timeout=timeout, check=False)
        returncode = run.returncode
        output = (run.stdout + run.stderr).decode(errors="replace")
    except subprocess.TimeoutExpired:
        output = f"Timeout after {timeout} seconds"
    except OSError as error:
        output = str(error)
    if report is not None:
        report[key] = {"argv": [execution_log.redact(str(arg), True) for arg in args],
                       "returncode": returncode, "seconds": round(time.monotonic() - started, 2),
                       "output": execution_log.redact(output[-3000:])}
    return returncode == 0, output


def activation_status(text):
    text = text.casefold()
    if any(word in text for word in ("inaccessible", "permission denied", "cannot read", "not readable")):
        return "配置不可读"
    if any(word in text for word in ("network error", "connection failed", "online verification failed", "timed out")):
        return "在线验证失败"
    if re.search(r"\b(?:not activated|unactivated|inactive|no saved activation)\b", text):
        return "未激活"
    if re.search(r"\b(?:is activated|already activated|activation verified|status:\s*activated)\b", text):
        return "已激活"
    return "无法确认"


def gpu_status():
    names = ("name", "driver_version", "memory.total", "memory.used", "utilization.gpu",
             "temperature.gpu", "power.draw")
    ok, value = diagnostic(["nvidia-smi", "--query-gpu=" + ",".join(names),
                            "--format=csv,noheader,nounits"], 4)
    rows = [[part.strip() for part in line.split(",")] for line in value.strip().splitlines() if line.strip()]
    if not ok or len(rows) != 1 or len(rows[0]) != len(names):
        return None
    return dict(zip(names, rows[0]))


def inspect():
    report = {}
    version_ok, version_raw = diagnostic([str(BINARY), "--version"], 60, True, report, "Jasna")
    help_ok, help_raw = diagnostic([str(BINARY), "--help"], 60, True, report, "Jasna CLI")
    match = re.search(r"(?<![\d.])(\d+\.\d+\.\d+)(?![\d.a-zA-Z-])", version_raw)
    flags = set(re.findall(r"(?<!\w)--[a-z][a-z0-9-]*", help_raw))
    gpu = gpu_status()
    if gpu and not re.search(r"\bRTX\s*50[0-9]{2}\b", gpu["name"], re.I):
        flags.discard("--ltx-fast")
    limits = {}
    for key, permission in capabilities.MODEL_LIMITS.items():
        choices = re.search(r"--" + re.escape(key) + r"\s+\{([^}]+)\}", help_raw)
        if choices:
            limits[permission] = [value.strip() for value in choices[1].split(",")]
    profile = capabilities.profile(match[1], flags, limits=limits) if match and version_ok and help_ok else None
    activation = "无法确认"
    if profile:
        _, raw = diagnostic([str(BINARY), "--activation-status"], 45, True, report, "激活")
        activation = activation_status(raw)
        # Activation responses can contain opaque device or license identifiers.
        report["激活"]["output"] = activation
    ffmpeg, encoders = diagnostic(["ffmpeg", "-hide_banner", "-encoders"])
    ffprobe, _ = diagnostic(["ffprobe", "-version"])
    nvenc = {}
    if gpu and ffmpeg:
        for codec in ("h264_nvenc", "hevc_nvenc", "av1_nvenc"):
            if codec in encoders:
                nvenc[codec], _ = diagnostic(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                                              "color=size=1280x720:rate=1", "-frames:v", "1", "-c:v", codec,
                                              "-f", "null", "-"], 15, report=report, key=codec)
    config_home = Path(jasna_env()["XDG_CONFIG_HOME"])
    cache = Path(jasna_env().get("XDG_CACHE_HOME") or Path.home() / ".cache")
    cache_parent = cache if cache.exists() else cache.parent
    weights = BINARY.parent / "model_weights"
    basic = (weights / "lada_mosaic_restoration_model_generic_v1.2.pth").is_file() or any(
        p.is_file() for p in weights.glob("**/*basicvsr*"))
    ltx_files = [p.name for p in (weights / "ltx-restore").glob("*.safetensors.enc") if p.is_file()]
    found = ["basicvsrpp"] if basic else []
    for model, suffix in zip(capabilities.LTX, ("-distill1", "-distill2", "-distill4", "-distill8", "")):
        if any(name.startswith(f"ltx-restore-alpha1{suffix}-" + precision) for name in ltx_files
               for precision in ("int8.", "nvfp4.")):
            found.append(model)

    cuda, cuda_raw = diagnostic(["nvidia-smi"], report=report, key="NVIDIA GPU")
    cuda_version = re.search(r"CUDA Version:\s*(\d+\.\d+)", cuda_raw) if cuda else None
    try:
        with tempfile.TemporaryFile(dir=WORK) as stream:
            stream.write(b"jrm")
            stream.flush()
            os.fsync(stream.fileno())
        write = True
    except OSError:
        write = False
    return {"checked": time.time(), "mode": MODE, "version": worker_ipc.VERSION, "protocol": worker_ipc.PROTOCOL, "gpu": gpu, "profile": profile, "diagnostics": report, "binary_path": str(BINARY),
            "account": runtime_account(), "jasna": match[1] if match and version_ok else None,
            "checks": {"binary": BINARY.is_file() and os.access(BINARY, os.X_OK), "starts": version_ok and help_ok,
                       "activation": activation, "ffmpeg": ffmpeg, "ffprobe": ffprobe, "gpu": gpu is not None,
                       "cuda_driver_version": cuda_version[1] if cuda_version else None,
                       "nvenc_listed": "h264_nvenc" in encoders and "hevc_nvenc" in encoders,
                       "nvenc_sample": all(nvenc.get(name, False) for name in ("h264_nvenc", "hevc_nvenc")) if nvenc else None,
                       "workspace": write, "config_readable": config_home.is_dir() and os.access(config_home, os.R_OK | os.X_OK),
                       "cache_writable": os.access(cache_parent, os.W_OK | os.X_OK),
                       "model": "发现权重：" + "、".join(found) if found else "权重位置未确认，需实跑验证"}}


def mark(db, row, state, now, **values):
    fields = dict(values, state=state, updated=now)
    assignments = ",".join(f"{key}=%s" for key in fields)
    return db.execute(f"UPDATE jobs SET {assignments} WHERE id=%s", (*fields.values(), row["id"]))


def heartbeat(db, environment):
    now = time.time()
    db.execute("""INSERT INTO worker VALUES (1,%s,%s) ON CONFLICT(id) DO UPDATE
               SET heartbeat=EXCLUDED.heartbeat,data=EXCLUDED.data""", (now, jsonb(environment)))


def check_input(row):
    try:
        path = workspace(row["id"]) / "input.video"
        with media.regular_at(None, path) as fd:
            if os.fstat(fd).st_size != row["size"] or media.digest(fd) != row["sha"]:
                return "INPUT_HASH"
    except (OSError, ValueError):
        return "WORKSPACE_MISSING"
    return None


def claim(environment):
    with worker_db() as db:
        lock(db)
        cfg = settings(db)
        if not environment["profile"] or not environment["gpu"] or not environment["checks"]["workspace"]:
            return None, 0
        if cfg["paused"] or (cfg["maintenance"] and not cfg["drain"]):
            return None, 0
        if db.execute("SELECT 1 FROM jobs WHERE state=ANY(%s)", (list(ACTIVE_GPU),)).fetchone():
            return None, 0
        now = time.time()
        result_limit = cfg["result_storage_limit"]
        backlog = 0
        if result_limit:
            backlog = db.execute("SELECT coalesce(sum(result_size),0) AS n FROM jobs WHERE state='RESULT_READY'").fetchone()["n"]
        for row in eligible(candidates(db, "QUEUED", "gpu", now)):
            if result_limit and backlog and backlog + row["size"] > result_limit:
                continue
            quotas = row["quotas"]
            used = usage(db, row["user_id"])
            quota_keys = ("daily_gpu", "total_gpu") if row["counted"] else ("daily_jobs", "total_jobs", "daily_gpu", "total_gpu")
            if not all(available(quotas, used, k) for k in quota_keys):
                continue
            try:
                capabilities.validated(row["profile"], row["params"], quotas)
            except ValueError:
                db.execute("""UPDATE jobs SET state='FAILED',error='PARAMETERS',updated=%s,finished=%s
                           WHERE id=%s AND state='QUEUED'""", (now, now, row["id"]))
                continue
            attempt = uuid.uuid4().hex
            if not db.execute("""UPDATE jobs SET state='RUNNING',execution_id=%s, lease=%s,updated=%s,counted=true,retained_until=NULL,progress=NULL
                              WHERE id=%s AND state='QUEUED' AND NOT cancel""",
                              (attempt, now + 30, now, row["id"])).rowcount:
                continue
            perf_key = execution_progress.performance_key(row, environment)
            db.execute("INSERT INTO attempts(id,job_id,started,heartbeat,performance_key) VALUES (%s,%s,%s,%s,%s)",
                       (attempt, row["id"], now, now, perf_key))
            history = db.execute("""SELECT a.elapsed,j.metadata->'duration' AS duration
                                    FROM attempts a JOIN jobs j ON j.id=a.job_id
                                    WHERE a.performance_key=%s AND a.outcome='RESULT_READY'
                                      AND a.elapsed>0 AND jsonb_typeof(j.metadata->'duration')='number'
                                    ORDER BY a.started DESC LIMIT 15""", (perf_key,)).fetchall()
            served(db, "gpu", row["user_id"])
            if not row["counted"]:
                increment(db, row["user_id"], started=1)
            seconds = min([cfg["execution_timeout"]] + [quotas[k] - used[k] for k in ("daily_gpu", "total_gpu")
                                                         if quotas[k] is not None])
            return {**{key: row[key] for key in ("id", "size", "sha", "params", "profile", "reserved", "name", "quotas", "metadata")},
                    "execution_id": attempt, "execution_started": now, "history": history}, seconds
    return None, 0


def attempt_update(jid, attempt, details):
    with worker_db() as db:
        db.execute("UPDATE attempts SET details=details || %s WHERE id=%s AND job_id=%s",
                   (jsonb(details), attempt, jid))


def complete(jid, attempt, state, error, elapsed, result, details=None):
    if state not in ("FAILED", "RESULT_READY"):
        raise ValueError("invalid execution outcome")
    with worker_db() as db:
        now = time.time()
        current = db.execute("SELECT * FROM jobs WHERE id=%s AND execution_id=%s FOR UPDATE",
                             (jid, attempt)).fetchone()
        if not current or current["state"] not in ACTIVE_GPU:
            return
        if current["cancel"]:
            state, error, result = "CANCELED", "CANCELED", {}
        elif state == "RESULT_READY":
            result = {"result_size": int(result["result_size"]), "result_sha": result["result_sha"],
                      "result_meta": jsonb(result["result_meta"])}
        else:
            result = {}
        retention = settings(db)["failed_input_ttl"]
        retained = now + retention if retention and state == "FAILED" and error not in (
            "INPUT_OR_PROFILE_INVALID", "WORKSPACE_MISSING", "INPUT_HASH") else None
        if retained:
            # Only the validated input remains after execution cleanup.
            result["reserved"] = current["size"]
        mark(db, current, state, now, error=error, finished=now, lease=None, retained_until=retained, **result)
        db.execute("""UPDATE attempts SET finished=%s,outcome=%s,elapsed=%s,details=details || %s WHERE id=%s""",
                   (now, state, elapsed, jsonb(details or {}), attempt))
        increment(db, current["user_id"], gpu=max(0, elapsed), succeeded=int(state == "RESULT_READY"),
                  failed=int(state == "FAILED"))


def verified_result(directory, params, src):
    extension = params["output-container"]
    if extension not in ("mkv", "mp4", "mov"):
        raise ValueError("invalid output container")
    with media.regular_at(None, directory / ("result." + extension)) as fd:
        metadata = media.probe(media.fd_path(fd))
        warnings = media.validate_output(src, metadata, "." + extension, params.get("upscale", "none") != "none")
        sha = media.digest(fd)
        os.fsync(fd)
        size = os.fstat(fd).st_size
    fsync_dir(directory)
    return {"result_size": size, "result_sha": sha, "result_meta": dict(metadata, warnings=warnings)}


def pending_execution():
    with worker_db() as db:
        return db.execute("""SELECT j.id,j.execution_id,j.cancel,j.state,j.sha,j.params,
                                    a.started AS run_from,a.heartbeat AS run_to
                             FROM jobs j LEFT JOIN attempts a ON a.id=j.execution_id
                             WHERE j.state=ANY(%s)""", (list(ACTIVE_GPU),)).fetchone()


def journal(directory, attempt, payload):
    target = directory / (".outcome-" + attempt)
    fd, name = tempfile.mkstemp(dir=directory, prefix=".outcome-tmp-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(worker_ipc.encode(payload))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, target)
        fsync_dir(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def erase_execution(directory, keep_output=False):
    for path in directory.iterdir():
        if path.name == "input.video" or (keep_output and path.name in {"result.mkv", "result.mp4", "result.mov"}):
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)


def recover():
    # Both worker modes own the same inherited workspace lock before reconciliation.
    row = operation("pending_execution")
    if not row:
        return
    attempt = row["execution_id"]
    elapsed = max(0, (row["run_to"] or 0) - (row["run_from"] or 0))
    state, error, result, details = "FAILED", "WORKER_INTERRUPTED", {}, {}
    try:
        directory = workspace(row["id"])
        if not ID.fullmatch(attempt or ""):
            raise ValueError("invalid execution ID")
        try:
            with media.regular_at(None, directory / (".outcome-" + attempt)) as fd:
                with os.fdopen(os.dup(fd), "rb") as stream:
                    saved = worker_ipc.read_message(stream)
            state, error, elapsed, result, details = saved["outcome"]
        except FileNotFoundError:
            if row["state"] == "VERIFYING_OUTPUT" and not row["cancel"]:
                with media.regular_at(None, directory / "input.video") as fd:
                    if media.digest(fd) != row["sha"]:
                        raise media.Invalid("invalid input checksum")
                    src = media.probe(media.fd_path(fd))
                result = verified_result(directory, row["params"], src)
                state, error = "RESULT_READY", None
            erase_execution(directory, state == "RESULT_READY")
    except (OSError, ValueError, KeyError):
        error = "WORKSPACE_MISSING"
    operation("complete", row["id"], attempt, state, error, elapsed, result, details)


def workspace_bytes(directory):
    seen = set()
    total = 0
    for parent, _, files in os.walk(directory, followlinks=False):
        for name in files:
            try:
                info = (Path(parent) / name).lstat()
            except FileNotFoundError:
                continue
            key = (info.st_dev, info.st_ino)
            if key not in seen:
                seen.add(key)
                total += info.st_blocks * 512
    return total


def parent_death(expected):
    # Linux sends SIGKILL if the supervising process disappears before it can signal the process group.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != expected:
        os._exit(126)


def stop_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def advertise(environment):
    with worker_db() as db:
        heartbeat(db, environment)


def check_requested():
    with worker_db() as db:
        return settings(db).get("check_at", 0)


def publish(jid, attempt, environment, value, verifying=False):
    now = time.time()
    with worker_db() as db:
        heartbeat(db, environment)
        info = db.execute("""UPDATE jobs SET progress=%s,updated=%s,lease=%s,
                          state=CASE WHEN %s THEN 'VERIFYING_OUTPUT' ELSE state END
                          WHERE id=%s AND execution_id=%s AND state=ANY(%s)
                          RETURNING cancel""",
                          (jsonb(value), now, now + 30, verifying, jid, attempt, list(ACTIVE_GPU))).fetchone()
        db.execute("UPDATE attempts SET heartbeat=%s WHERE id=%s AND job_id=%s", (now, attempt, jid))
        minimum_free = settings(db)["minimum_free"]
    return (not info or info["cancel"]), minimum_free


OPERATIONS = {"check_requested": check_requested, "heartbeat": advertise, "claim": claim,
              "pending_execution": pending_execution, "publish": publish, "attempt_update": attempt_update,
              "complete": complete}


def track(proc, row, seconds, environment, log):
    progress = execution_progress.Progress(row.get("history", []), row.get("metadata", {}).get("duration"))
    pending = {"stdout": b"", "stderr": b""}
    started = last = last_contact = time.monotonic()
    code = None
    with selectors.DefaultSelector() as sel:
        sel.register(proc.stdout, selectors.EVENT_READ, "stdout")
        sel.register(proc.stderr, selectors.EVENT_READ, "stderr")
        while sel.get_map() or proc.poll() is None:
            for key, _ in sel.select(0.3):
                buf = os.read(key.fd, 8192)
                channel = key.data
                if not buf:
                    sel.unregister(key.fileobj)
                    log.write(channel, pending[channel].decode(errors="replace"))
                    continue
                lines = re.split(b"([\r\n])", pending[channel] + buf)
                pending[channel] = lines.pop()[-8192:]
                for entry, separator in zip(lines[::2], lines[1::2]):
                    if entry:
                        line = entry.decode(errors="replace")
                        progress.observe(execution_log.redact(line))
                        log.write(channel, line, separator == b"\r")
            now = time.monotonic()
            if proc.poll() is None and not code:
                if STOP.is_set() or now - started >= seconds:
                    code = "WORKER_STOPPED" if STOP.is_set() else "GPU_TIME_LIMIT"
                elif now - last >= 2:
                    value = progress.snapshot(now - started)
                    log.flush_progress()
                    last = now
                    health_touch()
                    try:
                        environment["gpu"] = gpu_status() or environment["gpu"]
                        cancel, minimum = operation("publish", row["id"], row["execution_id"], environment, value)
                        last_contact = time.monotonic()
                        if cancel:
                            code = "CANCELED"
                        elif shutil.disk_usage(WORK).free < minimum or workspace_bytes(workspace(row["id"])) > row["reserved"] + 16 * 2**20:
                            code = "DISK_LOW"
                    except Exception:
                        if now - last_contact > 120:
                            code = "WORKER_DISCONNECTED"
                if code:
                    stop_group(proc)
            elif proc.poll() is not None and sel.get_map():
                # Close inherited writer descriptors in descendants, then drain both pipes.
                stop_group(proc)
    return code, progress.snapshot(time.monotonic() - started)


def execute(row, seconds, environment, lockfd):
    proc = log = directory = None
    code = None
    result = {}
    details = {"mode": MODE, "account": runtime_account(), "jasna": environment.get("jasna"),
               "gpu": (environment.get("gpu") or {}).get("name")}
    started = time.monotonic()
    gpu_elapsed = None
    value = {}
    attempt = row["execution_id"]
    try:
        if not ID.fullmatch(attempt) or time.time() - row["execution_started"] > 30 or not environment["gpu"]:
            raise ValueError("invalid execution authorization")
        directory = workspace(row["id"])
        erase_execution(directory)
        stored_source = directory / "input.video"
        with media.regular_at(None, stored_source) as fd:
            if os.fstat(fd).st_size != row["size"] or media.digest(fd) != row["sha"]:
                raise media.Invalid("invalid input checksum")
            src = media.probe(media.fd_path(fd))
        capabilities.validated(row["profile"], row["params"], row["quotas"])
        extension = row["params"]["output-container"]
        if extension not in ("mkv", "mp4", "mov"):
            raise ValueError("invalid output container")
        input_extension = Path(row["name"]).suffix.lower()
        if input_extension not in media.VIDEO:
            raise ValueError("invalid input container")
        source = directory / ("source" + input_extension)
        os.link(stored_source, source, follow_symlinks=False)
        output = directory / ("result." + extension)
        scratch = directory / "scratch"
        scratch.mkdir(mode=0o770 if SOCKET else 0o700)
        args = capabilities.command(BINARY, scratch, source, output, row["profile"], row["params"], environment["profile"])
        details["argv"] = [execution_log.redact(str(v), expose_paths=True) for v in args]
        operation("attempt_update", row["id"], attempt, details)
        log = execution_log.Log(attempt)
        parent = os.getpid()
        started = time.monotonic()
        proc = subprocess.Popen(args, cwd=BINARY.parent, env=jasna_env(scratch), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                                pass_fds=(lockfd,), preexec_fn=lambda: parent_death(parent))
        code, value = track(proc, row, seconds, environment, log)
        gpu_elapsed = time.monotonic() - started
        if proc.returncode:
            code = code or ("JASNA_SIGNAL" if proc.returncode < 0 else "JASNA_EXIT")
        if not code:
            if SOCKET:
                with media.regular_at(None, output) as fd:
                    os.fchmod(fd, 0o660)
            try:
                operation("publish", row["id"], attempt, environment, value, True)
            except Exception:
                pass
            result = verified_result(directory, row["params"], src)
    except (media.Invalid, ValueError, KeyError):
        code = "OUTPUT_INVALID" if proc else "INPUT_OR_PROFILE_INVALID"
    except Exception as exc:
        LOG.warning("job %s interrupted (%s)", row["id"], type(exc).__name__)
        code = "EXECUTION_INTERRUPTED"
    finally:
        if proc:
            stop_group(proc)
            proc.stdout.close()
            proc.stderr.close()
            details["returncode"] = proc.returncode
            details["signal"] = -proc.returncode if proc.returncode is not None and proc.returncode < 0 else None
        if log:
            log.close()
    elapsed = (gpu_elapsed if gpu_elapsed is not None else time.monotonic() - started) if proc else 0
    result_state = "FAILED" if code else "RESULT_READY"
    payload = [result_state, code, elapsed, result, details]
    if directory:
        try:
            erase_execution(directory, not code)
            journal(directory, attempt, {"outcome": payload})
        except OSError:
            LOG.warning("Failed to persist completion for %s", row["id"])
    operation("complete", row["id"], attempt, *payload)


def run():
    if SOCKET and os.geteuid() == 0:
        raise RuntimeError("Native Worker requires a non-root account")
    os.umask(0o007 if SOCKET else 0o077)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: STOP.set())
    WORK.mkdir(parents=True, exist_ok=True)
    logs = WORK / ".execution-logs"
    if not SOCKET:
        logs.mkdir(mode=0o700, exist_ok=True)
    lockfd = os.open(WORK / ".gpu.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o660)
    with os.fdopen(lockfd, "a") as stream:
        while not STOP.is_set():
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                STOP.wait(2)
        if STOP.is_set():
            return
        environment = None
        requested = 0
        recovered = False
        while not STOP.is_set():
            try:
                if not recovered:
                    recover()
                    recovered = True
                check_at = operation("check_requested")
                if not environment or check_at > requested:
                    environment, requested = inspect(), check_at
                else:
                    environment["gpu"] = gpu_status()
                operation("heartbeat", environment)
                health_touch()
                row, seconds = operation("claim", environment)
                if row:
                    execute(row, seconds, environment, stream.fileno())
            except Exception as exc:
                recovered = False
                LOG.warning("worker cycle failed (%s)", type(exc).__name__)
            STOP.wait(2)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--check-ipc", action="store_true")
    args = parser.parse_args()
    if args.check_ipc:
        if not SOCKET:
            parser.error("JRM_WORKER_SOCKET is required")
        operation("check_requested")
        print(f"Worker IPC protocol {worker_ipc.PROTOCOL} verified")
    elif args.check:
        print(json.dumps(inspect(), ensure_ascii=False, indent=2))
    else:
        run()
