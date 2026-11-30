import json
import logging
import os
import subprocess
import time
from contextlib import contextmanager

from . import media
from .common import fsync_dir
from .db import DATA, local
from .transfer import artifact

CACHE = DATA / "previews"
LOG = logging.getLogger("jrmshare.preview")


@contextmanager
def source(db, row):
    if row["attempt_id"]:
        a = db.execute("SELECT * FROM attempts WHERE id=%s", (row["attempt_id"],)).fetchone()
        if not a or not a["result_ext"]:
            raise media.Invalid("成果不可用")
        with media.regular_at(None, artifact(a["id"], a["result_ext"])) as fd:
            yield fd
    else:
        root = db.execute("SELECT * FROM roots WHERE id=%s", (row["root_id"],)).fetchone()
        if not root:
            raise media.Invalid("媒体根目录不可用")
        with media.source_file(root, row["path"]) as fd:
            yield fd


def clean(db, maximum, ttl):
    rows = db.execute("SELECT * FROM previews WHERE state IN ('ready','failed') ORDER BY touched DESC").fetchall()
    total, now = 0, time.time()
    for row in rows:
        total += row["size"] or 0
        if total > maximum or row["touched"] < now - ttl:
            (CACHE / (row["id"] + ".mp4")).unlink(missing_ok=True)
            db.execute("DELETE FROM previews WHERE id=%s", (row["id"],))


def loop(stop):
    CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with local() as db:
        db.execute("UPDATE previews SET state='queued' WHERE state='working'")
    for item in CACHE.glob("*.partial.mp4"):
        item.unlink(missing_ok=True)
    while not stop.is_set():
        try:
            with local() as db:
                settings = json.loads(db.execute("SELECT value FROM settings WHERE id=1").fetchone()["value"])
                clean(db, settings["preview_bytes"], settings["preview_ttl"])
                row = db.execute("SELECT * FROM previews WHERE state='queued' ORDER BY touched LIMIT 1").fetchone()
                if row:
                    db.execute("UPDATE previews SET state='working' WHERE id=%s", (row["id"],))
            if row:
                identifier = row["id"]
                part, final = CACHE / (identifier + ".partial.mp4"), CACHE / (identifier + ".mp4")
                try:
                    with local() as db, source(db, row) as fd:
                        if json.loads(row["identity"]) != media.identity(os.fstat(fd)):
                            raise media.Invalid("预览源已变更")
                        original_meta = media.probe(media.fd_path(fd))
                        args = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
                                "-protocol_whitelist", "file", "-format_whitelist", media.DEMUXERS,
                                "-i", media.fd_path(fd), "-map", "0:V:0", "-map", "0:a:0?", "-sn",
                                "-map_metadata", "-1", "-vf", "scale=-2:min(720\\,ih)", "-c:v", "libx264",
                                "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "23", "-threads", "2",
                                "-c:a", "aac", "-movflags", "+faststart", "-fs",
                                str(min(settings["preview_bytes"], 2**31)), "-y", str(part)]
                        subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       timeout=3600, check=True)
                        if json.loads(row["identity"]) != media.identity(os.fstat(fd)):
                            raise media.Invalid("预览源在转码期间发生变化")
                    meta = media.probe(part)
                    if (meta["codec"] != "h264" or
                            abs(meta["duration"] - original_meta["duration"]) > max(0.6, original_meta["duration"] * 0.002)):
                        raise media.Invalid("预览编码或时长校验失败")
                    os.replace(part, final)
                    fsync_dir(CACHE)
                    with local() as db:
                        db.execute("UPDATE previews SET state='ready',size=%s,touched=%s WHERE id=%s",
                                   (final.stat().st_size, time.time(), identifier))
                except (OSError, ValueError, subprocess.SubprocessError):
                    with local() as db:
                        db.execute("UPDATE previews SET state='failed',error=%s,touched=%s WHERE id=%s",
                                   ("FFmpeg 无法生成预览或达到缓存限制", time.time(), identifier))
                finally:
                    part.unlink(missing_ok=True)
        except Exception as exc:
            LOG.warning("preview queue failed (%s)", type(exc).__name__)
        stop.wait(2)
