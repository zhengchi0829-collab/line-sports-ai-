"""Read-only source validation for the multi-sport reference repair.

No API quota use, no production/cache writes, no access-control bypass.
The production fetch helper enforces robots policy and bounded reads.
Historical/finished rows are inspected only to verify parsing, never published.
"""
from datetime import datetime, timedelta
import json
from tw_playsport_fallback import (
    TZ, PUBLIC_LEAGUES, OddsSourceError, fetch_public_league, parse_public_table,
    TableRows,
)

def main():
    now = datetime.now(TZ)
    results = {}
    for league in PUBLIC_LEAGUES:
        try:
            url, html = fetch_public_league(now.date(), league)
            parser = TableRows()
            parser.feed(html)
            rows = parse_public_table(html, now.date(), source_league=league)
            upcoming = parse_public_table(html, now.date(), cutoff=now, source_league=league)
            if league == "NBA" and not rows:
                # Report only a bounded sample of table structure to diagnose
                # the parser; never publish these cells as a verified snapshot.
                import re
                for row in parser.rows[:12]:
                    print("NBA_SCHEMA", json.dumps({
                        "id": row["id"], "class": row["class"],
                        "cells": [{"class": cell["class"],
                                   "text": cell["text"][:80]}
                                  for cell in row["cells"][:12]]
                    }, ensure_ascii=False))
                print("NBA_TABLE", re.findall(r"<table\b[^>]*>", html, re.I)[:4])
            all_rows = [row for games in rows.values() for row in games]
            results[league] = {
                "status": "parsed" if all_rows else "no_verified_rows",
                "table_rows": len(parser.rows),
                "verified_rows": len(all_rows),
                "upcoming_rows": sum(map(len, upcoming.values())),
                "paired_spreads": sum(row.get("spread") is not None for row in all_rows),
                "paired_totals": sum(row.get("total") is not None for row in all_rows),
                "source": url,
            }
        except OddsSourceError as exc:
            results[league] = {"status": "source_unavailable", "reason": str(exc)}
    # Today's NBA games may all be completed; finished results only show
    # winning-side prices. Inspect tomorrow's public source separately,
    # without publishing tomorrow's prices into today's cache.
    try:
        day = now.date() + timedelta(days=1)
        url, html = fetch_public_league(day, "NBA")
        parser = TableRows()
        parser.feed(html)
        for row in parser.rows[:14]:
            print("NBA_NEXT_SCHEMA", json.dumps({
                "id": row["id"], "class": row["class"],
                "cells": [{"class": cell["class"], "text": cell["text"][:80]}
                          for cell in row["cells"][:12]]
            }, ensure_ascii=False))
        parsed = parse_public_table(html, day, cutoff=now, source_league="NBA")
        print("NBA_NEXT_CHECK", json.dumps({"day": day.isoformat(),
              "table_rows": len(parser.rows), "verified_rows": sum(map(len, parsed.values()))}, ensure_ascii=False))
    except OddsSourceError as exc:
        print("NBA_NEXT_UNAVAILABLE", str(exc))
    print(json.dumps({"checked_at": now.isoformat(), "checks": results}, ensure_ascii=False))
    # Today's NBA source must contain verified rows to establish parser feasibility.
    return 0 if results.get("NBA", {}).get("status") == "parsed" and all(
        value["status"] != "source_unavailable" for value in results.values()
    ) else 1

if __name__ == "__main__":
    raise SystemExit(main())
