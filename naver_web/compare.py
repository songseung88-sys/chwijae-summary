"""Compare a single pilot log with a private approved CSV locally, without networking."""
import argparse
import csv
import json
import re
from datetime import date

from .adapter import timestamp
from .core import compare, fingerprints


def read_log(lines):
    summary = None
    keys = dict(latest=[], union=[])
    for line in lines:
        # Plain stdout, or the UTC prefix from the GitHub job log.
        line = re.sub(r"^\d{4}-\d{2}-\d{2}T[0-9:.]+Z\s+", "", line.strip())
        if line.startswith("SUMMARY "):
            if summary is not None:
                raise ValueError("Expected one pilot run")
            summary = json.loads(line[8:])
        elif line.startswith("KEYS "):
            _, label, payload = line.split(" ", 2)
            keys[label].extend(json.loads(payload))
    if (not summary or summary.get("state") != "complete" or summary.get("completed") != 20
            or summary.get("failed") != 0 or summary.get("skipped") != 0):
        raise ValueError("Incomplete search day")
    if len(keys["latest"]) != summary["latest"] or len(keys["union"]) != summary["unique"]:
        raise ValueError("Missing fingerprint block")
    for rows in keys.values():
        if any(not row or not all(re.fullmatch("[un]:[a-f0-9]{32}", x) for x in row)
               for row in rows):
            raise ValueError("Invalid fingerprint")
    return date.fromisoformat(summary["day"]), keys


def audit(log, reference, count):
    day, keys = read_log(log)
    rows = csv.DictReader(reference)
    columns = {"날짜", "기사 시각", "기사 원문 링크", "네이버 뉴스 링크"}
    if not columns.issubset(rows.fieldnames or []):
        raise ValueError("Missing archive columns")
    approved = []
    for row in rows:
        if row["날짜"] != str(day):
            continue
        dt = timestamp(row["기사 시각"])
        if not dt or dt.date() != day:
            raise ValueError("Check the KST publication time")
        approved.append(fingerprints(row["기사 원문 링크"], row["네이버 뉴스 링크"]))
    if len(approved) != count:
        raise ValueError("Check the approved daily count and reference day")
    return {"day": str(day), **{label: compare(approved, items) for label, items in keys.items()}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("log")
    parser.add_argument("reference")
    parser.add_argument("--approved-count", type=int, required=True)
    args = parser.parse_args()
    with open(args.log, encoding="utf-8-sig") as log, \
            open(args.reference, encoding="utf-8-sig", newline="") as reference:
        print(json.dumps(audit(log, reference, args.approved_count), ensure_ascii=False))
