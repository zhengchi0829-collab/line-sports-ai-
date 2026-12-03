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



def verify_tpbl_images():
    # Direct, bounded image checks only for the official league asset URLs.
    import ast
    from pathlib import Path
    from urllib.request import Request, urlopen
    module = ast.parse((Path(__file__).resolve().parents[1] / "app/team_logos.py").read_text())
    assignment = next(n for n in module.body if isinstance(n, ast.Assign)
                      and any(isinstance(t, ast.Name) and t.id == "TPBL_OFFICIAL_BADGES" for t in n.targets))
    assets = ast.literal_eval(assignment.value)
    ok = 0
    for name, url in assets.items():
        try:
            with urlopen(Request(url, headers={"User-Agent": "line-sports-ai-logo-validation/1.0"}), timeout=6) as response:
                data = response.read(1800001)
                valid = (response.url == url and response.status == 200
                         and 60 <= len(data) <= 1800000
                         and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
                ok += int(valid)
                print("TPBL_LOGO", name, "valid" if valid else "invalid")
        except Exception as exc:
            print("TPBL_LOGO", name, type(exc).__name__)
    print("TPBL_LOGO_VALIDATED", ok, len(assets))
    return 0 if ok == len(assets) else 1


if __name__ == "__main__":
    raise SystemExit(verify_tpbl_images())
