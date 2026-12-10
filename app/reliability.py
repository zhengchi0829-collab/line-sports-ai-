"""Independent data sources, bounded caches and resilient LINE navigation.

Only public fixture metadata is cached. No LINE tokens, messages or user IDs are
stored in the data cache. An empty successful feed is NOT a connection failure.
"""
from __future__ import annotations

import asyncio
import os
from .odds import OddsGateway, format_book, odds_market_insights
from .team_logos import team_logo_url, TPBL_OFFICIAL_BADGES, NCAA_VERIFIED_BADGES
from .schedule import latest_analysis_slot
import hashlib
import math
from .baseball_analysis import verified_baseball_analysis
from .legacy import team_display
from .team_names import chinese_name
import logging
import re
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urljoin
from zoneinfo import ZoneInfo

import httpx

VERSION = "0.7.26"
TZ = ZoneInfo("Asia/Taipei")
SPORTS = {"soccer": "\u8db3\u7403", "basketball": "\u7c43\u7403", "baseball": "\u68d2\u7403"}
KEYS = {v: k for k, v in SPORTS.items()}
SOCCER_LEAGUES = {
    "英超": ("soccer_epl", "eng.1"),
    "西甲": ("soccer_laliga", "esp.1"),
    "德甲": ("soccer_bundesliga", "ger.1"),
    "義甲": ("soccer_seriea", "ita.1"),
    "法甲": ("soccer_ligue1", "fra.1"),
    "歐冠": ("soccer_ucl", "uefa.champions"),
}
SOCCER_LEAGUE_LABELS = {key: label for label, (key, _) in SOCCER_LEAGUES.items()}
SOCCER_SLUG_LABELS = {slug: label for label, (_, slug) in SOCCER_LEAGUES.items()}
KEYS.update({label: key for label, (key, _) in SOCCER_LEAGUES.items()})
KEYS.update({"NBA": "basketball", "NCAA": "basketball_ncaa", "NBL": "basketball_nbl", "TPBL": "basketball_tpbl", "MLB": "baseball", "NPB": "baseball_npb", "KBO": "baseball_kbo", "CPBL": "baseball_cpbl", "MiLB": "baseball_milb"})
DEMO_PAIRS = {
    "soccer": ("\u62dc\u4ec1\u6155\u5c3c\u9ed1", "\u591a\u7279\u8499\u5fb7"),
    "basketball": ("\u6d1b\u6749\u78ef\u6e56\u4eba", "\u91d1\u5dde\u52c7\u58eb"),
    "baseball": ("\u6d1b\u6749\u78ef\u9053\u5947", "\u7d10\u7d04\u6d0b\u57fa"),
}
MENU = "\u9078\u55ae"
TODAY = "\u4eca\u65e5\u8cfd\u4e8b"
FUTURE = "\u672a\u4f86\u8cfd\u4e8b"
SPECIFIED = "指定日期賽事"
log = logging.getLogger("sports_bot")


def instant(raw: str, assumed_tz=timezone.utc) -> datetime:
    dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    return (dt.replace(tzinfo=assumed_tz) if dt.tzinfo is None else dt).astimezone(TZ)


@dataclass(frozen=True)
class Game:
    ident: str
    sport: str
    league: str
    start: datetime
    home: str
    away: str
    home_logo: str = ""
    away_logo: str = ""
    source: str = ""
    state: str = "scheduled"
    time_known: bool = True
    home_score: int | None = None
    away_score: int | None = None
    home_team_id: str = ""
    away_team_id: str = ""


def final_score(value) -> int | None:
    """Accept only actual nonnegative integer scores, not predicted points."""
    if isinstance(value, dict):
        value = value.get("value", value.get("displayValue", value.get("score")))
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return int(number) if number >= 0 and number.is_integer() else None



def verified_form_match(event: dict, team_id: str, cutoff: datetime,
                        *, soccer: bool) -> tuple[datetime, str, int, int] | None:
    """Only count a completed result BEFORE the selected fixture kickoff.

    For Champions League ties, ESPN's `winner` flag may represent advancement
    on aggregate / penalties; win-draw-loss for form is based on the scored
    goals of this one fixture, never that advancement flag.
    """
    if not isinstance(event, dict) or not event.get("date"):
        return None
    try:
        when = instant(event["date"])
    except (TypeError, ValueError):
        return None
    if when >= cutoff:
        return None
    comps = event.get("competitions") or []
    if not comps or not isinstance(comps[0], dict):
        return None
    comp = comps[0]
    status = comp.get("status") or event.get("status") or {}
    kind = (status.get("type") or {}) if isinstance(status, dict) else {}
    if not isinstance(kind, dict) or not (
            kind.get("completed") is True or kind.get("state") == "post"):
        return None
    contestants = comp.get("competitors") or []
    mine = next((p for p in contestants
                 if isinstance(p, dict) and isinstance(p.get("team"), dict)
                 and str(p["team"].get("id")) == str(team_id)), None)
    other = next((p for p in contestants
                  if isinstance(p, dict) and isinstance(p.get("team"), dict)
                  and str(p["team"].get("id")) != str(team_id)), None)
    if mine is None or other is None:
        return None
    mine_goals = final_score(mine.get("score"))
    other_goals = final_score(other.get("score"))
    if mine_goals is None or other_goals is None:
        return None
    if mine_goals > other_goals:
        result = "W"
    elif mine_goals < other_goals:
        result = "L"
    else:
        result = "D" if soccer else "U"
    return (when, result, mine_goals, other_goals) if result != "U" else None


def score_only_card(game: Game, team_name) -> dict:
    """Completed-event response with final score only; no analysis actions."""
    home, away = team_name(game.home), team_name(game.away)
    result = (f"{game.home_score}：{game.away_score}"
              if game.home_score is not None and game.away_score is not None
              else "比分未提供")
    when = game.start.strftime("%Y/%m/%d %H:%M") if game.time_known else game.start.strftime("%Y/%m/%d")
    return {"type": "flex", "altText": f"{when}｜{home} VS {away}｜{result}"[:400],
            "contents": {"type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical", "paddingAll": "14px",
                           "backgroundColor": "#071A2D", "spacing": "xs",
                           "contents": [
                               text(when, "sm", "#8EF8FF", "bold"),
                               text(f"{home} VS {away}", "md", "#FFFFFF", "bold")]},
                "body": {"type": "box", "layout": "vertical", "paddingAll": "18px",
                         "backgroundColor": "#061425", "spacing": "sm",
                         "contents": [
                             odds_team_row(home, fallback_team_logo(
                                 "basketball" if game.league == "NBA" else
                                 "baseball" if game.league == "MLB" else
                                 "baseball_cpbl" if game.league == "CPBL" else "",
                                 game.home, game.home_logo), "主隊"),
                             odds_team_row(away, fallback_team_logo(
                                 "basketball" if game.league == "NBA" else
                                 "baseball" if game.league == "MLB" else
                                 "baseball_cpbl" if game.league == "CPBL" else "",
                                 game.away, game.away_logo), "客隊"),
                             text("最終比分" if result != "比分未提供" else "賽果", "sm",
                                  "#55EFFF", "bold"),
                             text(result, "xxl", "#FFFFFF", "bold")]}}}


def parse_feed(kind: str, data: Any, include_final: bool = False) -> list[Game]:
    """Normalize providers; a malformed game cannot discard the other games."""
    if kind == "openliga":
        if not isinstance(data, list):
            raise ValueError("OpenLigaDB payload is not a list")
        rows = data
    elif kind.startswith("nba"):
        if not isinstance(data, dict):
            raise ValueError("NBA payload is not an object")
        if kind == "nba_schedule":
            if "leagueSchedule" not in data:
                raise ValueError("NBA season schedule missing")
            rows = [g for d in data["leagueSchedule"].get("gameDates", []) for g in d.get("games", [])]
        else:
            if "scoreboard" not in data:
                raise ValueError("NBA scoreboard missing")
            rows = data["scoreboard"].get("games", [])
    elif kind in ("npb_archive", "kbo_archive"):
        if not isinstance(data, list):
            raise ValueError("Asian baseball archive must be a list")
        rows = data
    elif kind in ("mlb", "npb", "kbo", "milb"):
        if not isinstance(data, dict) or "dates" not in data:
            raise ValueError("Baseball dates missing")
        rows = [g for d in data["dates"] for g in d.get("games", [])]
    elif kind == "cpbl":
        rows = []
        def walk(value):
            if isinstance(value, dict):
                if {"date", "home", "away"}.issubset(value):
                    rows.append(value)
                for child in value.values():
                    walk(child)
            elif isinstance(value, list):
                for child in value:
                    walk(child)
        walk(data)
    else:
        if not isinstance(data, dict) or "events" not in data:
            raise ValueError("ESPN events missing")
        rows = data["events"]
    out = []
    for g in rows:
        try:
            if kind == "openliga":
                if g.get("matchIsFinished") and not include_final:
                    continue
                raw = g.get("matchDateTimeUTC")
                dt = instant(raw) if raw else instant(g["matchDateTime"], ZoneInfo("Europe/Berlin"))
                h, a = g["team1"], g["team2"]
                outcomes = g.get("matchResults") or []
                full_time = next(
                    (result for result in outcomes
                     if result.get("resultTypeID") == 2), None)
                if full_time is None and g.get("matchIsFinished") and outcomes:
                    full_time = outcomes[-1]
                item = Game(str(g["matchID"]), "soccer", "\u5fb7\u7532", dt,
                            h["teamName"], a["teamName"], h.get("teamIconUrl", ""),
                            a.get("teamIconUrl", ""), "OpenLigaDB",
                            "final" if g.get("matchIsFinished") else "scheduled",
                            True,
                            final_score(full_time.get("pointsTeam1")) if full_time else None,
                            final_score(full_time.get("pointsTeam2")) if full_time else None)
            elif kind.startswith("nba"):
                status = int(g.get("gameStatus", 1))
                if status not in ((1, 2, 3) if include_final else (1, 2)):
                    continue
                h, a = g["homeTeam"], g["awayTeam"]
                raw = g.get("gameDateTimeUTC") or g.get("gameTimeUTC")
                if not raw:
                    continue
                def nba_name(t):
                    return (t.get("teamCity", "") + " " + t.get("teamName", "")).strip()
                def nba_logo(t):
                    return f"https://cdn.nba.com/logos/nba/{t['teamId']}/primary/L/logo.svg" if t.get("teamId") else ""
                item = Game(str(g["gameId"]), "basketball", "NBA", instant(raw), nba_name(h),
                            nba_name(a), nba_logo(h), nba_logo(a), "NBA",
                            "final" if status == 3 else ("live" if status == 2 else "scheduled"),
                            not bool(g.get("isTimeTBD")),
                            final_score(h.get("score")) if status == 3 else None,
                            final_score(a.get("score")) if status == 3 else None)
            elif kind in ("mlb", "npb", "kbo", "milb", "npb_archive", "kbo_archive"):
                status = g.get("status", {})
                state = str(status.get("abstractGameState", ""))
                # Public NPB/KBO archives use P/F/L; MLB Stats uses Preview/Final/Live.
                is_preview = state in ("Preview", "P", "Scheduled")
                is_live = state in ("Live", "L", "In Progress")
                is_final = state in ("Final", "F") or str(status.get("detailedState", "")).lower().startswith("final")
                if not (is_preview or is_live or (include_final and is_final)) or any(
                        w in str(status.get("detailedState", "")).lower()
                        for w in ("cancel", "postpon")):
                    continue
                h, a = g["teams"]["home"]["team"], g["teams"]["away"]["team"]
                if kind == "milb":
                    # The MiLB schedule feed may contain MLB exhibition opponents.
                    # All MLB franchise IDs are within 100-199; exclude cross-league games.
                    home_id, away_id = int(h["id"]), int(a["id"])
                    if 100 <= home_id < 200 or 100 <= away_id < 200:
                        continue
                league_name = {"mlb": "MLB", "npb": "NPB", "kbo": "KBO", "milb": "MiLB",
                               "npb_archive": "NPB", "kbo_archive": "KBO"}[kind]
                item = Game(str(g["gamePk"]), "baseball", league_name, instant(g["gameDate"]), h["name"], a["name"],
                            ("" if kind.endswith("_archive") else f"https://www.mlbstatic.com/team-logos/{h['id']}.svg"),
                            ("" if kind.endswith("_archive") else f"https://www.mlbstatic.com/team-logos/{a['id']}.svg"),
                            ("Public league score archive" if kind.endswith("_archive") else "MLB Stats API"),
                            "final" if is_final else ("live" if is_live else "scheduled"),
                            not status.get("startTimeTBD", False),
                            final_score((g["teams"]["home"]).get("score")) if is_final else None,
                            final_score((g["teams"]["away"]).get("score")) if is_final else None)
            elif kind == "cpbl":
                cpbl_status = str(g.get("status", "")).lower()
                if cpbl_status in ("postponed", "cancelled", "canceled") or (
                        cpbl_status in ("final", "finished") and not include_final):
                    continue
                team_map = {"AAA": "味全龍", "AEO": "富邦悍將", "AKP": "台鋼雄鷹",
                            "ACN": "中信兄弟", "AJL": "樂天桃猿", "ADD": "統一7-ELEVEn獅"}
                raw_date = str(g["date"])
                raw_time = str(g.get("time") or "18:35")
                dt = datetime.strptime(raw_date + " " + raw_time, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
                home_name = team_map.get(str(g["home"]), str(g["home"]))
                away_name = team_map.get(str(g["away"]), str(g["away"]))
                item = Game("cpbl-" + str(g.get("no", raw_date + raw_time)), "baseball", "CPBL", dt,
                            home_name, away_name,
                            fallback_team_logo("baseball_cpbl", home_name),
                            fallback_team_logo("baseball_cpbl", away_name),
                            "CPBL 2026 data",
                            "final" if cpbl_status in ("final", "finished") else "scheduled",
                            bool(g.get("time")),
                            final_score(g.get("hs", g.get("home_score", g.get("homeScore"))))
                            if cpbl_status in ("final", "finished") else None,
                            final_score(g.get("as", g.get("away_score", g.get("awayScore"))))
                            if cpbl_status in ("final", "finished") else None)
            else:
                comp = g["competitions"][0]
                status = comp.get("status", g.get("status", {})).get("type", {})
                is_final = bool(status.get("completed")) or status.get("state") == "post"
                if (is_final and not include_final) or any(
                        word in status.get("name", "").lower() for word in ("cancel", "postpon")):
                    continue
                h = next(c["team"] for c in comp["competitors"] if c.get("homeAway") == "home")
                a = next(c["team"] for c in comp["competitors"] if c.get("homeAway") == "away")
                is_soccer = kind.startswith("soccer_")
                label = (SOCCER_SLUG_LABELS.get(kind.removeprefix("soccer_"), "足球")
                         if is_soccer else
                         {"basketball_ncaa": "NCAA", "basketball_nbl": "NBL"}.get(kind, "NBA"))
                def espn_logo(team):
                    logos = team.get("logos", [])
                    return team.get("logo") or (logos[0].get("href", "") if logos else "")
                item = Game(str(g["id"]), "soccer" if is_soccer else "basketball", label,
                            instant(g["date"]), h["displayName"], a["displayName"],
                            espn_logo(h), espn_logo(a), "ESPN",
                            "final" if is_final else (
                                "live" if status.get("state") == "in" else "scheduled"),
                            comp.get("timeValid") is not False,
                            final_score(next((c.get("score") for c in comp["competitors"]
                                              if c.get("homeAway") == "home"), None))
                            if is_final else None,
                            final_score(next((c.get("score") for c in comp["competitors"]
                                              if c.get("homeAway") == "away"), None))
                            if is_final else None,
                            str(h.get("id") or ""), str(a.get("id") or ""))
            if item.home.strip() and item.away.strip() and item.home != item.away:
                out.append(item)
        except (KeyError, TypeError, ValueError, IndexError, AttributeError, StopIteration):
            continue
    return out


@dataclass
class Snapshot:
    games: list[Game] = field(default_factory=list)
    fetched: datetime | None = None
    errors: list[str] = field(default_factory=list)
    successes: int = 0
    stale: bool = False


class Fixtures:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.cache: dict[str, tuple[float, Snapshot]] = {}
        self.jobs: dict[str, asyncio.Task] = {}
        self.cooldown: dict[str, float] = {}
        self.retry_after: dict[str, float] = {}
        self.last: dict[str, Snapshot] = {}
        self.date_cache: dict[tuple[str, date], tuple[float, Snapshot]] = {}
        self.scheduled_retry_limit = asyncio.Semaphore(4)

    def cached_or_warm(self, sport: str) -> Snapshot:
        """Fast scheduled-cache read for buttons; never wait on upstream HTTP.

        The scheduled 09:00/15:00/20:00 refresh is still authoritative.
        If a free instance has just booted, run one deduplicated background
        fetch and immediately tell LINE that its results are pending.
        """
        cached = self.last.get(sport)
        if cached is not None:
            return cached
        task = self.jobs.get(sport)
        if task is None or task.done():
            task = asyncio.create_task(self.refresh(sport))
            self.jobs[sport] = task

            def log_background_failure(done: asyncio.Task):
                if done.cancelled():
                    return
                try:
                    done.result()
                except Exception as exc:
                    log.warning("fixture_warm_failed sport=%s kind=%s",
                                sport, type(exc).__name__)

            task.add_done_callback(log_background_failure)
        return Snapshot(errors=["refresh_pending"])

    async def source(self, name: str, url: str, params: dict, kind: str,
                     include_final: bool = False) -> tuple[list[Game], str | None]:
        if time.monotonic() < self.cooldown.get(name, 0):
            return [], name + ":cooldown"
        try:
            async with asyncio.timeout(8.0):
                response = await self.client.get(url, params=params)
                response.raise_for_status()
                if kind == "tpbl_html":
                    html = response.text
                    game_no = re.search(r"GAME\s*(\d+)", html, re.I)
                    date_match = re.search(r"(\d{2})/(\d{2})\s*\([^)]*\)\s*(\d{2}:\d{2})", html)
                    teams = re.findall(r"<h4[^>]*>([^<]{2,30})</h4>", html)
                    if not date_match:
                        # Fallback to visible text extraction patterns used by official game pages.
                        text_body = re.sub(r"<[^>]+>", " ", html)
                        date_match = re.search(r"(\d{2})/(\d{2})\s*\([^)]*\)\s*(\d{2}:\d{2})", text_body)
                        if not teams:
                            names = ["臺北台新戰神", "新北中信特攻", "新北國王", "桃園台啤永豐雲豹",
                                     "新竹御嵿攻城獅", "福爾摩沙夢想家", "高雄全家海神"]
                            teams = [name for name in names if name in text_body]
                    if not date_match or len(teams) < 2:
                        raise ValueError("TPBL game page parse failed")
                    today = datetime.now(TZ)
                    month, day, hm = date_match.groups()
                    # Winter fixtures belong to the season that began last summer.
                    season_start = today.year if today.month >= 7 else today.year - 1
                    y = season_start if int(month) >= 7 else season_start + 1
                    dt = datetime.strptime(f"{y}-{month}-{day} {hm}", "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
                    # Official page text is away first, home second.
                    away, home = teams[0], teams[1]
                    away_logo = fallback_team_logo("basketball_tpbl", away)
                    home_logo = fallback_team_logo("basketball_tpbl", home)
                    game = Game("tpbl-" + (game_no.group(1) if game_no else url.rsplit("/",1)[-1]),
                                "basketball", "TPBL", dt, home, away, home_logo, away_logo,
                                "TPBL 官方", "scheduled", True)
                    return [game], None
                parsed = parse_feed(kind, response.json(), include_final=include_final)
                if kind == "milb":
                    level = name.removeprefix("milb_").split("_date_")[0]
                    parsed = [replace(game, source="MiLB:" + level) for game in parsed]
                return parsed, None
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in (401, 403, 429):
                delay = 300
                try:
                    delay = max(delay, int(exc.response.headers.get("Retry-After", "300")))
                except ValueError:
                    pass
                self.cooldown[name] = time.monotonic() + min(delay, 86400)
            log.warning("fixture_source source=%s status=%s", name, status)
            return [], f"{name}:http_{status}"
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError) as exc:
            self.cooldown[name] = time.monotonic() + 30
            log.warning("fixture_source source=%s error=%s", name, type(exc).__name__)
            return [], name + ":" + type(exc).__name__

    def specs(self, sport: str, now: datetime) -> list[tuple]:
        if sport == "soccer":
            season = now.year if now.month >= 7 else now.year - 1
            return [("openliga", f"https://api.openligadb.de/getmatchdata/bl1/{season}", {}, "openliga")]
        for label, (key, slug) in SOCCER_LEAGUES.items():
            if sport == key:
                # ESPN often rejects long YYYYMMDD-YYYYMMDD ranges with HTTP 400.
                # Monthly YYYYMM requests are supported and cover the next fixtures.
                first = now.replace(day=1)
                second = (first + timedelta(days=32)).replace(day=1)
                months = (first, second)
                feeds = [
                    (f"{key}_espn_{month:%Y%m}",
                     f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard",
                     {"dates": month.strftime("%Y%m"), "limit": 250}, "soccer_" + slug)
                    for month in months
                ]
                if key == "soccer_bundesliga":
                    season = now.year if now.month >= 7 else now.year - 1
                    feeds.append(("openliga_backup", f"https://api.openligadb.de/getmatchdata/bl1/{season}", {}, "openliga"))
                return feeds
        if sport == "basketball":
            # The NBA CDN consistently returns 403 in the free Render region.
            # ESPN supports month-form YYYYMM (not a dashed date range);
            # cover both this and next month so upcoming NBA games remain visible.
            base = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
            first = now.replace(day=1)
            second = (first + timedelta(days=32)).replace(day=1)
            return [
                ("nba_espn_month_" + month.strftime("%Y%m"), base,
                 {"dates": month.strftime("%Y%m"), "limit": 250}, "espn")
                for month in (first, second)
            ] + [
                ("nba_espn_today", base,
                 {"dates": now.strftime("%Y%m%d"), "limit": 100}, "espn")
            ]
        if sport == "basketball_ncaa":
            return [
                ("ncaa_today", "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard",
                 {"dates": now.strftime("%Y%m%d"), "groups": "50", "limit": "100"}, "basketball_ncaa"),
                ("ncaa_next", "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard",
                 {"dates": (now + timedelta(days=1)).strftime("%Y%m%d"), "groups": "50", "limit": "100"}, "basketball_ncaa"),
            ]
        if sport == "basketball_nbl":
            # The Australian NBL can have several rest days; a one-day lookahead
            # reports no games even when the next round is already published.
            base = "https://site.api.espn.com/apis/site/v2/sports/basketball/nbl/scoreboard"
            first = now.replace(day=1)
            second = (first + timedelta(days=32)).replace(day=1)
            return [
                (f"nbl_month_{month:%Y%m}", base,
                 {"dates": month.strftime("%Y%m"), "limit": 250}, "basketball_nbl")
                for month in (first, second)
            ]
        if sport == "basketball_tpbl":
            return [
                ("tpbl_official_13", "https://tpbl.basketball/schedule/27554", {}, "tpbl_html"),
                ("tpbl_official_15", "https://tpbl.basketball/schedule/27556", {}, "tpbl_html"),
                ("tpbl_official_17", "https://tpbl.basketball/schedule/27558", {}, "tpbl_html"),
                ("tpbl_official_19", "https://tpbl.basketball/schedule/27560", {}, "tpbl_html"),
                ("tpbl_official_20", "https://tpbl.basketball/schedule/27561", {}, "tpbl_html"),
            ]
        if sport == "baseball":
            return [("mlb", "https://statsapi.mlb.com/api/v1/schedule",
                     {"sportId": 1, "startDate": (now - timedelta(days=1)).strftime("%Y-%m-%d"),
                      "endDate": (now + timedelta(days=240)).strftime("%Y-%m-%d")}, "mlb")]
        if sport == "baseball_npb":
            return [("npb_archive",
                     f"https://raw.githubusercontent.com/dentearl/npb-data/main/data/npb/{now.year}.json",
                     {}, "npb_archive")]
        if sport == "baseball_kbo":
            return [("kbo_archive",
                     f"https://raw.githubusercontent.com/dentearl/kbo-data/main/data/kbo/{now.year}.json",
                     {}, "kbo_archive")]
        if sport == "baseball_milb":
            # MiLB requires level-specific schedules (AAA/AA/High-A/A/Rookie).
            return [
                (f"milb_{sid}", "https://statsapi.mlb.com/api/v1/schedule",
                 {"sportId": sid, "startDate": (now - timedelta(days=1)).strftime("%Y-%m-%d"),
                  "endDate": (now + timedelta(days=180)).strftime("%Y-%m-%d")}, "milb")
                for sid in (11, 12, 13, 14, 16)
            ]
        if sport == "baseball_cpbl":
            return [("cpbl", "https://raw.githubusercontent.com/pochih/cpbl2026/main/cpbl_data.json", {}, "cpbl")]
        return []

    def specs_for_date(self, sport: str, selected: date) -> list[tuple]:
        """Query the requested Taiwan calendar date; do not reuse today's fixture window."""
        day = datetime.combine(selected, datetime.min.time(), tzinfo=TZ)
        dates = ((day - timedelta(days=1)).strftime("%Y%m%d"), day.strftime("%Y%m%d"))
        if sport == "basketball":
            base = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
            result = [(f"nba_date_{d}", base, {"dates": d, "limit": 250}, "espn")
                      for d in dates]
        elif sport in ("basketball_ncaa", "basketball_nbl"):
            slug = "mens-college-basketball" if sport == "basketball_ncaa" else "nbl"
            base = f"https://site.api.espn.com/apis/site/v2/sports/basketball/{slug}/scoreboard"
            result = [(f"{sport}_{d}", base, {"dates": d, "limit": 250}, sport)
                      for d in dates]
        elif sport in SOCCER_LEAGUE_LABELS:
            league = SOCCER_LEAGUE_LABELS[sport]
            slug = SOCCER_LEAGUES[league][1]
            base = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard"
            months = sorted({day.strftime("%Y%m"), (day - timedelta(days=1)).strftime("%Y%m")})
            result = [(f"{sport}_{month}", base, {"dates": month, "limit": 250},
                       "soccer_" + slug) for month in months]
            if sport == "soccer_bundesliga":
                season = day.year if day.month >= 7 else day.year - 1
                result.append(("openliga_date_backup",
                               f"https://api.openligadb.de/getmatchdata/bl1/{season}", {},
                               "openliga"))
        else:
            result = self.specs(sport, day)
            if sport in ("baseball", "baseball_milb"):
                start = (day - timedelta(days=1)).strftime("%Y-%m-%d")
                end = (day + timedelta(days=1)).strftime("%Y-%m-%d")
                result = [(name, url, {**params, "startDate": start, "endDate": end}, kind)
                          for name, url, params, kind in result]
        return [(f"{name}_date_{selected.isoformat()}", url, params, kind)
                for name, url, params, kind in result]

    async def on_date(self, sport: str, selected: date) -> Snapshot:
        """Fetch an exact-date snapshot without contaminating live/upcoming caches."""
        now = datetime.now(TZ)
        # Current-date scores can change quickly. Historical and future
        # schedules remain reusable until the next 09/15/20 update slot.
        slot = latest_analysis_slot(now) if selected != now.date() else "live"
        key = (sport, selected, slot)
        cached = self.date_cache.get(key)
        # Missing or failed upstream data gets a short retry window, never
        # a whole-day stale negative cache. Successful future/history pages
        # can stay cached within the current scheduled refresh slot.
        verified_cache = (cached is not None and
                          cached[1].successes > 0 and not cached[1].errors)
        cache_ttl = (15 * 3600 if selected != now.date() and verified_cache
                     else 240)
        if cached and time.monotonic() - cached[0] < cache_ttl:
            log.info("dated_fixture_cache_hit sport=%s age_s=%d",
                     sport, int(time.monotonic() - cached[0]))
            return cached[1]
        # Pre-match "立即分析" must not fetch the exact same ESPN fixtures
        # again when the planned 09/15/20 refresh already verified them.
        # Only reuse scheduled *future* kickoffs. Live, final or past fixtures
        # need a new authoritative result instead of a stale pregame card.
        previous = self.last.get(sport)
        record = self.cache.get(sport)
        now = datetime.now(TZ)
        if (selected >= now.date() and previous and record and
                previous.successes > 0 and
                time.monotonic() - record[0] < 15 * 3600):
            available = [game for game in previous.games
                         if game.start.date() == selected
                         and game.start > now and game.state == "scheduled"]
            if available:
                snap = Snapshot(available, previous.fetched, previous.errors,
                                previous.successes, previous.stale)
                self.date_cache[key] = (time.monotonic(), snap)
                log.info("dated_analysis_fixture_cache_hit sport=%s date=%s games=%s",
                         sport, selected, len(available))
                return snap
        specs = self.specs_for_date(sport, selected)
        if not specs:
            return Snapshot(errors=["no_source_for_date"])
        results = await asyncio.gather(
            *(self.source(*spec, include_final=True) for spec in specs),
            return_exceptions=True)
        unique = {}
        errors = []
        successes = 0
        for result in results:
            if isinstance(result, BaseException):
                errors.append("source_exception")
                continue
            games, error = result
            if error:
                errors.append(error)
            else:
                successes += 1
            for game in games:
                if game.start.date() != selected:
                    continue
                signature = (game.start.isoformat(), game.home.casefold(), game.away.casefold())
                unique.setdefault(signature, game)
        snap = Snapshot(sorted(unique.values(), key=lambda game: game.start),
                        datetime.now(TZ), errors, successes)
        if len(self.date_cache) >= 120:
            self.date_cache.pop(next(iter(self.date_cache)))
        self.date_cache[key] = (time.monotonic(), snap)
        log.info("dated_fixture_result sport=%s date=%s count=%s successes=%s failures=%s",
                 sport, selected, len(snap.games), successes, len(errors))
        return snap

    async def refresh(self, sport: str, *, retry_transient: bool = False) -> Snapshot:
        now = datetime.now(TZ)
        specs = self.specs(sport, now)
        results = await asyncio.gather(*(self.source(*spec) for spec in specs))
        if retry_transient:
            # The regular fixture slots are several hours apart. Recover an
            # isolated transient failure within this same slot, retaining all
            # successful source responses. Respect source()'s 30s cooldown.
            transient = {"ConnectTimeout", "ReadTimeout", "WriteTimeout",
                         "PoolTimeout", "TimeoutError", "ConnectError",
                         "ReadError", "WriteError", "RemoteProtocolError",
                         "http_500", "http_502", "http_503", "http_504"}
            indices = [i for i, (_, error) in enumerate(results)
                       if error and error.rsplit(":", 1)[-1] in transient]
            if indices:
                await asyncio.sleep(31)
                async def retry_one(i):
                    async with self.scheduled_retry_limit:
                        return i, await self.source(*specs[i])
                recovered = await asyncio.gather(*(retry_one(i) for i in indices))
                for i, result in recovered:
                    results[i] = result
                log.info("fixture_transient_recovery sport=%s retried=%s recovered=%s",
                         sport, len(indices), sum(result[1] is None for _, result in recovered))
        errors = [error for _, error in results if error]
        # Source errors are independent: a failed NBA source cannot skip the others.
        unique: dict[tuple, Game] = {}
        for games, error in results:
            for g in games:
                key = (g.start.isoformat(), g.home.casefold(), g.away.casefold())
                unique.setdefault(key, g)
        snap = Snapshot(sorted(unique.values(), key=lambda g: g.start), now, errors,
                        sum(error is None for _, error in results))
        old = self.cache.get(sport)
        # Three planned daily fixture refreshes; ordinary menu taps reuse cache.
        # Explicit scheduler refresh() calls still bypass this per-tap cooldown.
        self.retry_after[sport] = time.monotonic() + 14 * 3600
        if not snap.games and errors and old and old[1].games and time.monotonic() - old[0] < 15 * 3600:
            cached_result = Snapshot(old[1].games, old[1].fetched, errors, snap.successes, True)
            self.last[sport] = cached_result
            return cached_result
        self.last[sport] = snap
        if snap.successes:
            self.cache[sport] = (time.monotonic(), snap)
        log.info("fixture_result sport=%s count=%s successes=%s failures=%s",
                 sport, len(snap.games), snap.successes, len(errors))
        return snap

    async def get(self, sport: str) -> Snapshot:
        old = self.cache.get(sport)
        if sport in self.last and time.monotonic() < self.retry_after.get(sport, 0):
            return self.last[sport]
        task = self.jobs.get(sport)
        if not task or task.done():
            task = asyncio.create_task(self.refresh(sport))
            self.jobs[sport] = task
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=6.0)
        except (TimeoutError, httpx.HTTPError):
            if old and time.monotonic() - old[0] < 15 * 3600:
                return Snapshot(old[1].games, old[1].fetched, ["refresh_timeout"], 0, True)
            return Snapshot(errors=["refresh_timeout"])

    async def close(self):
        for task in self.jobs.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.jobs.values(), return_exceptions=True)


def select_games(games: list[Game], now: datetime, today: bool = False,
                 future: bool = False, on_date: date | None = None) -> list[Game]:
    if on_date is not None:
        valid = [g for g in games if g.start.date() == on_date]
    elif today:
        # Today's calendar day in Asia/Taipei. No fallback to tomorrow.
        valid = [g for g in games if g.start.date() == now.date()]
    elif future:
        # Strictly exclude today, even games starting later tonight.
        valid = [g for g in games if g.start.date() > now.date()]
    else:
        valid = [g for g in games if g.state == "live" or g.start >= now or
                 (not g.time_known and g.start.date() >= now.date())]
    return sorted(valid, key=lambda g: (g.state != "live", g.start))[:12]


def text(value: str, size="sm", color="#334155", weight="regular") -> dict:
    return {"type": "text", "text": str(value)[:1000] or "-", "size": size,
            "color": color, "weight": weight, "wrap": True}


def button(label: str, command: str, color="#0F766E") -> dict:
    return {"type": "button", "style": "primary", "height": "sm", "color": color,
            "action": {"type": "message", "label": label[:20], "text": command[:300]}}


def quick_menu() -> dict:
    labels = [
        ("⚽ 足球", "足球"), ("🏀 籃球", "籃球"), ("⚾ 棒球", "棒球"),
        ("📅 今日賽事", TODAY), ("📆 指定日期", SPECIFIED),
        ("🗓️ 未來賽事", FUTURE), ("📊 賠率分析", "檢視賠率"), ("🏠 主選單", MENU),
    ]
    return {"items": [{"type": "action", "action": {"type": "message", "label": label, "text": cmd}}
                      for label, cmd in labels]}


CATEGORY_SOURCES = {
    "足球": ("soccer_epl", "soccer_laliga", "soccer_bundesliga",
             "soccer_seriea", "soccer_ligue1", "soccer_ucl"),
    "籃球": ("basketball", "basketball_ncaa", "basketball_nbl", "basketball_tpbl"),
    "棒球": ("baseball", "baseball_npb", "baseball_kbo", "baseball_cpbl", "baseball_milb"),
}


LEAGUE_CATEGORIES = {
    "足球": tuple(SOCCER_LEAGUES),
    "籃球": ("NBA", "NCAA", "NBL", "TPBL"),
    "棒球": ("MLB", "NPB", "KBO", "CPBL", "MiLB"),
}


def calendar_action() -> dict:
    now = datetime.now(TZ).date()
    return {"type": "datetimepicker", "label": "📆 從日曆選日期",
            "data": "cmd:" + SPECIFIED, "mode": "date",
            "initial": now.isoformat(),
            "min": (now - timedelta(days=365)).isoformat(),
            "max": (now + timedelta(days=365)).isoformat()}


def date_category_menu(mode: str, selected: date | None = None) -> dict:
    if mode == SPECIFIED and selected is None:
        title = "指定日期賽事"
        desc = "選擇日期，再挑選球類與聯盟；只列出該日真實賽程"
        actions = [
            {"type": "button", "style": "primary", "color": "#7C3AED",
             "height": "sm", "action": calendar_action()},
            text("也可直接輸入：指定日期賽事2026-06-20", "xs", "#64748B"),
            button("📅 回到今日賽事", TODAY, "#0F766E"),
            button("🏠 回主選單", MENU, "#334155"),
        ]
    else:
        title = (str(selected) + " 賽事") if mode == SPECIFIED else (
            "今日賽事" if mode == TODAY else "未來賽事")
        desc = ("只顯示台灣時間 " + str(selected) + " 的賽事" if selected else (
            "僅顯示台灣時間今日賽事" if mode == TODAY else
            "僅顯示明天起的賽事，不包含今日"))
        prefix = (SPECIFIED + selected.isoformat()) if mode == SPECIFIED else mode
        actions = [button("⚽ 足球", prefix + "足球", "#0F766E"),
                   button("🏀 籃球", prefix + "籃球", "#C2410C"),
                   button("⚾ 棒球", prefix + "棒球", "#7C3AED"),
                   {"type": "button", "style": "secondary", "height": "sm",
                    "action": calendar_action()},
                   button("🏠 回主選單", MENU, "#334155")]
    return {"type": "flex", "altText": title + "｜選擇賽事",
            "quickReply": quick_menu(),
            "contents": {"type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical",
                           "backgroundColor": "#0F172A", "paddingAll": "16px",
                           "contents": [text("📅 " + title, "lg", "#FFFFFF", "bold"),
                                        text(desc, "sm", "#CBD5E1")]},
                "body": {"type": "box", "layout": "vertical", "spacing": "md",
                         "contents": actions}}}


def date_league_menu(mode: str, category: str, selected: date) -> dict:
    prefix = SPECIFIED + selected.isoformat() if mode == SPECIFIED else TODAY
    options = LEAGUE_CATEGORIES[category]
    palette = "#7C3AED" if category == "棒球" else "#0F766E"
    contents = [button("🔎 " + label, prefix + label, palette) for label in options]
    contents.append(button("📆 更換日期", SPECIFIED, "#334155"))
    return {"type": "flex",
            "altText": f"{selected}｜{category}｜選擇聯盟",
            "quickReply": quick_menu(),
            "contents": {"type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical",
                           "backgroundColor": "#0F172A", "paddingAll": "16px",
                           "contents": [text(f"{selected}｜{category}", "lg", "#FFFFFF", "bold"),
                                        text("選擇聯盟後僅顯示指定日期的實際對戰", "sm", "#CBD5E1")]},
                "body": {"type": "box", "layout": "vertical", "spacing": "sm",
                         "contents": contents}}}



NBA_LOGO_IDS = {
    "Atlanta Hawks": 1610612737, "Boston Celtics": 1610612738,
    "Brooklyn Nets": 1610612751, "Charlotte Hornets": 1610612766,
    "Chicago Bulls": 1610612741, "Cleveland Cavaliers": 1610612739,
    "Dallas Mavericks": 1610612742, "Denver Nuggets": 1610612743,
    "Detroit Pistons": 1610612765, "Golden State Warriors": 1610612744,
    "Houston Rockets": 1610612745, "Indiana Pacers": 1610612754,
    "LA Clippers": 1610612746, "Los Angeles Clippers": 1610612746,
    "Los Angeles Lakers": 1610612747, "Memphis Grizzlies": 1610612763,
    "Miami Heat": 1610612748, "Milwaukee Bucks": 1610612749,
    "Minnesota Timberwolves": 1610612750, "New Orleans Pelicans": 1610612740,
    "New York Knicks": 1610612752, "Oklahoma City Thunder": 1610612760,
    "Orlando Magic": 1610612753, "Philadelphia 76ers": 1610612755,
    "Phoenix Suns": 1610612756, "Portland Trail Blazers": 1610612757,
    "Sacramento Kings": 1610612758, "San Antonio Spurs": 1610612759,
    "Toronto Raptors": 1610612761, "Utah Jazz": 1610612762,
    "Washington Wizards": 1610612764,
}
MLB_LOGO_IDS = {
    "Los Angeles Angels": 108, "Arizona Diamondbacks": 109,
    "Baltimore Orioles": 110, "Boston Red Sox": 111,
    "Chicago Cubs": 112, "Cincinnati Reds": 113,
    "Cleveland Guardians": 114, "Colorado Rockies": 115,
    "Detroit Tigers": 116, "Houston Astros": 117,
    "Kansas City Royals": 118, "Los Angeles Dodgers": 119,
    "Washington Nationals": 120, "New York Mets": 121,
    "Athletics": 133, "Oakland Athletics": 133,
    "Pittsburgh Pirates": 134, "San Diego Padres": 135,
    "Seattle Mariners": 136, "San Francisco Giants": 137,
    "St. Louis Cardinals": 138, "Tampa Bay Rays": 139,
    "Texas Rangers": 140, "Toronto Blue Jays": 141,
    "Minnesota Twins": 142, "Philadelphia Phillies": 143,
    "Atlanta Braves": 144, "Chicago White Sox": 145,
    "Miami Marlins": 146, "New York Yankees": 147,
    "Milwaukee Brewers": 158,
}


# Known TPBL team emblems from identifiable league/team and sports sources.
# These are references only; no odds API request is needed for images.
TPBL_LOGOS = dict(TPBL_OFFICIAL_BADGES)


def logo_key(name: str) -> str:
    return re.sub(r"[^\w]", "", str(name or "")).casefold()


# ESPN's direct PNG assets avoid SVG conversion through third-party proxies.
# Official league IDs remain the canonical keys for NBA / MLB lookup.
NBA_ESPN_SLUGS = {
    "Atlanta Hawks":"atl", "Boston Celtics":"bos", "Brooklyn Nets":"bkn",
    "Charlotte Hornets":"cha", "Chicago Bulls":"chi", "Cleveland Cavaliers":"cle",
    "Dallas Mavericks":"dal", "Denver Nuggets":"den", "Detroit Pistons":"det",
    "Golden State Warriors":"gsw", "Houston Rockets":"hou", "Indiana Pacers":"ind",
    "LA Clippers":"lac", "Los Angeles Clippers":"lac", "Los Angeles Lakers":"lal",
    "Memphis Grizzlies":"mem", "Miami Heat":"mia", "Milwaukee Bucks":"mil",
    "Minnesota Timberwolves":"min", "New Orleans Pelicans":"no",
    "New York Knicks":"ny", "Oklahoma City Thunder":"okc",
    "Orlando Magic":"orl", "Philadelphia 76ers":"phi", "Phoenix Suns":"phx",
    "Portland Trail Blazers":"por", "Sacramento Kings":"sac",
    "San Antonio Spurs":"sa", "Toronto Raptors":"tor",
    "Utah Jazz":"utah", "Washington Wizards":"was",
}


MLB_ESPN_SLUGS = {
    "Los Angeles Angels":"laa", "Arizona Diamondbacks":"ari",
    "Baltimore Orioles":"bal", "Boston Red Sox":"bos",
    "Chicago Cubs":"chc", "Cincinnati Reds":"cin",
    "Cleveland Guardians":"cle", "Colorado Rockies":"col",
    "Detroit Tigers":"det", "Houston Astros":"hou",
    "Kansas City Royals":"kc", "Los Angeles Dodgers":"lad",
    "Washington Nationals":"wsh", "New York Mets":"nym",
    "Athletics":"oak", "Oakland Athletics":"oak",
    "Pittsburgh Pirates":"pit", "San Diego Padres":"sd",
    "Seattle Mariners":"sea", "San Francisco Giants":"sf",
    "St. Louis Cardinals":"stl", "Tampa Bay Rays":"tb",
    "Texas Rangers":"tex", "Toronto Blue Jays":"tor",
    "Minnesota Twins":"min", "Philadelphia Phillies":"phi",
    "Atlanta Braves":"atl", "Chicago White Sox":"chw",
    "Miami Marlins":"mia", "New York Yankees":"nyy",
    "Milwaukee Brewers":"mil",
}


def official_logo(league: str, team: str) -> str:
    source = NBA_LOGO_IDS if league == "NBA" else MLB_LOGO_IDS if league == "MLB" else {}
    wanted = {logo_key(team), logo_key(chinese_name(team))}
    for name, ident in source.items():
        if wanted & {logo_key(name), logo_key(chinese_name(name))}:
            if league == "NBA":
                slug = NBA_ESPN_SLUGS.get(name)
                if slug:
                    return f"https://a.espncdn.com/i/teamlogos/nba/500/{slug}.png"
            if league == "MLB":
                slug = MLB_ESPN_SLUGS.get(name)
                if slug:
                    return f"https://a.espncdn.com/i/teamlogos/mlb/500/{slug}.png"
    return ""


def register_logo(logos: dict, name: str, url: str) -> None:
    if isinstance(url, str) and url.startswith("https://"):
        for alias in (name, chinese_name(name)):
            if alias:
                logos.setdefault(logo_key(alias), url)


def odds_logo_lookup(fixtures, league: str) -> dict[str, str]:
    """Verified match feeds plus official IDs for NBA and MLB."""
    source_key = {"NBA":"basketball", "NCAA":"basketball_ncaa",
        "NBL":"basketball_nbl", "TPBL":"basketball_tpbl",
        "MLB":"baseball", "NPB":"baseball_npb", "KBO":"baseball_kbo",
        "CPBL":"baseball_cpbl", "MiLB":"baseball_milb",
        **{name: pair[0] for name, pair in SOCCER_LEAGUES.items()}}.get(league)
    logos = {}
    for name in (NBA_LOGO_IDS if league == "NBA" else
                 MLB_LOGO_IDS if league == "MLB" else {}):
        register_logo(logos, name, official_logo(league, name))
    if league == "TPBL":
        for name, url in TPBL_LOGOS.items():
            register_logo(logos, name, url)
    snapshot = fixtures.last.get(source_key) if source_key else None
    if snapshot:
        for game in snapshot.games:
            for team, image in ((game.home, game.home_logo),
                                (game.away, game.away_logo)):
                register_logo(logos, team, fallback_team_logo(source_key, team, image))
    return logos


def odds_team_row(name: str, logo: str, role: str) -> dict:
    # The previous external image URLs frequently broke on LINE. All badge
    # slots now use our verified 128px PNG endpoint with a local fallback.
    parts = [{"type": "image", "url": team_logo_url(name, logo),
              "size": "48px", "flex": 0, "aspectMode": "fit",
              "aspectRatio": "1:1"}]
    parts.append({"type": "box", "layout": "vertical", "flex": 1,
                  "contents": [text(role, "xxs", "#64748B"),
                               text(name, "sm", "#0F172A", "bold")]})
    return {"type": "box", "layout": "horizontal", "spacing": "sm",
            "alignItems": "center", "contents": parts}

def odds_team_logo(logos: dict[str, str], original: str) -> str:
    """Match translated, English and bilingual API team labels."""
    raw = str(original or "").replace("（", "(").replace("）", ")").strip()
    candidates = [raw, chinese_name(raw)]
    if "(" in raw and ")" in raw:
        zh, eng = raw.split("(", 1)
        eng = eng.split(")", 1)[0]
        candidates.extend((zh.strip(), eng.strip(), chinese_name(eng.strip())))
    for candidate in candidates:
        image = logos.get(logo_key(candidate))
        if image:
            return image
    return ""


def estimated_fair_odds(home: str, away: str, league: str, metrics: dict | None) -> dict | None:
    """Uncalibrated fair odds from verified five-game form; not a bookmaker quote."""
    if not isinstance(metrics, dict) or metrics.get("form_games") != 5:
        return None
    rates = metrics.get("form_rates")
    if not isinstance(rates, (list, tuple)) or len(rates) != 2:
        return None
    try:
        a, b = (float(value) for value in rates)
    except (ValueError, TypeError):
        return None
    if not all(math.isfinite(v) and 0 <= v <= 1 for v in (a, b)):
        return None
    # Laplace smoothing of five W/L observations avoids 0% and 100% odds.
    sa, sb = (5 * a + 1) / 7, (5 * b + 1) / 7
    home_share = sa / (sa + sb)
    soccer = league in SOCCER_LEAGUES
    draw_probability = 0.0
    if soccer:
        draws = metrics.get("form_draw_rates")
        if not isinstance(draws, (list, tuple)) or len(draws) != 2:
            return None
        try:
            observed = (float(draws[0]) + float(draws[1])) / 2
        except (ValueError, TypeError):
            return None
        if not math.isfinite(observed) or not 0 <= observed <= 1:
            return None
        # A deliberately transparent, shrunk draw-rate estimate; not calibrated.
        draw_probability = max(0.12, min(0.40, (5 * observed + 1) / 7))
    home_probability = (1 - draw_probability) * home_share
    away_probability = (1 - draw_probability) * (1 - home_share)
    return {"home": home, "away": away, "home_probability": home_probability,
            "away_probability": away_probability, "draw_probability": draw_probability,
            "home_price": round(1 / home_probability, 2),
            "away_price": round(1 / away_probability, 2),
            "draw_price": round(1 / draw_probability, 2) if soccer else None,
            "expected_total": metrics.get("expected_total"),
            "expected_margin": metrics.get("expected_margin"),
            "model_total": metrics.get("total"),
            "model_handicap": metrics.get("handicap")}


def ai_fair_odds_card(league: str, item: dict, logos: dict[str, str] | None = None) -> dict:
    """Dedicated Taiwan-only model card. Never use market/API quote formatting."""
    logos = logos or {}
    home, away = item["home"], item["away"]
    lines = [
        f"🏆 {team_display(home)}｜合理賠率 {item['home_price']:.2f}｜推估 {item['home_probability']*100:.1f}%",
        f"🏆 {team_display(away)}｜合理賠率 {item['away_price']:.2f}｜推估 {item['away_probability']*100:.1f}%",
    ]
    if item.get("draw_price") is not None:
        lines.append(f"🤝 和局｜合理賠率 {item['draw_price']:.2f}｜推估 {item['draw_probability']*100:.1f}%")
    if item.get("model_total"):
        lines.append("📈 " + str(item["model_total"]))
    if item.get("model_handicap"):
        lines.append("⚖️ " + str(item["model_handicap"]))
    lines.append("依雙方最近五場戰績推算，僅供參考；非台灣運彩官方賠率，亦非校準過的預測機率。")
    return {"type": "flex", "altText": f"{league}｜AI 模型合理賠率",
            "quickReply": quick_menu(),
            "contents": {"type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical", "paddingAll": "16px",
                           "backgroundColor": "#0F172A",
                           "contents": [text(f"📊 {league}｜AI 合理賠率", "lg", "#FFFFFF", "bold"),
                                        text("模型試算｜不是官方盤口", "sm", "#CBD5E1")]},
                "body": {"type": "box", "layout": "vertical", "spacing": "md",
                         "paddingAll": "14px", "contents": [
                             odds_team_row(team_display(home), odds_team_logo(logos, home), "主隊"),
                             odds_team_row(team_display(away), odds_team_logo(logos, away), "客隊"),
                             *(text(line, "sm", "#334155") for line in lines)]},
                "footer": {"type": "box", "layout": "vertical", "spacing": "sm",
                           "contents": [button("↩ 選擇其他賽事", "賠率台灣運彩" + league, "#334155"),
                                        button("🏠 回主選單", MENU, "#334155")]}}}


def odds_fixture_picker(provider: str, league: str, records: list[dict],
                        logos: dict[str, str] | None = None, page: int = 0) -> dict:
    """Compact four-fixture pages with visible logos, not a huge carousel.

    Opening an event is always an explicit action; pagination uses cached
    records only, so it cannot spend another API request.
    """
    origin = "娛樂平台" if provider == "platform" else "台灣運彩"
    sport = odds_sport_for_league(league)
    logos = logos or {}
    records = records[:30]
    total = len(records)
    final_page = max(0, (total - 1) // ODDS_PAGE_SIZE)
    page = min(max(0, int(page)), final_page)
    start_index = page * ODDS_PAGE_SIZE
    visible = records[start_index:start_index + ODDS_PAGE_SIZE]
    entries = []
    for index, item in enumerate(visible, start_index):
        stamp = str(item.get("start") or "")
        try:
            when = instant(stamp).strftime("%m/%d %H:%M")
        except (ValueError, TypeError):
            when = stamp[:16] or "賽事時間待確認"
        away = team_display(str(item.get("away") or "-"))
        home = team_display(str(item.get("home") or "-"))
        command = f"賠率單場{origin}{league}#{index}"
        entries.append({
            "type": "box", "layout": "vertical", "spacing": "xs",
            "paddingAll": "12px", "cornerRadius": "10px",
            "backgroundColor": "#F1F5F9",
            "action": {"type": "message", "label": "查看本場賠率", "text": command},
            "contents": [
                text("🕒 " + when + "｜點此查看本場賠率", "xs", "#64748B"),
                {"type": "box", "layout": "horizontal", "spacing": "sm",
                 "alignItems": "center",
                 "contents": [
                     {"type": "image", "url": team_logo_url(away,
                         odds_team_logo(logos, item.get("away")), sport),
                      "size": "36px", "flex": 0,
                      "aspectMode": "fit", "aspectRatio": "1:1"},
                     {"type": "text", "text": away + " VS " + home,
                      "size": "sm", "weight": "bold",
                      "color": "#0F172A", "wrap": True, "flex": 1},
                     {"type": "image", "url": team_logo_url(home,
                         odds_team_logo(logos, item.get("home")), sport),
                      "size": "36px", "flex": 0,
                      "aspectMode": "fit", "aspectRatio": "1:1"},
                 ]},
            ]})
        # Display quoted numbers in the event list, not only after opening
        # the detail view. Prices are displayed only if actually provided.
        prices = []
        for label, key in (("主", "home_price"), ("和", "draw_price"),
                           ("客", "away_price")):
            value = item.get(key)
            if isinstance(value, (int, float)) and 1 < value < 1000:
                prices.append(f"{label} {value:.2f}")
        if prices:
            entries[-1]["contents"].append(
                text("🏆 獨贏｜" + "／".join(prices), "sm", "#0F766E", "bold"))
        totals = item.get("total")
        if isinstance(totals, (int, float)) and totals > 0:
            if (isinstance(item.get("over_price"), (int, float)) and
                    isinstance(item.get("under_price"), (int, float))):
                entries[-1]["contents"].append(
                    text(f"📈 大小 {totals:g}｜大 {item['over_price']:.2f}／小 {item['under_price']:.2f}",
                         "xs", "#475569"))
        handicap = item.get("spread")
        if isinstance(handicap, (int, float)):
            if (isinstance(item.get("spread_home_price"), (int, float)) and
                    isinstance(item.get("spread_away_price"), (int, float))):
                entries[-1]["contents"].append(
                    text(f"⚖️ 主讓分 {handicap:+g}｜主 {item['spread_home_price']:.2f}／客 {item['spread_away_price']:.2f}",
                         "xs", "#475569"))
    if not entries:
        entries = [text("這個聯賽目前沒有可核實的賽事賠率。", "sm", "#64748B")]
    footer_buttons = []
    if page > 0:
        footer_buttons.append(button(
            "⬅ 上一頁", f"賠率頁{origin}{league}#{page - 1}", "#0F766E"))
    if page < final_page:
        footer_buttons.append(button(
            "下一頁 ➡", f"賠率頁{origin}{league}#{page + 1}", "#0F766E"))
    footer_buttons.extend([
        button("↩ 返回聯賽分類", "賠率分類" + origin + sport, "#334155"),
        button("🏠 回主選單", MENU, "#334155"),
    ])
    return {"type": "flex",
            "altText": f"{origin}｜{league}｜{total}場有賠率賽事（第{page+1}/{final_page+1}頁）",
            "quickReply": quick_menu(),
            "contents": {
                "type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical",
                           "backgroundColor": "#0F172A",
                           "paddingAll": "16px", "contents": [
                               text(ODDS_EMOJIS[sport] + " " + league + "｜賽事列表",
                                    "lg", "#FFFFFF", "bold"),
                               text(f"共 {total} 場｜第 {page+1}/{final_page+1} 頁｜每頁最多 4 場",
                                    "sm", "#CBD5E1")]},
                "body": {"type": "box", "layout": "vertical", "spacing": "sm",
                         "paddingAll": "12px", "contents": entries},
                "footer": {"type": "box", "layout": "vertical", "spacing": "sm",
                           "paddingAll": "12px", "contents": footer_buttons}}}

def odds_single_match_card(provider: str, league: str, item: dict,
                           logos: dict[str, str] | None = None) -> dict:
    """Show only the selected matchup with its verified API quote."""
    source = "娛樂平台" if provider == "platform" else "台灣運彩"
    logos = logos or {}
    body_lines = format_book(item).split("\n")
    original_matchup = str(item.get("home") or "-") + " vs " + str(item.get("away") or "-")
    translated_matchup = team_display(item.get("home") or "-") + " VS " + team_display(item.get("away") or "-")
    body_lines = [translated_matchup if line == original_matchup else line for line in body_lines]
    # Subtle section icons exclusively in the final single-match odds card.
    odds_icons = (
        ("獨贏賠率", "🏆 "), ("盤口隱含機率", "📊 "),
        ("大小盤", "📈 "), ("讓球／讓分", "⚖️ "),
        ("盤口更新：", "🕒 "),
    )
    decorated = []
    for line in body_lines:
        prefix = next((emoji for label, emoji in odds_icons if line.startswith(label)), "")
        decorated.append(prefix + line)
    rows = [text(line, "sm", "#334155") for line in decorated]
    rows.append({"type": "separator", "color": "#CBD5E1", "margin": "md"})
    rows.append(text("🧠 賠率市場分析", "md", "#0F766E", "bold"))
    # Never mix up official Taiwan prices with other platform data or make up
    # an absent point spread / O-U line. This is price-based market context.
    for insight in odds_market_insights(
            item, soccer=odds_sport_for_league(league) == "足球"):
        rows.append(text(insight, "sm", "#334155"))
    rows.append(text(("官網截圖人工核對｜非即時賠率，請以官網當下盤口為準"
                      if "截圖" in str(item.get("source") or "") else
                      "台灣運彩賠率紀錄｜非官網即時同步；請以官網最新公告為準")
                     if provider == "tw" else "當日賠率資料｜實際盤口以平台為準",
                     "xs", "#64748B"))
    return {"type": "flex", "altText": (league + "｜" + team_display(item.get("home") or "-") +
            " VS " + team_display(item.get("away") or "-") + " 賠率分析")[:400],
            "quickReply": quick_menu(),
            "contents": {"type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical", "paddingAll": "16px",
                           "backgroundColor": "#0F172A",
                           "contents": [text("📊 " + league + "｜賠率分析", "lg", "#FFFFFF", "bold"),
                                        text(team_display(item.get("home") or "-") + " VS " + team_display(item.get("away") or "-"),
                                             "sm", "#CBD5E1")]},
                "body": {"type": "box", "layout": "vertical", "spacing": "md",
                         "paddingAll": "14px", "contents": [
                             odds_team_row(team_display(item.get("home") or "-"),
                                           odds_team_logo(logos, item.get("home")), "主隊"),
                             odds_team_row(team_display(item.get("away") or "-"),
                                           odds_team_logo(logos, item.get("away")), "客隊"),
                             *rows]},
                "footer": {"type": "box", "layout": "vertical", "spacing": "sm",
                           "contents": [button("↩ 選擇其他賽事", "賠率" + source + league, "#334155"),
                                        button("📂 返回聯賽分類",
                                               "賠率分類" + source + odds_sport_for_league(league),
                                               "#334155"),
                                        button("🏠 回主選單", MENU, "#334155")]}}}


def jbot_trial_access(user_id: str | None) -> bool:
    """Free JBot evaluation is for the authorized tester, never the public bot."""
    allowed = {entry.strip() for entry in re.split(
        r"[,;\s]+", os.getenv("JBOT_TRIAL_USER_IDS", "")) if entry.strip()}
    return bool(user_id and user_id in allowed)


def odds_category_menu() -> dict:
    return {"type": "flex", "altText": "賠率分析｜選擇來源",
            "quickReply": quick_menu(),
            "contents": {"type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical",
                           "backgroundColor": "#0F172A", "paddingAll": "16px",
                           "contents": [text("📊 賠率分析", "lg", "#FFFFFF", "bold"),
                                        text("台灣運彩選項僅顯示可核實盤口，絕不使用 AI 推估", "sm", "#CBD5E1")]},
                "body": {"type": "box", "layout": "vertical", "spacing": "md",
                         "contents": [button("🇹🇼 台灣運彩賠率", "台灣運彩賠率", "#334155"),
                                      button("🎮 娛樂平台賠率", "娛樂平台賠率", "#334155"),
                                      button("🏠 回主選單", MENU, "#334155")]}}}


ODDS_GROUPS = {
    "台灣運彩": {
        "足球": ("足球", "英超", "西甲", "德甲", "義甲", "法甲", "歐冠"),
        "籃球": ("NBA", "NCAA", "NBL", "TPBL"),
        "棒球": ("MLB", "NPB", "KBO", "CPBL", "MiLB"),
    },
    "娛樂平台": {
        "足球": ("英超", "西甲", "德甲", "義甲", "法甲", "歐冠"),
        "籃球": ("NBA", "NCAA", "NBL", "TPBL"),
        "棒球": ("MLB", "NPB", "KBO", "CPBL", "MiLB"),
    },
}
ODDS_EMOJIS = {"足球": "⚽", "籃球": "🏀", "棒球": "⚾"}
ODDS_COLORS = {"足球": "#0F766E", "籃球": "#C2410C", "棒球": "#7C3AED"}
ODDS_PAGE_SIZE = 4


def odds_sport_for_league(league: str) -> str:
    if league in ("足球", "英超", "西甲", "德甲", "義甲", "法甲", "歐冠"):
        return "足球"
    if league in ("NBA", "NCAA", "NBL", "TPBL"):
        return "籃球"
    return "棒球"


def odds_today_available(gateway: OddsGateway) -> dict[str, int]:
    """Count only today's actually verified Taiwan lottery quotes.

    Opening a menu must never trigger an unauthorized API query or spend quota.
    """
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    leagues = dict.fromkeys(league
        for categories in ODDS_GROUPS["台灣運彩"].values()
        for league in categories)
    return {league: len(gateway.official_daily_rows(league, today))
            for league in leagues}


def odds_available_menu(available: dict[str, int], probe: dict | None = None) -> dict:
    """Direct entry to events with actual verified Taiwan odds today."""
    total = sum(available.values())
    rows = [
        button(f"✅ {ODDS_EMOJIS[odds_sport_for_league(league)]} {league}｜{count} 場",
               "賠率台灣運彩" + league, ODDS_COLORS[odds_sport_for_league(league)])
        for league, count in available.items() if count
    ]
    if not rows:
        error = (probe or {}).get("status", "not_checked")
        when = (probe or {}).get("at", "尚未檢查")
        message = ("台彩官網拒絕自動讀取（HTTP 403）" if error == "http_403"
                   else "官網可讀取，但無法核對賠率" if error == "no_verified_prices"
                   else "來源回報：" + error)
        rows.append(text(message + "｜檢查：" + when, "sm", "#FCA5A5"))
        rows.append(button("🔄 立即抓取台彩賠率", "台彩立即更新", "#0F766E"))
        rows.append({"type": "button", "style": "primary", "height": "sm",
                     "color": "#2563EB", "action": {
                         "type": "uri", "label": "🔎 台彩官網賽事表",
                         "uri": "https://www.sportslottery.com.tw/sportsbook/daily-coupons"}})
    else:
        rows.append(text("部分賠率為第三方公開紀錄，非台彩官網即時核實；請以官方實際盤口為準。",
                         "xs", "#CBD5E1"))
    rows.append(button("↩ 返回台彩賠率分類", "台灣運彩賠率", "#334155"))
    return {"type": "flex",
            "altText": (f"今日有資料的台灣運彩賠率｜{total}場" if total
                        else "台彩賠率尚未同步｜請查看抓取狀態"),
            "quickReply": quick_menu(),
            "contents": {"type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical",
                           "backgroundColor": "#0F172A", "paddingAll": "16px",
                           "contents": [
                               text("🇹🇼 今日已同步的台彩盤口" if total
                                    else "🇹🇼 台彩官網賠率抓取狀態",
                                    "lg", "#FFFFFF", "bold"),
                               text(f"目前可核實 {total} 場賽事", "sm", "#CBD5E1")]},
                "body": {"type": "box", "layout": "vertical", "spacing": "sm",
                         "paddingAll": "14px", "contents": rows}}}


def odds_league_menu(provider: str, sport: str | None = None,
                     available: dict[str, int] | None = None,
                     probe: dict | None = None,
                     platform_daily: dict | None = None) -> dict:
    """Odds navigation: source -> sport -> league, with verified-data status."""
    prefix = "台灣運彩" if provider == "台灣運彩賠率" else "娛樂平台"
    groups = ODDS_GROUPS[prefix]
    counts = available or {}
    is_tw = prefix == "台灣運彩"
    # Production passes the saved daily snapshot. Standalone render tests may
    # omit it, preserving the simple source/league navigation in test fixtures.
    has_platform_status = not is_tw and isinstance(platform_daily, dict)
    current_day = datetime.now(TZ).date().isoformat()
    platform_valid = (has_platform_status and
                      platform_daily.get("day") == current_day)
    platform_rows = (platform_daily.get("leagues") or {}
                     if platform_valid else {})
    if not isinstance(platform_rows, dict):
        platform_rows = {}
    def platform_count(league: str) -> int:
        records = platform_rows.get(league, [])
        return len(records) if isinstance(records, list) else 0
    def platform_missing_reason(league: str) -> str:
        if not platform_valid:
            return "本日快取未建立"
        if league in platform_daily.get("deferred_leagues", []):
            return "免費額度未排程"
        if league in platform_daily.get("not_offered", []):
            return "來源未提供"
        if league in platform_daily.get("empty_leagues", []):
            return "無開盤賽事"
        if league in platform_daily.get("failed_leagues", []):
            return "來源連線失敗"
        return "沒有已保存盤口"
    if sport is None:
        actions = []
        total = sum(counts.values())
        if is_tw:
            actions.append(button(
                f"✅ 今日有資料｜{total} 場（點此查看）" if total
                else "🔄 立即抓取台彩賠率",
                "台彩已更新" if total else "台彩立即更新",
                "#0F766E"))
        elif has_platform_status:
            ready_count = sum(platform_count(league) for leagues in groups.values()
                              for league in leagues)
            if platform_valid:
                stamp = str(platform_daily.get("captured_at") or "")[:16].replace("T", " ")
                note = (f"📡 The Odds API｜今日已存 {ready_count} 場"
                        + (f"｜台灣時間 {stamp}" if stamp else "｜00:30 定時批次"))
                actions.append(text(note, "sm", "#0F766E", "bold"))
                if not ready_count:
                    actions.append(text("今天的批次沒有可查賽事，或免費額度不足；"
                                        "不會因點選而再次扣額。", "xs", "#64748B"))
            else:
                actions.append(text(
                    "⚠️ 本日平台賠率快取目前不存在，可能因免費主機重新部署而遺失。"
                    "不會為了點擊按鈕再扣一次額度；預定明日 00:30 同步。",
                    "sm", "#B45309"))
        for category in ("足球", "籃球", "棒球"):
            count = sum(counts.get(league, 0) for league in groups[category])
            label = ODDS_EMOJIS[category] + " " + category + "賽事"
            if is_tw:
                label += f"｜{count} 場已更新" if count else "｜尚未取得賠率"
            elif has_platform_status:
                count = sum(platform_count(league) for league in groups[category])
                label += f"｜{count} 場可查" if count else "｜無已存盤口"
            actions.append(button(label, "賠率分類" + prefix + category,
                                  ODDS_COLORS[category]))
        description = (
            ("台彩官網目前拒絕自動讀取（HTTP 403），請點「立即抓取」查看最近檢查結果。"
             if (probe or {}).get("status") == "http_403"
             else "有資料的賽事可直接查看；缺資料時按「立即抓取」重新檢查。")
            if is_tw else "先選擇球類，再查看聯賽與賽事")
        title = provider + "｜球類分類"
        actions.append(button("↩ 返回賠率來源", "檢視賠率", "#334155"))
    else:
        if sport not in groups:
            return odds_league_menu(provider, available=counts)
        title = provider + "｜" + sport
        description = ("帶有「已更新」標記的聯賽才有可核實的官網快照。"
                       if is_tw else
                       "綠色標記代表今日已保存真實盤口；灰色聯賽目前不可查。"
                       if has_platform_status else
                       "選擇聯賽後才載入實際可查賠率")
        actions = []
        for league in groups[sport]:
            if is_tw:
                count = counts.get(league, 0)
                label = (f"✅ {league}｜已更新 {count} 場" if count
                         else f"◻ {league}｜尚未取得賠率")
                color = ODDS_COLORS[sport] if count else "#334155"
                actions.append(button(label, "賠率" + prefix + league, color))
            elif has_platform_status:
                count = platform_count(league)
                if count:
                    actions.append(button(
                        f"✅ {league}｜{count} 場賠率",
                        "賠率" + prefix + league, ODDS_COLORS[sport]))
                else:
                    # Do not give a clickable appearance to a missing market.
                    actions.append(text(
                        f"◻ {league}｜{platform_missing_reason(league)}",
                        "sm", "#64748B"))
            else:
                actions.append(button(
                    "📈 " + league, "賠率" + prefix + league,
                    ODDS_COLORS[sport]))
        if is_tw:
            total = sum(counts.values())
            if total:
                actions.append(button(f"✅ 查看今日可查的 {total} 場",
                                      "台彩已更新", "#0F766E"))
        actions.append(button("↩ 返回球類分類", provider, "#334155"))
        actions.append(button("🏠 回主選單", MENU, "#334155"))
    return {"type": "flex", "altText": title, "quickReply": quick_menu(),
            "contents": {"type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical",
                           "backgroundColor": "#0F172A", "paddingAll": "16px",
                           "contents": [text("📊 " + title, "lg", "#FFFFFF", "bold"),
                                        text(description, "sm", "#CBD5E1")]},
                "body": {"type": "box", "layout": "vertical",
                         "spacing": "sm", "paddingAll": "14px",
                         "contents": actions}}}


def odds_missing_snapshot_card(league: str, available: dict[str, int]) -> dict:
    """Show exact missing league and a one-tap route to actual available prices."""
    ready = [(name, count) for name, count in available.items() if count]
    existing = "、".join(f"{name} {count} 場" for name, count in ready[:5])
    explanation = (f"今日「{league}」尚未取得可核實的台彩賠率。"
                   + (f"目前只有 {existing} 已同步；可點下方查看。"
                      if existing else "目前沒有已同步的台彩賠率。")
                   + " 官網存取受限時不會產生模擬盤口。")
    card = empty_state_card("台灣運彩｜" + league, explanation,
                            category="賠率", back="台灣運彩賠率")
    card["contents"]["footer"]["contents"].insert(
        0, button("🔄 立即抓取台彩", "台彩立即更新", "#0F766E"))
    if ready:
        card["contents"]["footer"]["contents"].insert(
            -1, button(f"✅ 查看今日已更新 {sum(available.values())} 場",
                       "台彩已更新", "#0F766E"))
    return card



def odds_source_card(provider: str) -> dict:
    official = provider == "台灣運彩賠率"
    desc = ("台灣運彩即時盤口需在 Render 設定 JBOT_API_TOKEN；目前尚未完成授權資料接入。"
            "請由官方賽事表查看當下價格；不會顯示猜測值。"
            if official else
            "娛樂平台盤口需在 Render 設定 ODDS_API_KEY；目前尚未完成授權資料接入。"
            "不同平台盤口與賠率不同，不能套用其他平台的數據。")
    controls = [button("🔄 重新查詢來源", provider, "#0F766E"),
                button("↩ 返回賠率分類", "檢視賠率", "#334155")]
    if official:
        controls.insert(0, {"type": "button", "style": "primary", "height": "sm",
                            "color": "#2563EB",
                            "action": {"type": "uri", "label": "🔎 官方賠率頁",
                                       "uri": "https://www.sportslottery.com.tw/"}})
    return {"type": "flex", "altText": provider + "｜尚未設定授權賠率 API",
            "quickReply": quick_menu(),
            "contents": {"type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical", "backgroundColor": "#0F172A",
                           "paddingAll": "16px", "contents": [
                               text("📊 " + provider, "lg", "#FFFFFF", "bold")]},
                "body": {"type": "box", "layout": "vertical", "spacing": "md",
                         "contents": [text("目前無可驗證賠率", "md", "#B45309", "bold"),
                                      text(desc, "sm"),
                                      text("賠率隨時可能變動；僅顯示經來源核實的資料。", "xs")]},
                "footer": {"type": "box", "layout": "vertical", "spacing": "sm",
                           "contents": controls}}}


def soccer_menu() -> dict:
    """Six popular football competitions with separate schedules and analysis."""
    options = [
        ("🏴 英超｜英格蘭", "英超", "#0F766E"),
        ("🇪🇸 西甲｜西班牙", "西甲", "#B91C1C"),
        ("🇩🇪 德甲｜德國", "德甲", "#C2410C"),
        ("🇮🇹 義甲｜義大利", "義甲", "#0369A1"),
        ("🇫🇷 法甲｜法國", "法甲", "#7C3AED"),
        ("🏆 歐冠｜冠軍聯賽", "歐冠", "#334155"),
    ]
    return {"type": "flex", "altText": "足球聯賽｜英超、西甲、德甲、義甲、法甲、歐冠",
            "quickReply": quick_menu(), "contents": {"type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical", "backgroundColor": "#0F172A",
                           "paddingAll": "16px", "contents": [
                               text("⚽ 足球賽事", "lg", "#FFFFFF", "bold"),
                               text("選擇聯賽，查看賽程及立即分析", "sm", "#CBD5E1")]},
                "body": {"type": "box", "layout": "vertical", "spacing": "sm",
                         "paddingAll": "14px", "contents": [
                             *(button(label, cmd, color) for label, cmd, color in options),
                             button("🏠 返回主選單", MENU, "#334155"),
                         ]}}}


def league_menu() -> dict:
    """Second-level league chooser opened from the basketball button."""
    return {"type": "flex", "altText": "選擇 NBA、NCAA、NBL 或 TPBL；TPBL 可查看賽程並立即分析", "quickReply": quick_menu(),
            "contents": {"type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical", "backgroundColor": "#0F172A",
                           "paddingAll": "16px", "contents": [
                               text("🏀 籃球入口", "lg", "#FFFFFF", "bold"),
                               text("選擇要查看的聯盟", "sm", "#CBD5E1")]},
                "body": {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "14px",
                         "contents": [
                             button("🏀 NBA｜美國職籃", "NBA", "#C2410C"),
                             button("🏀 NCAA｜美國大學籃球", "NCAA", "#B45309"),
                             button("🏀 NBL｜澳洲職籃", "NBL", "#0369A1"),
                             button("🏀 TPBL｜台灣職籃｜賽程＋分析", "TPBL", "#7C3AED"),
                             button("🏠 回主選單", MENU, "#334155")
                         ]}}}


def baseball_menu() -> dict:
    """Compact 6-button baseball menu matching the original screenshot proportions.

    Reuse LINE Flex message actions and retain the global cyan holographic palette.
    """
    return {"type": "flex", "altText": "棒球入口｜MLB、NPB、KBO、CPBL、MiLB",
            "quickReply": quick_menu(),
            "contents": {"type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical",
                           "backgroundColor": "#0F172A", "paddingAll": "16px",
                           "contents": [
                               text("⚾ 棒球入口", "lg", "#FFFFFF", "bold"),
                               text("選擇要查看的聯盟", "sm", "#CBD5E1")]},
                "body": {"type": "box", "layout": "vertical",
                         "spacing": "xs", "paddingAll": "12px",
                         "contents": [
                             button("⚾ MLB｜美國職棒", "MLB"),
                             button("⚾ NPB｜日本職棒", "NPB"),
                             button("⚾ KBO｜韓國職棒", "KBO"),
                             button("⚾ CPBL｜中華職棒", "CPBL"),
                             button("⚾ MiLB｜美國小聯盟", "MiLB"),
                             button("🏠 返回主選單", MENU, "#263D56"),
                         ]}}}



def empty_state_card(title: str, message: str, *, category: str = "賽事",
                     error: bool = False, back: str = MENU,
                     retry: str | None = None) -> dict:
    """Shared dark-tech LINE flex design for missing results and unavailable feeds."""
    accent = "#D97706" if error else "#0D9488"
    status = "來源狀態" if error else "暫無資料"
    icon = "⚠️" if error else "📭"
    # Flex footer is styleable; LINE Quick Reply chips below the message are not.
    # Keep their original actions and add a high-contrast sci-fi control deck.
    actions = [
        {"type": "box", "layout": "horizontal", "alignItems": "center",
         "spacing": "sm", "contents": [
            {"type": "box", "layout": "vertical", "width": "5px", "height": "8px",
             "backgroundColor": accent, "contents": []},
            text("SYSTEM NAVIGATION", "xs", "#67E8F9", "bold"),
            {"type": "filler"},
            text("● ONLINE", "xs", "#5EEAD4", "bold")]},
        {"type": "separator", "margin": "sm", "color": "#155E75"},
    ]
    if retry:
        actions.append(button("↻ 重新查詢", retry, "#0E7490"))
    actions.append(button("‹ 返回" + ("賠率選單" if category == "賠率" else "主選單"),
                          back, "#1E3A5F"))
    actions.append({"type": "box", "layout": "horizontal", "spacing": "sm",
                    "margin": "md", "contents": [
                        {"type": "button", "style": "primary", "height": "sm",
                         "flex": 1, "color": "#0F766E",
                         "action": {"type": "message", "label": "⚡ 賽事",
                                    "text": TODAY}},
                        {"type": "button", "style": "primary", "height": "sm",
                         "flex": 1, "color": "#1D4ED8",
                         "action": {"type": "message", "label": "◈ 賠率",
                                    "text": "檢視賠率"}},
                        {"type": "button", "style": "primary", "height": "sm",
                         "flex": 1, "color": "#334155",
                         "action": {"type": "message", "label": "⌂ 首頁",
                                    "text": MENU}}
                    ]})
    return {"type": "flex", "altText": (title + "｜" + status)[:400],
            "quickReply": quick_menu(),
            "contents": {"type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical", "spacing": "sm",
                           "backgroundColor": "#0F172A", "paddingAll": "16px",
                           "contents": [text("📊 " + title, "lg", "#FFFFFF", "bold"),
                                        text(category + "｜" + status, "sm", "#CBD5E1")]},
                "body": {"type": "box", "layout": "vertical", "spacing": "md",
                         "paddingAll": "16px", "contents": [
                             {"type": "box", "layout": "horizontal", "spacing": "sm",
                              "alignItems": "center", "contents": [
                                 {"type": "box", "layout": "vertical", "width": "5px",
                                  "height": "46px", "backgroundColor": accent,
                                  "contents": []},
                                 {"type": "box", "layout": "vertical", "flex": 1,
                                  "spacing": "sm", "contents": [
                                      text(icon + " " + status, "md", "#0F172A", "bold"),
                                      text(message, "sm", "#475569")]}]},
                             text("資料更新後即可重新查詢", "xs", "#64748B")]},
                "footer": {"type": "box", "layout": "vertical", "spacing": "sm",
                           "backgroundColor": "#081826",
                           "paddingAll": "14px", "contents": actions}}}


def next_fixture_hint(games, team_name, now: datetime, after_date: date | None = None) -> str:
    """Only show a known upcoming fixture, not an invented or already-started match."""
    candidates = [g for g in games if g.state == "scheduled"
                  and (g.start > now if g.time_known else g.start.date() > now.date())
                  and (after_date is None or g.start.date() > after_date)]
    if not candidates:
        return ""
    game = min(candidates, key=lambda g: g.start)
    when = (game.start.strftime("%m/%d %H:%M") if game.time_known
            else game.start.strftime("%m/%d") + " 時間待定")
    return f"\n下一場已知賽事（台灣時間）：{when}｜{team_name(game.away)} VS {team_name(game.home)}"


def notice(sport: str, snapshot: Snapshot, hint: str = "") -> dict:
    if sport.startswith("baseball"):
        name = BASEBALL_LEAGUE_LABELS.get(sport, "MLB")
        error = bool(snapshot.errors)
        msg = ("賽程資料來源暫時沒有回應，尚無法確認當前賽事。"
               if error else "當前無賽事紀錄，可稍後查詢。")
        return empty_state_card(name, msg + hint, category="賽事", error=error,
                                back="棒球", retry=name)
    name = (SOCCER_LEAGUE_LABELS.get(sport) or
            BASKETBALL_LEAGUE_LABELS.get(sport) or SPORTS.get(sport, "賽事"))
    error = bool(snapshot.errors)
    msg = ("賽程資料來源暫時沒有回應，尚無法確認當前賽事。"
           if error else "當前無賽事紀錄，可稍後查詢。")
    return empty_state_card(name, msg + hint, category="賽事", error=error,
                            back=MENU, retry=name)


BASKETBALL_LEAGUE_LABELS = {
    "basketball": "NBA",
    "basketball_ncaa": "NCAA",
    "basketball_nbl": "NBL",
    "basketball_tpbl": "TPBL",
}


def basketball_league_label(sport: str) -> str:
    return BASKETBALL_LEAGUE_LABELS.get(sport, "籃球")


BASEBALL_LEAGUE_LABELS = {
    "baseball": "MLB",
    "baseball_npb": "NPB",
    "baseball_kbo": "KBO",
    "baseball_cpbl": "CPBL",
    "baseball_milb": "MiLB",
}


def baseball_league_label(sport: str) -> str:
    return BASEBALL_LEAGUE_LABELS.get(sport, "棒球")


CPBL_TEAM_DOMAINS = {
    "味全龍": "wdragons.com",
    "富邦悍將": "fubonguardians.com",
    "台鋼雄鷹": "tsghawks.com",
    "中信兄弟": "brothers.tw",
    "樂天桃猿": "monkeys.rakuten.com.tw",
    "統一7-ELEVEn獅": "uni-lions.com.tw",
    "統一獅": "uni-lions.com.tw",
}


def fallback_team_logo(sport: str, raw_name: str, current: str = "") -> str:
    """Return a stable logo when the fixture provider did not include one."""
    name = str(raw_name).strip()
    if sport == "basketball_tpbl":
        logo = TPBL_LOGOS.get(name) or TPBL_LOGOS.get(chinese_name(name))
        if logo:
            return logo
    if isinstance(current, str) and current.startswith("https://"):
        return current
    if sport == "basketball_ncaa" and name in NCAA_VERIFIED_BADGES:
        return NCAA_VERIFIED_BADGES[name]
    league = "NBA" if sport == "basketball" else "MLB" if sport == "baseball" else ""
    known = official_logo(league, name)
    if known:
        return known
    if sport == "baseball_cpbl":
        domain = CPBL_TEAM_DOMAINS.get(name)
        if domain:
            # Official team-site favicon. Small but stable and branded; used only
            # when the schedule source has no direct team-logo field.
            return "https://www.google.com/s2/favicons?domain=" + domain + "&sz=128"
    return ""


def nearby_html_image(html: str, team_name: str, base_url: str) -> str:
    """Find an official team image near the team name in a TPBL game page."""
    if not html or not team_name:
        return ""
    pos = html.find(team_name)
    if pos < 0:
        return ""
    start = max(0, pos - 1600)
    end = min(len(html), pos + 1600)
    chunk = html[start:end]
    candidates = re.findall(
        r'(?:src|data-src|data-original)=["\']([^"\']+)["\']',
        chunk, re.I
    )
    # Prefer image-like assets and skip generic tracking/icons.
    for src in reversed(candidates):
        low = src.lower()
        if any(ext in low for ext in (".png", ".svg", ".webp", ".jpg", ".jpeg")):
            return urljoin(base_url, src)
    return ""


def fixture_cards(sport: str, snapshot: Snapshot, team_name, today=False, now=None,
                  on_date: date | None = None) -> dict:
    now = now or datetime.now(TZ)
    games = select_games(snapshot.games, now, today, on_date=on_date)
    if not games:
        hint = next_fixture_hint(snapshot.games, team_name, now, on_date or (now.date() if today else None))
        return notice(sport, snapshot, hint)
    colors = {"soccer": "#0F766E", "soccer_epl": "#0F766E", "soccer_laliga": "#B91C1C", "soccer_bundesliga": "#C2410C", "soccer_seriea": "#0369A1", "soccer_ligue1": "#7C3AED", "soccer_ucl": "#334155", "basketball": "#C2410C", "basketball_ncaa": "#B45309",
              "basketball_nbl": "#0369A1", "basketball_tpbl": "#7C3AED", "baseball": "#4F46E5", "baseball_npb": "#B91C1C",
              "baseball_kbo": "#0369A1", "baseball_cpbl": "#047857", "baseball_milb": "#92400E"}
    accent = colors[sport]
    bubbles = []
    for g in games:
        if g.state == "final":
            bubbles.append(score_only_card(g, team_name)["contents"])
            continue
        if g.start < now and g.state != "live":
            # Do not offer pregame recommendations for a past, unverified result.
            when = g.start.strftime("%Y/%m/%d %H:%M")
            bubbles.append({"type": "bubble", "size": "kilo",
                "header": {"type": "box", "layout": "vertical", "paddingAll": "14px",
                           "backgroundColor": "#071A2D",
                           "contents": [text(when, "sm", "#8EF8FF", "bold"),
                                        text(f"{team_name(g.home)} VS {team_name(g.away)}",
                                             "md", "#FFFFFF", "bold")]},
                "body": {"type": "box", "layout": "vertical", "paddingAll": "15px",
                         "contents": [text("尚未取得正式賽果", "sm", "#CBD5E1")]}})
            continue
        home, away = team_display(g.home), team_display(g.away)
        home_logo = fallback_team_logo(sport, g.home, g.home_logo)
        away_logo = fallback_team_logo(sport, g.away, g.away_logo)
        label = g.start.strftime("%m/%d %H:%M") if g.time_known else g.start.strftime("%m/%d") + " \u6642\u9593\u5f85\u5b9a"
        subtitle = ("已結束｜歷史賽事" if g.state == "final" else
                    "進行中" if g.state == "live" else
                    "即將開賽" if g.start >= now else "時間已過｜狀態未核實")
        if today and g.start.date() != now.date():
            subtitle = "\u4eca\u65e5\u7121\u5f85\u958b\u8cfd\uff5c\u4e0b\u4e00\u5834"
        def team_row(name, logo, role):
            # Do not route valid PNGs through an unreliable third-party proxy.
            # The endpoint serves a real downloaded crest when reachable and
            # always falls back to a small deterministic local team badge.
            content = [{"type": "image", "url": team_logo_url(name, logo, sport),
                        "size": "48px", "flex": 0,
                        "aspectMode": "fit", "aspectRatio": "1:1"}]
            content.append({"type": "box", "layout": "vertical", "flex": 1,
                            "contents": [text(role, "xxs", "#64748B"),
                                         text(name, "md", weight="bold")]})
            return {"type": "box", "layout": "horizontal", "spacing": "sm",
                    "alignItems": "center", "contents": content}
        stamp = snapshot.fetched.strftime("%m/%d %H:%M") if snapshot.fetched else "-"
        bubbles.append({"type": "bubble", "size": "kilo",
            "header": {"type": "box", "layout": "vertical", "backgroundColor": "#0F172A", "paddingAll": "14px",
                       "spacing": "xs", "contents": [text((basketball_league_label(sport) if sport.startswith("basketball") else (baseball_league_label(sport) if sport.startswith("baseball") else g.league)) + " | " + ("籃球" if sport.startswith("basketball") else ("棒球" if sport.startswith("baseball") else ("足球" if sport.startswith("soccer") else SPORTS[sport]))), "xs", "#CBD5E1"),
                       text(label, "xl", "#FFFFFF", "bold"), text("\u53f0\u7063\u6642\u9593 | " + subtitle, "xs", "#CBD5E1")]},
            "body": {"type": "box", "layout": "vertical", "backgroundColor": "#F4F7FB", "paddingAll": "14px",
                     "spacing": "sm", "contents": [team_row(home, home_logo, "\u4e3b\u968a"), text("VS", color=accent, weight="bold"),
                     team_row(away, away_logo, "\u5ba2\u968a"), text(g.source + " | " + stamp +
                     (" | \u5feb\u53d6\u8cc7\u6599" if snapshot.stale else ""), "xxs", "#64748B")]},
            "footer": {"type": "box", "layout": "vertical", "paddingAll": "10px", "contents": [
                button("立即分析", "分析" + (
                    basketball_league_label(sport) if sport.startswith("basketball") else
                    baseball_league_label(sport) if sport.startswith("baseball") else
                    SOCCER_LEAGUE_LABELS.get(sport, SPORTS.get(sport, sport))) +
                    f" {g.start:%Y-%m-%d} {g.home} vs {g.away}", accent)]}})
    return {"type": "flex", "altText": (basketball_league_label(sport) if sport.startswith("basketball") else (baseball_league_label(sport) if sport.startswith("baseball") else SOCCER_LEAGUE_LABELS.get(sport, SPORTS.get(sport, sport)))) + "｜賽事比分與賽程",
            "quickReply": quick_menu(), "contents": {"type": "carousel", "contents": bubbles}}



# Shared holographic visual theme. This changes presentation, never actions,
# original team identities, match dates, or numeric analysis values.
HUD_BG = "#061425"
HUD_HEADER = "#071A2D"
HUD_PANEL = "#10304F"
HUD_BLUE = "#075491"
HUD_BORDER = "#12DCFF"
HUD_LIGHT = "#E9F9FF"
HUD_MUTED = "#9ABBD0"


def holographic_theme(message: dict) -> dict:
    """Style every LINE Flex UI while preserving all actionable payloads.

    Uses only supported LINE Flex elements; unlike an image mock-up, its
    navigation stays tappable and readable on Android and iOS.
    """
    if not isinstance(message, dict) or message.get("type") != "flex":
        return message
    # The baseball entry is already the approved first-preview implementation.
    if "全息科技選單" in message.get("altText", ""):
        return message

    # League-specific alignment: basketball left, football center.
    # All other buttons retain the shared centered HUD style.
    alt = message.get("altText", "")
    basketball_leagues = alt.startswith("選擇 NBA、NCAA、NBL 或 TPBL")
    soccer_leagues = alt.startswith("足球聯賽｜")
    def transform(value):
        if isinstance(value, list):
            return [transform(item) for item in value]
        if not isinstance(value, dict):
            return value
        node = {key: transform(item) for key, item in value.items()}
        kind = node.get("type")
        if kind == "button":
            action = node.get("action", {})
            if action.get("type") == "message":
                label = action.get("label", "選擇")
                is_basketball_league = basketball_leagues and action.get("text") in (
                    "NBA", "NCAA", "NBL", "TPBL")
                center = soccer_leagues or not is_basketball_league
                return {
                    "type": "box", "layout": "horizontal", "flex": node.get("flex", 1),
                    "height": "42px", "alignItems": "center",
                    "justifyContent": "center" if center else "flex-start",
                    "cornerRadius": "8px", "backgroundColor": (
                        "#263D56" if action.get("text") == MENU else HUD_BLUE),
                    "borderColor": HUD_BORDER, "borderWidth": "1px",
                    "paddingStart": "12px" if is_basketball_league else "7px",
                    "paddingEnd": "7px",
                    "action": action,
                    "contents": [{"type": "text", "text": label, "size": "sm",
                                  "color": "#FFFFFF", "weight": "bold",
                                  "wrap": True,
                                  "align": "start" if is_basketball_league else "center"}],
                }
            # Date picker and external links keep their native LINE button
            # representation, which has better platform compatibility.
            if node.get("style") == "secondary":
                node["style"] = "primary"
            node["color"] = HUD_BLUE
        elif kind == "box":
            original = node.get("backgroundColor")
            if original:
                if original.upper() in ("#FFFFFF", "#F4F7FB", "#F1F5F9",
                                        "#F5F7FA", "#E2E8F0"):
                    node["backgroundColor"] = HUD_PANEL
                elif original.upper() in ("#0F172A", "#061425", "#071A2D"):
                    node["backgroundColor"] = HUD_HEADER
                elif original.upper() in ("#263D56", "#103B5E", "#075491"):
                    node["backgroundColor"] = original
                else:
                    node["backgroundColor"] = HUD_BLUE
            if node.get("borderColor"):
                node["borderColor"] = HUD_BORDER
        elif kind == "text":
            original = str(node.get("color", "#334155")).upper()
            if original in ("#334155", "#0F172A", "#111827", "#475569",
                            "#1F2937", "#FFFFFF", "#F8FAFC", "#E2E8F0"):
                node["color"] = HUD_LIGHT
            elif original in ("#64748B", "#94A3B8", "#CBD5E1", "#9CA3AF"):
                node["color"] = HUD_MUTED
            elif original not in ("#FDE68A", "#FBBF24", "#F87171"):
                node["color"] = "#55EFFF"
        elif kind == "separator":
            node["color"] = "#175876"
        elif kind == "bubble":
            node["styles"] = {
                "header": {"backgroundColor": HUD_HEADER},
                "body": {"backgroundColor": HUD_BG},
                "footer": {"backgroundColor": HUD_BG},
            }
            for section in ("header", "body", "footer"):
                box = node.get(section)
                if isinstance(box, dict):
                    box["backgroundColor"] = (HUD_HEADER if section == "header"
                                              else HUD_BG)
            if isinstance(node.get("header"), dict) and "對戰分析" not in message.get("altText", ""):
                header = node["header"]
                texts = header.get("contents")
                if isinstance(texts, list) and texts and len(texts) < 9:
                    texts.insert(0, {"type": "text", "text": "H Z  /  SPORTS AI",
                                     "size": "xxs", "color": HUD_BORDER,
                                     "weight": "bold"})
        return node

    result = transform(message)
    result["altText"] = str(result.get("altText", "SPORTS AI"))[:400]
    return result


def holographic_messages(messages: list[dict]) -> list[dict]:
    return [holographic_theme(message) for message in messages]



class Controller:
    async def category_fixtures(self, mode: str, category: str,
                                selected: date | None = None,
                                league: str | None = None) -> dict:
        now = datetime.now(TZ)
        requested = selected or (now.date() if mode == TODAY else None)
        keys = (KEYS[league],) if league else CATEGORY_SOURCES[category]
        # Today/upcoming buttons display the three-times-daily warm snapshot.
        # Exact historical/custom dates still perform their own dated fetch.
        if mode in (TODAY, FUTURE) and (
                requested is None or requested == now.date()):
            results = [self.fixtures.cached_or_warm(key) for key in keys]
        elif requested is not None:
            results = await asyncio.gather(
                *(self.fixtures.on_date(key, requested) for key in keys),
                return_exceptions=True)
        else:
            results = await asyncio.gather(
                *(self.fixtures.get(key) for key in keys),
                return_exceptions=True)
        options = []
        known_games = []
        had_error = False
        warming = False
        for key, result in zip(keys, results):
            if not isinstance(result, Snapshot):
                had_error = True
                continue
            warming = warming or "refresh_pending" in result.errors
            had_error = had_error or any(error != "refresh_pending"
                                         for error in result.errors)
            known_games.extend(result.games)
            for game in result.games:
                if ((requested is not None and game.start.date() == requested) or
                    (requested is None and mode == FUTURE and game.start.date() > now.date())):
                    options.append((game, key, result))
        options.sort(key=lambda item: (item[0].start, item[1], item[0].ident))
        bubbles = []
        used = set()
        for game, key, snap in options:
            unique = (game.start.isoformat(), game.home.casefold(), game.away.casefold())
            if unique in used:
                continue
            used.add(unique)
            single = Snapshot([game], snap.fetched, snap.errors, snap.successes, snap.stale)
            result = fixture_cards(key, single, self.ui.team_zh,
                                   on_date=requested, now=now)
            bubbles.extend(result["contents"].get("contents", []))
            if len(bubbles) >= 8:
                break
        caption = f"{requested}｜{league or category}" if requested else f"{mode}｜{league or category}"
        if not bubbles:
            if warming:
                info = caption + " 賽程資料正在背景同步，請稍後再點一次。"
            else:
                info = caption + " 沒有查到該日實際賽事。"
            if had_error:
                info += "\n部分賽程資料來源未回應，無法確認賽程是否完整。"
            if mode == TODAY:
                info += next_fixture_hint(known_games, self.ui.team_zh, now, requested)
            return empty_state_card(caption, info, category="賽事",
                                    error=had_error, back=SPECIFIED if requested else MENU)
        return {"type": "flex", "altText": caption + ("｜部分聯賽仍在同步" if warming
                                                        else "｜點選實際賽事進行分析"),
                "quickReply": quick_menu(),
                "contents": {"type": "carousel", "contents": bubbles}}

    def baseball_league_entry(self, league: str, zh: str) -> dict:
        return {"type": "flex", "altText": f"{league}｜{zh} 對戰分析", "quickReply": quick_menu(),
                "contents": {"type": "bubble", "size": "kilo",
                    "header": {"type": "box", "layout": "vertical", "backgroundColor": "#0F172A",
                               "paddingAll": "16px", "contents": [
                                   text(f"⚾ {league}", "lg", "#FFFFFF", "bold"),
                                   text(zh, "sm", "#CBD5E1")]},
                    "body": {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "14px",
                             "contents": [
                                 text(f"輸入：分析{league} A隊 vs B隊", "sm"),
                                 text("系統會使用棒球分析模型產生對戰重點與模擬推薦方向。", "xs", "#64748B"),
                                 button("🏠 回棒球選單", "棒球", "#334155")
                             ]}}}

    def tpbl_analysis_entry(self) -> dict:
        return {"type": "flex", "altText": "TPBL 台灣職業籃球大聯盟｜對戰分析", "quickReply": quick_menu(),
                "contents": {"type": "bubble", "size": "kilo",
                    "header": {"type": "box", "layout": "vertical", "backgroundColor": "#4C1D95",
                               "paddingAll": "16px", "contents": [
                                   text("🏀 TPBL", "lg", "#FFFFFF", "bold"),
                                   text("台灣職業籃球大聯盟", "sm", "#E9D5FF")]},
                    "body": {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "14px",
                             "contents": [
                                 text("輸入：分析TPBL A隊 vs B隊", "sm"),
                                 text("系統會使用籃球分析模型產生對戰重點與模擬推薦方向。", "xs", "#64748B"),
                                 {"type": "button", "style": "primary", "height": "sm", "color": "#7C3AED",
                                  "action": {"type": "uri", "label": "查看 TPBL 官方賽程",
                                             "uri": "https://tpbl.basketball/schedule"}},
                                 button("🏠 回籃球選單", "籃球", "#334155")
                             ]}}}

    def __init__(self, ui, client):
        self.ui = ui
        self.fixtures = Fixtures(client)
        self.odds = OddsGateway(client)
        self.details: dict[tuple, tuple] = {}
        self.jobs: dict[tuple, asyncio.Task] = {}

    async def team_details(self, sport, a, b, league=None,
                           as_of: date | None = None, fixture: Game | None = None):
        """Verified recent form and registered players from the selected competition."""
        now = datetime.now(TZ)
        # Statistics must be refetched after the next scheduled analysis slot.
        # Verified successful samples stay reusable for repeat LINE taps.
        slot = (latest_analysis_slot(now)
                if as_of is None or as_of >= now.date()
                else "historical")
        key = (sport, league, a, b, as_of, fixture.ident if fixture else None,
               fixture.start.isoformat() if fixture else None, slot)
        cached = self.details.get(key)
        # Incomplete data is checked again sooner than a verified recommendation.
        if cached and time.monotonic() - cached[0] < (
                15 * 3600 if cached[1][2] is not None else 1200):
            log.info("analysis_stats_cache_hit league=%s", league or sport)
            return cached[1]
        if sport == "棒球":
            # League-specific score and roster lookup; do not use MLB results for CPBL.
            team_ids = None
            milb_level = None
            if league == "MiLB":
                # Fixture logos encode the official Stats API team IDs; they are more
                # reliable than a generic team search when the next season is scheduled.
                snapshot = (Snapshot([fixture]) if fixture else
                            self.fixtures.last.get("baseball_milb"))
                def norm_team(value):
                    return re.sub(r"[^\w]", "", str(value)).casefold()
                if snapshot:
                    for game in snapshot.games:
                        if (norm_team(a) in (norm_team(game.home), norm_team(self.ui.team_zh(game.home)))
                            and norm_team(b) in (norm_team(game.away), norm_team(self.ui.team_zh(game.away)))):
                            home_id = re.search(r"/(\d+)\.svg$", game.home_logo)
                            away_id = re.search(r"/(\d+)\.svg$", game.away_logo)
                            if home_id and away_id:
                                team_ids = (home_id.group(1), away_id.group(1))
                                if game.source.startswith("MiLB:"):
                                    try:
                                        milb_level = int(game.source.split(":", 1)[1])
                                    except ValueError:
                                        milb_level = None
                            break
            result = await verified_baseball_analysis(
                self.fixtures.client, league or "MLB", a, b, self.ui.team_zh,
                team_ids=team_ids, sport_id=milb_level, as_of=as_of)
            if len(self.details) >= 128:
                self.details.pop(next(iter(self.details)))
            self.details[key] = (time.monotonic(), result)
            return result
        paths = {
            "英超": "soccer/eng.1", "西甲": "soccer/esp.1",
            "德甲": "soccer/ger.1", "義甲": "soccer/ita.1",
            "法甲": "soccer/fra.1", "歐冠": "soccer/uefa.champions",
            "NBA": "basketball/nba", "NCAA": "basketball/mens-college-basketball",
            "NBL": "basketball/nbl", "MLB": "baseball/mlb",
        }
        fallback = ("⚠️ 近五場真實賽果不足，暫無可核實勝率。", "⚠️ 尚未取得可核實的主力球員資料。", None, None)
        path = paths.get(league or {"足球":"德甲","籃球":"NBA","棒球":"MLB"}.get(sport))
        if not path:
            return fallback
        import difflib
        import re as regex
        base = "https://site.api.espn.com/apis/site/v2/sports/" + path
        def norm(value):
            return regex.sub(r"[^\w]", "", str(value)).casefold()
        def score_team(team, requested):
            names = [team.get(k, "") for k in ("displayName", "name", "shortDisplayName", "abbreviation")]
            names.extend(self.ui.team_zh(n) for n in list(names))
            names.extend([team.get("location", "") + " " + team.get("name", "")])
            rname = norm(requested)
            return max((1.0 if norm(n) == rname else difflib.SequenceMatcher(None, norm(n), rname).ratio()
                        for n in names if n), default=0.0)
        async def fetch():
            try:
                # Prefer IDs from the actual ESPN fixture to avoid UCL club
                # collisions caused by fuzzy team-name matching.
                if (league == "歐冠" and fixture is not None
                        and fixture.home_team_id and fixture.away_team_id):
                    ids = [fixture.home_team_id, fixture.away_team_id]
                else:
                    response = await self.fixtures.client.get(base + "/teams",
                                                             params={"limit": "500"})
                    response.raise_for_status()
                    entries = response.json().get("sports", [{}])[0].get("leagues", [{}])[0].get("teams", [])
                    teams = [x.get("team", {}) for x in entries if isinstance(x, dict)]
                    matches = []
                    for name in (a, b):
                        if not teams:
                            return fallback
                        team = max(teams, key=lambda x: score_team(x, name))
                        if score_team(team, name) < 0.72 or not team.get("id"):
                            return fallback
                        matches.append(team)
                    if str(matches[0]["id"]) == str(matches[1]["id"]):
                        return fallback
                    ids = [str(team["id"]) for team in matches]
                # No look-ahead: never include results from this fixture or later.
                cutoff = (fixture.start if fixture is not None else
                          datetime.combine(as_of, datetime.min.time(), tzinfo=TZ)
                          if as_of is not None else datetime.now(TZ))
                ucl_start_year = cutoff.year if cutoff.month >= 7 else cutoff.year - 1
                # Prior to matchday 5 this season's UCL has only four league
                # phase games. Include the preceding verified UCL season when
                # available; event-ID dedup prevents double-counting if an
                # upstream endpoint ignores the season query.
                seasons = (None, ucl_start_year - 1) if league == "歐冠" else (None,)
                responses = await asyncio.gather(*(
                    self.fixtures.client.get(
                        base + "/teams/" + ident + "/schedule",
                        params={"season": season} if season is not None else None)
                    for ident in ids for season in seasons
                ), return_exceptions=True)
                records = []
                scores = []
                historical_games = []
                for index, ident in enumerate(ids):
                    played = []
                    seen_event_ids = set()
                    for response in responses[index * len(seasons):(index + 1) * len(seasons)]:
                        if not isinstance(response, httpx.Response) or response.status_code != 200:
                            continue
                        events = response.json().get("events", [])
                        if not isinstance(events, list):
                            continue
                        for event in events:
                            verified = verified_form_match(
                                event, ident, cutoff, soccer=(sport == "足球"))
                            if verified is None:
                                continue
                            when, outcome, mine_score, other_score = verified
                            event_id = str(event.get("id") or
                                           f"{when.isoformat()}:{mine_score}:{other_score}")
                            if event_id in seen_event_ids:
                                continue
                            seen_event_ids.add(event_id)
                            played.append((when, outcome, mine_score, other_score))
                    played.sort(key=lambda match: match[0], reverse=True)
                    # Only the last five completed games, newest first.
                    recent_games = played[:5]
                    historical_games.append(recent_games)
                    recent = [outcome for _, outcome, _, _ in recent_games]
                    wins = recent.count("W")
                    draws = recent.count("D")
                    losses = recent.count("L")
                    records.append((wins, draws, losses, len(recent)))
                    scores.append([(for_score, against_score)
                                   for _, _, for_score, against_score in recent_games
                                   if for_score is not None and against_score is not None])
                # A real five-game form sample, not a random pick or betting probability.
                # Both clubs require five verified finished games before a comparison.
                if any(rec[3] != 5 for rec in records):
                    if league == "歐冠":
                        # Four 2026/27 league-phase matches had been played by
                        # Nov 15; showing fabricated "last five" is misleading.
                        # Reveal verified partial forms but disable predictions.
                        summaries = []
                        for name, (wins, draws, losses, total) in zip((a, b), records):
                            team = self.ui.team_zh(name)
                            if total:
                                summaries.append(
                                    f"{team}：{total}/5場 {wins}勝{draws}和{losses}敗"
                                    f"（{total}場勝率 {wins / total * 100:.0f}%）")
                            else:
                                summaries.append(f"{team}：近五場資料尚未取得")
                        return ("歐冠近五場資料不足：\n" + "\n".join(summaries)
                                + "\n未滿五場，不提供推薦或比分模型。",
                                "歐冠球員資料尚未核實；不根據不足樣本推薦。",
                                None, None)
                    return ("雙方歷史最近五場資料不完整，暫無可驗證的五場勝率。",
                            "球員資料待核實；不根據不足樣本推薦。", None, None)
                rates = [rec[0] / 5 for rec in records]
                margins_avg = [
                    sum(x - y for x, y in values) / len(values) if values else None
                    for values in scores
                ]
                # Compare wins first, then net scores as a transparent tie-break.
                if rates[0] == rates[1]:
                    if any(val is None for val in margins_avg) or margins_avg[0] == margins_avg[1]:
                        return ("兩隊歷史五場勝率相同，且分差不足以區分；暫不推薦。",
                                "球員資料待核實。", None, None)
                    chosen_index = 0 if margins_avg[0] > margins_avg[1] else 1
                else:
                    chosen_index = 0 if rates[0] > rates[1] else 1
                chosen = (a, b)[chosen_index]
                wins, draws, losses, n = records[chosen_index]
                history = (f"{chosen}｜歷史最近五場：{wins}勝、{draws}和、{losses}敗"
                           f"｜勝率 {wins / 5 * 100:.1f}%")
                cross_season = (league == "歐冠" and any(
                    when < datetime(ucl_start_year, 7, 1, tzinfo=TZ)
                    for games in historical_games for when, _, _, _ in games))
                if cross_season:
                    history += "｜跨賽季"
                metrics = None
                if len(scores[0]) == 5 and len(scores[1]) == 5:
                    # Team-specific expected scoring from each team's last five scored
                    # and conceded points/goals. A simple form estimator, not market odds.
                    # Played games are newest first. Weight the most recent result
                    # highest for projection while retaining the five-game sample.
                    weights = (5, 4, 3, 2, 1)
                    weight_sum = sum(weights)
                    avg_for = [sum(weights[i] * x for i, (x, _) in enumerate(group)) / weight_sum
                               for group in scores]
                    avg_against = [sum(weights[i] * y for i, (_, y) in enumerate(group)) / weight_sum
                                   for group in scores]
                    expected_home = (avg_for[0] + avg_against[1]) / 2
                    expected_away = (avg_for[1] + avg_against[0]) / 2
                    expected_total = expected_home + expected_away
                    expected_margin = expected_home - expected_away
                    historical_totals = [x + y for group in scores for x, y in group]
                    historical_mean = sum(historical_totals) / len(historical_totals)
                    # Internal reference threshold derived from history, not an offered line.
                    # Half-point model lines (x.5): avoid integer push outcomes.
                    reference = math.floor(historical_mean) + 0.5
                    total_direction = ("大" if expected_total > reference + 0.15 else
                                       ("小" if expected_total < reference - 0.15 else "接近參考線"))
                    unit = "球" if sport == "足球" else "分"
                    total_text = (f"{total_direction} {reference:.1f} {unit}（歷史模型參考線）"
                                  f"｜預估合計 {expected_total:.1f} {unit}")
                    if sport == "足球":
                        handicap_line = 0.5
                    elif sport == "棒球":
                        handicap_line = 1.5
                    else:
                        handicap_line = math.floor(abs(expected_margin)) + 0.5
                    # Choose a side only if projected difference exceeds the internal line.
                    favored_index = 0 if expected_margin > 0 else 1
                    favored = (a, b)[favored_index]
                    projected = abs(expected_margin)
                    if projected > handicap_line + (0.1 if sport == "足球" else 0.3):
                        handicap_text = f"{favored} -{handicap_line:.1f} {unit}（模型參考）"
                    else:
                        handicap_text = f"讓分差距不足｜參考 {favored} -{handicap_line:.1f} {unit}"
                    metrics = {"total": total_text, "handicap": handicap_text,
                               "expected_total": expected_total, "expected_margin": expected_margin,
                               "form_rates": rates, "form_draw_rates": [rec[1] / 5 for rec in records],
                               "form_games": 5,
                               "ucl_cross_season": cross_season}
                selected_id = ids[0 if chosen == a else 1]
                roster_response, leaders_response = await asyncio.gather(
                    self.fixtures.client.get(base + "/teams/" + selected_id + "/roster"),
                    self.fixtures.client.get(base + "/teams/" + selected_id + "/leaders"),
                    return_exceptions=True)
                leaders = []
                if isinstance(leaders_response, httpx.Response) and leaders_response.status_code == 200:
                    for category in leaders_response.json().get("leaders", []):
                        if not isinstance(category, dict):
                            continue
                        for entry in category.get("leaders", [])[:2]:
                            if not isinstance(entry, dict):
                                continue
                            athlete = entry.get("athlete") or {}
                            name = athlete.get("displayName") or athlete.get("fullName")
                            if name and name not in leaders:
                                leaders.append(name)
                names = []
                if isinstance(roster_response, httpx.Response) and roster_response.status_code == 200:
                    athletes = roster_response.json().get("athletes", [])
                    if isinstance(athletes, dict):
                        athletes = list(athletes.values())
                    for group in athletes:
                        items = group.get("items", []) if isinstance(group, dict) else []
                        if not items and isinstance(group, dict):
                            items = [group]
                        for player in items:
                            if not isinstance(player, dict):
                                continue
                            athlete = player.get("athlete", player)
                            if not isinstance(athlete, dict):
                                continue
                            name = athlete.get("displayName") or athlete.get("fullName")
                            if name and name not in names:
                                names.append(name)
                # Prefer actual statistical leaders to arbitrary roster ordering.
                player_text = (f"{chosen}｜ESPN 球隊數據領先球員（非確定先發）："
                               + "、".join(leaders[:5])) if leaders else (
                               (f"{chosen}｜ESPN 現役登錄球員（尚未核實主力／先發）："
                                + "、".join(names[:5])) if names else
                               f"{chosen}｜尚無可驗證的主力球員名單。")
                return (history, player_text, chosen, metrics)
            except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError) as exc:
                log.warning("verified_team_stats_failed league=%s reason=%s", league, type(exc).__name__)
                return fallback
        job = self.jobs.get(key)
        if job is None or job.done():
            job = asyncio.create_task(fetch())
            self.jobs[key] = job
            job.add_done_callback(lambda done: self.jobs.pop(key, None) if self.jobs.get(key) is done else None)
        try:
            result = await asyncio.wait_for(asyncio.shield(job), 8.0 if league == "歐冠" else 6.0)
        except TimeoutError:
            return cached[1] if cached else fallback
        if len(self.details) >= 128:
            self.details.pop(next(iter(self.details)))
        self.details[key] = (time.monotonic(), result)
        return result

    async def reply(self, raw: str, user_id: str | None = None) -> list[dict]:
        raw = str(raw).strip()[:300]
        demo = raw.startswith("\u6a21\u64ec\u5206\u6790")
        if demo:
            raw = raw[2:]
        compact = re.sub(r"\s+", "", raw)
        if compact in ("體育集成檢查", "體育遊戲清單", "集成平台檢查", "集成遊戲清單"):
            # The provided tenant integration documents games, not fixture,
            # statistics or price-feed endpoints. Never show demo-game links or
            # present game catalogs as verified sports odds. Keep existing
            # analysis and odds sources separate and unchanged.
            return [{"type": "text",
                     "text": ("🏟️ 體育數據查詢\n"
                              "集成平台目前沒有已核實可用的體育賽事分析或賠率 API，"
                              "因此沒有接入其遊戲清單。\n"
                              "請使用「今日賽事」選擇對戰進行分析，"
                              "或使用「檢視賠率」查看目前已核實的盤口。\n"
                              "原有足球、籃球、棒球分析及賠率功能維持不變。"),
                     "quickReply": quick_menu()}]
        if compact in ("我的LINEID", "我的LINE用戶ID"):
            return [{"type": "text",
                     "text": ("你的 LINE userId：\n" + user_id) if user_id
                             else "請在 LINE 聊天室內發送這個指令。",
                     "quickReply": quick_menu()}]
        if compact == "足球":
            return [soccer_menu()]
        if compact == "籃球":
            return [league_menu()]
        if compact == "棒球":
            return [baseball_menu()]
        if compact in (TODAY, FUTURE, SPECIFIED):
            return [date_category_menu(compact)]
        specific = re.fullmatch(
            rf"{re.escape(SPECIFIED)}(\d{{4}}-\d{{2}}-\d{{2}})(.*)", compact)
        if specific:
            date_text, suffix = specific.groups()
            try:
                requested = date.fromisoformat(date_text)
            except ValueError:
                return [{"type": "text", "text": "日期格式不正確，請用 YYYY-MM-DD。",
                         "quickReply": quick_menu()}]
            if not (datetime.now(TZ).date() - timedelta(days=365) <= requested <=
                    datetime.now(TZ).date() + timedelta(days=365)):
                return [{"type": "text", "text": "請選擇過去一年至未來一年內的日期。",
                         "quickReply": quick_menu()}]
            if not suffix:
                return [date_category_menu(SPECIFIED, requested)]
            if suffix in CATEGORY_SOURCES:
                return [date_league_menu(SPECIFIED, suffix, requested)]
            if suffix in LEAGUE_CATEGORIES["足球"] + LEAGUE_CATEGORIES["籃球"] + LEAGUE_CATEGORIES["棒球"]:
                return [await self.category_fixtures(
                    SPECIFIED, ("足球" if suffix in LEAGUE_CATEGORIES["足球"] else
                                "籃球" if suffix in LEAGUE_CATEGORIES["籃球"] else "棒球"),
                    selected=requested, league=suffix)]
        if compact.startswith(TODAY):
            suffix = compact[len(TODAY):]
            if suffix in CATEGORY_SOURCES:
                return [date_league_menu(TODAY, suffix, datetime.now(TZ).date())]
            if suffix in LEAGUE_CATEGORIES["足球"] + LEAGUE_CATEGORIES["籃球"] + LEAGUE_CATEGORIES["棒球"]:
                return [await self.category_fixtures(
                    TODAY, ("足球" if suffix in LEAGUE_CATEGORIES["足球"] else
                            "籃球" if suffix in LEAGUE_CATEGORIES["籃球"] else "棒球"),
                    selected=datetime.now(TZ).date(), league=suffix)]
        if compact.startswith(FUTURE) and compact[len(FUTURE):] in CATEGORY_SOURCES:
            return [await self.category_fixtures(FUTURE, compact[len(FUTURE):])]
        if compact == "檢視賠率":
            return [odds_category_menu()]
        if compact in ("賽事分析", "體育分析"):
            return [date_category_menu(TODAY)]
        if compact in ("台灣運彩賠率", "娛樂平台賠率"):
            if compact == "台灣運彩賠率" and not sum(
                    odds_today_available(self.odds).values()):
                self.odds.schedule_tw_public_probe()
            available = (odds_today_available(self.odds)
                         if compact == "台灣運彩賠率" else None)
            return [odds_league_menu(
                compact, available=available, probe=self.odds.tw_probe,
                platform_daily=self.odds.daily if compact == "娛樂平台賠率" else None)]
        if compact == "台彩立即更新":
            await self.odds.refresh_remote_reference()
            if not sum(odds_today_available(self.odds).values()):
                await self.odds.check_tw_public_now()
            return [odds_available_menu(
                odds_today_available(self.odds), self.odds.tw_probe)]
        if compact == "台彩已更新":
            return [odds_available_menu(
                odds_today_available(self.odds), self.odds.tw_probe)]
        odds_sport = re.fullmatch(
            r"賠率分類(台灣運彩|娛樂平台)(足球|籃球|棒球)", compact)
        if odds_sport:
            source, sport = odds_sport.groups()
            available = (odds_today_available(self.odds)
                         if source == "台灣運彩" else None)
            return [odds_league_menu(
                source + "賠率", sport, available,
                self.odds.tw_probe if source == "台灣運彩" else None,
                platform_daily=self.odds.daily if source == "娛樂平台" else None)]
        odds_page = re.fullmatch(
            r"賠率頁(台灣運彩|娛樂平台)(足球|英超|西甲|德甲|義甲|法甲|歐冠|NBA|NCAA|NBL|TPBL|MLB|NPB|KBO|CPBL|MiLB)#([0-9]{1,2})",
            compact)
        if odds_page:
            source, league_name, page = odds_page.groups()
            provider = "tw" if source == "台灣運彩" else "platform"
            today = datetime.now(TZ).strftime("%Y-%m-%d")
            if provider == "tw":
                official = self.odds.official_daily_rows(league_name, today)
                if not official and not jbot_trial_access(user_id):
                    return [odds_missing_snapshot_card(
                        league_name, odds_today_available(self.odds))]
                data = official or self.odds.cache.get(
                    ("tw", league_name, today), (0, []))[1]
            else:
                if self.odds.daily.get("day") != today:
                    return [empty_state_card(
                        "娛樂平台｜資料過期", "請重新選擇聯賽取得今日資料。",
                        category="賠率", error=True, back="娛樂平台賠率")]
                data = self.odds.stored_platform_rows(league_name)
            if not data:
                return [empty_state_card(
                    source + "｜" + league_name, "目前沒有可顯示的賽事賠率紀錄。",
                    category="賠率", back="賠率分類" +
                    source + odds_sport_for_league(league_name))]
            return [odds_fixture_picker(
                provider, league_name, data,
                odds_logo_lookup(self.fixtures, league_name), page=int(page))]
        selected_odds = re.fullmatch(
            r"賠率單場(台灣運彩|娛樂平台)(足球|英超|西甲|德甲|義甲|法甲|歐冠|NBA|NCAA|NBL|TPBL|MLB|NPB|KBO|CPBL|MiLB)#([0-9]{1,2})",
            compact)
        if selected_odds:
            source, league_name, slot = selected_odds.groups()
            provider = "tw" if source == "台灣運彩" else "platform"
            official_records = (self.odds.official_daily_rows(
                league_name, datetime.now(TZ).strftime("%Y-%m-%d"))
                if provider == "tw" else [])
            if provider == "tw" and not official_records and not jbot_trial_access(user_id):
                return [odds_missing_snapshot_card(
                    league_name, odds_today_available(self.odds))]
            # No API call for platform detail clicks: read only the daily snapshot.
            if provider == "platform":
                daily = self.odds.daily
                if daily.get("day") != datetime.now(TZ).strftime("%Y-%m-%d"):
                    return [{"type": "text",
                             "text": "本日平台賠率尚無已保存快照。"
                                     "重新點選不會增加額度消耗；請查看每日 00:30 的更新結果。",
                             "quickReply": quick_menu()}]
                records = self.odds.stored_platform_rows(league_name)
            else:
                records = official_records or self.odds.cache.get(
                    ("tw", league_name, datetime.now(TZ).strftime("%Y-%m-%d")), (0, []))[1]
            index = int(slot)
            if not isinstance(records, list) or index >= len(records):
                return [{"type": "text", "text": "本場賠率已失效，請回到賠率選單重新查詢。",
                         "quickReply": quick_menu()}]
            return [odds_single_match_card(provider, league_name, records[index],
                                           odds_logo_lookup(self.fixtures, league_name))]
        match_odds = re.fullmatch(r"賠率(台灣運彩|娛樂平台)(足球|英超|西甲|德甲|義甲|法甲|歐冠|NBA|NCAA|NBL|TPBL|MLB|NPB|KBO|CPBL|MiLB)", compact)
        if match_odds:
            source, league_name = match_odds.groups()
            provider = "tw" if source == "台灣運彩" else "platform"
            if provider == "tw":
                today = datetime.now(TZ).strftime("%Y-%m-%d")
                official = self.odds.official_daily_rows(league_name, today)
                if not official:
                    self.odds.schedule_tw_public_probe()
                    official = self.odds.official_daily_rows(league_name, today)
                if official:
                    return [odds_fixture_picker(
                        "tw", league_name, official,
                        odds_logo_lookup(self.fixtures, league_name))]
                if not os.getenv("JBOT_API_TOKEN", "").strip() or not jbot_trial_access(user_id):
                    return [odds_missing_snapshot_card(
                        league_name, odds_today_available(self.odds))]
            else:
                configured = bool((os.getenv("ODDS_API_KEY") or
                                   os.getenv("THE_ODDS_API_KEY") or "").strip())
                if not configured:
                    return [odds_source_card("娛樂平台賠率")]
            now = datetime.now(TZ)
            data = await self.odds.feed(provider, league_name, now.strftime("%Y-%m-%d"))
            if not data:
                if provider == "platform":
                    status = self.odds.daily_status(league_name)
                    reason = ("當日平台快取不存在（可能因免費主機重啟遺失），"
                              "為保護免費額度不會立即重抓。預定明日 00:30 更新。"
                              if status == "not_cached" else
                              "共享快取暫時無法寫入；為保護免費額度停止本日盤口請求。"
                              if status == "storage_unavailable" else
                              "免費賠率額度不足以同步全部聯盟；本日暫不進行額外查詢。"
                              if status == "quota" else
                              "為保留每月免費 Credits，本日未排程此聯賽；下次 00:30 再更新。"
                              if status == "deferred" else
                              "The Odds API 金鑰尚未設定，無法更新娛樂平台賠率。"
                              if status == "missing_key" else
                              "今日 00:30 的賠率來源／額度查詢失敗，不會重複扣額度。"
                              if status == "catalog_error" else
                              "目前沒有開放此聯盟的賠率市場，並非程式故障。"
                              if status == "not_offered" else
                              "當前賠率來源沒有提供此聯盟的開盤賽事。"
                              if status == "no_events" else
                              "今日賠率資料請求失敗，為避免重複消耗 API 額度，暫不自動重試。"
                              if status == "api_error" else
                              "本日查詢已嘗試，尚未取得可用盤口；不會重複扣除額度。"
                              if status == "unavailable" else
                              "賠率來源暫時無法連線，請稍後再試。")
                    if status in ("not_offered", "no_events"):
                        reason = "當日無賽事賠率"
                    return [empty_state_card(f"{source}｜{league_name}", reason,
                                             category="賠率",
                                             error=status not in ("not_offered", "no_events"),
                                             back="娛樂平台賠率")]
                status = self.odds.trial_status(league_name)
                notes = {
                    "local_limit": "JBot 免費試用：機器人今天已達自行設定的 2 次查詢上限，避免消耗其他人的共用額度。",
                    "cooldown": "距離上次 JBot 查詢不足 6 秒，請稍後再選擇聯盟。",
                    "unauthorized": "JBot 試用金鑰無效或沒有權限，請確認 Render 的 JBOT_API_TOKEN。",
                    "quota": "JBot 免費試用額度已用完，今天不會自動重試。",
                    "quota_or_error": "JBot 回傳非成功狀態，今天不會重複查詢相同球類。",
                    "no_events": "JBot 今日沒有可用的台灣運彩賠率紀錄。",
                    "api_error": "JBot 暫時無法連線，今天不會自動重試相同球類。",
                    "cache_unavailable": "無法建立試用快取，為保護免費額度已取消查詢。",
                    "attempted": "今天已嘗試查詢此球類，不再重複扣用免費額度。",
                }
                return [empty_state_card(f"JBot 試用｜{league_name}",
                                         notes.get(status, "目前沒有可核實的台灣運彩賠率紀錄；不會產生模擬價格。"),
                                         category="賠率",
                                         error=status not in ("no_events",),
                                         back="台灣運彩賠率")]
            return [odds_fixture_picker(provider, league_name, data,
                                        odds_logo_lookup(self.fixtures, league_name))]
        if compact in KEYS:
            key = KEYS[compact]
            snap = self.fixtures.cached_or_warm(key)
            if "refresh_pending" in snap.errors:
                return [empty_state_card(
                    compact, "賽程正在背景同步，請稍後再點一次。",
                    category="賽事", back=MENU)]
            return [fixture_cards(key, snap, self.ui.team_zh)]
        match = re.match(r"^\s*分析\s*(英超|西甲|德甲|義甲|法甲|歐冠|足球|籃球|棒球|NBA|NCAA|NBL|TPBL|MLB|NPB|KBO|CPBL|MiLB)\s*(.*)$", raw, re.S)
        if match:
            sport, matchup = match.groups()
            basketball_league = sport if sport in ("NBA", "NCAA", "NBL", "TPBL") else None
            baseball_league = sport if sport in ("MLB", "NPB", "KBO", "CPBL", "MiLB") else None
            soccer_league = sport if sport in SOCCER_LEAGUES else None
            league = basketball_league or baseball_league or soccer_league
            base_sport = "籃球" if basketball_league else ("棒球" if baseball_league else ("足球" if soccer_league else sport))
            if not matchup:
                key = {"NBA": "basketball", "NCAA": "basketball_ncaa", "NBL": "basketball_nbl", "TPBL": "basketball_tpbl",
                       "MLB": "baseball", "NPB": "baseball_npb", "KBO": "baseball_kbo",
                       "CPBL": "baseball_cpbl", "MiLB": "baseball_milb", **{name: data[0] for name, data in SOCCER_LEAGUES.items()}}.get(league) if league else KEYS[sport]
                return [fixture_cards(key, await self.fixtures.get(key), self.ui.team_zh)]
            matchup = matchup.strip()
            requested_date = None
            date_prefix = re.match(r"^(\d{4}-\d{2}-\d{2})\s+(.+)$", matchup, re.S)
            if date_prefix:
                try:
                    requested_date = date.fromisoformat(date_prefix.group(1))
                except ValueError:
                    return [{"type": "text", "text": "賽事日期格式錯誤，請重新選擇。",
                             "quickReply": quick_menu()}]
                matchup = date_prefix.group(2).strip()
            parts = re.split(r"\s*(?:\bvs\.?\b|\u5c0d\u6230|\u5c0d|\uff0d|\u2014)\s*",
                             matchup, maxsplit=1, flags=re.I)
            if len(parts) == 2 and all(p.strip() for p in parts):
                a, b = (p.strip().lstrip(".").strip()[:35] for p in parts)
                fixture_key = {
                    "NBA": "basketball", "NCAA": "basketball_ncaa",
                    "NBL": "basketball_nbl", "TPBL": "basketball_tpbl",
                    "MLB": "baseball", "NPB": "baseball_npb",
                    "KBO": "baseball_kbo", "CPBL": "baseball_cpbl",
                    "MiLB": "baseball_milb",
                    **{label: key for label, (key, _) in SOCCER_LEAGUES.items()},
                }.get(league)
                def comparable(given, actual):
                    return re.sub(r"[^\w]", "", str(given)).casefold() == (
                        re.sub(r"[^\w]", "", str(actual)).casefold())
                matched_game = None
                kickoff = None
                if requested_date:
                    if not fixture_key:
                        return [{"type": "text",
                                 "text": "請先選擇聯盟與日期，再點選當天的實際對戰。",
                                 "quickReply": quick_menu()}]
                    if not (datetime.now(TZ).date() - timedelta(days=365)
                            <= requested_date <= datetime.now(TZ).date() + timedelta(days=365)):
                        return [{"type": "text", "text": "只提供過去一年至未來一年的日期查詢。",
                                 "quickReply": quick_menu()}]
                    snapshot = await self.fixtures.on_date(fixture_key, requested_date)
                else:
                    snapshot = self.fixtures.last.get(fixture_key) if fixture_key else None
                if snapshot:
                    for game in snapshot.games:
                        if requested_date and game.start.date() != requested_date:
                            continue
                        if ((comparable(game.home, a) or
                             comparable(self.ui.team_zh(game.home), a))
                            and (comparable(game.away, b) or
                                 comparable(self.ui.team_zh(game.away), b))):
                            matched_game = game
                            kickoff = game.start
                            break
                if league == "歐冠" and matched_game is None and not requested_date:
                    # Reject guessed matchups in a cup competition; only the
                    # actual UCL fixture may be analyzed under that label.
                    checked = await self.fixtures.get("soccer_ucl")
                    for game in checked.games:
                        if ((comparable(game.home, a) or
                             comparable(self.ui.team_zh(game.home), a)) and
                            (comparable(game.away, b) or
                             comparable(self.ui.team_zh(game.away), b))):
                            matched_game = game
                            kickoff = game.start
                            break
                    if matched_game is None:
                        return [{"type": "text", "text":
                                 "尚未核實這場歐冠對戰與開賽時間，請從「足球 → 歐冠」的實際賽事卡片點選分析。",
                                 "quickReply": quick_menu()}]
                if requested_date and matched_game is None:
                    message = (f"{requested_date}｜{league} 找不到"
                               f"「{a} vs {b}」的已核實賽程，請重新選日期及賽事。")
                    if snapshot and snapshot.errors:
                        message += "\n資料來源部分無法連線，賽事可能尚未更新。"
                    return [{"type": "text", "text": message,
                             "quickReply": quick_menu()}]
                if matched_game is not None and matched_game.state == "final":
                    return [score_only_card(matched_game, self.ui.team_zh)]
                if (matched_game is not None and matched_game.start < datetime.now(TZ)
                        and matched_game.state != "live"):
                    return [{"type": "text",
                             "text": "此場比賽尚未取得已核實的最終比分，暫不進行其他分析。",
                             "quickReply": quick_menu()}]
                retrospective_other_sport = bool(
                    requested_date and base_sport != "棒球" and
                    (requested_date < datetime.now(TZ).date()
                     or (matched_game and matched_game.state == "final")))
                if demo:
                    history, players, recommended, metrics = None, None, None, None
                elif retrospective_other_sport:
                    history = "該場已結束，但沒有可核實的賽前近五場資料；不使用事後戰績冒充預測。"
                    players = "沒有可核實的該場賽前先發與傷停資料。"
                    recommended, metrics = None, None
                else:
                    history, players, recommended, metrics = await self.team_details(
                        base_sport, a, b, league, as_of=requested_date,
                        fixture=matched_game)
                # This is an analysis-only view: no sportsbook API request, prices,
                # bookmakers or live odds. Both authorized feeds belong exclusively
                # to the separate "檢視賠率" menu.
                card = self.ui.offline_analysis(base_sport, a + " vs " + b, history, players,
                                                league=league, recommended_team=recommended,
                                                recent_metrics=metrics)
                if isinstance(card, dict):
                    panel = card["contents"]["body"]["contents"][-1]
                    cells = panel.get("contents", [])
                    if league:
                        header_contents = card["contents"]["header"]["contents"]
                        header_contents[-1]["text"] = f"{league} · 已選賽事分析"
                        buttons = card["contents"].get("footer", {}).get("contents", [])
                        if buttons:
                            buttons[0]["action"]["label"] = f"🔎 其他{league}賽事"
                            buttons[0]["action"]["text"] = (
                                SPECIFIED + requested_date.isoformat() + league
                                if requested_date else league)
                        if requested_date and matched_game:
                            header_contents.append(
                                text("📅 台灣時間 " + matched_game.start.strftime("%Y/%m/%d %H:%M"),
                                     "xs", "#CBD5E1"))
                            if matched_game.state == "final":
                                header_contents.append(
                                    text("已結束｜賽前資料回測，非賽前預測",
                                         "xs", "#FDE68A"))
                            elif matched_game.state == "scheduled":
                                header_contents.append(
                                    text("按該場日期分析｜歷史戰績不代表預測勝率",
                                         "xs", "#CBD5E1"))
                    # Render team logos for every analysis league and date.
                    # Only use authenticated fixture-source identity or known
                    # official team IDs; do not infer a logo from a similar name.
                    logo_map = odds_logo_lookup(self.fixtures, league or
                        ("NBA" if base_sport == "籃球" else
                         "MLB" if base_sport == "棒球" else ""))
                    if matched_game:
                        register_logo(logo_map, matched_game.home,
                                      matched_game.home_logo)
                        register_logo(logo_map, matched_game.away,
                                      matched_game.away_logo)
                    home_logo = odds_team_logo(logo_map, a)
                    away_logo = odds_team_logo(logo_map, b)
                    card["contents"]["body"]["contents"].insert(
                        0, {"type": "box", "layout": "vertical",
                            "spacing": "sm", "contents": [
                                odds_team_row(self.ui.team_zh(a), home_logo, "主隊"),
                                odds_team_row(self.ui.team_zh(b), away_logo, "客隊")]})
                    # Keep title to actual date/time and two short Chinese team names.
                    event_time = matched_game.start if matched_game else kickoff
                    stamp = (event_time.strftime("%Y/%m/%d %H:%M")
                             if event_time else
                             (requested_date.strftime("%Y/%m/%d") + " 時間待確認"
                              if requested_date else "日期／時間待確認"))
                    card["contents"]["header"]["contents"] = [
                        text(stamp, "sm", "#8EF8FF", "bold"),
                        text(f"{self.ui.team_zh(a)} VS {self.ui.team_zh(b)}",
                             "md", "#FFFFFF", "bold"),
                    ]
                    if matched_game and matched_game.state == "final":
                        card["contents"]["body"]["contents"].insert(
                            0, text("歷史回測｜非賽前即時預測", "xs", "#FDE68A"))
                    if demo:
                        card["contents"]["body"]["contents"].insert(
                            0, text("模擬分析｜非真實賽程", "xs", "#FDE68A"))
                    # Rounded to 0.5 units. This is a model estimate, not a result.
                    if metrics is not None:
                        total_value = metrics.get("expected_total")
                        margin_value = metrics.get("expected_margin")
                        if isinstance(total_value, (int, float)) and isinstance(margin_value, (int, float)):
                            home_est = max(0.0, round(total_value + margin_value) / 2)
                            away_est = max(0.0, round(total_value - margin_value) / 2)
                            cells.insert(1, text(
                                f"模型預估比分 {home_est:.1f}：{away_est:.1f}",
                                "md", "#FFFFFF", "bold"))
                    card["quickReply"] = quick_menu()
                    return [card]
            return [{"type": "text", "text": "\u8acb\u9ede\u9078\u8cfd\u4e8b\u5361\u7247\u7684\u300c\u7acb\u5373\u5206\u6790\u300d\u3002", "quickReply": quick_menu()}]
        if compact in ("\u6703\u54e1\u4e2d\u5fc3", "VIP"):
            return [{"type": "text", "text": "\u76ee\u524d\u4f7f\u7528\u514d\u8cbb\u529f\u80fd\uff0c\u672a\u555f\u7528\u4ed8\u8cbb\u8a02\u95b1\u3002", "quickReply": quick_menu()}]
        card = self.ui.menu_card()
        card["quickReply"] = quick_menu()
        return [card]

    async def close(self):
        await self.fixtures.close()
        await self.odds.close()
        tasks = list(self.jobs.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
