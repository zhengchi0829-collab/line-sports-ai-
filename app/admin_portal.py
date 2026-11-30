"""Session-based owner authentication for the membership portal."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from html import escape
from fastapi.responses import HTMLResponse, RedirectResponse

PREFIX = "line-sports-ai:members:v1:admin:"
COOKIE = "__Secure-hz_admin"
TTL = 8 * 3600
USERNAME = re.compile(r"^[A-Za-z0-9_.-]{3,40}$")
TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")
RATE = """local n=redis.call('INCR',KEYS[1]); if n==1 then redis.call('EXPIRE',KEYS[1],300) end; return n"""
CHANGE = """
local current=redis.call('HGET',KEYS[1],'version')
if (current or '') ~= ARGV[1] then return 0 end
redis.call('HSET',KEYS[1],'username',ARGV[2],'salt',ARGV[3],'hash',ARGV[4],'version',ARGV[5])
return 1
"""


def secret():
    return os.getenv("MEMBER_ADMIN_PASSWORD", "").strip()


def headers():
    return {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"}


def _redis(request):
    redis = request.app.state.controller.odds.shared_redis
    if redis is None:
        raise RuntimeError("admin_storage_unavailable")
    return redis


async def call(request, method, *args, **kwargs):
    return await asyncio.wait_for(getattr(_redis(request), method)(*args, **kwargs), timeout=3)


def dec(value):
    return value.decode() if isinstance(value, bytes) else str(value)


def hashed(value):
    return hashlib.sha256(value.encode()).hexdigest()


def equal(a, b):
    return hmac.compare_digest(str(a).encode(), str(b).encode())


def _derive(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600000).hex()


async def credentials(request):
    record = {dec(k): dec(v) for k, v in (await call(request, "hgetall", PREFIX+"credentials")).items()}
    if record:
        if not all(record.get(k) for k in ("username", "salt", "hash", "version")):
            raise RuntimeError("invalid_credentials_record")
        return record
    # First-time migration: retain the owner's existing Render password.
    password = secret()
    if len(password) < 12:
        raise RuntimeError("admin_password_not_configured")
    username = os.getenv("MEMBER_ADMIN_USERNAME", "admin").strip()
    if not USERNAME.fullmatch(username):
        raise RuntimeError("invalid_admin_username")
    return {"username": username, "version": "",
            "bootstrap_version": hmac.new(password.encode(), b"hz-admin-bootstrap-v2", hashlib.sha256).hexdigest()}


def version(record):
    return record["version"] or record["bootstrap_version"]


async def verify(record, username, password):
    if not isinstance(password, str) or len(password) > 256:
        return False
    if record["version"]:
        derived = await asyncio.to_thread(_derive, password, record["salt"])
        return equal(derived, record["hash"]) and equal(username, record["username"])
    return equal(username, record["username"]) and equal(password, secret())


def cookie_token(request):
    token = request.cookies.get(COOKIE, "")
    return token if TOKEN.fullmatch(token) else ""


def csrf(request):
    token = cookie_token(request)
    return hmac.new(secret().encode(), ("hz-admin-csrf:"+token).encode(), hashlib.sha256).hexdigest()


async def session(request):
    token = cookie_token(request)
    if not token or len(secret()) < 12:
        return None
    raw = await call(request, "get", PREFIX+"session:"+hashed(token))
    if not raw:
        return None
    record = await credentials(request)
    return record if equal(dec(raw), version(record)) else None


async def start_session(request, record, url="/admin/members"):
    token = secrets.token_urlsafe(32)
    if not await call(request, "set", PREFIX+"session:"+hashed(token), version(record), ex=TTL):
        raise RuntimeError("session_write_failed")
    response = RedirectResponse(url, status_code=303, headers=headers())
    response.set_cookie(COOKIE, token, max_age=TTL, httponly=True, secure=True, samesite="strict", path="/admin")
    return response


async def logout(request):
    token = cookie_token(request)
    if token:
        await call(request, "delete", PREFIX+"session:"+hashed(token))
    response = RedirectResponse("/admin/login", status_code=303, headers=headers())
    response.delete_cookie(COOKIE, path="/admin", secure=True, httponly=True, samesite="strict")
    return response


async def change_credentials(request, record, current, username, new_password):
    if not USERNAME.fullmatch(username) or not 12 <= len(new_password) <= 256:
        return False
    if not await verify(record, record["username"], current):
        return False
    salt = secrets.token_hex(16)
    value = await asyncio.to_thread(_derive, new_password, salt)
    updated = await call(request, "eval", CHANGE, 1, PREFIX+"credentials",
                         record["version"], username, salt, value, secrets.token_hex(32))
    return updated == 1


async def audit(request, action, target=""):
    """Bounded audit trail, never store passwords, codes, or raw LINE IDs."""
    try:
        entry = json.dumps({"time": int(time.time()), "action": str(action)[:80], "target": str(target)[:32]}, ensure_ascii=False)
        redis = _redis(request)
        pipe = redis.pipeline(transaction=True)
        pipe.lpush(PREFIX+"audit", entry)
        pipe.ltrim(PREFIX+"audit", 0, 499)
        await asyncio.wait_for(pipe.execute(), timeout=2)
    except Exception:
        # Audit storage failure is surfaced by the audit page, not an auth bypass.
        return False
    return True


async def audit_rows(request):
    return [json.loads(dec(x)) for x in await call(request, "lrange", PREFIX+"audit", 0, 99)]


async def allow_login_attempt(request):
    return int(await call(request, "eval", RATE, 1, PREFIX+"login-rate")) <= 20


def login_page(message="", status=200):
    msg = '<div class="error">'+escape(message)+'</div>' if message else ""
    return HTMLResponse("""<!doctype html><html lang="zh-Hant"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hz SPORTS AI | 安全登入</title><style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:20px;background:radial-gradient(ellipse at 50% 0,#15374a,#07111e 65%);color:#e5eef9;font:15px system-ui}
main{width:min(100%,420px);padding:36px;background:#101f30;border:1px solid #30516a;border-radius:20px;box-shadow:0 25px 80px #0007}
.brand{color:#6ce5f4;letter-spacing:.15em;font-weight:800;font-size:24px}h1{font-size:22px;margin:25px 0 8px}p{color:#a4b9ca}
label{display:block;margin:18px 0 7px;color:#c2d7e9}input,button{width:100%;padding:13px;border-radius:9px;font:inherit}
input{background:#07111e;border:1px solid #35526a;color:white}button{margin-top:22px;border:0;background:#40d2e4;color:#07111e;font-weight:800;cursor:pointer}
.error{padding:12px;background:#48252d;border-radius:8px;color:#ffd0d5}.foot{font-size:12px;text-align:center;margin-top:24px}
</style><main><div class="brand">Hz SPORTS AI</div><p>ADMIN PORTAL</p><h1>會員管理中心</h1><p>請使用管理員帳號登入。</p>"""+msg+"""
<form method="post" action="/admin/login"><label for="username">管理員帳號</label>
<input id="username" name="username" autocomplete="username" maxlength="40" required autofocus>
<label for="password">管理員密碼</label><input id="password" type="password" name="password" autocomplete="current-password" maxlength="256" required>
<button>安全登入</button></form><p class="foot">管理員專用 · 安全工作階段 8 小時</p></main></html>""", status_code=status, headers=headers())
