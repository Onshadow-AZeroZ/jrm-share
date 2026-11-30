import asyncio
import json
import os
import re
import time
from collections import defaultdict, deque
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

API = "/api/v1"
CHUNK = 4 * 1024 * 1024
ID = re.compile(r"[a-f0-9]{32}")
SHA = r"^[a-f0-9]{64}$"


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


def fail(status, code, message):
    raise HTTPException(status, {"code": code, "message": message})


def document(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Rate:
    def __init__(self):
        self.entries = defaultdict(deque)
        self.lock = Lock()
        self.swept = 0

    def check(self, category, key, count, window):
        now = time.monotonic()
        with self.lock:
            if now - self.swept > 60:
                self.entries = defaultdict(deque, {k: v for k, v in self.entries.items()
                                                    if v and v[-1] > now - 600})
                self.swept = now
            entries = self.entries[(category, key)]
            while entries and entries[0] <= now - window:
                entries.popleft()
            if len(entries) >= count:
                fail(429, "RATE_LIMIT", "请求频率超限，请稍后重试")
            entries.append(now)


rate = Rate()


class BodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            return await self.app(scope, receive, send)
        limit = CHUNK if scope["method"] == "PATCH" and scope["path"].endswith("/upload") else 2**20
        received = 0

        async def bounded():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    fail(413, "BODY_LIMIT", "请求体超出限制")
            return message

        await self.app(scope, bounded, send)


def application(title, lifespan):
    app = FastAPI(title=title, version="1.0.0", lifespan=lifespan, docs_url=None,
                  redoc_url=None, openapi_url=None)
    app.add_middleware(BodyLimit)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return JSONResponse({"detail": {"code": "INVALID_REQUEST", "message": "请求字段、类型或取值无效",
                                        "fields": [list(e["loc"])[-1] for e in exc.errors()]}}, status_code=422)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        length = request.headers.get("content-length")
        limit = CHUNK if request.method == "PATCH" and request.url.path.endswith("/upload") else 2**20
        if length is not None and (not length.isdecimal() or len(length) > 12 or int(length) > limit):
            return JSONResponse({"detail": {"code": "BODY_LIMIT", "message": "请求体超出限制"}}, status_code=413)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and (
                request.headers.get("sec-fetch-site") == "cross-site"):
            return JSONResponse({"detail": {"code": "CROSS_SITE", "message": "跨站请求已阻止"}}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; media-src 'self' blob:; "
            "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if request.url.path.startswith(API) and "Cache-Control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
        return response

    return app


def frontend(app, prefix=""):
    from fastapi.staticfiles import StaticFiles

    dist = Path(os.environ.get("JRM_WEB", "/app/web/dist"))
    if (dist / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    @app.get(prefix or "/", include_in_schema=False)
    @app.get((prefix + "/") if prefix else "/index.html", include_in_schema=False)
    def index():
        target = dist / "index.html"
        if not target.is_file():
            fail(503, "WEB_BUILD_MISSING", "前端尚未构建")
        return FileResponse(target, headers={"Cache-Control": "no-cache"})


def event_response(request, snapshot):
    async def events():
        prev = None
        for _ in range(90):
            if await request.is_disconnected():
                return
            try:
                value = document(await run_in_threadpool(snapshot))
            except Exception:
                return
            if value != prev:
                yield "data: " + value + "\n\n"
                prev = value
            else:
                yield ": keepalive\n\n"
            await asyncio.sleep(3)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
