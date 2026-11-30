import hashlib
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


class Sessions:
    def __init__(self, db, cookie, secure, audit=None):
        self.db = db
        self.cookie = cookie
        self.secure = secure
        self.audit = audit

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
        @app.post(prefix + "/login")
        def login(body: Login, request: Request, response: Response):
            peer = request.client.host if request.client else "unknown"
            rate.check("login-ip", peer, 25, 300)
            rate.check("login-account", body.username.casefold(), 12, 300)
            with self.db() as db:
                account = db.execute("SELECT * FROM accounts WHERE username=%s", (body.username,)).fetchone()
                if not verify(body.password, account["password"] if account else None) or not account:
                    fail(401, "LOGIN_FAILED", "账户或密码错误")
                now = time.time()
                value, csrf = secret(), secret()
                db.execute("DELETE FROM sessions WHERE expires<=%s", (now,))
                db.execute("INSERT INTO sessions VALUES (%s,%s,%s,%s)",
                           (fingerprint(value), body.username, csrf, now + 43200))
                if self.audit:
                    self.audit(db, body.username, "login", body.username)
            response.set_cookie(self.cookie, value, httponly=True, secure=self.secure, samesite="strict",
                                max_age=43200, path="/")
            return {"username": body.username, "csrf": csrf}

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
