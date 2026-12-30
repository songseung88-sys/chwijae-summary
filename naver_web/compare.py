"""Compare a single pilot log with a private approved CSV locally, without networking."""
import argparse
import csv
import json
import re
from datetime import date, datetime, timedelta

from .adapter import timestamp
from .core import compare, fingerprints, matched_indices


def read_pilot(lines, target=None):
    summary = None
    shadow = None
    keys = dict(latest=[], union=[])
    tick = None
    seen = False
    for line in lines:
        # Plain stdout, or the UTC prefix from the GitHub job log.
        line = re.sub(r"^\d{4}-\d{2}-\d{2}T[0-9:.]+Z\s+", "", line.strip())
        if line.startswith("TICK "):
            if tick is not None:
                raise ValueError("Unclosed tick")
            tick = date.fromisoformat(json.loads(line[5:]))
            if target is None or tick == target:
                if seen or summary is not None:
                    raise ValueError("Specify one day with --day")
                seen = True
                keys["intraday"] = []
            continue
        if line.startswith("END_TICK "):
            if tick is None or str(tick) != json.loads(line[9:]):
                raise ValueError("Wrong tick boundary")
            if (target is None or target == tick) and (
                    not summary or summary.get("day") != str(tick) or shadow is None):
                raise ValueError("Missing daily verification")
            tick = None
            continue
        if target is not None and tick is not None and target != tick:
            continue
        if line.startswith("SUMMARY "):
            if summary is not None:
                raise ValueError("Expected one pilot run")
            summary = json.loads(line[8:])
        elif line.startswith("KEYS "):
            _, label, payload = line.split(" ", 2)
            keys[label].extend(json.loads(payload))
        elif line.startswith("SHADOW "):
            if shadow is not None:
                raise ValueError("Expected one verification result")
            shadow = json.loads(line[7:])
    if (tick is not None or not summary or (target and summary.get("day") != str(target))
            or summary.get("state") != "complete" or summary.get("completed") != 20
            or summary.get("failed") != 0 or summary.get("skipped") != 0):
        raise ValueError("Incomplete search day")
    if seen:
        day = date.fromisoformat(summary["day"])
        slots = summary.get("slots")
        if (summary.get("closed") is not True or not isinstance(slots, list) or not slots
                or not all(isinstance(s, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d", s)
                           for s in slots)
                or slots != sorted(set(slots))
                or datetime.fromisoformat(slots[-1]).date() != day + timedelta(days=1)
                or any(datetime.fromisoformat(s).date() not in (day, day+timedelta(days=1)) for s in slots)
                or shadow.get("pending", {}).get("deferred")):
            raise ValueError("Missing or incomplete closing verification")
    elif "closed" in summary or "slots" in summary or "intraday" in summary:
        raise ValueError("Missing tick framing")
    if (len(keys["latest"]) != summary["latest"] or len(keys["union"]) != summary["unique"]
            or (seen and len(keys["intraday"]) != summary["intraday"])):
        raise ValueError("Missing fingerprint block")
    for rows in keys.values():
        if any(not row or not all(re.fullmatch("[un]:[a-f0-9]{32}", x) for x in row)
               for row in rows):
            raise ValueError("Invalid fingerprint")
    return date.fromisoformat(summary["day"]), keys, shadow, summary


def compare_verification(approved, union, result):
    """Compare only accepted bodies. Indexes always refer to the unfiltered lists."""
    if result is None:
        return None
    state = result.get("state")
    if state == "incomplete":
        return {"state": state, "recovery_pct": None}
    if state not in ("complete", "needs_review"):
        raise ValueError("Unknown verification state")

    def indices(label):
        raw = result.get(label + "_indices", [])
        if (not isinstance(raw, list) or
                any(type(i) is not int or not 0 <= i < len(union) for i in raw) or
                len(raw) != len(set(raw))):
            raise ValueError("Invalid verification index")
        return set(raw)

    pending, rejected = indices("pending"), indices("rejected")
    if (len(pending) != sum(result["pending"].values())
            or len(rejected) != result["rejected"] or pending & rejected
            or len(union) != len(pending) + result["processed"]
            or result["processed"] != result["accepted"] + result["rejected"]
            or (state == "complete") != (not pending and not rejected)):
        raise ValueError("Inconsistent verification counts")
    eligible = set(range(len(union))) - pending - rejected
    links = matched_indices(approved, union)
    found = {links[i] for i in eligible if i in links}
    common = len(found)
    n = len(approved)
    return dict(state=state, accepted=len(eligible), common=common,
                pending=len(pending), rejected=len(rejected),
                approved_only=n-common, web_only=len(eligible)-common,
                recovery_pct=round(100 * common / n, 2) if n else None,
                missing_indices=sorted(set(range(n)) - found),
                extra_indices=sorted(eligible - links.keys()),
                pending_approved_indices=sorted(links[i] for i in pending if i in links),
                rejected_approved_indices=sorted(links[i] for i in rejected if i in links))


def audit(log, reference, count, target=None):
    day, keys, shadow, meta = read_pilot(log, target)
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
    out = {"day": str(day), **{label: compare(approved, items) for label, items in keys.items()},
           "body": compare_verification(approved, keys["union"], shadow)}
    if "intraday" in keys:
        slots = [s for s in meta["slots"] if s.startswith(str(day) + "T")]
        # Observed wall-clock windows only. A delayed or manual run does not
        # prove that a particular scheduled event was dispatched.
        observed = {datetime.fromisoformat(s).hour // 3 for s in slots}
        missing = [f"{3*i:02d}-{3*i+3:02d}" for i in range(8) if i not in observed]
        out.update(closed=meta["closed"], slots=slots, reporters_found=shadow["reporters_found"],
                   pending_reasons=shadow["pending"], observed_windows=len(observed),
                   unobserved_windows=missing, closing_slot=meta["slots"][-1])
        if not slots:
            out["intraday"] = None
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("log")
    parser.add_argument("reference")
    parser.add_argument("--approved-count", type=int, required=True)
    parser.add_argument("--day", type=date.fromisoformat)
    args = parser.parse_args()
    with open(args.log, encoding="utf-8-sig") as log, \
            open(args.reference, encoding="utf-8-sig", newline="") as reference:
        print(json.dumps(audit(log, reference, args.approved_count, args.day), ensure_ascii=False))
