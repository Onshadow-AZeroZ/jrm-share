import ctypes
import json
import logging
import os
import shutil
import stat
import time
from pathlib import PurePosixPath

from . import media
from .common import document
from .db import local
from .transfer import FIELDS, artifact, valid_artifact

LOG = logging.getLogger("jrmshare.replacement")
RENAME = ctypes.CDLL(None, use_errno=True).renameat2
RENAME.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
RENAME.restype = ctypes.c_int
NOREPLACE, EXCHANGE = 1, 2


def rename(fd, old, new, flag):
    if RENAME(fd, os.fsencode(old), fd, os.fsencode(new), flag):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def signature(fd, name):
    value = media.stat_at(fd, name)
    return media.identity(value) if value and stat.S_ISREG(value.st_mode) else None


def check(fd, name, expected, sha, ctime=False):
    try:
        with media.regular_at(fd, name) as value:
            before = media.identity(os.fstat(value))
            if expected and not media.matches(expected, before, ctime):
                return False
            return (media.digest(value) == sha and media.matches(before, media.identity(os.fstat(value)))
                    and (latest := signature(fd, name)) is not None and media.matches(before, latest))
    except (OSError, media.Invalid):
        return False


def set_stage(tx, stage, job_state=None, **fields):
    with local() as db:
        data = dict(stage=stage, error=None, updated=time.time(), **fields)
        db.execute("UPDATE replacements SET " + ",".join(f"{k}=%s" for k in data) + " WHERE id=%s",
                   (*data.values(), tx["id"]))
        if job_state:
            db.execute("UPDATE jobs SET state=%s,error=NULL,updated=%s WHERE id=%s",
                       (job_state, time.time(), tx["job_id"]))
    tx.update(data)


def prepare(fd, stage, tx, path, row, permissions, ownership=None):
    existing = signature(fd, stage)
    owner = json.loads(tx["staged"]) if tx["staged"] else None
    if existing:
        if not owner or (existing["dev"], existing["ino"]) != (owner["dev"], owner["ino"]):
            raise media.Invalid("发现无法确认身份的暂存文件，需人工检查")
    else:
        if media.stat_at(fd, stage) is not None:
            raise media.Invalid("事务暂存路径已被占用")
        target = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, permissions, dir_fd=fd)
        try:
            owner = media.identity(os.fstat(target))
            os.fsync(fd)
            set_stage(tx, "preparing", staged=document(owner))
        finally:
            os.close(target)
    if not check(fd, stage, None, row["result_sha"]):
        if not valid_artifact(path, row["result_size"], row["result_sha"]):
            raise media.Invalid("客户端成果缺失或校验失败")
        stats = os.fstatvfs(fd)
        if stats.f_bavail * stats.f_frsize < row["result_size"] + 8 * 2**20:
            raise media.Invalid("目标媒体目录的剩余空间不足")
        out = os.open(stage, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(out, "wb") as stream, media.regular_at(None, path) as source:
            current = os.fstat(out)
            if not stat.S_ISREG(current.st_mode) or (current.st_dev, current.st_ino) != (owner["dev"], owner["ino"]):
                raise media.Invalid("暂存文件在复制期间发生变化")
            os.ftruncate(out, 0)
            with os.fdopen(os.dup(source), "rb") as input_file:
                shutil.copyfileobj(input_file, stream, 2**20)
            stream.flush()
            os.fchmod(out, permissions)
    if ownership:
        # New files should remain accessible to the media owner when Docker
        # starts the client as root. Some filesystems assign ownership themselves.
        with media.regular_at(fd, stage) as target:
            current = os.fstat(target)
            if (current.st_dev, current.st_ino) != (owner["dev"], owner["ino"]):
                raise media.Invalid("暂存文件在保存期间发生变化")
            uid, gid = ownership
            if current.st_uid != uid or (gid != -1 and current.st_gid != gid):
                try:
                    os.fchown(target, uid, gid)
                except PermissionError:
                    pass
            os.fsync(target)
    else:
        with media.regular_at(fd, stage) as target:
            os.fsync(target)
    staged = signature(fd, stage)
    if not staged or (staged["dev"], staged["ino"]) != (owner["dev"], owner["ino"]) or not check(
            fd, stage, staged, row["result_sha"]):
        raise media.Invalid("目标文件系统中的暂存成果校验失败")
    os.fsync(fd)
    set_stage(tx, "staged", staged=document(staged))
    return staged


def finalize(tx, row, root):
    replace = tx["mode"] == "replace"
    source_name = PurePosixPath(row["path"]).name
    src = json.loads(tx["original"]) if tx["original"] else None
    src_sha = tx["original_sha"]
    old_name = ".jrm-" + tx["id"] + ".original"
    stage = ".jrm-" + tx["id"] + ".stage"
    backup = ".jrm-" + tx["id"] + ".backup"
    artifact_path = artifact(row["aid"], row["result_ext"])
    with media.parent(root, tx["destination"], create=tx["mode"] == "directory") as (fd, dest):
        same = replace and dest == source_name
        if tx["stage"] in ("planned", "preparing"):
            permissions = 0o660
            ownership = None
            if replace:
                if not check(fd, source_name, src, src_sha, ctime=True):
                    raise media.Invalid("原视频自选取后已变更，事务已停止")
                original_stat = media.stat_at(fd, source_name)
                if original_stat is None:
                    raise media.Invalid("原视频已移动")
                permissions = stat.S_IMODE(original_stat.st_mode) & 0o666
                if os.geteuid() == 0:
                    ownership = (original_stat.st_uid, original_stat.st_gid)
            elif os.geteuid() == 0:
                try:
                    with media.source_file(root={"mount": row["mount"]}, path=row["path"]) as original:
                        ownership = (os.fstat(original).st_uid, -1)
                except (KeyError, OSError, ValueError):
                    pass
            staged = prepare(fd, stage, tx, artifact_path, row, permissions, ownership)
        else:
            staged = json.loads(tx["staged"])
        published = check(fd, dest, staged, row["result_sha"])
        if tx["stage"] == "staged":
            if not published:
                if not check(fd, stage, staged, row["result_sha"]):
                    raise media.Invalid("暂存成果缺失或已变更")
                if replace:
                    if not check(fd, source_name, src, src_sha, ctime=media.stat_at(fd, backup) is None):
                        raise media.Invalid("原视频在替换前发生变化")
                    if media.stat_at(fd, backup) is None:
                        os.link(source_name, backup, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                        with media.regular_at(fd, backup) as original_fd:
                            os.fsync(original_fd)
                        os.fsync(fd)
                    if not check(fd, backup, src, src_sha):
                        raise media.Invalid("恢复副本校验失败")
                if same:
                    rename(fd, stage, dest, EXCHANGE)
                    if not check(fd, stage, src, src_sha):
                        if check(fd, dest, staged, row["result_sha"]) and media.stat_at(fd, stage) is not None:
                            rename(fd, stage, dest, EXCHANGE)
                            os.fsync(fd)
                        raise media.Invalid("交换期间原视频发生变化，已保留恢复副本")
                else:
                    rename(fd, stage, dest, NOREPLACE)
                os.fsync(fd)
            if not check(fd, dest, staged, row["result_sha"]):
                raise media.Invalid("目标成果校验失败，保留恢复文件")
            if replace:
                if not check(fd, backup, src, src_sha):
                    raise media.Invalid("恢复文件无法确认，保留事务数据")
                if not same and media.stat_at(fd, old_name) is None:
                    if not check(fd, source_name, src, src_sha):
                        raise media.Invalid("原视频发生变化，已保留两个版本")
                    rename(fd, source_name, old_name, NOREPLACE)
                    os.fsync(fd)
                if not check(fd, stage if same else old_name, src, src_sha):
                    if not same and media.stat_at(fd, source_name) is None and media.stat_at(fd, old_name) is not None:
                        rename(fd, old_name, source_name, NOREPLACE)
                        os.fsync(fd)
                    raise media.Invalid("移出的原件发生变化，已保留恢复数据")
            set_stage(tx, "committed", "COMPLETED")
        if not check(fd, dest, staged, row["result_sha"]):
            raise media.Invalid("已保存的目标文件无法校验，恢复数据已保留")
        for name in (stage, backup, old_name):
            if media.stat_at(fd, name) is not None:
                if not replace or not check(fd, name, src, src_sha):
                    raise media.Invalid("检测到无法确认的恢复文件，已保留供人工检查")
                os.unlink(name, dir_fd=fd)
        os.fsync(fd)
        set_stage(tx, "cleaned", "COMPLETED")


def loop(stop):
    while not stop.is_set():
        try:
            with local() as db:
                tx = db.execute("""SELECT * FROM replacements WHERE stage<>'cleaned' AND error IS NULL
                                 ORDER BY updated LIMIT 1""").fetchone()
                if tx:
                    row = db.execute(FIELDS + " WHERE j.id=%s", (tx["job_id"],)).fetchone()
                    root = db.execute("SELECT * FROM roots WHERE id=%s", (tx["root_id"],)).fetchone()
            if tx:
                try:
                    finalize(dict(tx), row, root)
                except (OSError, media.Invalid, ValueError) as exc:
                    message = ("目标路径已被其他文件占用" if isinstance(exc, FileExistsError) else
                               str(exc) if isinstance(exc, media.Invalid) else "文件系统写入或原子操作失败")
                    with local() as db:
                        db.execute("UPDATE replacements SET error=%s,updated=%s WHERE id=%s",
                                   (message, time.time(), tx["id"]))
                        db.execute("UPDATE jobs SET error=%s,updated=%s WHERE id=%s",
                                   (message, time.time(), tx["job_id"]))
        except Exception as exc:
            LOG.warning("replacement recovery failed (%s)", type(exc).__name__)
        stop.wait(1)
