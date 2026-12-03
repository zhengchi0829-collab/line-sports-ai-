import unittest
from datetime import datetime, timedelta
from scripts.odds_refresh_due import TZ, recovery_due


class OddsRecoveryGuardTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 3, 20, 37, tzinfo=TZ)

    def snapshot(self, minutes):
        return {"day": self.now.date().isoformat(),
                "captured_at": (self.now - timedelta(minutes=minutes)).isoformat(),
                "capture_method": "third_party_playsport",
                "leagues": {"足球": [{"event_id": "123"}]}}

    def test_fresh_skips_recovery(self):
        for minutes in (0, 30, 69):
            self.assertFalse(recovery_due(self.snapshot(minutes), self.now))

    def test_recover_before_90_minute_expiry(self):
        for minutes in (70, 90, 120):
            self.assertTrue(recovery_due(self.snapshot(minutes), self.now))

    def test_invalid_missing_or_wrong_day_recovers(self):
        for invalid in ({}, [], None, {**self.snapshot(30), "day": "2026-12-02"},
                        {**self.snapshot(30), "leagues": {}},
                        {**self.snapshot(30), "capture_method": "unknown"},
                        self.snapshot(-6)):
            self.assertTrue(recovery_due(invalid, self.now))
