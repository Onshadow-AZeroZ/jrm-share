import hashlib
import logging
import secrets
import time
from contextlib import contextmanager

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import Request, Response
from pydantic import Field

from .common import Input, fail, rate

HASHER = PasswordHasher()
DUMMY = HASHER.hash(secrets.token_urlsafe(24))


def secret():
    return secrets.token_urlsafe(32)


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


def password_hash(value):
    if not 12 <= len(value) <= 128:
        raise ValueError("密码长度必须为 12–128 个字符")
    return HASHER.hash(value)


def verify(value, hashed):
    try:
        return HASHER.verify(hashed or DUMMY, value)
    except VerificationError:
        return False


class Login(Input):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=128)


class Password(Input):
    current: str = Field(min_length=1, max_length=128)
    new: str = Field(min_length=12, max_length=128)


class ClientSetup(Input):
    username: str = Field(min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")
    password: str = Field(min_length=12, max_length=128)


class Setup(ClientSetup):
    code: str = Field(min_length=1, max_length=128)


class Sessions:
    def __init__(self, db, cookie, secure, audit=None, setup_lock=None, *, setup_requires_code=True):
        self.db = db
        self.cookie = cookie
        self.secure = secure
        self.audit = audit
        self.setup_lock = setup_lock
        self.setup_requires_code = setup_requires_code
        self.setup_digest = None

    @staticmethod
    def has_account(db):
        return db.execute("SELECT 1 FROM accounts LIMIT 1").fetchone() is not None

    def announce_setup(self):
        with self.db() as db:
            if self.has_account(db):
                return
        code = secret()
        self.setup_digest = fingerprint(code)
        logging.getLogger("uvicorn.error").warning("JRM 初始化码 / Setup code: %s", code)

    def new_session(self, db, username, response):
        now = time.time()
        value, csrf = secret(), secret()
        db.execute("DELETE FROM sessions WHERE expires<=%s", (now,))
        db.execute("INSERT INTO sessions VALUES (%s,%s,%s,%s)",
                   (fingerprint(value), username, csrf, now + 43200))
        response.set_cookie(self.cookie, value, httponly=True, secure=self.secure, samesite="strict",
                            max_age=43200, path="/")
        return {"username": username, "csrf": csrf}

    def check(self, request, db, write=True):
        value = request.cookies.get(self.cookie, "")
        if not value or len(value) > 100:
            fail(401, "LOGIN_REQUIRED", "请登录")
        session = db.execute("SELECT * FROM sessions WHERE id=%s AND expires>%s",
                             (fingerprint(value), time.time())).fetchone()
        if not session:
            fail(401, "SESSION_EXPIRED", "会话已过期")
        if write and request.method not in ("GET", "HEAD", "OPTIONS") and not secrets.compare_digest(
                request.headers.get("x-csrf-token", "").encode(), session["csrf"].encode()):
            fail(403, "CSRF", "会话校验失败，请刷新页面")
        return session

    @contextmanager
    def authenticated(self, request):
        with self.db() as db:
            yield db, self.check(request, db)

    def routes(self, app, prefix):
        setup_input = Setup if self.setup_requires_code else ClientSetup

        @app.get(prefix + "/setup")
        def setup_status():
            with self.db() as db:
                enabled = not self.setup_requires_code or self.setup_digest is not None
                return {"required": enabled and not self.has_account(db)}

        @app.post(prefix + "/setup", status_code=201)
        def setup(body: setup_input, request: Request, response: Response):
            if self.secure and request.url.scheme != "https":
                fail(403, "HTTPS_REQUIRED", "请通过 HTTPS 打开初始化页面")
            peer = request.client.host if request.client else "unknown"
            rate.check("setup-ip", peer, 12, 300)
            username = body.username.strip()
            if not username:
                fail(422, "INVALID_USERNAME", "账户名不能为空")
            with self.db() as db:
                if self.has_account(db):
                    fail(409, "SETUP_COMPLETE", "账户已创建，请刷新并登录")
                if self.setup_requires_code:
                    if not self.setup_digest or not secrets.compare_digest(fingerprint(body.code.strip()), self.setup_digest):
                        fail(403, "INVALID_SETUP_CODE", "初始化码不正确，请查看当前容器日志")
                db.execute(self.setup_lock)
                if self.has_account(db):
                    fail(409, "SETUP_COMPLETE", "账户已创建，请刷新并登录")
                db.execute("INSERT INTO accounts VALUES (%s,%s)", (username, password_hash(body.password)))
                if self.audit:
                    self.audit(db, username, "account.setup", username)
                result = self.new_session(db, username, response)
            return result

        @app.post(prefix + "/login")
        def login(body: Login, request: Request, response: Response):
            peer = request.client.host if request.client else "unknown"
            rate.check("login-ip", peer, 25, 300)
            rate.check("login-account", body.username.casefold(), 12, 300)
            with self.db() as db:
                account = db.execute("SELECT * FROM accounts WHERE username=%s", (body.username,)).fetchone()
                if not verify(body.password, account["password"] if account else None) or not account:
                    fail(401, "LOGIN_FAILED", "账户或密码错误")
                if self.audit:
                    self.audit(db, body.username, "login", body.username)
                result = self.new_session(db, body.username, response)
            return result

        @app.get(prefix + "/session")
        def session(request: Request):
            with self.authenticated(request) as (_, row):
                return {"username": row["username"], "csrf": row["csrf"]}

        @app.post(prefix + "/logout")
        def logout(request: Request, response: Response):
            with self.authenticated(request) as (db, row):
                db.execute("DELETE FROM sessions WHERE id=%s", (row["id"],))
            response.delete_cookie(self.cookie, path="/", secure=self.secure, httponly=True, samesite="strict")
            return {"ok": True}

        @app.post(prefix + "/password")
        def password(request: Request, body: Password):
            with self.authenticated(request) as (db, row):
                rate.check("password-change", row["username"], 8, 300)
                account = db.execute("SELECT password FROM accounts WHERE username=%s", (row["username"],)).fetchone()
                if not account or not verify(body.current, account["password"]):
                    fail(403, "PASSWORD_INCORRECT", "当前密码错误")
                changed = db.execute("UPDATE accounts SET password=%s WHERE username=%s AND password=%s",
                                     (password_hash(body.new), row["username"], account["password"])).rowcount
                if not changed:
                    fail(409, "PASSWORD_CHANGED", "密码已由其他会话修改")
                db.execute("DELETE FROM sessions WHERE username=%s", (row["username"],))
                if self.audit:
                    self.audit(db, row["username"], "password", row["username"])
            return {"ok": True}
