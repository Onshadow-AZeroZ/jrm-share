"""User-initiated, authenticated measurements through the normal HTTPS entry."""
import os
import socket
import threading
import time

from . import transfer
from .common import document
from .db import local
from .transport import Pools, schedule
from .wire import BUFFER, MAX_SEGMENT

LOCK = threading.Lock()
RUNS = {}


def report(cid):
    with local() as db:
        import json
        history = [json.loads(r["report"]) for r in db.execute(
            "SELECT report FROM network_reports WHERE connection_id=%s ORDER BY rowid DESC LIMIT 32", (cid,))]
    with LOCK:
        live = RUNS.get(cid)
        return {"running": live is not None, "history": history,
                "error": ERRORS.get(cid)}


ERRORS = {}


def start(connection, size, count, route):
    cid = connection["id"]
    with LOCK:
        if len(RUNS) >= 2 or cid in RUNS:
            return False
        event = threading.Event()
        RUNS[cid] = (event, {})
        ERRORS.pop(cid, None)
    worker = threading.Thread(target=run, args=(connection, size, count, route, event), daemon=True)
    worker.start()
    return True


def cancel(cid):
    with LOCK:
        if cid in RUNS:
            RUNS[cid][0].set()


def stop_all():
    with LOCK:
        for event, _ in RUNS.values():
            event.set()


def run(connection, size, count, route, event):
    cid = connection["id"]
    pools = Pools()
    outcome = {"route": route, "connections": count, "size": size, "time": time.time()}
    try:
        ticket = None
        def proxy(direction):
            return connection[direction + "_proxy"] if route == "configured" else None

        import json
        config = json.loads(connection["transfer_settings"])
        def inherit(direction):
            return route == "configured" and not proxy(direction) and config.get(direction + "_inherit", False)

        def check():
            if event.is_set():
                raise transfer.Suspended()
        with pools.borrow(connection, proxy("upload"), inherit=inherit("upload")) as control:
            info = transfer.binding(None, control, connection)
            if not (info.get("transfer") or {}).get("diagnostics"):
                raise transfer.RemoteError("DIAGNOSTICS_DISABLED", "服务器未启用网络测速")
            plan = transfer.response(control.post("network", json={"size": size, "connections": count})).json()
            ticket = plan["ticket"]
            outcome["namespace_congestion"] = plan["namespace_congestion"]
            try:
                block = os.urandom(BUFFER)
                for direction in ("upload", "download"):
                    with pools.borrow(connection, proxy(direction), data=True, inherit=inherit(direction)) as client:
                        timings = {}
                        def trace(name, _):
                            key, _, stage = name.rpartition(".")
                            if stage == "started":
                                timings[key] = time.monotonic()
                            elif stage == "complete" and key in timings:
                                timings[key] = (time.monotonic() - timings[key]) * 1000

                        start_time = time.monotonic()
                        check()
                        ping = transfer.response(client.get("network", extensions={"trace": trace}))
                        socket_stream = ping.extensions.get("network_stream")
                        sock = socket_stream.get_extra_info("socket") if socket_stream else None
                        congestion = None
                        if sock is not None:
                            try:
                                congestion = sock.getsockopt(socket.IPPROTO_TCP, 13, 32).split(b"\0")[0].decode()
                            except (OSError, AttributeError, UnicodeError):
                                pass
                        result = {"latency_ms": (time.monotonic() - start_time) * 1000,
                                  "connect_ms": timings.get("connection.connect_tcp"),
                                  "tls_ms": timings.get("connection.start_tls"), "socket_congestion": congestion,
                                  "protocol": ping.http_version, "used_proxy": bool(proxy(direction)),
                                  "inherited_proxy": inherit(direction), "samples": [], "streams": []}
                        began = time.monotonic()
                        transferred, last = 0, 0
                        lock = threading.Lock()
                        def sample(n):
                            nonlocal transferred, last
                            with lock:
                                transferred += n
                                current = int(time.monotonic()-began)
                                if current > last and len(result["samples"]) < 300:
                                    result["samples"].append([current, transferred])
                                    last = current

                        def move(amount):
                            check()
                            started = time.monotonic()
                            headers = {"Network-Ticket": ticket}
                            if direction == "upload":
                                def data():
                                    for offset in range(0, amount, BUFFER):
                                        check()
                                        part = block[:min(BUFFER, amount-offset)]
                                        yield part
                                        sample(len(part))
                                reply = transfer.response(client.put("network/upload", content=data(),
                                    headers={**headers, "Content-Length": str(amount)})).json()
                                if reply["received"] != amount:
                                    raise ValueError("unexpected upload size")
                            else:
                                received = 0
                                with client.stream("GET", "network/download", params={"size": amount}, headers=headers) as reply:
                                    transfer.response(reply)
                                    for data in reply.iter_bytes():
                                        check()
                                        received += len(data)
                                        sample(len(data))
                                if received != amount:
                                    raise ValueError("unexpected download size")
                            with lock:
                                result["streams"].append({"bytes": amount, "seconds": time.monotonic() - started})
                            return amount

                        part = min(MAX_SEGMENT, (size + count - 1) // count)
                        schedule((min(part, size-offset) for offset in range(0, size, part)),
                                 move, "parallel", count, lambda _: False)
                        result.update(seconds=time.monotonic()-began, bytes=transferred, retries=0)
                        result["speed"] = transferred / max(0.001, result["seconds"])
                        outcome[direction] = result
            finally:
                control.delete("network/" + ticket)
        with local() as db:
            db.execute("INSERT OR REPLACE INTO network_reports VALUES(%s,%s,%s,%s,%s)",
                       (cid, route, count, size, document(outcome)))
    except Exception as exc:
        import httpx
        message = ("测速已取消" if isinstance(exc, transfer.Suspended) else str(exc)
                   if isinstance(exc, transfer.RemoteError) else transfer.network_error(exc)
                   if isinstance(exc, httpx.HTTPError) else "测速未能完成")
        with LOCK:
            ERRORS[cid] = message
    finally:
        pools.close()
        with LOCK:
            RUNS.pop(cid, None)
