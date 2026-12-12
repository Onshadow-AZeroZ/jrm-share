"""Bounded, redacted execution logs independent of the media workspace lifecycle."""
import json
import os
import re
import time

from .common import ID
from .db import WORK
from .media import regular_at

LIMIT = 2 * 1024 * 1024
RETENTION = 7 * 86400
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
CREDENTIAL = re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?|\bbearer\s+|(?:activation[ _-]*code|license[ _-]*(?:key|code)|api[ _-]*key|token|secret|password|passwd)\s*[:=]\s*)[^\s,;]+")
URL_AUTH = re.compile(r"(://)[^\s/@]+@")
PATH = re.compile(r"(?<![\w:])(?:/[\w.\-+]+){2,}(?:/)?")
OPAQUE = re.compile(r"(?<!\w)[A-Za-z0-9_-]{32,}(?!\w)")
PEM = re.compile(r"-----BEGIN [^-]+-----.*?(?:-----END [^-]+-----|$)", re.S)


def redact(text, expose_paths=False):
    text = ANSI.sub("", text)
    text = PEM.sub("[redacted PEM]", text)
    text = URL_AUTH.sub(r"\1[redacted]@", text)
    text = CREDENTIAL.sub(r"\1[redacted]", text)
    text = OPAQUE.sub("[redacted]", text)
    if not expose_paths:
        text = PATH.sub("[path]", text)
    return "".join(c for c in text if (ord(c) >= 32 and ord(c) not in range(127, 160)) or c in "\n\t")


def path_for(attempt):
    if not ID.fullmatch(attempt or ""):
        raise ValueError("invalid attempt")
    return WORK / ".execution-logs" / (attempt + ".jsonl")


class Log:
    def __init__(self, attempt):
        path = path_for(attempt)
        self.fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o660)
        self.bytes = 0
        self.refresh = {}
        self.private = set()

    def write(self, channel, text, replace=False):
        if "-----BEGIN " in text:
            self.private.add(channel)
        if channel in self.private:
            if "-----END " in text:
                self.private.discard(channel)
            return
        if replace:
            self.refresh[channel] = text
            return
        if channel in self.refresh:
            self.emit(channel, self.refresh.pop(channel), True)
        self.emit(channel, text, False)

    def flush_progress(self):
        for channel, text in self.refresh.items():
            self.emit(channel, text, True)
        self.refresh.clear()

    def emit(self, stream, text, replace):
        safe = redact(text[:4096])
        if not safe.strip() or self.bytes >= LIMIT - 32768:
            return
        value = json.dumps({"time": time.time(), "stream": stream, "text": safe, "replace": replace},
                           ensure_ascii=True).encode() + b"\n"
        os.write(self.fd, value)
        self.bytes += len(value)

    def close(self):
        try:
            self.flush_progress()
            if self.bytes >= LIMIT - 32768:
                os.write(self.fd, b'{"stream":"system","text":"[log size limit reached]","replace":false}\n')
            os.fdatasync(self.fd)
        finally:
            os.close(self.fd)


def read(attempt, cursor):
    try:
        with regular_at(None, path_for(attempt)) as fd, os.fdopen(os.dup(fd), "rb") as stream:
            size = os.fstat(fd).st_size
            if cursor > size:
                cursor = 0
            if cursor:
                stream.seek(cursor - 1)
                if stream.read(1) != b"\n":
                    cursor = 0
            stream.seek(cursor)
            entries = []
            while len(entries) < 100 and stream.tell() < cursor + 65536:
                row = stream.readline(32768)
                if not row.endswith(b"\n"):
                    break
                entries.append(json.loads(row))
            return {"execution_id": attempt, "cursor": stream.tell() if entries else cursor,
                    "entries": entries, "available": True}
    except FileNotFoundError:
        return {"execution_id": attempt, "cursor": 0, "entries": [], "available": False}


def prune():
    cutoff = time.time() - RETENTION
    try:
        files = [(path.stat(follow_symlinks=False), path) for path in (WORK / ".execution-logs").glob("*.jsonl")]
        total = sum(info.st_size for info, _ in files)
        for info, path in sorted(files, key=lambda entry: entry[0].st_mtime):
            if info.st_mtime < cutoff or (total > 256 * 1024 * 1024 and info.st_mtime < time.time() - 300):
                path.unlink(missing_ok=True)
                total -= info.st_size
    except OSError:
        pass
