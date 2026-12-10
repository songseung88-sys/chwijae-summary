"""Promote an ordinary scheduled archive run if today's full sync was missed.

No credentials or writes: use the existing sanitized operational heartbeat.
A failed status read does not manufacture a successful timestamp or change mode.
"""
import json
import sys
from datetime import datetime, time
from urllib.request import urlopen, Request
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
STATUS_URL = "https://chwijae-api-761297976744.asia-northeast3.run.app/api/archive-sync-status"


def needs_full_sync(payload, now):
    now = now.astimezone(KST)
    if now.time() < time(2, 13):
        return False
    if not isinstance(payload, dict) or not isinstance(payload.get("full"), dict):
        return False
    full = payload["full"]
    state = full.get("status")
    if state in ("failure", "not_run"):
        return True
    if state != "success":
        return False
    try:
        stamp = datetime.fromisoformat(full["updated_at"])
        if stamp.tzinfo is None:
            return False
    except (KeyError, TypeError, ValueError):
        return False
    return stamp.astimezone(KST).date() < now.date()


def main():
    try:
        with urlopen(Request(STATUS_URL, headers={"User-Agent":"archive-schedule-guard"}),
                     timeout=12) as response:
            data = json.load(response)
        promote = needs_full_sync(data, datetime.now(KST))
        print("Archive schedule guard: " + ("full reconciliation due" if promote else "logs only"))
        return 0 if promote else 1
    except Exception as exc:
        print("Archive schedule status unavailable; keeping logs mode: " + type(exc).__name__,
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
