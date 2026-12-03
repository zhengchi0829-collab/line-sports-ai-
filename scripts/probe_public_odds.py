"""Read-only validation of public pre-match odds source compatibility.

No quota requests or cache writes. Finished results are not live odds.
"""
from datetime import datetime, timedelta
import json
from tw_playsport_fallback import TZ, PUBLIC_LEAGUES, OddsSourceError, fetch_public_league, parse_public_table

def main():
    now = datetime.now(TZ)
    checks = {}
    for league in PUBLIC_LEAGUES:
        for offset in ((0, 1) if league == "NBA" else (0,)):
            day = now.date() + timedelta(days=offset)
            key = league + ("_next_day" if offset else "")
            try:
                url, html = fetch_public_league(day, league)
                rows = [row for games in parse_public_table(
                    html, day, cutoff=now, source_league=league).values() for row in games]
                checks[key] = {
                    "status": "parsed" if rows else "no_verified_upcoming_rows",
                    "day": day.isoformat(), "verified_rows": len(rows),
                    "paired_spreads": sum(row.get("spread") is not None for row in rows),
                    "paired_totals": sum(row.get("total") is not None for row in rows),
                    "paired_moneyline": sum(bool(row.get("away_price") and row.get("home_price")) for row in rows),
                    "source": url,
                }
            except OddsSourceError as exc:
                checks[key] = {"status": "source_unavailable", "reason": str(exc)}
    print(json.dumps({"checked_at": now.isoformat(), "checks": checks}, ensure_ascii=False))
    # Verify a real upcoming NBA sample, not historical result rows.
    # An off-season MLB page does not prove MLB market compatibility.
    nba_ok = any(checks.get(key, {}).get("paired_spreads", 0) > 0
                 and checks[key]["paired_totals"] > 0
                 and checks[key]["paired_moneyline"] > 0
                 for key in ("NBA", "NBA_next_day"))
    return 0 if nba_ok and checks.get("足球", {}).get("status") == "parsed" and all(
        value["status"] != "source_unavailable" for value in checks.values()) else 1

if __name__ == "__main__":
    raise SystemExit(main())
