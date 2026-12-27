"""Run a single read-only search day. Output contains no private sheet values."""
import argparse
from datetime import date
from functools import partial
import json
import time

from .browser import fetch_page
from .core import SearchError, run_day, yesterday


def main(verify=None):
    from playwright.sync_api import sync_playwright
    from collector.main import TARGET_SEARCH_QUERIES
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=date.fromisoformat, default=yesterday())
    parser.add_argument("--fingerprints", action="store_true",
                        help="Emit hashed public article identifiers for offline comparison")
    args = parser.parse_args()
    start = time.monotonic()
    with sync_playwright() as pw:
        with pw.chromium.launch() as browser:
            context = browser.new_context(locale="ko-KR", timezone_id="Asia/Seoul")
            report, groups = run_day(partial(fetch_page, context), args.day, TARGET_SEARCH_QUERIES)
            context.close()
    report["wall_seconds"] = round(time.monotonic()-start, 2)
    # Flush the independently completed search before any slow publisher work.
    # A missing SHADOW result means that body verification did not finish.
    for order in ("latest", "union"):
        keys = report.get(order + "_keys", [])
        if args.fingerprints:
            for i in range(0, len(keys), 20):
                print("KEYS", order, json.dumps(keys[i:i+20], separators=(",", ":")))
    for row in report["runs"]:
        print("QUERY", json.dumps(row, ensure_ascii=False, separators=(",", ":")))
    summary = {k: v for k, v in report.items() if k not in ("runs", "union_keys", "latest_keys")}
    print("SUMMARY", json.dumps(summary, ensure_ascii=False, separators=(",", ":")), flush=True)
    shadow = None
    if verify and report["state"] == "complete":
        try:
            shadow = verify(report, groups, args.day)
        except SearchError as exc:
            shadow = dict(state="incomplete", error=str(exc))
        print("SHADOW", json.dumps(shadow, ensure_ascii=False, separators=(",", ":")), flush=True)
    if report["state"] != "complete":
        return 1
    return 2 if shadow and shadow["state"] != "complete" else 0


if __name__ == "__main__":
    raise SystemExit(main())
