"""Strict public third-party Taiwan odds parsing with source provenance."""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from scripts.tw_playsport_fallback import TZ, parse_football, refresh, fetch_public_football

HTML = """<table class="predictgame-table predictgame-table-soccer">
<tr><th>賽事資訊</th></tr>
<tr gameid="2026111641047">
<td class="td-gameinfo"><p class="football__nameWorld">歐洲國家聯賽</p>
<h3>1047</h3><h4>PM 11:00</h4></td>
<td class="td-teaminfo"><div><h3>摩爾多瓦</h3></div></td>
<td class="td-bank-bet03"><strong class="team-side">客</strong>
<span class="data-wrap"><span>3.8</span></span></td>
<td class="td-bank-bet02">大 2.5, 2.00</td></tr>
<tr><td class="td-teaminfo"><h3>法羅群島</h3></td>
<td class="td-bank-bet03">主 1.60</td>
<td class="td-bank-bet02">小 2.5, 1.48</td></tr>
<tr><td class="td-teaminfo"></td>
<td class="td-bank-bet03">和 2.85</td><td></td></tr>
<tr class="gaprow"><td colspan="4"></td></tr>
</table>"""
NOW = datetime(2026, 11, 16, 16, 59, tzinfo=TZ)


class PlaySportTests(unittest.TestCase):
    def test_nba_two_way_markets_and_large_total(self):
        from scripts.tw_playsport_fallback import parse_public_table
        # Synthetic structure only; never used as real market data.
        sample = (HTML.replace("predictgame-table-soccer", "predictgame-table-basketball")
                  .replace("摩爾多瓦", "Away Team").replace("法羅群島", "Home Team")
                  .replace("大 2.5, 2.00", "大 220.5, 1.72")
                  .replace("小 2.5, 1.48", "小 220.5, 1.73")
                  .replace('<td class="td-bank-bet03"><strong', '<td class="td-bank-bet01">客-4.5, 1.72</td><td class="td-bank-bet03"><strong')
                  .replace('<td class="td-bank-bet03">主 1.60', '<td class="td-bank-bet01">主+4.5, 1.73</td><td class="td-bank-bet03">主 1.60'))
        game = parse_public_table(sample, NOW.date(), NOW, "NBA")["NBA"][0]
        self.assertEqual((game["spread"], game["spread_home_price"], game["spread_away_price"]), (4.5, 1.73, 1.72))
        self.assertEqual(game["total"], 220.5)
        self.assertEqual((game["away_price"], game["home_price"]), (3.8, 1.6))
        self.assertIsNone(game["draw_price"])
        self.assertEqual(parse_public_table(HTML, NOW.date(), NOW, "NBA"), {})
        self.assertEqual(parse_public_table(sample, NOW.date(), datetime(2026, 11, 16, 23, 30, tzinfo=TZ), "NBA"), {})
        bad = sample.replace("主+4.5", "主+5.5")
        self.assertIsNone(parse_public_table(bad, NOW.date(), NOW, "NBA")["NBA"][0]["spread"])

    def test_new_sources_require_exact_league_provenance(self):
        from app.odds import third_party_league_valid
        from scripts.tw_playsport_fallback import public_source_url
        record = {"source_url": public_source_url(NOW.date())}
        day = NOW.date().isoformat()
        self.assertTrue(third_party_league_valid(record, "足球", day))
        self.assertFalse(third_party_league_valid(record, "NBA", day))
        record["league_sources"] = {"NBA": public_source_url(NOW.date(), "NBA")}
        self.assertTrue(third_party_league_valid(record, "NBA", day))
        self.assertFalse(third_party_league_valid(record, "MLB", day))

    def test_other_leagues_are_not_mislabeled_as_laliga(self):
        for name, expected in (("巴西甲", "足球"), ("墨西甲", "足球"),
                               ("西甲", "西甲"), ("西班牙甲級", "西甲")):
            with self.subTest(league=name):
                html = HTML.replace("歐洲國家聯賽", name)
                self.assertEqual(list(parse_football(html, NOW.date(), cutoff=NOW)), [expected])

    def test_realistic_public_odds(self):
        result = parse_football(HTML, NOW.date(), cutoff=NOW)
        self.assertEqual(list(result), ["足球"])
        game = result["足球"][0]
        self.assertEqual((game["away"], game["home"]), ("摩爾多瓦", "法羅群島"))
        self.assertEqual((game["away_price"], game["home_price"], game["draw_price"]),
                         (3.8, 1.6, 2.85))
        self.assertEqual(game["total"], 2.5)
        self.assertEqual((game["over_price"], game["under_price"]), (2, 1.48))

    def test_real_site_repeats_gameid_across_three_rows(self):
        repeated = HTML.replace(
            '<tr><td class="td-teaminfo">',
            '<tr gameid="2026111641047"><td class="td-teaminfo">')
        self.assertEqual(len(parse_football(repeated, NOW.date(), cutoff=NOW)["足球"]), 1)

    def test_completed_game_is_not_reported(self):
        self.assertEqual(parse_football(
            HTML, NOW.date(), cutoff=datetime(2026, 11, 16, 23, 30, tzinfo=TZ)), {})

    def test_cancelled_postponed_fixture_with_prices_is_not_reported(self):
        for status in ("取消", "延期", "延賽", "中止", "腰斬", "Cancelled", "Postponed"):
            with self.subTest(status=status):
                html = HTML.replace("PM 11:00", "PM 11:00 " + status)
                self.assertEqual(parse_football(html, NOW.date(), cutoff=NOW), {})
        for status in ("cancelled", "postponed", "abandoned"):
            with self.subTest(row_class=status):
                html = HTML.replace('<tr gameid="2026111641047">',
                                    '<tr class="' + status + '" gameid="2026111641047">')
                self.assertEqual(parse_football(html, NOW.date(), cutoff=NOW), {})
        self.assertEqual(len(parse_football(HTML, NOW.date(), cutoff=NOW)["足球"]), 1)

    def test_busy_public_page_size_limit(self):
        from unittest.mock import patch
        from scripts.tw_playsport_fallback import ROBOTS
        from io import BytesIO

        class Response(BytesIO):
            status = 200
            def __init__(self, url, body):
                super().__init__(body)
                self.url = url

        def open_page(req, timeout):
            url = req.full_url
            body = (b"User-agent: *\nAllow: /" if url == ROBOTS else
                    b" " * 1_100_000 + HTML.encode("utf-8"))
            return Response(url, body)

        with patch("scripts.tw_playsport_fallback.urlopen", side_effect=open_page):
            _, html = fetch_public_football(NOW.date())
            self.assertEqual(len(parse_football(html, NOW.date(), cutoff=NOW)["足球"]), 1)

        def oversized_page(req, timeout):
            url = req.full_url
            return Response(url, b"User-agent: *\nAllow: /" if url == ROBOTS else b"x" * 8_000_001)

        with patch("scripts.tw_playsport_fallback.urlopen", side_effect=oversized_page):
            with self.assertRaisesRegex(ValueError, "PAGE_TOO_LARGE"):
                fetch_public_football(NOW.date())

    def test_robots_disallow_is_respected(self):
        def fetch(url):
            if url.endswith("/robots.txt"):
                return "User-agent: *\nDisallow: /gamesData/"
            return HTML
        with self.assertRaisesRegex(ValueError, "ROBOTS_DISALLOW"):
            fetch_public_football(NOW.date(), fetch=fetch)

    def test_source_is_labeled_as_third_party(self):
        def fetch(url):
            if url.endswith("/robots.txt"):
                return "User-agent: *\nAllow: /"
            return HTML
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder) / "odds.json"
            q=Path(folder) / "status.json"
            self.assertEqual(refresh(p,q,NOW,fetch=fetch),0)
            row=json.loads(p.read_text())
            self.assertEqual(row["capture_method"],"third_party_playsport")
            self.assertIn("NOT verified",row["source_note"])
            self.assertEqual(len(row["leagues"]["足球"]),1)

    def test_third_party_quotes_are_labeled_and_day_scoped(self):
        from app.odds import OddsGateway
        import httpx
        with tempfile.TemporaryDirectory() as folder:
            official = Path(folder) / "official.json"
            third = Path(folder) / "third.json"
            official.write_text('{"day":"2026-11-15"}', encoding="utf-8")
            third.write_text(json.dumps({
                "day": "2026-11-16",
                "captured_at": NOW.isoformat(),
                "source_url": "https://www.playsport.cc/gamesData/result?allianceid=4&gametime=20261116",
                "capture_method": "third_party_playsport",
                "leagues": {"足球": [{
                    "away": "摩爾多瓦", "home": "法羅群島",
                    "start": "2026-11-16T23:00:00+08:00",
                    "away_price": 3.8, "home_price": 1.6, "draw_price": 2.85,
                }]},
            }, ensure_ascii=False), encoding="utf-8")
            with httpx.Client() as client:
                gateway = OddsGateway(client)
                gateway.official_snapshot_file = official
                gateway.third_party_snapshot_file = third
                rows = gateway.official_daily_rows("足球", "2026-11-16")
                self.assertEqual(len(rows), 1)
                self.assertIn("第三方", rows[0]["source"])
                self.assertEqual(rows[0]["away_price"], 3.8)
                self.assertEqual(gateway.official_daily_rows("足球", "2026-11-17"), [])

    def test_unknown_html_never_invents_quotes(self):
        self.assertEqual(parse_football("<div>主1.5 客2.5</div>",NOW.date()),{})


if __name__ == "__main__":
    unittest.main()
