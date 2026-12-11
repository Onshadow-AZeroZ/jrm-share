import argparse
import ctypes
import fcntl
import json
import logging
import os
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

from . import capabilities, media
from .common import fsync_dir
from .db import WORK, postgres
from .queue import (ACTIVE_GPU, available, candidates, eligible, increment, jsonb, lock,
                    served, settings, usage, workspace)

LOG = logging.getLogger("jrmshare.worker")
BINARY = Path(os.environ.get("JRM_JASNA_BIN", "/opt/jasna/jasna"))
STOP = threading.Event()


def jasna_env(tmp=None):
    allowed = ("PATH", "HOME", "LANG", "LD_LIBRARY_PATH", "CUDA_VISIBLE_DEVICES",
               "NVIDIA_VISIBLE_DEVICES", "NVIDIA_DRIVER_CAPABILITIES", "SSL_CERT_FILE", "SSL_CERT_DIR")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env["XDG_CONFIG_HOME"] = os.environ.get("XDG_CONFIG_HOME", "/run/jasna-config")
    env["PYTHONUNBUFFERED"] = "1"
    if tmp:
        env["TMPDIR"] = str(tmp)
    return env


def diagnostic(args, timeout=15, jasna=False):
    try:
        run = subprocess.run(args, cwd=BINARY.parent if jasna else None, env=jasna_env(),
                             capture_output=True, timeout=timeout, check=False)
        return run.returncode == 0, run.stdout.decode(errors="replace") + run.stderr.decode(errors="replace")
    except (OSError, subprocess.SubprocessError):
        return False, ""


def gpu_status():
    names = ("name", "driver_version", "memory.total", "memory.used", "utilization.gpu",
             "temperature.gpu", "power.draw")
    ok, value = diagnostic(["nvidia-smi", "--query-gpu=" + ",".join(names),
                            "--format=csv,noheader,nounits"], 4)
    rows = [line.split(", ") for line in value.strip().splitlines() if line.strip()]
    if not ok or len(rows) != 1 or len(rows[0]) != len(names):
        return None
    return dict(zip(names, rows[0]))


def inspect():
    version_ok, version_raw = diagnostic([str(BINARY), "--version"], 60, True)
    help_ok, help_raw = diagnostic([str(BINARY), "--help"], 60, True)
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
    activation, _ = diagnostic([str(BINARY), "--activation-status"], 45, True) if profile else (None, "")
    ffmpeg, encoders = diagnostic(["ffmpeg", "-hide_banner", "-encoders"])
    ffprobe, _ = diagnostic(["ffprobe", "-version"])
    nvenc = None
    if gpu and ffmpeg:
        nvenc, _ = diagnostic(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                               "color=size=128x128:rate=1", "-frames:v", "1", "-c:v", "h264_nvenc",
                               "-f", "null", "-"], 10)
    weights = BINARY.parent / "model_weights"
    basic = (weights / "lada_mosaic_restoration_model_generic_v1.2.pth").is_file() or any(
        p.is_file() for p in weights.glob("**/*basicvsr*"))
    ltx_files = [p.name for p in (weights / "ltx-restore").glob("*.safetensors.enc") if p.is_file()]
    found = ["basicvsrpp"] if basic else []
    for model, suffix in zip(capabilities.LTX, ("-distill1", "-distill2", "-distill4", "-distill8", "")):
        if any(name.startswith(f"ltx-restore-alpha1{suffix}-" + precision) for name in ltx_files
               for precision in ("int8.", "nvfp4.")):
            found.append(model)

    cuda, cuda_raw = diagnostic(["nvidia-smi"])
    cuda_version = re.search(r"CUDA Version:\s*(\d+\.\d+)", cuda_raw) if cuda else None
    try:
        with tempfile.TemporaryFile(dir=WORK) as stream:
            stream.write(b"jrm")
            stream.flush()
            os.fsync(stream.fileno())
        write = True
    except OSError:
        write = False
    return {"checked": time.time(), "gpu": gpu, "profile": profile, "jasna": match[1] if match and version_ok else None,
            "checks": {"binary": BINARY.is_file() and os.access(BINARY, os.X_OK), "starts": version_ok and help_ok,
                       "activation": activation, "ffmpeg": ffmpeg, "ffprobe": ffprobe, "gpu": gpu is not None,
                       "cuda_driver_version": cuda_version[1] if cuda_version else None,
                       "nvenc_listed": "h264_nvenc" in encoders and "hevc_nvenc" in encoders,
                       "nvenc_sample": nvenc, "workspace": write,
                       "model": "发现权重：" + "、".join(found) if found else "权重位置未确认，需实跑验证"}}


def mark(db, row, state, now, **values):
    fields = dict(values, state=state, updated=now)
    assignments = ",".join(f"{key}=%s" for key in fields)
    return db.execute(f"UPDATE jobs SET {assignments} WHERE id=%s", (*fields.values(), row["id"]))


def heartbeat(db, environment):
    now = time.time()
    db.execute("""INSERT INTO worker VALUES (1,%s,%s) ON CONFLICT(id) DO UPDATE
               SET heartbeat=EXCLUDED.heartbeat,data=EXCLUDED.data""", (now, jsonb(environment)))


def verify_inputs():
    with postgres(worker=True) as db:
        row = db.execute("""SELECT * FROM jobs WHERE state='VERIFYING_INPUT'
                         ORDER BY updated LIMIT 1""").fetchone()
    if not row:
        return
    error = None
    try:
        path = workspace(row["id"]) / "input.video"
        with media.regular_at(None, path) as fd:
            if os.fstat(fd).st_size != row["size"] or media.digest(fd) != row["sha"]:
                error = "INPUT_HASH"
    except (OSError, ValueError):
        error = "WORKSPACE_MISSING"
    with postgres(worker=True) as db:
        now = time.time()
        db.execute("""UPDATE jobs SET state=%s,error=%s,updated=%s,finished=%s,lease=NULL
                   WHERE id=%s AND state='VERIFYING_INPUT'""",
                   ("FAILED" if error else "QUEUED", error, now, now if error else None, row["id"]))


def claim(environment):
    with postgres(worker=True) as db:
        lock(db)
        cfg = settings(db)
        if not environment["profile"] or not environment["gpu"] or not environment["checks"]["workspace"]:
            return None, 0
        if cfg["paused"] or (cfg["maintenance"] and not cfg["drain"]):
            return None, 0
        now = time.time()
        for row in eligible(candidates(db, "QUEUED", "gpu", now)):
            quotas = row["quotas"]
            used = usage(db, row["user_id"])
            if not all(available(quotas, used, k) for k in ("daily_jobs", "total_jobs", "daily_gpu", "total_gpu")):
                continue
            try:
                capabilities.validated(row["profile"], row["params"], quotas)
            except ValueError:
                db.execute("""UPDATE jobs SET state='FAILED',error='PARAMETERS',updated=%s,finished=%s
                           WHERE id=%s AND state='QUEUED'""", (now, now, row["id"]))
                continue
            attempt = uuid.uuid4().hex
            if not db.execute("""UPDATE jobs SET state='RUNNING',execution_id=%s, lease=%s,updated=%s
                              WHERE id=%s AND state='QUEUED' AND NOT cancel""",
                              (attempt, now + 30, now, row["id"])).rowcount:
                continue
            db.execute("INSERT INTO attempts(id,job_id,started,heartbeat) VALUES (%s,%s,%s,%s)",
                       (attempt, row["id"], now, now))
            served(db, "gpu", row["user_id"])
            increment(db, row["user_id"], started=1)
            seconds = min([cfg["execution_timeout"]] + [quotas[k] - used[k] for k in ("daily_gpu", "total_gpu")
                                                         if quotas[k] is not None])
            return dict(row, execution_id=attempt, execution_started=now), seconds
    return None, 0


def complete(db, row, state, error=None, elapsed=0, **result):
    now = time.time()
    current = db.execute("SELECT * FROM jobs WHERE id=%s AND execution_id=%s FOR UPDATE",
                         (row["id"], row["execution_id"])).fetchone()
    if not current or current["state"] not in ACTIVE_GPU:
        return
    if current["cancel"]:
        state, error, result = "CANCELED", "CANCELED", {}
    mark(db, row, state, now, error=error, finished=now, lease=None, **result)
    db.execute("UPDATE attempts SET finished=%s,outcome=%s WHERE id=%s", (now, state, row["execution_id"]))
    increment(db, row["user_id"], gpu=max(0, elapsed), succeeded=int(state == "RESULT_READY"),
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
    return {"result_size": size, "result_sha": sha, "result_meta": jsonb(dict(metadata, warnings=warnings))}


def recover():
    # The worker holds the shared workspace lock and only its process tree can execute Jasna.
    with postgres(worker=True) as db:
        rows = db.execute("""SELECT j.*,a.started AS run_from,a.heartbeat AS run_to
                          FROM jobs j LEFT JOIN attempts a ON a.id=j.execution_id
                          WHERE j.state=ANY(%s)""", (list(ACTIVE_GPU),)).fetchall()
    for row in rows:
        elapsed = (row["run_to"] or 0) - (row["run_from"] or 0)
        state, error, result = "FAILED", "WORKER_INTERRUPTED", {}
        if row["state"] == "VERIFYING_OUTPUT" and not row["cancel"]:
            try:
                directory = workspace(row["id"])
                with media.regular_at(None, directory / "input.video") as fd:
                    if media.digest(fd) != row["sha"]:
                        raise media.Invalid("invalid input checksum")
                    src = media.probe(media.fd_path(fd))
                result = verified_result(directory, row["params"], src)
                state, error = "RESULT_READY", None
            except (OSError, ValueError, KeyError):
                error = "OUTPUT_INVALID"
        with postgres(worker=True) as db:
            complete(db, row, state, error, elapsed=elapsed, **result)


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


def publish(row, environment, value):
    now = time.time()
    Path("/tmp/jrm-worker-health").write_text(str(now))
    with postgres(worker=True) as db:
        heartbeat(db, environment)
        info = db.execute("""UPDATE jobs SET progress=%s,updated=%s,lease=%s
                          WHERE id=%s AND execution_id=%s AND state=ANY(%s) RETURNING cancel""",
                          (jsonb(value), now, now + 30, row["id"], row["execution_id"], list(ACTIVE_GPU))).fetchone()
        db.execute("UPDATE attempts SET heartbeat=%s WHERE id=%s", (now, row["execution_id"]))
        minimum_free = settings(db)["minimum_free"]
    return (not info or info["cancel"]), minimum_free


def execute(row, seconds, environment, lockfd):
    proc = None
    code = None
    result = {}
    elapsed = 0
    started = time.monotonic()
    try:
        directory = workspace(row["id"])
        stored_source = directory / "input.video"
        with media.regular_at(None, stored_source) as fd:
            if media.digest(fd) != row["sha"]:
                raise media.Invalid("invalid input checksum")
            src = media.probe(media.fd_path(fd))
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
        scratch.mkdir(mode=0o700)
        args = capabilities.command(BINARY, scratch, source, output, row["profile"], row["params"], environment["profile"])
        parent = os.getpid()
        started = time.monotonic()
        proc = subprocess.Popen(args, cwd=BINARY.parent, env=jasna_env(scratch), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
                                pass_fds=(lockfd,), preexec_fn=lambda: parent_death(parent))
        value, line, last = None, b"", 0
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            while proc.poll() is None:
                for key, _ in sel.select(0.5):
                    buf = os.read(key.fd, 8192)
                    if not buf:
                        sel.unregister(key.fileobj)
                        continue
                    lines = (line + buf).replace(b"\r", b"\n").split(b"\n")
                    line = lines.pop()[-8192:]
                    for entry in lines:
                        value = capabilities.progress(entry.decode(errors="replace")) or value
                now = time.monotonic()
                if STOP.is_set() or now - started >= seconds:
                    code = "WORKER_STOPPED" if STOP.is_set() else "GPU_TIME_LIMIT"
                    break
                if now - last > 3:
                    environment["gpu"] = gpu_status() or environment["gpu"]
                    cancel, minimum_free = publish(row, environment, value)
                    last = now
                    if cancel or shutil.disk_usage(WORK).free < minimum_free or workspace_bytes(directory) > row["reserved"] + 16 * 2**20:
                        code = "CANCELED" if cancel else "DISK_LOW"
                        break
        elapsed = time.monotonic() - started
        if code or proc.returncode:
            code = code or "JASNA_EXIT"
        else:
            stop_group(proc)
            with postgres(worker=True) as db:
                mark(db, row, "VERIFYING_OUTPUT", time.time())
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
            elapsed = elapsed or (time.monotonic() - started)
    with postgres(worker=True) as db:
        complete(db, row, "FAILED" if code else "RESULT_READY", code, elapsed, **result)


def run():
    os.umask(0o077)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: STOP.set())
    WORK.mkdir(parents=True, exist_ok=True)
    with (WORK / ".gpu.lock").open("a") as stream:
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
                with postgres(worker=True) as db:
                    check_at = settings(db).get("check_at", 0)
                if not environment or check_at > requested:
                    environment, requested = inspect(), check_at
                else:
                    environment["gpu"] = gpu_status()
                with postgres(worker=True) as db:
                    heartbeat(db, environment)
                Path("/tmp/jrm-worker-health").write_text(str(time.time()))
                verify_inputs()
                row, seconds = claim(environment)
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
    args = parser.parse_args()
    if args.check:
        print(json.dumps(inspect(), ensure_ascii=False, indent=2))
    else:
        run()
