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
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from . import admin_portal as portal

PREFIX = "line-sports-ai:members:v1:"
TZ = ZoneInfo("Asia/Taipei")
CODE = re.compile(r"^HZ-[A-F0-9]{32}$")
DIGEST = re.compile(r"^[a-f0-9]{64}$")
CODE_TTL = 7 * 86400
router = APIRouter()
LOCKED = "🔒 尚未開通會員使用權\n請聯繫管理員開通，或輸入開通碼「開通 HZ-...」。"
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
    'expires', member_expiry, 'code', ARGV[3], 'label', redis.call('HGET', KEYS[1], 'label') or '')
redis.call('ZADD', KEYS[3], now, ARGV[2])
redis.call('ZADD', KEYS[4], now, ARGV[3])
redis.call('DEL', KEYS[5])
redis.call('ZREM', KEYS[6], ARGV[2])
return 'ok'
"""
REGISTER_PENDING = """
local status=redis.call('HGET',KEYS[1],'status')
if status and status ~= 'pending' then return 0 end
local fresh=0
if not status then
    redis.call('HSET',KEYS[1],'status','pending','first_seen',ARGV[1],'expires',0)
    fresh=1
end
redis.call('HSET',KEYS[1],'last_seen',ARGV[1])
redis.call('ZADD',KEYS[2],ARGV[1],ARGV[2])
redis.call('ZADD',KEYS[3],ARGV[1],ARGV[2])
return fresh
"""
APPROVE_PENDING = """
if redis.call('HGET',KEYS[1],'status') ~= 'pending' then return 0 end
local expires=tonumber(ARGV[2])
if expires ~= 0 and expires <= tonumber(ARGV[1]) then return 0 end
redis.call('HSET',KEYS[1],'status','active','activated',ARGV[1],'expires',expires,'code','','label',ARGV[4])
redis.call('ZADD',KEYS[2],ARGV[1],ARGV[3])
redis.call('ZREM',KEYS[3],ARGV[3])
return 1
"""
SET_DISPLAY_NAME = """
if redis.call('EXISTS',KEYS[1]) ~= 1 then return 0 end
redis.call('HSET',KEYS[1],'display_name',ARGV[1])
return 1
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
    return len(password) >= 8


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
        result = await self._call("eval", CLAIM, 6, PREFIX + "code:" + ident,
                                  PREFIX + "member:" + user, PREFIX + "members",
                                  PREFIX + "codes", PREFIX + "attempt:" + user, PREFIX + "pending",
                                  int(time.time()), user, ident)
        return _decode(result)

    async def register_pending(self, user_id, profile_loader=None):
        if not user_id:
            return
        ident = digest(user_id)
        new = await self._call("eval", REGISTER_PENDING, 3, PREFIX+"member:"+ident,
                               PREFIX+"members", PREFIX+"pending", int(time.time()), ident)
        if new == 1 and profile_loader is not None:
            try:
                name = await asyncio.wait_for(profile_loader(user_id), timeout=1.5)
                if isinstance(name, str) and name.strip():
                    await self._call("eval", SET_DISPLAY_NAME, 1, PREFIX+"member:"+ident, name.strip()[:80])
            except Exception:
                # Registration already succeeded, so a profile error cannot block it.
                pass

    async def approve_pending(self, ident, expires, label=""):
        now = int(time.time())
        if not DIGEST.fullmatch(ident) or not isinstance(expires, int):
            return False
        if expires != 0 and not now < expires <= now + 3650 * 86400:
            return False
        return bool(await self._call("eval", APPROVE_PENDING, 3, PREFIX+"member:"+ident,
                                     PREFIX+"members", PREFIX+"pending", now, expires, ident,
                                     str(label).strip()[:80]))

    async def list_pending(self, limit=100, offset=0):
        ids = await self._call("zrevrange", PREFIX+"pending", offset, offset+limit-1)
        if not ids:
            return []
        pipe = self.redis.pipeline(transaction=False)
        for ident in ids:
            pipe.hgetall(PREFIX+"member:"+_decode(ident))
        rows = await asyncio.wait_for(pipe.execute(), timeout=3)
        return [(_decode(ident), row) for ident, raw in zip(ids, rows)
                if (row := _mapping(raw)).get("status") == "pending"]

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

    async def record_use(self, user_id):
        try:
            key = PREFIX + "member:" + digest(user_id)
            script = """
if redis.call('HGET',KEYS[1],'status') ~= 'active' then return 0 end
local expiry=tonumber(redis.call('HGET',KEYS[1],'expires') or '0')
if expiry ~= 0 and expiry <= tonumber(ARGV[1]) then return 0 end
redis.call('HINCRBY',KEYS[1],'uses',1)
redis.call('HSET',KEYS[1],'last_used',ARGV[1])
return 1
"""
            await asyncio.wait_for(self.redis.eval(script, 1, key, int(time.time())), timeout=.4)
        except Exception:
            pass

    async def restore(self, ident):
        if not DIGEST.fullmatch(ident):
            return False
        script = """
local state=redis.call('HGET',KEYS[1],'status')
if state ~= 'revoked' then return 0 end
local expiry=tonumber(redis.call('HGET',KEYS[1],'expires') or '0')
if expiry ~= 0 and expiry <= tonumber(ARGV[1]) then return 0 end
redis.call('HSET',KEYS[1],'status','active')
return 1
"""
        return bool(await self._call("eval", script, 1, PREFIX+"member:"+ident, int(time.time())))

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


async def gate_reply(store, raw, user_id, profile_loader=None):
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
            if isinstance(store, Membership):
                await store.register_pending(user_id, profile_loader)
            return _text("開通碼無效、已使用或已過期，請向管理員索取新開通碼。")
        if await store.is_active(user_id):
            if isinstance(store, Membership):
                await store.record_use(user_id)
            return None
        if isinstance(store, Membership):
            await store.register_pending(user_id, profile_loader)
        return _text(LOCKED + "\n申請識別碼：" + digest(user_id)[:12].upper() + "\n若首次使用，系統會登記會員識別碼與可取得的 LINE 顯示名稱，供管理員審核。")
    except Exception:
        # Storage failures never grant access or expose raw codes/user IDs.
        return _text(UNAVAILABLE)


def _headers():
    return portal.headers()


def _denied():
    return RedirectResponse("/admin/login", status_code=303, headers=_headers())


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


def _form(request, action, ident="", kind=""):
    return ('<form method="post" action="/admin/members" class="inline">'
            f'<input type="hidden" name="csrf" value="{portal.csrf(request)}">'
            f'<input type="hidden" name="action" value="{_e(action)}">'
            f'<input type="hidden" name="kind" value="{_e(kind)}">'
            f'<input type="hidden" name="id" value="{_e(ident)}">')
    

def _issued_fallback(issued):
    codes = [issued] if isinstance(issued, str) else issued
    return HTMLResponse('<!doctype html><html lang="zh-Hant"><meta charset="utf-8">'
        '<h1>已產生開通碼</h1><p>後台列表暫時無法讀取。請先私下保存以下開通碼，勿重新送出表單。</p>'
        + "".join("<p><code>"+_e(code)+"</code></p>" for code in codes)
        + '<a href="/admin/members">返回後台</a></html>', headers=_headers())


async def _page(request, notice="", issued="", offset=0, q=""):
    store = _store(request)
    try:
        codes, members = await asyncio.gather(store.list_recent("code", offset=offset),
                                               store.list_recent("member", offset=offset))
    except Exception:
        return _issued_fallback(issued) if issued else HTMLResponse("會員儲存服務無法使用。", status_code=503, headers=_headers())
    now = int(time.time())
    try:
        all_members = await store.list_recent("member", limit=1000)
        all_codes = await store.list_recent("code", limit=1000)
        total = int(await store._call("zcard", PREFIX+"members"))
        pending_total = int(await store._call("zcard", PREFIX+"pending"))
        pending_rows = await store.list_pending(limit=1000 if q else 100, offset=0 if q else offset)
        code_total = int(await store._call("zcard", PREFIX+"codes"))
        audits = await portal.audit_rows(request)
        account = await portal.session(request)
    except Exception:
        return _issued_fallback(issued) if issued else HTMLResponse("會員管理資料暫時無法讀取。", status_code=503, headers=_headers())
    labels = {ident: row.get("label", "") for ident, row in all_codes}
    def matches(ident, row):
        haystack = " ".join((ident, row.get("label",""), row.get("display_name",""), labels.get(row.get("code",""),""), row.get("code","")))
        return not q or q.casefold() in haystack.casefold()
    if q:
        codes = [(i,r) for i,r in all_codes if matches(i,r)][:100]
        members = [(i,r) for i,r in all_members if matches(i,r)][:100]
        pending_rows = [(i,r) for i,r in pending_rows if matches(i,r)][:100]
    active_count = sum(r.get("status")=="active" and (not int(r.get("expires","0")) or int(r["expires"])>now) for _,r in all_members)
    expiring_count = sum(r.get("status")=="active" and now<int(r.get("expires","0"))<=now+7*86400 for _,r in all_members)
    expired_count = sum(r.get("status")=="active" and 0<int(r.get("expires","0"))<=now for _,r in all_members)
    suffix = "（最近1000筆）" if total>1000 else ""
    audit_html = "".join(f"<tr><td>{_stamp(a.get('time'))}</td><td>{_e(a.get('action'))}</td><td>{_e(a.get('target'))}</td></tr>" for a in audits)
    code_rows = []
    for ident, row in codes:
        status = row.get("status", "")
        expired = status == "issued" and int(row.get("expires", "0")) <= now
        display = "已過期" if expired else {"issued": "未使用", "used": "已開通", "revoked": "已作廢"}.get(status, "未知")
        action = (_form(request, "revoke", ident, "code") + '<button class="secondary">作廢</button></form>'
                  if status == "issued" and not expired else "")
        fixed = int(row.get("member_expires", "0"))
        days = int(row.get("days", "0"))
        duration = _stamp(fixed) if fixed else (f"開通後 {days} 天" if days else "永久")
        code_rows.append(f"<tr><td>{_e(ident[:12])}</td><td>{_e(row.get('label',''))}</td>"
                         f"<td>{display}</td><td>{_stamp(row.get('expires'))}</td><td>{duration}</td><td>{action}</td></tr>")
    pending_html = []
    for ident, row in pending_rows:
        action = (_form(request, "approve", ident, "member")
                  + '<label>到期時間（台灣） <input type="datetime-local" name="member_expires" required></label>'
                  + '<label>備註 <input name="label" maxlength="80" placeholder="選填"></label>'
                  + '<button>直接開通</button></form>')
        action += (_form(request, "approve_permanent", ident, "member")
                   + '<button class="secondary">永久開通</button></form>')
        pending_html.append(f"<tr><td>{_e(row.get('display_name') or '未取得名稱')}<small>{_e(ident[:12].upper())}</small></td>"
                            f"<td>{_stamp(row.get('first_seen'))}</td><td>{_stamp(row.get('last_seen'))}</td><td>{action}</td></tr>")
    member_rows = []
    for ident, row in members:
        if row.get("status") == "pending":
            continue
        status = row.get("status", "")
        expiry = int(row.get("expires", "0"))
        active = status == "active" and (expiry == 0 or expiry > now)
        action = (_form(request, "revoke", ident, "member") + '<button class="secondary">停用</button></form>'
                  if active else "")
        if status == "active":
            action += (_form(request, "set_expiry", ident, "member")
                       + '<label>新到期時間 <input type="datetime-local" name="member_expires" required></label>'
                       + '<button class="secondary">更新期限</button></form>')
            action += (_form(request, "permanent", ident, "member")
                       + '<button class="secondary">改為永久</button></form>')
        if status == "revoked" and (not expiry or expiry > now):
            action += _form(request, "restore", ident, "member") + '<button class="secondary">恢復權限</button></form>'
        display = "使用中" if active else ("已停用" if status == "revoked" else "已到期")
        label = row.get("label") or labels.get(row.get("code",""), "") or row.get("display_name","")
        member_rows.append(f"<tr><td>{_e(label or '未命名')}<small>{_e(ident[:12])}</small></td><td>{_e(row.get('code','')[:12] or '直接開通')}</td>"
                           f"<td>{display}</td><td>{_stamp(expiry, True)}</td><td>{_stamp(row.get('last_used'))}<small>{_e(row.get('uses','0'))} 次</small></td><td>{action}</td></tr>")
    issued_codes = [issued] if isinstance(issued, str) else issued
    new_code = ('<div class="notice">開通碼（僅此顯示一次）：' +
                "".join(f"<p><code>{_e(code)}</code></p>" for code in issued_codes) +
                '請複製後私下交給會員。不要重新整理此頁。</div>' if issued else "")
    message = f'<div class="notice">{_e(notice)}</div>' if notice else ""
    pagination = (f'<a href="/admin/members?offset={max(0, offset-100)}">上一頁</a>　' if offset else "")
    if len(codes) == 100 or len(members) == 100 or len(pending_rows) == 100:
        pagination += f'<a href="/admin/members?offset={offset+100}">下一頁</a>'
    html = f"""<!doctype html><html lang="zh-Hant"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hz｜會員管理</title>
<style>
*{{box-sizing:border-box}}
html{{scroll-behavior:smooth;scroll-padding-top:22px;color-scheme:dark}}
body{{font:15px system-ui,sans-serif;background:#050b16;color:#e3edf9;margin:0;min-height:100vh;background-image:radial-gradient(ellipse at 90% 0%,#10344980,transparent 45%),radial-gradient(ellipse at 25% 95%,#12366955,transparent 50%),linear-gradient(#55c7ff09 1px,transparent 1px),linear-gradient(90deg,#55c7ff09 1px,transparent 1px);background-size:auto,auto,36px 36px,36px 36px;background-attachment:fixed}}
.shell{{display:grid;grid-template-columns:240px minmax(0,1fr);min-height:100vh}}
.sidebar{{position:sticky;top:0;height:100dvh;overflow:auto;padding:28px 15px;border-right:1px solid #20405a;background:linear-gradient(160deg,#102033f5,#07111ef5 65%);box-shadow:8px 0 45px #0003}}
.brand{{padding:0 9px 25px;border-bottom:1px solid #294158;margin-bottom:23px}}
.brand-mark{{font-size:32px;line-height:1;font-weight:900;letter-spacing:-2px;color:#76f1ff;text-shadow:0 0 22px #26e2ff80}}
.brand strong{{display:block;margin-top:12px;letter-spacing:.12em;font-size:13px;color:#e5f5ff}}
.brand small{{letter-spacing:.16em;font-size:10px;color:#7e9bb4}}
.nav-label{{font-size:10px;letter-spacing:.19em;color:#7895b1;padding:0 10px;margin:18px 0 8px}}
nav{{display:flex;flex-direction:column;gap:7px}}
nav a{{display:flex;align-items:center;gap:10px;padding:13px 10px;border:1px solid transparent;border-radius:8px;color:#b9cde0;text-decoration:none;font-weight:600;transition:background .2s,border-color .2s,color .2s}}
nav a:hover,nav a:focus-visible{{background:#1b3850;border-color:#49d7ec65;color:#a9f6ff}}
nav a .nav-icon{{width:24px;text-align:center;color:#70e7f7;font-size:17px}}
.side-note{{margin:24px 9px;color:#7794ad;font-size:11px;line-height:1.7}}
main{{width:100%;max-width:1600px;min-width:0;margin:auto;padding:32px clamp(18px,3vw,48px)}}
h1{{margin:0;color:#e9f7ff;font-size:clamp(22px,2.4vw,32px);letter-spacing:.02em}}h2{{font-size:18px;margin-top:0;color:#dbf4ff}}
.top{{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap;margin-bottom:25px}}
.eyebrow{{color:#59d9ee;font-size:11px;font-weight:700;letter-spacing:.22em;margin-bottom:9px}}
.account{{padding:10px 14px;border:1px solid #28445e;border-radius:10px;background:#0b1929}}
section,.stat{{position:relative;isolation:isolate;overflow:hidden;background:linear-gradient(135deg,#12263be8,#0b182ae8);border:1px solid #29445b;border-radius:13px;box-shadow:0 12px 32px #0003}}
section{{padding:22px;margin:20px 0;scroll-margin-top:18px}}
section::before,.stat::before{{content:"";position:absolute;top:0;left:0;right:0;height:1px;background:linear-gradient(90deg,transparent,#64e4f79c,transparent);pointer-events:none}}
section:target{{border-color:#59d9ee;box-shadow:0 0 0 1px #59d9ee35,0 0 24px #12c4ee15}}
.stats{{display:grid;grid-template-columns:repeat(auto-fit,minmax(142px,1fr));gap:12px}}
.stat{{padding:18px;color:#9db7cb;font-size:13px}}
.stat strong{{display:block;font-size:32px;color:#a1f3ff;margin-top:8px;font-variant-numeric:tabular-nums}}
.stat:first-child{{border-color:#bb8a3e80}}.stat:first-child strong{{color:#ffd18a}}
.stat::after{{content:"";position:absolute;inset:0;z-index:-1;pointer-events:none;background:linear-gradient(112deg,transparent 30%,#5fdfff13 48%,transparent 64%);transform:translateX(-110%);animation:sweep 8s ease-in-out infinite}}
.stat:nth-child(2)::after{{animation-delay:1s}}.stat:nth-child(3)::after{{animation-delay:2s}}.stat:nth-child(4)::after{{animation-delay:3s}}
@keyframes sweep{{0%,25%{{transform:translateX(-110%)}}60%,100%{{transform:translateX(110%)}}}}
input,select,button{{font:inherit;padding:10px;border-radius:8px;border:1px solid #34516a;max-width:100%}}
input,select{{color:#e5eef9;background:#081322}}input:focus,select:focus{{outline:2px solid #63d9ea;outline-offset:1px}}
button{{background:linear-gradient(120deg,#79eaf5,#1fb6d7);color:#061522;font-weight:800;cursor:pointer;box-shadow:0 0 14px #36cfe51c;transition:filter .2s}}button:hover{{filter:brightness(1.15)}}button:focus-visible{{outline:2px solid #fff;outline-offset:2px}}
.secondary{{background:#20374f;color:#e0eef9;font-size:13px;padding:7px 12px;box-shadow:none}}.inline{{display:inline}}
.notice{{padding:15px;background:#123d4c;border:1px solid #41cbe766;border-radius:9px;margin:14px 0;overflow-wrap:anywhere}}
code{{font-size:18px;user-select:all}}table{{width:100%;border-collapse:collapse;font-size:14px}}
th,td{{text-align:left;padding:12px 9px;border-bottom:1px solid #29445a;vertical-align:middle}}
th{{background:#102338;color:#92d9eb;font-size:12px;white-space:nowrap}}tbody tr:hover{{background:#60cfff08}}
a{{color:#7de5f7}}.scroll{{overflow-x:auto}}label{{display:inline-block;margin:8px 8px 8px 0}}
small{{display:block;color:#91abc2;margin-top:4px}}p{{line-height:1.65}}.footnote{{color:#8ba7bd;font-size:12px}}
details summary{{cursor:pointer;color:#9fe6f4;font-weight:700;padding:7px 0}}details[open] summary{{margin-bottom:12px}}
.mobile-toggle{{display:none}}
@media(max-width:850px){{.shell{{grid-template-columns:185px minmax(0,1fr)}}.sidebar{{padding:20px 9px}}main{{padding:22px 16px}}nav a{{padding:12px 7px;font-size:13px}}.brand strong{{font-size:11px}}}}
@media(max-width:620px){{.shell{{grid-template-columns:76px minmax(0,1fr)}}.sidebar{{padding:16px 5px}}.brand{{padding:0 4px 15px;text-align:center}}.brand-mark{{font-size:26px}}.brand strong,.brand small,.nav-label,.side-note{{display:none}}nav a{{flex-direction:column;gap:5px;text-align:center;font-size:10px;line-height:1.2;padding:10px 2px}}.nav-icon{{font-size:18px}}main{{padding:16px 10px}}section{{padding:13px}}.stats{{grid-template-columns:repeat(2,minmax(0,1fr));gap:7px}}.stat{{padding:12px}}.stat strong{{font-size:25px}}.top{{gap:10px}}.account{{font-size:12px}}h1{{font-size:20px}}th,td{{padding:9px 7px}}}}
@media(prefers-reduced-motion:reduce){{html{{scroll-behavior:auto}}.stat::after{{animation:none}}*{{transition:none!important}}}}

/* Neon command center — decorative layers never intercept interaction. */
body{{isolation:isolate}}
body::before,body::after{{content:"";position:fixed;inset:0;pointer-events:none;z-index:-1}}
body::before{{inset:-15%;background:radial-gradient(ellipse at 22% 32%,#00d9ff25,transparent 35%),radial-gradient(ellipse at 74% 66%,#4e46ff27,transparent 38%),radial-gradient(ellipse at 82% 8%,#00ffba12,transparent 32%);animation:aurora-drift 19s ease-in-out infinite alternate;will-change:transform}}
body::after{{background:repeating-linear-gradient(0deg,transparent 0px,transparent 79px,#73dfff0b 80px,#73dfff0b 81px);animation:grid-drift 14s linear infinite}}
@keyframes aurora-drift{{from{{transform:translate3d(-3%,2%,0) scale(1)}}to{{transform:translate3d(5%,-4%,0) scale(1.09)}}}}
@keyframes grid-drift{{from{{transform:translateY(-81px)}}to{{transform:translateY(0)}}}}
.sidebar{{z-index:2;isolation:isolate;border-right-color:#36dfff55;box-shadow:5px 0 34px #00d9ff0d,12px 0 40px #0005}}
.sidebar::after{{content:"";position:absolute;right:0;top:0;bottom:0;width:2px;background:linear-gradient(180deg,transparent 4%,#40dfff 20%,#b2faff 24%,transparent 39%);background-size:100% 200%;animation:rail-flow 6s linear infinite;pointer-events:none}}
@keyframes rail-flow{{from{{background-position:0 100%}}to{{background-position:0 -100%}}}}
.brand-mark{{display:inline-block;position:relative;text-shadow:0 0 8px #4ef2ffbb,0 0 30px #14a6ff88;animation:brand-breathe 4.5s ease-in-out infinite}}
@keyframes brand-breathe{{0%,100%{{opacity:.87}}50%{{opacity:1}}}}
nav a{{position:relative;overflow:hidden;isolation:isolate;transition:transform .18s,background .2s,border-color .2s,color .2s,box-shadow .2s}}
nav a::after{{content:"";position:absolute;inset:0;pointer-events:none;background:linear-gradient(115deg,transparent 18%,#77e9ff25 50%,transparent 78%);transform:translateX(-125%);transition:transform .55s}}
nav a:hover,nav a:focus-visible{{transform:translateX(3px);box-shadow:inset 3px 0 #59e7ff,0 0 14px #00cfff1c}}
nav a:hover::after,nav a:focus-visible::after{{transform:translateX(125%)}}
nav a:active{{transform:translateX(1px)}}
.top{{position:relative;padding:18px 0 24px;border-bottom:1px solid #2a8ba64d}}
.top::after{{content:"";position:absolute;left:0;bottom:-1px;width:34%;height:2px;background:linear-gradient(90deg,transparent,#6eefff,transparent);animation:header-scan 5s ease-in-out infinite alternate;pointer-events:none}}
@keyframes header-scan{{from{{transform:translateX(0)}}to{{transform:translateX(194%)}}}}
h1{{text-shadow:0 0 28px #44ddff22}}
section,.stat{{border-color:#2b566c;background:linear-gradient(135deg,#142e45ef,#091627f0);box-shadow:0 10px 30px #0005,0 0 16px #11d0ff0b}}
section::before,.stat::before{{height:2px;background:linear-gradient(90deg,#26dbff8f,transparent 25%,#5fe6ffb5 52%,transparent 80%,#7d77ff8c);background-size:200% 100%;animation:edge-stream 9s linear infinite}}
@keyframes edge-stream{{from{{background-position:0 0}}to{{background-position:200% 0}}}}
section{{transition:border-color .25s,box-shadow .25s}}
section:hover{{border-color:#3e819a;box-shadow:0 12px 30px #0005,0 0 20px #00ceff12}}
section:target{{border-color:#5beaff;box-shadow:0 0 0 1px #59d9ee55,0 0 32px #12c4ee24}}
section h2{{display:flex;align-items:center;gap:10px}}
section h2::before{{content:"";width:4px;height:19px;border-radius:3px;background:#58eaff;box-shadow:0 0 12px #29d9ffbb;flex:none}}
.stat{{transition:transform .2s,border-color .2s,box-shadow .2s}}
.stat:hover{{transform:translateY(-3px);border-color:#69dcf8;box-shadow:0 8px 25px #0006,0 0 23px #00d6ff23}}
.stat strong{{text-shadow:0 0 15px #55dcff48}}
.stat::after{{z-index:1;background:linear-gradient(110deg,transparent 28%,#80eaff06 40%,#b1f3ff22 49%,#80eaff06 58%,transparent 72%);animation:sweep 5.8s ease-in-out infinite}}
.stat:nth-child(2)::after{{animation-delay:.65s}}.stat:nth-child(3)::after{{animation-delay:1.3s}}.stat:nth-child(4)::after{{animation-delay:1.95s}}.stat:nth-child(5)::after{{animation-delay:2.6s}}.stat:nth-child(6)::after{{animation-delay:3.25s}}
#pending::after{{content:"";position:absolute;top:0;left:0;width:100%;height:100%;pointer-events:none;z-index:1;background:linear-gradient(105deg,transparent 40%,#64e6ff09 49%,#64e6ff03 53%,transparent 62%);animation:panel-scan 10s ease-in-out infinite}}
@keyframes panel-scan{{0%,40%{{transform:translateX(-100%)}}75%,100%{{transform:translateX(100%)}}}}
button{{position:relative;overflow:hidden;isolation:isolate;transition:transform .16s,filter .2s,box-shadow .2s;box-shadow:0 0 10px #00deff28,inset 0 1px #d1fbff8c}}
button::after{{content:"";position:absolute;inset:0;pointer-events:none;background:linear-gradient(110deg,transparent 26%,#ffffff52 48%,transparent 70%);transform:translateX(-120%);transition:transform .55s}}
button:hover{{transform:translateY(-1px);box-shadow:0 0 20px #40dfff4d}}
button:hover::after,button:focus-visible::after{{transform:translateX(120%)}}
button:active{{transform:scale(.98)}}.secondary{{box-shadow:none;border-color:#39728c}}.secondary:hover{{box-shadow:0 0 14px #24c9ff30}}
input:focus,select:focus{{box-shadow:0 0 14px #26cce328}}
@media(max-width:620px){{body::after{{animation:none}}body::before{{animation-duration:27s}}.stat::after{{animation-duration:8s}}#pending::after{{animation:none}}nav a:hover,nav a:focus-visible{{transform:none}}.top{{padding-top:3px}}}}
@media(prefers-reduced-motion:reduce){{body::before,body::after,.sidebar::after,.brand-mark,.top::after,section::before,.stat::before,.stat::after,#pending::after{{animation:none!important}}*{{transition:none!important}}nav a:hover,.stat:hover,button:hover,button:active{{transform:none}}}}

/* Red / blue neon: chromatic lighting, no changes to membership behavior. */
body{{background-color:#070914;background-image:radial-gradient(ellipse at 96% 0%,#fa174520,transparent 46%),radial-gradient(ellipse at 20% 85%,#145bff27,transparent 54%),linear-gradient(#416dff0c 1px,transparent 1px),linear-gradient(90deg,#416dff0c 1px,transparent 1px)}}
body::before{{background:radial-gradient(ellipse at 20% 30%,#175eff40,transparent 36%),radial-gradient(ellipse at 80% 65%,#ff174738,transparent 38%),radial-gradient(ellipse at 78% 8%,#2355ff20,transparent 32%);animation-duration:14s}}
body::after{{background:repeating-linear-gradient(0deg,transparent 0px,transparent 79px,#4c70ff12 80px,#ff315512 81px)}}
.sidebar{{background:linear-gradient(165deg,#101a39f7,#080a19fa 55%,#1b0c22f8);border-right-color:#385aff88;box-shadow:5px 0 35px #235dff23,12px 0 40px #0005}}
.sidebar::after{{width:2px;background:linear-gradient(180deg,transparent 2%,#285bff 16%,#8facff 23%,transparent 38%,#ff245a 61%,#ff8c9e 69%,transparent 86%);background-size:100% 200%}}
.brand{{border-bottom-color:#593969}}
.brand-mark{{color:#e9f0ff;text-shadow:-3px 0 11px #376dff,3px 0 12px #ff275b,0 0 28px #2e59ff88}}
.brand strong{{color:#dce7ff}}.brand small,.nav-label{{color:#91a6d1}}
nav a .nav-icon{{color:#88abff;text-shadow:0 0 12px #4275ff9c}}
nav a:hover,nav a:focus-visible{{background:linear-gradient(100deg,#18356fbc,#43152b9c);border-color:#526fffbb;color:#fff;box-shadow:inset 3px 0 #4d79ff,0 0 17px #3765ff38,0 0 13px #ff315522}}
nav a::after{{background:linear-gradient(115deg,transparent 18%,#4a79ff44 42%,#ff426640 58%,transparent 78%)}}
.top{{border-bottom-color:#4a427488}}
.top::after{{height:3px;background:linear-gradient(90deg,transparent,#3975ff,#a6baff,#ff3155,transparent)}}
.eyebrow{{color:#9db8ff;letter-spacing:.24em}}
h1{{text-shadow:-2px 0 22px #3466ff44,2px 0 20px #ff204633}}
.account{{background:#101529;border-color:#424a7c}}
section,.stat{{background:linear-gradient(135deg,#111d38ef,#0b1022f5 65%,#231027e8);border-color:#39466d;box-shadow:0 10px 30px #0007,0 0 16px #3d66ff13}}
section::before,.stat::before{{background:linear-gradient(90deg,#3977ff,transparent 23%,#578aff 37%,#ff3155 58%,transparent 80%,#ff5277);background-size:200% 100%}}
section h2{{color:#e5eaff}}
section h2::before{{background:linear-gradient(180deg,#467fff,#ff3155);box-shadow:0 0 10px #3264ffaa,0 0 10px #ff315566}}
section:hover,section:target{{border-color:#577eff;box-shadow:0 0 0 1px #5176ff33,0 0 25px #3266ff24,0 0 20px #ff315516}}
.stat strong{{color:#a8c3ff;text-shadow:0 0 17px #4279ff88}}
.stat:nth-child(odd){{border-color:#6c344e}}
.stat:nth-child(odd) strong{{color:#ff9eb0;text-shadow:0 0 17px #ff31557c}}
.stat:first-child{{border-color:#a13b58}}.stat:first-child strong{{color:#ff8fa7}}
.stat:hover{{border-color:#7496ff;box-shadow:0 8px 25px #0006,0 0 23px #3d70ff40}}
.stat:nth-child(odd):hover{{border-color:#ff557c;box-shadow:0 8px 25px #0006,0 0 23px #ff315540}}
.stat::after{{background:linear-gradient(110deg,transparent 28%,#5585ff0e 40%,#b3c8ff28 49%,#5585ff0e 58%,transparent 72%)}}
.stat:nth-child(odd)::after{{background:linear-gradient(110deg,transparent 28%,#ff45660e 40%,#ffb3c328 49%,#ff45660e 58%,transparent 72%)}}
#pending::after{{background:linear-gradient(105deg,transparent 40%,#ff41661c 49%,#4276ff12 53%,transparent 62%)}}
input,select{{background:#0b1022;border-color:#414d79}}
input:focus,select:focus{{outline-color:#80a5ff;box-shadow:0 0 15px #3968ff48}}
button{{color:#fff;background:linear-gradient(115deg,#2048c9,#355de9 48%,#992c77 100%);border-color:#6788ff9c;box-shadow:0 0 13px #3467ff49,inset 0 1px #b5c5ff88}}
button:hover{{box-shadow:0 0 20px #4275ff75,0 0 15px #ff315535}}
.secondary{{color:#e3eaff;background:linear-gradient(130deg,#182748,#281728);border-color:#515b88;box-shadow:none}}
.secondary:hover{{box-shadow:0 0 15px #ff315542}}
.notice{{background:linear-gradient(110deg,#172a54,#301529);border-color:#6a79bf}}
th{{background:#141e37;color:#a6bfff}}th,td{{border-bottom-color:#303b5d}}tbody tr:hover{{background:#4773ff12}}
a,details summary{{color:#a1bdff}}
</style><div class="shell"><aside class="sidebar"><div class="brand"><div class="brand-mark">Hz</div><strong>SPORTS AI</strong><small>ADMIN CONTROL</small></div>
<div class="nav-label">CONTROL PANEL</div><nav aria-label="管理功能">
<a href="#overview"><span class="nav-icon" aria-hidden="true">▦</span>總覽</a>
<a href="#pending"><span class="nav-icon" aria-hidden="true">◉</span>待開通會員</a>
<a href="#members"><span class="nav-icon" aria-hidden="true">♙</span>會員管理</a>
<a href="#issue"><span class="nav-icon" aria-hidden="true">＋</span>產生開通碼</a>
<a href="#codes"><span class="nav-icon" aria-hidden="true">◇</span>開通碼紀錄</a>
<a href="#audit"><span class="nav-icon" aria-hidden="true">≡</span>安全稽核</a>
<a href="#settings"><span class="nav-icon" aria-hidden="true">⚙</span>帳號設定</a>
<a href="#backup"><span class="nav-icon" aria-hidden="true">▤</span>資料備份</a>
<a href="/health/features" target="_blank" rel="noopener noreferrer"><span class="nav-icon" aria-hidden="true">↗</span>系統健康檢查</a>
</nav><div class="side-note">Hz SPORTS AI<br>SECURE ADMIN PORTAL</div></aside>
<main id="overview"><div class="top"><div><div class="eyebrow">MEMBERSHIP CONTROL CENTER</div><h1>Hz 體育 AI｜營運控制中心</h1></div>
<div class="account">管理員：{_e(account["username"] if account else "")}　{_form(request, "logout")}<button class="secondary">登出</button></form></div></div>
<div class="stats"><div class="stat">待開通<strong>{pending_total}</strong></div><div class="stat">已登記總數<strong>{total}</strong></div>
<div class="stat">使用中{suffix}<strong>{active_count}</strong></div>
<div class="stat">7天內到期{suffix}<strong>{expiring_count}</strong></div>
<div class="stat">已到期{suffix}<strong>{expired_count}</strong></div>
<div class="stat">開通碼總數<strong>{code_total}</strong></div></div>
<section><h2>會員搜尋</h2><form method="get" action="/admin/members"><input name="q" value="{_e(q)}" maxlength="80" placeholder="名稱、備註或 ID"><button>搜尋</button>　<a href="/admin/members">清除</a></form><small>搜尋最近1000筆會員與開通碼，最多顯示100筆結果。</small></section>
<p>會員限制：{'已啟用' if enabled() else '尚未啟用（設定完成後開啟）'}　｜　開通碼單次使用、7 天內有效</p>
{message}{new_code}
<section id="pending"><h2>待開通會員（{pending_total}）</h2><p>加入好友或在 LINE 聊天室操作後，未開通的使用者會出現在此。重新整理即可查看最新申請。</p>
<div class="scroll"><table><thead><tr><th>LINE 名稱 / 申請識別碼</th><th>首次申請</th><th>最近操作</th><th>開通權限</th></tr></thead><tbody>{''.join(pending_html) or '<tr><td colspan="4">目前沒有待開通會員</td></tr>'}</tbody></table></div></section>
<section id="issue"><h2>產生開通碼</h2>{_form(request, "issue")}
<label>使用期限 <select name="days"><option value="fixed">指定日期與時間</option><option value="0">永久（直到停用）</option>
<option value="7">開通後 7 天</option><option value="30">開通後 30 天</option><option value="90">開通後 90 天</option><option value="365">開通後 365 天</option></select></label>
<label>指定到期時間（台灣） <input type="datetime-local" name="member_expires"></label>
<p>選擇指定日期與時間時必須填寫到期時間。其他期限請留空；開通碼最晚在會員到期前失效。</p>
<label>會員備註 <input name="label" maxlength="80" placeholder="例：會員 A"></label>
<label>數量 <input type="number" name="count" value="1" min="1" max="10" style="width:90px"></label><button>產生開通碼</button></form></section>
<section id="codes"><h2>開通碼紀錄</h2><div class="scroll"><table><thead><tr><th>代碼 ID</th><th>備註</th><th>狀態</th><th>兌換期限</th><th>會員使用期限</th><th>操作</th></tr></thead><tbody>{''.join(code_rows) or '<tr><td colspan="6">尚無紀錄</td></tr>'}</tbody></table></div></section>
<section id="members"><h2>會員使用權</h2><div class="scroll"><table><thead><tr><th>會員備註 / ID</th><th>開通碼 ID</th><th>狀態</th><th>到期日</th><th>最近使用 / 次數</th><th>操作</th></tr></thead><tbody>{''.join(member_rows) or '<tr><td colspan="6">尚無會員</td></tr>'}</tbody></table></div></section>
<p>{pagination if not q else ""}</p>
<section id="audit"><h2>安全稽核</h2><details><summary>查看管理員操作明細</summary><div class="scroll"><table><tr><th>時間</th><th>操作</th><th>目標</th></tr>{audit_html or '<tr><td colspan="3">尚無紀錄</td></tr>'}</table></div></details></section>
<section id="settings"><h2>管理員帳號設定</h2>{_form(request, "credentials")}
<label>目前密碼 <input name="current_password" type="password" autocomplete="current-password" required maxlength="256"></label>
<label>新帳號 <input name="username" value="{_e(account['username'] if account else '')}" required minlength="3" maxlength="40"></label>
<label>新密碼 <input name="new_password" type="password" autocomplete="new-password" required minlength="8" maxlength="256"></label>
<button>儲存並重新登入</button></form><small>帳號限英數及 . _ - ，密碼至少8字元。</small></section>
<section id="backup"><h2>資料備份</h2>{_form(request, "export")}<button>匯出會員紀錄 JSON</button></form><small>僅匯出會員與開通碼雜湊及狀態，不含登入密碼或可兌換的明碼。請私下保存。</small></section>
<p>會員 ID 為不可直接還原的識別碼；不顯示 LINE 原始 ID。</p>
</main></div></html>"""
    return HTMLResponse(html, headers=_headers())


@router.get("/admin/members", include_in_schema=False)
async def admin_members(request: Request, offset: int = 0, q: str = ""):
    try:
        if not await portal.session(request):
            return _denied()
    except Exception:
        return portal.login_page("會員儲存服務暫時無法使用。", 503)
    return await _page(request, offset=max(0, min(offset, 100000)), q=q.strip()[:80])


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
    try:
        account = await portal.session(request)
    except Exception:
        return portal.login_page("會員儲存服務暫時無法使用。", 503)
    if not account:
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
        if not hmac.compare_digest(get("csrf").encode(), portal.csrf(request).encode()):
            return HTMLResponse("表單驗證失敗。", status_code=403, headers=_headers())
        store = _store(request)
        if get("action") == "logout":
            await portal.audit(request, "登出")
            return await portal.logout(request)
        if get("action") == "credentials":
            if not await portal.change_credentials(request, account, get("current_password"), get("username"), get("new_password")):
                return await _page(request, notice="帳號格式或目前密碼不正確，未修改設定。")
            await portal.audit(request, "更新管理員帳號密碼")
            return await portal.logout(request)
        if get("action") == "export":
            members_total = int(await store._call("zcard", PREFIX+"members"))
            codes_total = int(await store._call("zcard", PREFIX+"codes"))
            if max(members_total, codes_total)>10000:
                return await _page(request, notice="超過單次匯出上限10000筆，請使用資料庫備份。")
            data = {}
            for kind,total in (("member",members_total),("code",codes_total)):
                rows=[]
                for off in range(0,total,200):
                    rows.extend(await store.list_recent(kind,limit=200,offset=off))
                if len(rows)!=total:
                    return await _page(request, notice="匯出期間資料有變動，請重試。")
                data[kind+"s"] = dict(rows)
            await portal.audit(request, "匯出會員紀錄")
            return JSONResponse({"format":"hz-members-v1","exported_at":int(time.time()),**data},
                                headers={**_headers(),"Content-Disposition":'attachment; filename="hz-members-backup.json"'})
        if get("action") in ("approve", "approve_permanent"):
            expiry = parse_expiry(get("member_expires")) if get("action") == "approve" else 0
            ok = await store.approve_pending(get("id"), expiry, get("label"))
            if ok:
                await portal.audit(request, "直接開通會員", get("id")[:12])
            return await _page(request, notice="會員已開通，下次操作即可使用。" if ok else "無法開通：會員已處理或申請不存在。")
        if get("action") == "restore":
            ok = await store.restore(get("id"))
            if ok:
                await portal.audit(request, "恢復會員", get("id")[:12])
            return await _page(request, notice="已恢復使用權。" if ok else "無法恢復已到期會員，請重新開通。")
        if get("action") == "issue":
            duration = get("days")
            selected = get("member_expires")
            count = int(get("count") or "1")
            if not 1 <= count <= 10:
                raise ValueError("invalid_count")
            fixed = parse_expiry(selected) if duration == "fixed" else 0
            if duration != "fixed" and selected:
                raise ValueError("conflicting_duration")
            days = 0 if duration == "fixed" else int(duration)
            if not 0 <= days <= 3650:
                raise ValueError("invalid_duration")
            issued = []
            for i in range(count):
                try:
                    issued.append(await store.issue(days, get("label"), member_expires=fixed))
                except Exception:
                    break
            if issued:
                await portal.audit(request, "產生開通碼 "+str(len(issued))+" 組")
            return await _page(request, notice=f"已建立 {len(issued)} / {count} 組開通碼。", issued=issued)
        if get("action") in ("set_expiry", "permanent"):
            expiry = parse_expiry(get("member_expires")) if get("action") == "set_expiry" else 0
            ok = await store.set_expiry(get("id"), expiry)
            if ok:
                await portal.audit(request, "更新會員期限", get("id")[:12])
            return await _page(request, notice="會員期限已更新。" if ok else "未變更會員期限。")
        if get("action") == "revoke":
            ok = await store.revoke(get("kind"), get("id"))
            if ok:
                await portal.audit(request, "停用會員／作廢開通碼", get("id")[:12])
            return await _page(request, notice="使用權已停用／開通碼已作廢。" if ok else "未變更紀錄。")
        return HTMLResponse("未知操作。", status_code=400, headers=_headers())
    except ValueError:
        return HTMLResponse("表單資料不正確。", status_code=400, headers=_headers())
    except Exception:
        return HTMLResponse("會員管理操作未能確認完成，請重新登入查核。", status_code=503, headers=_headers())


@router.get("/admin/login", include_in_schema=False)
async def admin_login_page(request: Request):
    try:
        if await portal.session(request):
            return RedirectResponse("/admin/members", status_code=303, headers=_headers())
    except Exception:
        return portal.login_page("會員儲存服務暫時無法使用。", 503)
    return portal.login_page()


@router.post("/admin/login", include_in_schema=False)
async def admin_login(request: Request):
    expected = os.getenv("MEMBER_ADMIN_ORIGIN", "https://line-sports-ai-bot.onrender.com").rstrip("/")
    if not _valid_admin_origin(request.headers, expected):
        return portal.login_page("請從正式登入頁重新操作。", 403)
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        return portal.login_page("表單格式不正確。", 400)
    body = await request.body()
    if len(body)>4096:
        return portal.login_page("表單過大。", 413)
    try:
        form = parse_qs(body.decode("utf-8"), max_num_fields=4)
        if not await portal.allow_login_attempt(request):
            return portal.login_page("登入嘗試過多，請5分鐘後再試。", 429)
        account = await portal.credentials(request)
        if not await portal.verify(account, form.get("username",[""])[0], form.get("password",[""])[0]):
            return portal.login_page("帳號或密碼不正確。", 401)
        response = await portal.start_session(request, account)
        await portal.audit(request, "管理員登入")
        return response
    except Exception:
        return portal.login_page("登入服務暫時無法使用。", 503)
