"""End-to-end routing checks for retained LINE sports/odds features."""
import json
import unittest
from datetime import datetime
from unittest.mock import patch

import httpx

from app import legacy
from app.reliability import Controller, odds_category_menu


class RetainedSportsNavigationTests(unittest.TestCase):
    def test_fixed_rich_menu_has_sports_and_quotations_button(self):
        entries = legacy.RICH_MENU_ACTIONS
        self.assertEqual(len(entries), 6)
        self.assertEqual([action for _, action, _ in entries],
                         ["足球", "籃球", "棒球",
                          "今日賽事", "未來賽事", "檢視賠率"])
        all_labels = " ".join(x for entry in entries for x in entry)
        for forbidden in ("ATG", "試玩", "百家樂", "SLOT", "真人"):
            self.assertNotIn(forbidden, all_labels)


    def test_platform_menu_displays_only_actual_saved_quotes_as_buttons(self):
        from app.reliability import odds_league_menu
        from datetime import datetime
        from app.reliability import TZ
        today = datetime.now(TZ).date().isoformat()
        saved = {
            "day": today, "state": "ready",
            "captured_at": today + "T00:30:00+08:00",
            "leagues": {"NBA": [{"home": "Home", "away": "Away"}]},
            "deferred_leagues": ["NCAA"], "not_offered": ["NBL", "TPBL"],
        }
        panel = odds_league_menu("娛樂平台賠率", "籃球",
                                 platform_daily=saved)
        body = panel["contents"]["body"]["contents"]
        actions = [row.get("action", {}).get("text") for row in body]
        self.assertIn("賠率娛樂平台NBA", actions)
        for not_available in ("NCAA", "NBL", "TPBL"):
            self.assertNotIn("賠率娛樂平台" + not_available, actions)
        info = json.dumps(body, ensure_ascii=False)
        self.assertIn("NBA｜1 場", info)
        self.assertIn("NCAA｜免費額度未排程", info)
        self.assertIn("NBL｜來源未提供", info)
        self.assertIn("TPBL｜來源未提供", info)

    def test_missing_platform_cache_is_labeled_not_empty_leagues(self):
        from app.reliability import odds_league_menu
        menu = odds_league_menu("娛樂平台賠率", platform_daily={})
        shown = json.dumps(menu, ensure_ascii=False)
        self.assertIn("快取目前不存在", shown)
        self.assertIn("00:30", shown)

    def test_flex_menu_and_odds_sources_are_connected(self):
        menu = json.dumps(legacy.menu_card(), ensure_ascii=False)
        data = json.dumps(odds_category_menu(), ensure_ascii=False)
        self.assertIn("檢視賠率", menu)
        for command in ("台灣運彩賠率", "娛樂平台賠率"):
            self.assertIn(command, data)
        self.assertNotIn("賠率資料狀態", data)



    def test_tpbl_official_logo_identity_and_allowlist(self):
        from app.reliability import fallback_team_logo
        from app.team_logos import TPBL_OFFICIAL_BADGES, team_logo_url, _allowed_image_url
        from urllib.parse import parse_qs, urlparse
        expected = {
            "New Taipei Kings": "新北國王",
            "Taoyuan Leopards": "桃園台啤永豐雲豹",
            "Hsinchu Toplus Lioneers": "新竹御嵿攻城獅",
            "Formosa Dreamers": "福爾摩沙夢想家",
            "Kaohsiung Aquas": "高雄全家海神",
            "Taipei Taishin Mars": "臺北台新戰神",
            "New Taipei CTBC DEA": "新北中信特攻",
        }
        self.assertEqual(len({TPBL_OFFICIAL_BADGES[v] for v in expected.values()}), 7)
        for raw, zh in expected.items():
            url = fallback_team_logo("basketball_tpbl", raw,
                                     "https://example.com/wrong-image.png")
            self.assertEqual(url, TPBL_OFFICIAL_BADGES[zh])
            self.assertTrue(_allowed_image_url(url))
            self.assertEqual(parse_qs(urlparse(team_logo_url(zh, url)).query)["src"], [url])
        self.assertEqual(fallback_team_logo("basketball_tpbl", "Unknown Team"), "")
        self.assertFalse(_allowed_image_url("https://assets.tpbl.basketball.evil.example/a.webp"))

    def test_ncaa_verified_badge_fallback_is_exact_and_restricted(self):
        from app.reliability import fallback_team_logo
        from app.team_logos import NCAA_VERIFIED_BADGES, team_logo_url, _allowed_image_url
        from urllib.parse import parse_qs, urlparse
        self.assertEqual(set(NCAA_VERIFIED_BADGES), {
            "Brescia Bearcats",
            "Kentucky Christian Knights",
            "Spalding Pelicans",
            "Bluefield Ramblin' Rams",
            "Cumberland Phoenix",
            "Justice Lions",
            "Nelson American Indian Warriors",
            "Mitchell Mariners", "Virginia Lynchburg Dragons",
            "North Central (MN) Rams", "St. Francis (IL) Fighting Saints",
            "Mission Patriots", "Jarvis Christian Bulldogs",
        })
        for name, url in NCAA_VERIFIED_BADGES.items():
            self.assertEqual(fallback_team_logo("basketball_ncaa", name), url)
            self.assertTrue(_allowed_image_url(url))
            self.assertEqual(parse_qs(urlparse(team_logo_url(name, url)).query)["src"], [url])
            self.assertEqual(fallback_team_logo("basketball_ncaa", name,
                             "https://a.espncdn.com/team.png"), "https://a.espncdn.com/team.png")
            self.assertEqual(fallback_team_logo("soccer", name), "")
        self.assertEqual(fallback_team_logo("basketball_ncaa", "Unknown Bulldogs"), "")
        self.assertFalse(_allowed_image_url("https://www.jarvis.edu/unrelated.jpg"))
        self.assertFalse(_allowed_image_url("https://dxbhsrqyrr690.cloudfront.net/unrelated.png"))


class RetainedControllerTests(unittest.IsolatedAsyncioTestCase):
    async def test_tpbl_binary_octet_stream_webp_is_rendered_safely(self):
        import io
        from PIL import Image
        from app.team_logos import _fetch_image, TPBL_OFFICIAL_BADGES

        image = Image.new("RGB", (64, 64), "red")
        raw = io.BytesIO()
        image.save(raw, format="WEBP", lossless=True)
        payload = raw.getvalue()
        # Ensure the fixture exceeds the production minimum byte limit.
        if len(payload) < 60:
            for i in range(64):
                image.putpixel((i, i), (i, 255-i, i*3))
            raw = io.BytesIO()
            image.save(raw, format="WEBP", lossless=True)
            payload = raw.getvalue()
        url = next(iter(TPBL_OFFICIAL_BADGES.values()))
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=payload,
                    headers={"Content-Type": "binary/octet-stream"}))) as client:
            rendered = await _fetch_image(client, url)
            self.assertIsNotNone(rendered)
            with Image.open(io.BytesIO(rendered)) as output:
                self.assertEqual(output.size, (128, 128))
                self.assertEqual(output.format, "PNG")
            self.assertIsNone(await _fetch_image(client, "https://example.com/logo.webp"))
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=b"not an image" * 20,
                    headers={"Content-Type": "binary/octet-stream"}))) as client:
            self.assertIsNone(await _fetch_image(client, url))


    async def test_analysis_odds_and_sports_only_commands(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda req: httpx.Response(503))) as client:
            ctl = Controller(legacy, client)
            ctl.odds.official_snapshot_file = __import__("pathlib").Path("/invalid/no_tw_official.json")
            ctl.odds.third_party_snapshot_file = __import__("pathlib").Path("/invalid/no_tw_third.json")
            for command, expected in (
                ("檢視賠率", "台灣運彩賠率"),
                ("賽事分析", "今日賽事"),
                ("體育分析", "今日賽事"),
            ):
                messages = await ctl.reply(command)
                self.assertTrue(messages)
                self.assertEqual(messages[0]["type"], "flex")
                self.assertIn(expected, json.dumps(messages, ensure_ascii=False))
            self.assertNotIn("賠率資料狀態",
                             json.dumps(await ctl.reply("檢視賠率"), ensure_ascii=False))
            await ctl.close()


if __name__ == "__main__":
    unittest.main()
