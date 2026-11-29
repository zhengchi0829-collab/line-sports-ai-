import os
import unittest
from unittest.mock import AsyncMock, patch
from app.membership import Membership, gate_reply, parse_code, digest, CODE

VALID_CODE = "HZ-" + "A" * 32
PASSWORD = "test-password-with-20-chars"


class MembershipTests(unittest.IsolatedAsyncioTestCase):
    def test_code_format_is_strict(self):
        self.assertEqual(parse_code("開通 " + VALID_CODE.lower()), VALID_CODE)
        self.assertEqual(parse_code(VALID_CODE), VALID_CODE)
        self.assertIsNone(parse_code("分析 " + VALID_CODE))
        self.assertIsNone(parse_code("HZ-123"))
        self.assertEqual(len(digest(VALID_CODE)), 64)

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
