import errno
import hashlib
import math
import os
import re
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

import json

MEDIA = Path(os.environ.get("JRM_MEDIA", "/media"))
decode = json.loads

STAGING_FOLDER = ".jasna-staging"
VIDEO = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".wmv", ".mpg", ".mpeg",
         ".mts", ".m2ts", ".ts", ".vob", ".flv", ".ogv", ".3gp", ".asf", ".rmvb"}
DEMUXERS = "mov,matroska,webm,avi,asf,mpeg,mpegts,mpegvideo,flv,ogg,rm"
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class Invalid(ValueError):
    pass


def parts(path, allow_empty=False):
    if not isinstance(path, str) or len(path) > 4096 or re.search(r"[\x00-\x1f\x7f]|[\ud800-\udfff]", path):
        raise Invalid("路径包含无效字符")
    if not path and allow_empty:
        return ()
    segments = path.split("/")
    if any(not s or s in (".", "..", STAGING_FOLDER) or s.startswith(".jrm-") or "\\" in s or len(os.fsencode(s)) > 255 for s in segments):
        raise Invalid("路径必须为根目录内的相对路径")
    return tuple(segments)


@contextmanager
def directory(start, segments=(), create=False):
    fd = os.open(start, DIR) if not isinstance(start, int) else os.dup(start)
    try:
        for name in segments:
            if create:
                try:
                    os.mkdir(name, 0o775, dir_fd=fd)
                    os.fsync(fd)
                except FileExistsError:
                    pass
            child = os.open(name, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def root_dir(root):
    with directory(MEDIA, parts(root["mount"])) as fd:
        yield fd


@contextmanager
def parent(root, path, create=False):
    segments = parts(path)
    with root_dir(root) as base, directory(base, segments[:-1], create) as fd:
        yield fd, segments[-1]


@contextmanager
def regular_at(fd, name):
    child = os.open(name, READ, dir_fd=fd)
    try:
        if not stat.S_ISREG(os.fstat(child).st_mode):
            raise Invalid("路径不是普通文件")
        yield child
    finally:
        os.close(child)


@contextmanager
def source_file(root, path):
    if PurePosixPath(path).suffix.lower() not in VIDEO:
        raise Invalid("请选择受支持的视频文件")
    with parent(root, path) as (fd, name), regular_at(fd, name) as child:
        yield child


def identity(s):
    return dict(dev=s.st_dev, ino=s.st_ino, size=s.st_size, mtime=s.st_mtime_ns, ctime=s.st_ctime_ns)


def matches(expected, actual, ctime=True):
    return all(expected[k] == actual[k] for k in ("dev", "ino", "size", "mtime", "ctime") if ctime or k != "ctime")


def stat_at(fd, name):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def digest(fd):
    h = hashlib.sha256()
    with os.fdopen(os.dup(fd), "rb") as stream:
        stream.seek(0)
        for block in iter(lambda: stream.read(2**20), b""):
            h.update(block)
        stream.seek(0)
    return h.hexdigest()


def file_digest(path):
    with regular_at(None, path) as fd:
        return digest(fd)


def fd_path(fd):
    return f"/proc/{os.getpid()}/fd/{fd}"


def probe(path, timeout=35):
    try:
        run = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-format_whitelist", DEMUXERS, "-show_format",
                              "-show_streams", "-of", "json", "-i", str(path)],
                             capture_output=True, timeout=timeout, check=True)
        data = decode(run.stdout)
        streams = data.get("streams", [])
        video = next(s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic"))
        fmt = data["format"]
        duration = float(fmt.get("duration", video.get("duration", 0)))
        if not math.isfinite(duration) or duration <= 0 or not video["width"] or not video["height"]:
            raise ValueError
        return dict(duration=duration, width=video["width"], height=video["height"], codec=video.get("codec_name"),
                    pixel=video.get("pix_fmt"), color={k: video.get(k) for k in ("color_space", "color_range", "color_transfer", "color_primaries")}, fps=video.get("avg_frame_rate"), container=fmt.get("format_name"),
                    audio=[dict(codec=s.get("codec_name"), channels=s.get("channels"), language=s.get("tags", {}).get("language"))
                           for s in streams if s.get("codec_type") == "audio"],
                    subtitles=sum(s.get("codec_type") == "subtitle" for s in streams))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, StopIteration) as exc:
        raise Invalid("FFprobe 无法读取有效的视频流和时长") from exc


def validate_output(src, result, extension, upscale):
    container = result["container"].split(",")
    if extension == ".mkv" and "matroska" not in container or extension in {".mp4", ".mov"} and "mov" not in container:
        raise Invalid("输出文件容器与扩展名不一致")
    if abs(src["duration"] - result["duration"]) > max(2, min(15, src["duration"] * 0.025)):
        raise Invalid("输出时长超出允许偏差")
    warnings = []
    if (src["width"], src["height"]) != (result["width"], result["height"]):
        if not upscale:
            raise Invalid("输出分辨率与原视频不一致")
        ratio = (result["width"] / result["height"]) / (src["width"] / src["height"])
        if not 0.94 <= ratio <= 1.06 or result["height"] < src["height"]:
            raise Invalid("放大后的分辨率或宽高比异常")
        warnings.append("输出分辨率发生变化")
    if src["audio"] != result["audio"]:
        warnings.append("音轨数量、编码、声道或语言发生变化，请人工核对")
    if src["subtitles"] != result["subtitles"]:
        warnings.append("字幕流数量发生变化")
    return warnings


def scan(root, path, recursive, query, extension, min_bytes, max_bytes, min_duration, max_duration, limit, offset,
         status, selectable, *, eligible=False, excluded=False, summaries=False):
    entries = []
    count = 0
    segments = parts(path, True)
    query = query.strip().casefold()
    recursive = recursive or bool(query)
    other_results = bool(query) and not (eligible or excluded)
    probe_duration = min_duration is not None or max_duration is not None

    def add(entry):
        nonlocal count
        if offset <= count < offset + limit:
            entries.append(entry)
        count += 1

    def video(fd, name, suffix, size):
        if query not in name.casefold():
            return "name", None
        if extension and suffix != extension:
            return "format", None
        if min_bytes is not None and size < min_bytes:
            return "min_bytes", None
        if max_bytes is not None and size > max_bytes:
            return "max_bytes", None
        if not probe_duration:
            return None, None
        try:
            with regular_at(fd, name) as media_fd:
                duration = probe(fd_path(media_fd))["duration"]
        except Invalid:
            return "duration_unreadable", None
        if min_duration is not None and duration < min_duration:
            return "min_duration", duration
        if max_duration is not None and duration > max_duration:
            return "max_duration", duration
        return None, duration

    def counters():
        return dict(selectable=0, processed=0, excluded=0, pending=0, unreadable=0)

    def walk(fd, prefix, emit, totals=None):
        for name in sorted(os.listdir(fd), key=str.casefold):
            child_totals = totals
            try:
                parts(name)
                st = stat_at(fd, name)
                if st is None:
                    continue
                relative = "/".join((*prefix, name))
                if stat.S_ISDIR(st.st_mode):
                    entry = dict(kind="directory", name=name, path=relative)
                    if emit and not recursive and not excluded:
                        entries.append(entry)
                        if summaries:
                            child_totals = entry["summary"] = counters()
                    elif emit and other_results and query in name.casefold():
                        add(entry)
                    if recursive or child_totals is not None:
                        with directory(fd, (name,)) as child:
                            walk(child, (*prefix, name), emit and recursive, child_totals)
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                suffix = Path(name).suffix.lower()
                if suffix not in VIDEO:
                    if emit and other_results and query in name.casefold():
                        add(dict(kind="file", name=name, path=relative, size=st.st_size, extension=suffix))
                    continue
                state = status(relative, identity(st))
                can_select = selectable(state)
                if totals is not None and state in ("processed", "excluded", "pending"):
                    totals[state] += 1
                if not can_select and totals is not None:
                    continue
                reason, duration = video(fd, name, suffix, st.st_size)
                if totals is not None and reason is None:
                    totals["selectable"] += 1
                if (eligible or excluded) and reason is None and not can_select:
                    reason = state
                if emit and excluded == bool(reason):
                    add(dict(kind="video", name=name, path=relative, size=st.st_size, extension=suffix,
                             duration=duration, modified=st.st_mtime, processing=state, reason=reason))
            except (Invalid, FileNotFoundError, NotADirectoryError):
                continue
            except OSError as exc:
                if exc.errno not in (errno.ELOOP, errno.EACCES, errno.EPERM):
                    raise
                if child_totals is not None:
                    child_totals["unreadable"] += 1

    with root_dir(root) as base, directory(base, segments) as fd:
        walk(fd, segments, True)
    return dict(entries=entries, total=count, next=offset + limit if offset + limit < count else None)
