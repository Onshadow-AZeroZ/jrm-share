"""Prepare private database credentials for the standalone Compose deployment."""

import fcntl
import os
import secrets
import tempfile
from pathlib import Path

from .common import fsync_dir


def write_secret(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write((value + "\n").encode())
            stream.flush()
            os.fchmod(stream.fileno(), 0o444)
            os.fsync(stream.fileno())
            os.replace(staged, path)
            fsync_dir(path.parent)
        finally:
            staged.unlink(missing_ok=True)


def provision(root):
    database = root / "database"
    with (database / ".bootstrap.lock").open("a") as guard:
        fcntl.flock(guard.fileno(), fcntl.LOCK_EX)
        passwords = {}
        for role in ("postgres", "server", "worker"):
            path = database / (role + "_password")
            if not path.exists():
                write_secret(path, secrets.token_hex(32))
            passwords[role] = path.read_text().strip()
        for role in ("server", "worker"):
            write_secret(root / role / "dsn", f"postgresql://jrm_{role}:{passwords[role]}@postgres/jrm")


if __name__ == "__main__":
    provision(Path("/bootstrap"))
