"""Read-only freshness guard for the free public-reference recovery job."""
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Taipei")


def recovery_due(snapshot, now):
    """Leave a 20-minute margin before the existing 90-minute expiry."""
    try:
        captured = datetime.fromisoformat(snapshot["captured_at"])
        if captured.tzinfo is None or snapshot["day"] != now.astimezone(TZ).date().isoformat():
            return True
        if snapshot.get("capture_method") != "third_party_playsport":
            return True
        leagues = snapshot.get("leagues")
        if not isinstance(leagues, dict) or not any(isinstance(rows, list) and rows for rows in leagues.values()):
            return True
        age = (now - captured).total_seconds()
        return age < -300 or age >= 70 * 60
    except (KeyError, TypeError, ValueError, AttributeError):
        return True


def main():
    try:
        snapshot = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        snapshot = {}
    print("true" if recovery_due(snapshot, datetime.now(TZ)) else "false")


if __name__ == "__main__":
    main()
