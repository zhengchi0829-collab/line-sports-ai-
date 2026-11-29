"""Owner-controlled LINE membership. Codes are single-use, stored only as hashes."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import re
import secrets
import time
from datetime import datetime
from html import escape
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

PREFIX = "line-sports-ai:members:v1:"
TZ = ZoneInfo("Asia/Taipei")
CODE = re.compile(r"^HZ-[A-F0-9]{32}$")
DIGEST = re.compile(r"^[a-f0-9]{64}$")
CODE_TTL = 7 * 86400
router = APIRouter()
LOCKED = "🔒 尚未開通會員使用權\n請向管理員索取開通碼，並在此聊天室輸入「開通 HZ-...」。開通後即可使用全部功能。"
UNAVAILABLE = "會員驗證系統暫時無法連線，請稍後再試。"
CLAIM = """
local attempts = redis.call('INCR', KEYS[5])
if attempts == 1 then redis.call('EXPIRE', KEYS[5], 300) end
if attempts > 10 then return 'limited' end
local now = tonumber(ARGV[1])
local status = redis.call('HGET', KEYS[1], 'status')
if status ~= 'issued' then return 'invalid' end
local expires = tonumber(redis.call('HGET', KEYS[1], 'expires') or '0')
if expires <= now then return 'invalid' end
local days = tonumber(redis.call('HGET', KEYS[1], 'days') or '-1')
if days < 0 or days > 3650 then return 'invalid' end
local existing = redis.call('HGET', KEYS[2], 'status')
local existing_expiry = tonumber(redis.call('HGET', KEYS[2], 'expires') or '0')
if existing == 'active' and (existing_expiry == 0 or existing_expiry > now) then
    return 'already'
end
local member_expiry = 0
local fixed = tonumber(redis.call('HGET', KEYS[1], 'member_expires') or '0')
if fixed > 0 then
    if fixed <= now then return 'invalid' end
    member_expiry = fixed
elseif days > 0 then
    member_expiry = now + days * 86400
end
redis.call('HSET', KEYS[1], 'status', 'used', 'used_at', now, 'member', ARGV[2])
redis.call('HSET', KEYS[2], 'status', 'active', 'activated', now,
    'expires', member_expiry, 'code', ARGV[3])
redis.call('ZADD', KEYS[3], now, ARGV[2])
redis.call('ZADD', KEYS[4], now, ARGV[3])
redis.call('DEL', KEYS[5])
return 'ok'
"""
ISSUE = """
if redis.call('EXISTS', KEYS[1]) ~= 0 then return 0 end
redis.call('HSET', KEYS[1], 'status', 'issued', 'created', ARGV[1],
    'expires', ARGV[2], 'days', ARGV[3], 'label', ARGV[4], 'member_expires', ARGV[6])
redis.call('ZADD', KEYS[2], ARGV[1], ARGV[5])
return 1
"""
REVOKE_CODE = """
if redis.call('HGET', KEYS[1], 'status') ~= 'issued' then return 0 end
redis.call('HSET', KEYS[1], 'status', 'revoked')
return 1
"""
REVOKE_MEMBER = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
redis.call('HSET', KEYS[1], 'status', 'revoked')
return 1
"""


SET_EXPIRY = """
if redis.call('HGET', KEYS[1], 'status') ~= 'active' then return 0 end
local expires = tonumber(ARGV[1])
if expires ~= 0 and expires <= tonumber(ARGV[2]) then return 0 end
redis.call('HSET', KEYS[1], 'expires', expires)
return 1
"""


def parse_expiry(value, now=None):
    """Convert an explicit Taiwan local date/time to a UTC epoch."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", str(value)):
        raise ValueError("invalid_datetime")
    expires = int(datetime.fromisoformat(value).replace(tzinfo=TZ).timestamp())
    now = int(time.time()) if now is None else now
    if not now < expires <= now + 3650 * 86400:
        raise ValueError("invalid_expiry")
    return expires


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def enabled():
    # Membership is now required by default. Only an explicit emergency override disables it.
    return os.getenv("MEMBER_ACTIVATION_REQUIRED", "1").strip().lower() not in ("0", "false", "no")


def admin_password():
    return os.getenv("MEMBER_ADMIN_PASSWORD", "").strip()


def valid_admin_password(password):
    return len(password) >= 12


def parse_code(raw):
    raw = str(raw).strip().upper()
    if raw.startswith("開通"):
        raw = raw[2:].strip()
    return raw if CODE.fullmatch(raw) else None


def _decode(value):
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def _mapping(value):
    return {_decode(k): _decode(v) for k, v in (value or {}).items()}


def _text(value):
    return [{"type": "text", "text": value}]


class Membership:
    def __init__(self, redis):
        self.redis = redis

    async def _call(self, method, *args, **kwargs):
        if self.redis is None:
            raise RuntimeError("membership_storage_unavailable")
        return await asyncio.wait_for(getattr(self.redis, method)(*args, **kwargs), timeout=2.5)

    async def is_active(self, user_id):
        if not user_id:
            return False
        info = _mapping(await self._call("hgetall", PREFIX + "member:" + digest(user_id)))
        expires = int(info.get("expires", "0"))
        return info.get("status") == "active" and (expires == 0 or expires > int(time.time()))

    async def issue(self, days, label="", member_expires=0):
        if not isinstance(days, int) or not 0 <= days <= 3650:
            raise ValueError("invalid_duration")
        now = int(time.time())
        if not isinstance(member_expires, int) or (member_expires != 0 and
                (days != 0 or not now < member_expires <= now + 3650 * 86400)):
            raise ValueError("invalid_expiry")
        code = "HZ-" + secrets.token_hex(16).upper()
        ident = digest(code)
        redeem_until = min(now + CODE_TTL, member_expires) if member_expires else now + CODE_TTL
        result = await self._call("eval", ISSUE, 2, PREFIX + "code:" + ident,
                                  PREFIX + "codes", now, redeem_until,
                                  days, str(label)[:80], ident, member_expires)
        if result != 1:
            raise RuntimeError("code_collision")
        return code

    async def claim(self, user_id, code):
        if not user_id or not CODE.fullmatch(code):
            return "invalid"
        user, ident = digest(user_id), digest(code)
        result = await self._call("eval", CLAIM, 5, PREFIX + "code:" + ident,
                                  PREFIX + "member:" + user, PREFIX + "members",
                                  PREFIX + "codes", PREFIX + "attempt:" + user,
                                  int(time.time()), user, ident)
        return _decode(result)

    async def revoke(self, kind, ident):
        if kind not in ("code", "member") or not DIGEST.fullmatch(ident):
            return False
        script = REVOKE_CODE if kind == "code" else REVOKE_MEMBER
        return bool(await self._call("eval", script, 1, PREFIX + kind + ":" + ident))

    async def set_expiry(self, ident, expires):
        now = int(time.time())
        if not DIGEST.fullmatch(ident) or not isinstance(expires, int):
            return False
        if expires != 0 and not now < expires <= now + 3650 * 86400:
            return False
        return bool(await self._call("eval", SET_EXPIRY, 1,
                                    PREFIX + "member:" + ident, expires, now))

    async def list_recent(self, kind, limit=100, offset=0):
        if kind not in ("code", "member"):
            raise ValueError("invalid_kind")
        ids = await self._call("zrevrange", PREFIX + kind + "s", offset, offset + limit - 1)
        if not ids:
            return []
        pipeline = self.redis.pipeline(transaction=False)
        for ident in ids:
            pipeline.hgetall(PREFIX + kind + ":" + _decode(ident))
        rows = await asyncio.wait_for(pipeline.execute(), timeout=3)
        return [(_decode(ident), _mapping(row)) for ident, row in zip(ids, rows) if row]


async def gate_reply(store, raw, user_id):
    """Return a locked/activation response, or None to allow the controller."""
    if not enabled():
        return None
    if not user_id:
        return _text("🔒 請在機器人的 LINE 一對一聊天室開通及使用。")
    if not valid_admin_password(admin_password()):
        return _text(UNAVAILABLE)
    code = parse_code(raw)
    try:
        if code:
            result = await store.claim(user_id, code)
            if result == "ok":
                return _text("✅ 會員開通成功！請點選下方主選單，開始使用完整功能。")
            if result == "already":
                return _text("✅ 你目前已開通使用權，無須再次輸入開通碼。")
            if result == "limited":
                return _text("開通嘗試次數過多，請 5 分鐘後再試。")
            return _text("開通碼無效、已使用或已過期，請向管理員索取新開通碼。")
        if await store.is_active(user_id):
            return None
        return _text(LOCKED)
    except Exception:
        # Storage failures never grant access or expose raw codes/user IDs.
        return _text(UNAVAILABLE)


def _admin_ok(request):
    password = admin_password()
    if not valid_admin_password(password):
        return False
    try:
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Basic ") or len(auth) > 4096:
            return False
        value = base64.b64decode(auth[6:], validate=True).decode("utf-8")
        username, supplied = value.split(":", 1)
        return username == "admin" and hmac.compare_digest(supplied.encode(), password.encode())
    except (ValueError, UnicodeError):
        return False


def _csrf():
    return hmac.new(admin_password().encode(), b"line-sports-members-admin-v1", hashlib.sha256).hexdigest()


def _headers():
    return {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"}


def _denied():
    headers = _headers()
    if not valid_admin_password(admin_password()):
        return HTMLResponse("會員管理後台尚未設定管理員密碼。", status_code=503, headers=headers)
    headers["WWW-Authenticate"] = 'Basic realm="LINE membership admin", charset="UTF-8"'
    return HTMLResponse("請登入會員管理後台。", status_code=401, headers=headers)


def _store(request):
    return Membership(request.app.state.controller.odds.shared_redis)


def _e(value):
    return escape(str(value), quote=True)


def _stamp(raw, permanent=False):
    try:
        value = int(raw or 0)
        if not value:
            return "永久" if permanent else "—"
        return datetime.fromtimestamp(value, TZ).strftime("%Y/%m/%d %H:%M")
    except (ValueError, OverflowError, OSError):
        return "—"


def _form(action, ident="", kind=""):
    return ('<form method="post" action="/admin/members" class="inline">'
            f'<input type="hidden" name="csrf" value="{_csrf()}">'
            f'<input type="hidden" name="action" value="{_e(action)}">'
            f'<input type="hidden" name="kind" value="{_e(kind)}">'
            f'<input type="hidden" name="id" value="{_e(ident)}">')
    

async def _page(request, notice="", issued="", offset=0):
    store = _store(request)
    try:
        codes, members = await asyncio.gather(store.list_recent("code", offset=offset),
                                               store.list_recent("member", offset=offset))
    except Exception:
        return HTMLResponse("會員儲存服務無法使用；未授予任何新權限。", status_code=503, headers=_headers())
    now = int(time.time())
    code_rows = []
    for ident, row in codes:
        status = row.get("status", "")
        expired = status == "issued" and int(row.get("expires", "0")) <= now
        display = "已過期" if expired else {"issued": "未使用", "used": "已開通", "revoked": "已作廢"}.get(status, "未知")
        action = (_form("revoke", ident, "code") + '<button class="secondary">作廢</button></form>'
                  if status == "issued" and not expired else "")
        fixed = int(row.get("member_expires", "0"))
        days = int(row.get("days", "0"))
        duration = _stamp(fixed) if fixed else (f"開通後 {days} 天" if days else "永久")
        code_rows.append(f"<tr><td>{_e(ident[:12])}</td><td>{_e(row.get('label',''))}</td>"
                         f"<td>{display}</td><td>{_stamp(row.get('expires'))}</td><td>{duration}</td><td>{action}</td></tr>")
    member_rows = []
    for ident, row in members:
        status = row.get("status", "")
        expiry = int(row.get("expires", "0"))
        active = status == "active" and (expiry == 0 or expiry > now)
        action = (_form("revoke", ident, "member") + '<button class="secondary">停用</button></form>'
                  if active else "")
        if status == "active":
            action += (_form("set_expiry", ident, "member")
                       + '<label>新到期時間 <input type="datetime-local" name="member_expires" required></label>'
                       + '<button class="secondary">更新期限</button></form>')
            action += (_form("permanent", ident, "member")
                       + '<button class="secondary">改為永久</button></form>')
        display = "使用中" if active else ("已停用" if status == "revoked" else "已到期")
        member_rows.append(f"<tr><td>{_e(ident[:12])}</td><td>{_e(row.get('code','')[:12])}</td>"
                           f"<td>{display}</td><td>{_stamp(expiry, True)}</td><td>{action}</td></tr>")
    new_code = (f'<div class="notice">開通碼（僅此顯示一次）：<p><code>{_e(issued)}</code></p>'
                '請複製後私下交給會員。不要重新整理此頁。</div>' if issued else "")
    message = f'<div class="notice">{_e(notice)}</div>' if notice else ""
    pagination = (f'<a href="/admin/members?offset={max(0, offset-100)}">上一頁</a>　' if offset else "")
    if len(codes) == 100 or len(members) == 100:
        pagination += f'<a href="/admin/members?offset={offset+100}">下一頁</a>'
    html = f"""<!doctype html><html lang="zh-Hant"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hz｜會員管理</title>
<style>
*{{box-sizing:border-box}} body{{font:16px system-ui,sans-serif;background:#07111e;color:#e5eef9;margin:0}}
main{{max-width:1050px;margin:auto;padding:24px}} h1{{margin:0 0 12px;color:#7de5f7}} h2{{font-size:19px}}
section{{background:#102033;border:1px solid #274258;border-radius:12px;padding:20px;margin:18px 0}}
input,select,button{{font:inherit;padding:10px;border-radius:7px;border:1px solid #42617c}}
input,select{{color:#e5eef9;background:#07111e}} button{{background:#17b9d0;color:#07111e;font-weight:bold;cursor:pointer}}
.secondary{{background:#21384f;color:#e5eef9;font-size:13px;padding:6px 12px}} .inline{{display:inline}}
.notice{{padding:15px;background:#163c4b;border-radius:8px;margin:14px 0;overflow-wrap:anywhere}}
code{{font-size:18px;user-select:all}} table{{width:100%;border-collapse:collapse;font-size:14px}}
th,td{{text-align:left;padding:10px 8px;border-bottom:1px solid #29445a}} a{{color:#7de5f7}}
.scroll{{overflow-x:auto}} label{{display:inline-block;margin:8px 8px 8px 0}}
</style><main><h1>Hz 體育 AI｜會員管理</h1>
<p>會員限制：{'已啟用' if enabled() else '尚未啟用（設定完成後開啟）'}　｜　開通碼單次使用、7 天內有效</p>
{message}{new_code}
<section><h2>產生開通碼</h2>{_form("issue")}
<label>使用期限 <select name="days"><option value="fixed">指定日期與時間</option><option value="0">永久（直到停用）</option>
<option value="7">開通後 7 天</option><option value="30">開通後 30 天</option><option value="90">開通後 90 天</option><option value="365">開通後 365 天</option></select></label>
<label>指定到期時間（台灣） <input type="datetime-local" name="member_expires"></label>
<p>選擇指定日期與時間時必須填寫到期時間。其他期限請留空；開通碼最晚在會員到期前失效。</p>
<label>會員備註 <input name="label" maxlength="80" placeholder="例：會員 A"></label>
<button>產生開通碼</button></form></section>
<section><h2>開通碼紀錄</h2><div class="scroll"><table><thead><tr><th>代碼 ID</th><th>備註</th><th>狀態</th><th>兌換期限</th><th>會員使用期限</th><th>操作</th></tr></thead><tbody>{''.join(code_rows) or '<tr><td colspan="6">尚無紀錄</td></tr>'}</tbody></table></div></section>
<section><h2>會員使用權</h2><div class="scroll"><table><thead><tr><th>會員 ID</th><th>開通碼 ID</th><th>狀態</th><th>到期日</th><th>操作</th></tr></thead><tbody>{''.join(member_rows) or '<tr><td colspan="5">尚無會員</td></tr>'}</tbody></table></div></section>
<p>{pagination}</p><p>會員 ID 為不可直接還原的識別碼；不顯示 LINE 原始 ID。</p>
</main></html>"""
    return HTMLResponse(html, headers=_headers())


@router.get("/admin/members", include_in_schema=False)
async def admin_members(request: Request, offset: int = 0):
    if not _admin_ok(request):
        return _denied()
    return await _page(request, offset=max(0, min(offset, 100000)))


def _valid_admin_origin(headers, expected_origin):
    """Accept a same-origin browser form even when its Origin is opaque.

    Referrer-Policy: no-referrer on the old page can cause Origin: null.
    Explicit cross-origin requests still fail, and the secret CSRF token
    and administrator authentication are always required separately.
    """
    origin = headers.get("origin")
    site = headers.get("sec-fetch-site", "").lower()
    if site in ("cross-site", "same-site"):
        return False
    if origin == expected_origin:
        return True
    if origin not in (None, "", "null"):
        return False
    return site == "same-origin"


@router.post("/admin/members", include_in_schema=False)
async def admin_members_action(request: Request):
    if not _admin_ok(request):
        return _denied()
    expected_origin = os.getenv("MEMBER_ADMIN_ORIGIN", "https://line-sports-ai-bot.onrender.com").rstrip("/")
    if not _valid_admin_origin(request.headers, expected_origin):
        return HTMLResponse("不允許的請求來源。請從正式會員管理後台重新開啟頁面後再操作。", status_code=403, headers=_headers())
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        return HTMLResponse("不支援的表單格式。", status_code=400, headers=_headers())
    body = await request.body()
    if len(body) > 4096:
        return HTMLResponse("表單過大。", status_code=413, headers=_headers())
    try:
        form = parse_qs(body.decode("utf-8"), max_num_fields=10)
        get = lambda key: form.get(key, [""])[0]
        if not hmac.compare_digest(get("csrf").encode(), _csrf().encode()):
            return HTMLResponse("表單驗證失敗。", status_code=403, headers=_headers())
        store = _store(request)
        if get("action") == "issue":
            duration = get("days")
            selected = get("member_expires")
            if duration == "fixed":
                code = await store.issue(0, get("label"), member_expires=parse_expiry(selected))
            else:
                if selected:
                    raise ValueError("conflicting_duration")
                code = await store.issue(int(duration), get("label"))
            return await _page(request, notice="開通碼已建立。", issued=code)
        if get("action") in ("set_expiry", "permanent"):
            expiry = parse_expiry(get("member_expires")) if get("action") == "set_expiry" else 0
            ok = await store.set_expiry(get("id"), expiry)
            return await _page(request, notice="會員期限已更新。" if ok else "未變更會員期限。")
        if get("action") == "revoke":
            ok = await store.revoke(get("kind"), get("id"))
            return await _page(request, notice="使用權已停用／開通碼已作廢。" if ok else "未變更紀錄。")
        return HTMLResponse("未知操作。", status_code=400, headers=_headers())
    except ValueError:
        return HTMLResponse("表單資料不正確。", status_code=400, headers=_headers())
    except Exception:
        return HTMLResponse("會員管理操作未能確認完成，請重新登入查核。", status_code=503, headers=_headers())
