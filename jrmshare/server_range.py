import re


def byte_range(value, size):
    if value is None:
        return 0, size - 1
    match = re.fullmatch(r"bytes=(\d{0,15})-(\d{0,15})", value)
    if match and (match[1] or match[2]):
        if match[1]:
            start = int(match[1])
            end = min(size - 1, int(match[2])) if match[2] else size - 1
        else:
            start, end = max(0, size - int(match[2])), size - 1
        if 0 <= start <= end < size:
            return start, end
    return None
