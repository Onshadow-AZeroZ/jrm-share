import hashlib
import json
import re
from statistics import median

from .capabilities import progress

PHASE = re.compile(r"\b(LTX)\s+(\d{1,2})/(\d{1,2})\s+([\w -]{1,45})", re.I)
BAR_ETA = re.compile(r"\[[\d:]+<((?:\d+:)?\d+:\d{2}),")


def performance_key(row, env):
    meta = row.get("metadata") or {}
    values = [env.get("jasna"), (env.get("gpu") or {}).get("name"), meta.get("width"), meta.get("height"),
              meta.get("fps"), row["params"]]
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


class Progress:
    def __init__(self, history, duration):
        self.history = history
        self.duration = duration
        self.current = {}
        self.last_phase = None
        self.smoothed = None

    def observe(self, line):
        phase = PHASE.search(line)
        if phase:
            name, index, count, label = phase.groups()
            phase_id = (int(index), int(count), label.strip())
            if phase_id != self.last_phase and 1 <= phase_id[0] <= phase_id[1]:
                self.last_phase = phase_id
                self.current = {"phase": name + " " + label.strip(), "stage": int(index), "stages": int(count)}
                self.smoothed = None
        values = progress(line)
        if values:
            self.current.update(values)
            eta = BAR_ETA.search(line)
            if eta:
                seconds = 0
                for part in eta[1].split(":"):
                    seconds = seconds * 60 + int(part)
                self.current["eta"] = seconds
            if self.current["eta"] is not None:
                sample = self.current["eta"]
                self.smoothed = sample if self.smoothed is None else self.smoothed * .65 + sample * .35
                self.current["eta"] = round(self.smoothed)

    def snapshot(self, elapsed):
        data = dict(self.current, elapsed=round(elapsed))
        known = [row["elapsed"] / row["duration"] for row in self.history if row.get("duration") and row["duration"] > 0]
        overall = median(known) * self.duration if len(known) >= 2 and self.duration else None
        if overall is not None and overall > elapsed:
            data["gpu_eta"] = max(overall - elapsed, data.get("eta") or 0)
        elif data.get("eta") is not None and data.get("stage") == data.get("stages"):
            data["gpu_eta"] = data["eta"]
        return data
