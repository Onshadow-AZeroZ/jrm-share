"""Estimate the three pipeline stages from comparable completed work."""
import json
from statistics import median

from .db import local

FINISHED = {"AWAITING_REVIEW", "APPROVED", "REJECTED", "SAVING", "COMPLETED", "FAILED", "CANCELED", "EXPIRED"}
BEFORE_UPLOAD = {"LOCAL_PENDING", "REMOTE_QUEUED", "WAITING_UPLOAD_PERMISSION", "UPLOADING"}
BEFORE_DOWNLOAD = BEFORE_UPLOAD | {"VERIFYING_INPUT", "WAITING_GPU", "PROCESSING", "VERIFYING_OUTPUT"}


def read_json(value):
    return json.loads(value) if value else {}


def gpu_key(params, metadata):
    return (params, metadata.get("width"), metadata.get("height"), metadata.get("fps"))


def pipeline(jobs, overlapping):
    if not overlapping:
        return sum(sum(stages) for stages in jobs)
    upload = gpu = download = 0
    for upload_time, gpu_time, download_time in jobs:
        upload += upload_time
        gpu = max(upload, gpu) + gpu_time
        download = max(gpu, download) + download_time
    return download


def estimate(batch, live):
    if batch["paused"]:
        return None
    columns = """SELECT j.state,j.source,j.metadata,j.params,a.id,a.remote_status,
                       a.result_size,a.upload_seconds,a.download_seconds
                 FROM jobs j JOIN attempts a ON a.id=j.active
                 JOIN batches b ON b.id=j.batch_id """
    with local() as db:
        rows = db.execute(columns + "WHERE b.id=%s ORDER BY j.updated,j.id LIMIT 501", (batch["id"],)).fetchall()
        history = db.execute(columns + """WHERE b.connection_id=%s AND a.download_seconds>0
                                          ORDER BY j.updated DESC LIMIT 80""",
                             (batch["connection_id"],)).fetchall()
        connection = db.execute("SELECT info FROM connections WHERE id=%s", (batch["connection_id"],)).fetchone()
    if len(rows) > 500:
        return None
    uploads, downloads, ratios = [], [], []
    gpu = {}
    for row in history:
        source = read_json(row["source"])
        metadata = read_json(row["metadata"])
        progress = read_json(row["remote_status"]).get("progress") or {}
        if row["upload_seconds"] and row["upload_seconds"] >= 1:
            uploads.append(source["size"] / row["upload_seconds"])
        if row["download_seconds"] >= 1 and row["result_size"]:
            downloads.append(row["result_size"] / row["download_seconds"])
            ratios.append(row["result_size"] / source["size"])
        if progress.get("elapsed") and metadata.get("duration"):
            gpu.setdefault(gpu_key(row["params"], metadata), []).append(progress["elapsed"] / metadata["duration"])
    estimates = []
    stage_rank = {"DOWNLOADING": 0, "WAITING_DOWNLOAD": 0, "VERIFYING_RESULT": 0,
                  "PROCESSING": 1, "VERIFYING_OUTPUT": 1, "WAITING_GPU": 2, "VERIFYING_INPUT": 2, "UPLOADING": 3}
    for row in sorted(rows, key=lambda r: stage_rank.get(r["state"], 4)):
        state = row["state"]
        if state in FINISHED:
            continue
        source = read_json(row["source"])
        meta = read_json(row["metadata"])
        server = read_json(row["remote_status"])
        progress = server.get("progress") or {}
        transfer = live.get(row["id"]) or {}
        upload = gpu_seconds = download = 0
        if state in BEFORE_UPLOAD:
            upload = transfer.get("eta") if state == "UPLOADING" else None
            if upload is None and uploads:
                upload = (source["size"] - (server.get("offset_bytes") or 0)) / median(uploads)
        if state in BEFORE_DOWNLOAD and state != "VERIFYING_OUTPUT":
            gpu_seconds = progress.get("gpu_eta") if state == "PROCESSING" else None
            compatible = gpu.get(gpu_key(row["params"], meta), [])
            if gpu_seconds is None and len(compatible) >= 2 and meta.get("duration"):
                total = median(compatible) * meta["duration"]
                elapsed = progress.get("elapsed", 0) if state == "PROCESSING" else 0
                gpu_seconds = max(0, total - elapsed)
        if state != "VERIFYING_RESULT":
            download = transfer.get("eta") if state == "DOWNLOADING" else None
            size = row["result_size"] or (source["size"] * median(ratios) if ratios else None)
            if download is None and downloads and size:
                download = max(0, size - transfer.get("confirmed", 0)) / median(downloads)
        if any(stage is None for stage in (upload, gpu_seconds, download)):
            return None
        estimates.append((upload, gpu_seconds, download))
    overlapping = read_json(connection["info"]).get("pipeline_mode") not in (None, "serial")
    return round(pipeline(estimates, overlapping))
