"""Local transport for structured worker operations."""
import json
import logging
import os
import socket
import socketserver
import stat
import struct
from pathlib import Path

PROTOCOL = 1
VERSION = "1.5.0"
MESSAGE_LIMIT = 256 * 1024
LOG = logging.getLogger(__name__)


def read_message(stream):
    line = stream.readline(MESSAGE_LIMIT + 1)
    if not line.endswith(b"\n") or len(line) > MESSAGE_LIMIT:
        raise ValueError("Invalid worker message length")
    message = json.loads(line)
    if not isinstance(message, dict):
        raise ValueError("Invalid worker message")
    return message


def encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode() + b"\n"


def request(path, operation, arguments):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(8)
        client.connect(path)
        client.sendall(encode({"protocol": PROTOCOL, "operation": operation, "args": arguments}))
        with client.makefile("rb") as stream:
            answer = read_message(stream)
    if "error" in answer:
        raise RuntimeError(answer["error"])
    return answer["result"]


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(6)
        _, uid, _ = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != self.server.worker_uid:
            return
        try:
            message = read_message(self.rfile)
            if message.get("protocol") != PROTOCOL:
                self.wfile.write(encode({"error": f"Unsupported Worker IPC protocol. Expected {PROTOCOL}."}))
                return
            operation = self.server.operations.get(message.get("operation"))
            if operation is None or not isinstance(message.get("args"), list):
                raise ValueError("Unknown worker operation")
            self.wfile.write(encode({"result": operation(*message["args"])}))
        except Exception as exc:
            LOG.warning("Worker IPC operation failed (%s)", type(exc).__name__)
            try:
                self.wfile.write(encode({"error": "Worker operation rejected"}))
            except OSError:
                pass


class Listener(socketserver.UnixStreamServer):
    def __init__(self, path, worker_uid, operations):
        self.path = Path(path)
        self.worker_uid = worker_uid
        self.operations = operations
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                raise ValueError("Invalid Worker socket path")
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(path)
                except ConnectionRefusedError:
                    self.path.unlink()
                else:
                    raise RuntimeError("Worker socket already active")
        super().__init__(path, Handler)
        self.path.chmod(0o660)

    def server_close(self):
        super().server_close()
        self.path.unlink(missing_ok=True)
