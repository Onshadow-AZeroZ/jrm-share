"""Connection reuse and bounded range scheduling for the local client."""
import concurrent.futures as futures
import hashlib
import os
import ssl
import threading
import time
from contextlib import contextmanager

import httpx

from .common import API
from .wire import BUFFER, CONNECTIONS

class Pools:
    def __init__(self):
        self.entries = {}
        self.lock = threading.Lock()

    @contextmanager
    def borrow(self, connection, proxy, data=False, inherit=False):
        values = (connection["url"], connection["token"], connection["ca"], connection["timeout"],
                  proxy, data, inherit)
        key = hashlib.sha256(repr(values).encode()).digest()
        with self.lock:
            now = time.monotonic()
            for k, entry in list(self.entries.items()):
                if not entry[1] and (now - entry[2] > 300 or len(self.entries) >= 32 and k != key):
                    self.entries.pop(k)[0].close()
            entry = self.entries.get(key)
            if entry is None:
                verify = ssl.create_default_context()
                if connection["ca"]:
                    verify.load_verify_locations(cadata=connection["ca"])
                client = httpx.Client(base_url=values[0].rstrip("/") + API + "/",
                                      headers={"Authorization": "Bearer " + values[1], "Accept-Encoding": "identity"},
                                      proxy=proxy or None, trust_env=inherit, verify=verify,
                                      timeout=httpx.Timeout(max(65, values[3]) if data else values[3],
                                                            connect=min(25, values[3])),
                                      limits=httpx.Limits(max_connections=CONNECTIONS if data else 8,
                                                          max_keepalive_connections=CONNECTIONS if data else 4,
                                                          keepalive_expiry=120),
                                      http2=not data, follow_redirects=False)
                entry = self.entries[key] = [client, 0, now]
            entry[1] += 1
        try:
            yield entry[0]
        finally:
            with self.lock:
                entry[1] -= 1
                entry[2] = time.monotonic()

    def close(self):
        with self.lock:
            for key, entry in list(self.entries.items()):
                if not entry[1]:
                    self.entries.pop(key)[0].close()


class Adaptive:
    def __init__(self, mode, limit):
        self.mode = mode
        self.limit = limit
        self.target = 1 if mode == "single" else limit if mode == "parallel" else min(2, limit)
        self.baseline = 0.0
        self.previous = 0
        self.ceiling = limit

    def sample(self, rate, errors):
        if self.mode != "auto":
            return
        if errors:
            self.ceiling = max(1, self.target - 1)
            self.target = self.ceiling
        elif self.previous and rate <= self.baseline * 1.08:
            self.ceiling = self.previous
            self.target = self.previous
        elif self.target < self.ceiling:
            self.baseline, self.previous = rate, self.target
            self.target += 1


class Split:
    def __init__(self, committed, remaining):
        self.committed, self.remaining = committed, remaining


def schedule(items, worker, mode, limit, retryable, target_changed=lambda count: None):
    """Use a rolling queue so fast connections naturally serve more ranges."""
    from collections import deque
    queue = deque((item, 0) for item in items)
    active = {}
    adaptive = Adaptive(mode, limit)
    sample_time = time.monotonic()
    sample_bytes = errors = 0
    with futures.ThreadPoolExecutor(max_workers=limit) as pool:
        while queue or active:
            target_changed(adaptive.target)
            while queue and len(active) < adaptive.target:
                item, retries = queue.popleft()
                active[pool.submit(worker, item)] = (item, retries)
            done, _ = futures.wait(active, return_when=futures.FIRST_COMPLETED)
            for pending in done:
                item, retries = active.pop(pending)
                try:
                    outcome = pending.result()
                    if isinstance(outcome, Split):
                        sample_bytes += outcome.committed
                        queue.extend((region, retries) for region in outcome.remaining)
                    else:
                        sample_bytes += outcome
                except Exception as exc:
                    if retries >= 2 or not retryable(exc):
                        for task in active:
                            task.cancel()
                        raise
                    errors += 1
                    queue.append((item, retries + 1))
            elapsed = time.monotonic() - sample_time
            if elapsed >= 4 and (queue or errors):
                adaptive.sample(sample_bytes / elapsed, errors)
                sample_bytes = errors = 0
                sample_time = time.monotonic()
            if errors and queue and not active:
                time.sleep(1)


def read_blocks(fd, start, size, check):
    position = start
    while position < start + size:
        check()
        block = os.pread(fd, min(BUFFER, start + size - position), position)
        if not block:
            raise EOFError("source truncated")
        position += len(block)
        yield block
