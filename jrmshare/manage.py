import argparse
import fcntl
import getpass
import os
import shutil
import sqlite3
import tempfile
import sys
from pathlib import Path

from .auth import password_hash
from .common import fsync_dir
from .db import DATA, local, migrate, postgres


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("side", choices=("client", "server"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate")
    account = commands.add_parser("init-account")
    account.add_argument("username")
    account.add_argument("--reset", action="store_true")
    backup = commands.add_parser("backup")
    backup.add_argument("target")
    commands.add_parser("restore")
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "migrate":
        migrate(args.side)
    elif args.command == "init-account":
        if not (1 <= len(args.username) <= 80) or not args.username.strip():
            parser.error("账户名长度必须为 1–80")
        value = getpass.getpass("密码（至少 12 个字符）：")
        if value != getpass.getpass("再次输入密码："):
            parser.error("两次密码输入不一致")
        try:
            hashed = password_hash(value)
        except ValueError as exc:
            parser.error(str(exc))
        migrate(args.side)
        connect = local if args.side == "client" else postgres
        with connect() as db:
            if args.reset:
                db.execute("""INSERT INTO accounts VALUES (%s,%s) ON CONFLICT(username)
                           DO UPDATE SET password=excluded.password""", (args.username, hashed))
                db.execute("DELETE FROM sessions WHERE username=%s", (args.username,))
            elif not db.execute("INSERT INTO accounts VALUES (%s,%s) ON CONFLICT DO NOTHING",
                                (args.username, hashed)).rowcount:
                parser.error("账户已存在，显式使用 --reset 才会更改密码")
        print("账户已保存。")
    elif args.command == "restore":
        if args.side != "client":
            parser.error("服务端恢复使用 scripts/restore.sh")
        DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (DATA / ".client.lock").open("a") as guard:
            fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with tempfile.NamedTemporaryFile(dir=DATA, delete=False) as stream:
                staged = Path(stream.name)
                shutil.copyfileobj(sys.stdin.buffer, stream)
                stream.flush()
                os.fsync(stream.fileno())
            dest = DATA / "client.sqlite3"
            try:
                with sqlite3.connect(staged) as check:
                    version = check.execute("SELECT count(*) FROM schema_version").fetchone()[0]
                    if not version or check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        parser.error("无法验证客户端备份")
                    check.execute("DELETE FROM sessions")
                if dest.exists():
                    with sqlite3.connect(dest) as current:
                        current.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    os.link(dest, DATA / ("previous-" + str(os.stat(staged).st_mtime_ns) + ".sqlite3"))
                for suffix in ("-wal", "-shm"):
                    Path(str(dest) + suffix).unlink(missing_ok=True)
                with staged.open("rb") as stream:
                    os.fsync(stream.fileno())
                os.replace(staged, dest)
                fsync_dir(DATA)
            finally:
                staged.unlink(missing_ok=True)
    else:
        if args.side != "client":
            parser.error("服务端备份使用 scripts/backup.sh")
        target = Path(args.target)
        if target.exists():
            parser.error("备份目标已存在")
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            source = sqlite3.connect("file:" + str(DATA / "client.sqlite3") + "?mode=ro", uri=True)
            with sqlite3.connect(target) as destination:
                source.backup(destination)
            source.close()
            with target.open("rb") as stream:
                os.fsync(stream.fileno())
        except BaseException:
            target.unlink(missing_ok=True)
            raise


if __name__ == "__main__":
    sys.exit(main())
