import os
import unittest
from unittest.mock import AsyncMock, patch
from app.membership import Membership, gate_reply, parse_code, digest, CODE

VALID_CODE = "HZ-" + "A" * 32
PASSWORD = "test-password-with-20-chars"


class MembershipTests(unittest.IsolatedAsyncioTestCase):
    def test_admin_form_origin(self):
        from app.membership import _valid_admin_origin
        expected = "https://line-sports-ai-bot.onrender.com"
        self.assertTrue(_valid_admin_origin({"origin": expected}, expected))
        for origin in ("null", "", None):
            headers = {"sec-fetch-site": "same-origin"}
            if origin is not None:
                headers["origin"] = origin
            self.assertTrue(_valid_admin_origin(headers, expected))
        for site in ("cross-site", "same-site"):
            self.assertFalse(_valid_admin_origin({"origin": expected, "sec-fetch-site": site}, expected))
        self.assertFalse(_valid_admin_origin({"origin": "https://example.org", "sec-fetch-site": "same-origin"}, expected))
        self.assertFalse(_valid_admin_origin({"origin": "null"}, expected))
        self.assertFalse(_valid_admin_origin({}, expected))

    def test_admin_password_minimum_length(self):
        from app.membership import valid_admin_password
        self.assertFalse(valid_admin_password("a" * 7))
        self.assertTrue(valid_admin_password("a" * 8))
        self.assertTrue(valid_admin_password("a" * 11))
        self.assertTrue(valid_admin_password("a" * 12))
        self.assertTrue(valid_admin_password("a" * 20))

    def test_code_format_is_strict(self):
        self.assertEqual(parse_code("開通 " + VALID_CODE.lower()), VALID_CODE)
        self.assertEqual(parse_code(VALID_CODE), VALID_CODE)
        self.assertIsNone(parse_code("分析 " + VALID_CODE))
        self.assertIsNone(parse_code("HZ-123"))
        self.assertEqual(len(digest(VALID_CODE)), 64)

    def test_exact_expiry_uses_taiwan_timezone(self):
        from datetime import datetime, timezone
        from app.membership import parse_expiry
        expected = int(datetime(2027, 1, 15, 12, 30, tzinfo=timezone.utc).timestamp())
        self.assertEqual(parse_expiry("2027-01-15T20:30", now=expected-60), expected)
        for invalid in ("2027-01-15", "2027-01-15T20:30+08:00", "2027-01-15T25:30"):
            with self.assertRaises(ValueError):
                parse_expiry(invalid, now=expected-60)
        with self.assertRaises(ValueError):
            parse_expiry("2027-01-15T20:30", now=expected)

    async def test_fixed_expiry_is_not_extended_by_late_redemption(self):
        from app.membership import CODE_TTL, ISSUE, CLAIM
        redis = AsyncMock()
        redis.eval.return_value = 1
        store = Membership(redis)
        now = 1800000000
        with patch("app.membership.time.time", return_value=now):
            await store.issue(0, "Fixed", member_expires=now+3600)
            args = redis.eval.await_args.args
            self.assertEqual(args[0], ISSUE)
            self.assertEqual(args[5], now+3600)
            self.assertEqual(args[-1], now+3600)
            with self.assertRaises(ValueError):
                await store.issue(0, member_expires=now)
            with self.assertRaises(ValueError):
                await store.issue(7, member_expires=now+3600)
        self.assertIn("member_expiry = fixed", CLAIM)
        self.assertIn("fixed <= now", CLAIM)

    async def test_admin_expiry_update(self):
        redis = AsyncMock()
        redis.eval.return_value = 1
        store = Membership(redis)
        ident = digest("member")
        with patch("app.membership.time.time", return_value=1800000000):
            self.assertTrue(await store.set_expiry(ident, 1800003600))
            self.assertTrue(await store.set_expiry(ident, 0))
            self.assertFalse(await store.set_expiry(ident, 1799999999))
            self.assertFalse(await store.set_expiry("invalid", 0))

    def test_membership_required_by_default(self):
        from app.membership import enabled
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MEMBER_ACTIVATION_REQUIRED", None)
            self.assertTrue(enabled())
        for value in ("0", "false", "no"):
            with patch.dict(os.environ, {"MEMBER_ACTIVATION_REQUIRED": value}):
                self.assertFalse(enabled())

    async def test_pending_registration_is_hashed_and_profile_is_optional(self):
        from app.membership import REGISTER_PENDING, SET_DISPLAY_NAME, PREFIX
        redis = AsyncMock()
        redis.eval.side_effect = [1, 1, 0]
        loader = AsyncMock(return_value="LINE 測試會員")
        store = Membership(redis)
        uid = "private-test-line-id"
        await store.register_pending(uid, loader)
        first, profile = redis.eval.await_args_list[:2]
        self.assertEqual(first.args[0], REGISTER_PENDING)
        self.assertEqual(first.args[2], PREFIX+"member:"+digest(uid))
        self.assertNotIn(uid, repr(first.args))
        self.assertEqual(profile.args[0], SET_DISPLAY_NAME)
        self.assertEqual(profile.args[-1], "LINE 測試會員")
        await store.register_pending(uid, loader)
        loader.assert_awaited_once_with(uid)

    async def test_pending_registration_does_not_grant_access(self):
        from app.membership import REGISTER_PENDING
        redis = AsyncMock()
        redis.hgetall.return_value = {}
        redis.eval.return_value = 1
        with patch.dict(os.environ, {"MEMBER_ACTIVATION_REQUIRED":"1", "MEMBER_ADMIN_PASSWORD":PASSWORD}):
            result = await gate_reply(Membership(redis), "足球", "U-pending")
        self.assertIn("尚未開通", result[0]["text"])
        self.assertIn(digest("U-pending")[:12].upper(), result[0]["text"])
        self.assertEqual(redis.eval.await_args.args[0], REGISTER_PENDING)

    async def test_direct_approval_expiry_and_known_pending_only(self):
        from app.membership import APPROVE_PENDING, PREFIX
        redis = AsyncMock()
        redis.eval.return_value = 1
        store = Membership(redis)
        ident = digest("pending-user")
        with patch("app.membership.time.time", return_value=1800000000):
            self.assertFalse(await store.approve_pending(ident, 1799999999))
            self.assertFalse(await store.approve_pending("not-a-hash", 0))
            redis.eval.assert_not_awaited()
            self.assertTrue(await store.approve_pending(ident, 1800003600, "test"))
            args = redis.eval.await_args.args
            self.assertEqual(args[0], APPROVE_PENDING)
            self.assertIn(PREFIX+"pending", args)
            self.assertEqual(args[-3:], (1800003600, ident, "test"))
            self.assertIn("~= 'pending'", APPROVE_PENDING)
            self.assertIn("ZREM", APPROVE_PENDING)
            redis.eval.return_value = 0
            self.assertFalse(await store.approve_pending(ident, 0))

    async def test_claim_removes_pending_index(self):
        from app.membership import CLAIM, PREFIX
        redis = AsyncMock()
        redis.eval.return_value = b"ok"
        self.assertEqual(await Membership(redis).claim("U1", VALID_CODE), "ok")
        self.assertEqual(redis.eval.await_args.args[1], 6)
        self.assertIn(PREFIX+"pending", redis.eval.await_args.args)
        self.assertIn("ZREM", CLAIM)

    async def test_disabled_does_not_affect_existing_users(self):
        with patch.dict(os.environ, {"MEMBER_ACTIVATION_REQUIRED": "0"}):
            store = AsyncMock()
            self.assertIsNone(await gate_reply(store, "足球", "U1"))
            store.is_active.assert_not_awaited()

    async def test_unactivated_user_cannot_bypass_via_direct_commands(self):
        store = AsyncMock()
        store.is_active.return_value = False
        with patch.dict(os.environ, {"MEMBER_ACTIVATION_REQUIRED": "1", "MEMBER_ADMIN_PASSWORD": PASSWORD}):
            for command in ("足球", "分析 NBA", "今日賽事", "檢視賠率", "選單"):
                result = await gate_reply(store, command, "U1")
                self.assertIn("尚未開通", result[0]["text"])
            result = await gate_reply(store, "足球", None)
            self.assertIn("一對一", result[0]["text"])
            store.is_active.return_value = True
            self.assertIsNone(await gate_reply(store, "足球", "U1"))

    async def test_claim_result_and_failure_are_safe(self):
        store = AsyncMock()
        with patch.dict(os.environ, {"MEMBER_ACTIVATION_REQUIRED": "1", "MEMBER_ADMIN_PASSWORD": PASSWORD}):
            store.claim.return_value = "ok"
            result = await gate_reply(store, "開通 " + VALID_CODE, "U1")
            self.assertIn("開通成功", result[0]["text"])
            store.claim.assert_awaited_once_with("U1", VALID_CODE)
            self.assertNotIn(VALID_CODE, result[0]["text"])
            store.claim.return_value = "invalid"
            self.assertIn("無效", (await gate_reply(store, VALID_CODE, "U2"))[0]["text"])
            store.claim.return_value = "limited"
            self.assertIn("5 分鐘", (await gate_reply(store, VALID_CODE, "U2"))[0]["text"])
            store.is_active.side_effect = RuntimeError("offline")
            self.assertIn("無法連線", (await gate_reply(store, "足球", "U1"))[0]["text"])

    async def test_no_storage_or_admin_secret_never_grants_access(self):
        with patch.dict(os.environ, {"MEMBER_ACTIVATION_REQUIRED": "1", "MEMBER_ADMIN_PASSWORD": ""}):
            self.assertIn("無法連線", (await gate_reply(Membership(None), "足球", "U1"))[0]["text"])
        with patch.dict(os.environ, {"MEMBER_ACTIVATION_REQUIRED": "1", "MEMBER_ADMIN_PASSWORD": PASSWORD}):
            self.assertIn("無法連線", (await gate_reply(Membership(None), "足球", "U1"))[0]["text"])

    async def test_store_passes_only_hashes_to_redis(self):
        redis = AsyncMock()
        redis.eval.return_value = 1
        store = Membership(redis)
        code = await store.issue(30, "Test")
        self.assertTrue(CODE.fullmatch(code))
        args = redis.eval.await_args.args
        self.assertNotIn(code, repr(args))
        self.assertIn(digest(code), repr(args))
        redis.eval.return_value = b"ok"
        self.assertEqual(await store.claim("private-line-id", code), "ok")
        args = redis.eval.await_args.args
        self.assertNotIn("private-line-id", repr(args))
        self.assertNotIn(code, repr(args))
        self.assertIn(digest("private-line-id"), repr(args))

    async def test_revoked_and_expired_accounts(self):
        redis = AsyncMock()
        store = Membership(redis)
        for state, expires, expected in (("active", "0", True), ("active", "1", False), ("revoked", "0", False)):
            redis.hgetall.return_value = {b"status": state.encode(), b"expires": expires.encode()}
            self.assertEqual(await store.is_active("U1"), expected)


if __name__ == "__main__":
    unittest.main()
