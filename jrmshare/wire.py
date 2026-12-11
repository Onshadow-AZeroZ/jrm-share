import re
import threading
import time
from contextlib import contextmanager

MIB = 2**20
BUFFER = 512 * 1024
SEGMENT = 32 * MIB
MAX_SEGMENT = 128 * MIB
CONNECTIONS = 16
API = "/api/v1"

def body_limit(method, path):
    if method == "PUT" and (re.fullmatch(API + r"/jobs/[^/]+/upload/segments/[0-9]+", path)
                            or path == API + "/network/upload"):
        return MAX_SEGMENT
    return 4 * MIB if method == "PATCH" and path.endswith("/upload") else MIB

def write_at(fd, block, position):
    import os
    tail = memoryview(block)
    while tail:
        n = os.pwrite(fd, tail, position)
        if not n:
            raise OSError("short disk write")
        tail = tail[n:]
        position += n

class Slots:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = {}
        self.samples = {}

    @contextmanager
    def take(self, uid, direction, job, item, limit=CONNECTIONS):
        key = (uid, direction, job, item)
        with self.lock:
            admitted = (key not in self.active and len(self.active) < 64
                        and sum(k[:2] == key[:2] for k in self.active) < limit)
            if admitted:
                self.active[key] = None
        try:
            yield admitted
        finally:
            if admitted:
                with self.lock:
                    self.active.pop(key, None)

    def record(self, uid, direction, jid, amount, sync=0):
        with self.lock:
            now = int(time.monotonic())
            if len(self.samples) >= 4096:
                self.samples = {k: v for k, v in self.samples.items() if k[0] > now - 10}
            key = (now, uid, direction, jid)
            if len(self.samples) < 4096 or key in self.samples:
                data = self.samples.setdefault(key, [0, 0.0, 0])
                data[0] += amount
                data[1] += sync
                data[2] += bool(sync)

    def report(self):
        with self.lock:
            now = int(time.monotonic())
            totals = {}
            for (sec, uid, direction, job), data in self.samples.items():
                if sec + 10 <= now:
                    continue
                row = totals.setdefault((uid, direction, job), [0, 0.0, 0])
                for i, value in enumerate(data):
                    row[i] += value
            return {"active": [{"user": u, "direction": d, "job": j} for u, d, j, _ in self.active],
                    "recent": [{"user": u, "direction": d, "job": j, "bytes_per_second": b / 10,
                                "sync_seconds": t, "sync_count": n}
                               for (u, d, j), (b, t, n) in totals.items()]}
