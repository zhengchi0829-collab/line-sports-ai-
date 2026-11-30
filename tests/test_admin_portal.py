import os
import types
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from app import admin_portal as portal
from app import membership as members

ORIGIN = "https://line-sports-ai-bot.onrender.com"
PASSWORD = "test-password-123"
HEADERS = {"origin": ORIGIN, "sec-fetch-site": "same-origin"}


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.expirations = {}
        self.hashes = {}
        self.attempts = 0

    async def hgetall(self, key):
        return self.hashes.get(key, {})

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ex=None):
        self.values[key] = value
        self.expirations[key] = ex
        return True

    async def delete(self, key):
        self.values.pop(key, None)
        self.expirations.pop(key, None)

    async def eval(self, script, count, key, *args):
        if script == portal.RATE:
            self.attempts += 1
            return self.attempts
        if script == portal.CHANGE:
            previous, name, salt, value, version = args
            if self.hashes.get(key, {}).get("version", "") != previous:
                return 0
            self.hashes[key] = dict(username=name, salt=salt, hash=value, version=version)
            return 1
        raise AssertionError("unexpected script")


class AdminPortalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.redis = FakeRedis()
        self.env = patch.dict(os.environ, {"MEMBER_ADMIN_PASSWORD": PASSWORD, "MEMBER_ADMIN_USERNAME":"admin", "MEMBER_ADMIN_ORIGIN": ORIGIN})
        self.env.start()
        self.app = FastAPI()
        self.app.include_router(members.router)
        self.app.state.controller = types.SimpleNamespace(odds=types.SimpleNamespace(shared_redis=self.redis))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=ORIGIN)
        self.audit = patch.object(portal, "audit", AsyncMock(return_value=True))
        self.audit.start()

    async def asyncTearDown(self):
        await self.client.aclose()
        self.audit.stop()
        self.env.stop()

    async def login(self, username="admin", password=PASSWORD):
        return await self.client.post("/admin/login", data={"username":username, "password":password}, headers=HEADERS)

    def csrf(self):
        token = self.client.cookies.get(portal.COOKIE)
        return portal.csrf(types.SimpleNamespace(cookies={portal.COOKIE:token}))

    async def test_login_cookie_and_logout(self):
        denied = await self.client.get("/admin/members")
        self.assertEqual(denied.status_code, 303)
        self.assertEqual(denied.headers["location"], "/admin/login")
        page = await self.client.get("/admin/login")
        self.assertEqual(page.status_code, 200)
        self.assertIn("@keyframes login-scan", page.text)
        self.assertIn("#356aff", page.text)
        self.assertIn("#ff3155", page.text)
        self.assertNotIn("www-authenticate", page.headers)
        invalid = await self.login(password="wrong")
        self.assertEqual(invalid.status_code, 401)
        accepted = await self.login()
        self.assertEqual(accepted.status_code, 303)
        cookie = accepted.headers["set-cookie"].lower()
        for attribute in ("httponly", "secure", "samesite=strict", "path=/admin"):
            self.assertIn(attribute, cookie)
        self.assertNotIn("max-age=", cookie)
        self.assertNotIn("expires=", cookie)
        token = self.client.cookies.get(portal.COOKIE)
        key = portal.PREFIX+"session:"+portal.hashed(token)
        self.assertIn(key, self.redis.expirations)
        self.assertIsNone(self.redis.expirations[key])
        request = types.SimpleNamespace(cookies={portal.COOKIE:token}, app=self.app)
        self.assertIsNotNone(await portal.session(request))
        logout = await self.client.post("/admin/members", data={"action":"logout", "csrf":self.csrf()}, headers=HEADERS)
        self.assertEqual(logout.status_code, 303)
        self.assertNotIn(portal.PREFIX+"session:"+portal.hashed(token), self.redis.values)

    async def test_csrf_and_cross_site_requests_blocked(self):
        response = await self.login()
        self.assertEqual(response.status_code, 303)
        denied = await self.client.post("/admin/members", data={"action":"logout", "csrf":"bad"}, headers=HEADERS)
        self.assertEqual(denied.status_code, 403)
        denied = await self.client.post("/admin/members", data={"action":"logout", "csrf":self.csrf()}, headers={"origin":"https://other.example","sec-fetch-site":"cross-site"})
        self.assertEqual(denied.status_code, 403)

    async def test_change_credentials_rejects_old_password_and_sessions(self):
        self.assertEqual((await self.login()).status_code, 303)
        old_token = self.client.cookies.get(portal.COOKIE)
        other = await self.login()
        self.assertEqual(other.status_code, 303)
        changed = await self.client.post("/admin/members", data={
            "action":"credentials", "csrf":self.csrf(), "current_password":PASSWORD,
            "username":"new-owner", "new_password":"new-strong-password-456"}, headers=HEADERS)
        self.assertEqual(changed.status_code, 303)
        record = self.redis.hashes[portal.PREFIX+"credentials"]
        self.assertNotIn("new-strong-password-456", repr(record))
        self.assertEqual((await self.login()).status_code, 401)
        self.assertEqual((await self.login("new-owner","new-strong-password-456")).status_code, 303)
        request = types.SimpleNamespace(cookies={portal.COOKIE:old_token}, app=self.app)
        self.assertIsNone(await portal.session(request))

    async def test_direct_approval_requires_admin_session_and_csrf(self):
        ident = members.digest("pending-user")
        data = {"action":"approve_permanent", "id":ident}
        with patch.object(members.Membership, "approve_pending", AsyncMock(return_value=True)) as approve, patch.object(members, "_page", AsyncMock(return_value=HTMLResponse('ok'))):
            denied = await self.client.post("/admin/members", data=data, headers=HEADERS)
            self.assertEqual(denied.status_code, 303)
            approve.assert_not_awaited()
            self.assertEqual((await self.login()).status_code, 303)
            denied = await self.client.post("/admin/members", data={**data,"csrf":"bad"}, headers=HEADERS)
            self.assertEqual(denied.status_code, 403)
            approve.assert_not_awaited()
            accepted = await self.client.post("/admin/members", data={**data,"csrf":self.csrf()}, headers=HEADERS)
            self.assertEqual(accepted.status_code, 200)
            approve.assert_awaited_once_with(ident, 0, "")

    async def test_cyber_dashboard_preserves_member_management_forms(self):
        from html.parser import HTMLParser
        class DashboardParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.ids = set()
                self.links = []
                self.actions = []
            def handle_starttag(self, tag, attrs):
                a = dict(attrs)
                if "id" in a:
                    self.ids.add(a["id"])
                if tag == "a" and a.get("href","").startswith("#"):
                    self.links.append(a["href"][1:])
                if tag == "input" and a.get("name") == "action":
                    self.actions.append(a.get("value"))
        self.assertEqual((await self.login()).status_code, 303)
        ident = members.digest("pending-user")
        active = members.digest("active-user")
        pending = [(ident, {"status":"pending","display_name":"<test>","first_seen":"1800000000"})]
        rows = pending + [(active, {"status":"active","expires":"0"})]
        async def list_recent(kind, **kwargs):
            return rows if kind == "member" else []
        with patch.object(members.Membership, "list_recent", side_effect=list_recent), patch.object(members.Membership, "list_pending", AsyncMock(return_value=pending)), patch.object(members.Membership, "_call", AsyncMock(return_value=2)), patch.object(portal, "audit_rows", AsyncMock(return_value=[])):
            response = await self.client.get("/admin/members")
        self.assertEqual(response.status_code, 200)
        parser = DashboardParser()
        parser.feed(response.text)
        self.assertIn('class="sidebar"', response.text)
        self.assertIn("@keyframes sweep", response.text)
        self.assertIn("Red / blue neon", response.text)
        self.assertIn("#3977ff", response.text)
        self.assertIn("#ff3155", response.text)
        for animation in ("aurora-drift", "grid-drift", "rail-flow", "header-scan", "edge-stream", "panel-scan"):
            self.assertIn("@keyframes " + animation, response.text)
        self.assertIn("pointer-events:none", response.text)
        self.assertIn("prefers-reduced-motion", response.text)
        self.assertIn("&lt;test&gt;", response.text)
        self.assertIn("<details>", response.text)
        self.assertTrue(set(parser.links).issubset(parser.ids))
        self.assertTrue({"approve","approve_permanent","issue","logout","credentials","export","revoke","set_expiry","permanent"}.issubset(parser.actions))

    async def test_eight_character_admin_password(self):
        with patch.dict(os.environ, {"MEMBER_ADMIN_PASSWORD":"Ab7!xQ2z"}):
            self.assertEqual((await self.login(password="Ab7!xQ2z")).status_code, 303)
            denied = await self.client.post("/admin/members", data={
                "action":"credentials", "csrf":self.csrf(), "current_password":"Ab7!xQ2z",
                "username":"admin", "new_password":"Ab7!xQ2"}, headers=HEADERS)
            self.assertNotIn(portal.PREFIX+"credentials", self.redis.hashes)
            response = await self.client.post("/admin/members", data={
                "action":"credentials", "csrf":self.csrf(), "current_password":"Ab7!xQ2z",
                "username":"admin", "new_password":"Z9!rT4qs"}, headers=HEADERS)
            self.assertEqual(response.status_code, 303)
            self.assertEqual((await self.login(password="Z9!rT4qs")).status_code, 303)

    async def test_rate_limit(self):
        self.redis.attempts = 20
        response = await self.login()
        self.assertEqual(response.status_code, 429)

    async def test_missing_storage_fails_closed(self):
        self.app.state.controller.odds.shared_redis = None
        self.assertEqual((await self.login()).status_code, 503)


if __name__ == "__main__":
    unittest.main()
