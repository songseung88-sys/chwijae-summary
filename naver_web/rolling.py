"""Read-only three-hour rehearsal. Keep hashes and decisions, never article contents."""
from collections import Counter
from copy import deepcopy
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import time

from .core import AccessRestricted, KST, SearchError, matched_indices, run_day, signature

VERSION = 1
STATE = Path("outputs/naver-pilot/state.json")
KEY = re.compile(r"[un]:[a-f0-9]{32}")
REASONS = {"publisher_restricted", "date_conflict", "unverified_time", "outside_day",
           "rejected", "verified", "deferred", "body_unavailable", "midnight_boundary"}
BODY_PATHS = {"naver", "publisher_fallback", "publisher_only", "prior_unknown"}


def blank():
    return dict(version=VERSION, days={}, restricted=[], halted=False)


def read_state(path):
    if not path.exists():
        return blank()
    data = json.loads(path.read_text(encoding="utf-8"))
    if (data["version"] != VERSION or type(data["halted"]) is not bool
            or not all(re.fullmatch(r"[0-9a-f]{32}", k) for k in data["restricted"])):
        raise SearchError("invalid_state")
    if "stop" in data:
        stop = data["stop"]
        if (not data["halted"] or not isinstance(stop, dict)
                or stop.get("stage") not in AccessRestricted.STAGES
                or stop.get("signal") not in AccessRestricted.SIGNALS
                or not re.fullmatch(r"\d{4}-\d\d-\d\d", stop.get("day", ""))):
            raise SearchError("invalid_stop")
    for day, entry in data["days"].items():
        if not re.fullmatch(r"\d{4}-\d\d-\d\d", day):
            raise SearchError("invalid_day")
        date.fromisoformat(day)
        if (type(entry["closed"]) is not bool or not isinstance(entry["slots"], list)
                or not all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d", s) for s in entry["slots"])):
            raise SearchError("invalid_slots")
        for row in entry["rows"]:
            if (not row["keys"] or not all(KEY.fullmatch(x) for x in row["keys"])
                    or not set(row["day_keys"]) <= set(row["keys"])
                    or type(row["byline"]) is not bool or type(row["latest"]) is not bool
                    or row["status"] not in REASONS or row["attempts"] not in (0, 1, 2)
                    or row.get("body_path", "prior_unknown") not in BODY_PATHS):
                raise SearchError("invalid_row")
        matched_indices([], [x["keys"] for x in entry["rows"]])
    return data


def save_state(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    os.replace(temp, path)


def preflight(path, *, hold=False):
    """Inspect the existing trial offline. A lost cache is never a fresh authorization."""
    if not path.is_file():
        return dict(state="blocked", error="missing_state")
    try:
        data = read_state(path)
    except (OSError, KeyError, TypeError, AttributeError, SearchError, ValueError):
        return dict(state="blocked", error="invalid_state")
    if data["halted"]:
        info = data.get("stop", {})
        return dict(state="blocked", error="previous_access_restriction",
                    **{k: info[k] for k in ("day", "stage", "signal") if k in info})
    if hold:
        return dict(state="blocked", error="review_required")
    if not data["days"]:
        return dict(state="blocked", error="empty_history")
    return dict(state="ready")


def target_days(now, state):
    """Close a missed day even when the first scheduled runner starts after 07 KST."""
    local = now.astimezone(KST)
    today = local.date()
    previous = today - timedelta(days=1)
    prior = state["days"].get(str(previous), {})
    days = []
    if (not prior.get("closed") and
            (local.hour < 7 or any(k <= str(previous) for k in state["days"]))):
        days.append(previous)
    days.append(today)
    return days


def validate_discovery(day, report, groups):
    if (report.get("state") != "complete" or report.get("completed") != 20
            or report.get("day") != str(day) or report.get("unique") != len(groups)
            or signature(groups) != report.get("union_keys")):
        raise SearchError("incomplete_batch")


def merge(entry, report, groups, day, now, verify, restricted, deadline):
    """Re-scan all cards. A verified body can only be enriched, never downgraded."""
    validate_discovery(day, report, groups)
    entry = deepcopy(entry or dict(rows=[], slots=[], closed=False))
    # Legacy cache rows can include a recoverable NAVER read error recorded
    # as publisher_restricted. Recheck the public copy, never lift a host block.
    legacy = "checks" not in entry.get("last", {})
    rows = entry["rows"]
    prior = [r["keys"] for r in rows]
    current = report["union_keys"]
    mapping = matched_indices(prior, current)
    close = day < now.astimezone(KST).date()
    selected, retry, enrich = [], [], set()
    checks = {}
    for j, keys in enumerate(current):
        if j not in mapping:
            mapping[j] = len(rows)
            rows.append(dict(keys=keys, status="deferred", attempts=0, latest=False,
                             day_keys=[], byline=False))
        row = rows[mapping[j]]
        has_copy = any(k.startswith("n:") for k in keys)
        new_copy = has_copy and not any(k.startswith("n:") for k in row["keys"])
        row["keys"] = sorted(set(row["keys"]) | set(keys))
        if not close:
            row["day_keys"] = row["keys"].copy()
        row["latest"] |= any(h.order == "latest" for h in groups[j])
        if row["status"] == "verified":
            if not row["byline"] and row["attempts"] < 2 and (
                    close or new_copy or "body_path" not in row):
                retry.append(j)
                enrich.add(j)
            continue
        retry_legacy = legacy and (row["status"] in ("outside_day", "unverified_time") or
                                   (row["status"] == "publisher_restricted" and has_copy))
        if not row["attempts"]:
            selected.append(j)
        elif row["attempts"] < 2 and (new_copy or retry_legacy or
                (close and row["status"] not in ("publisher_restricted", "outside_day", "midnight_boundary"))):
            retry.append(j)
    selected.extend(retry)
    if selected:
        result = verify(report, groups, day, selected=selected, restricted=restricted, deadline=deadline)
        pending = result["pending_reasons"]
        rejected = set(result["rejected_indices"])
        missing = set(result["missing_reporter_indices"])
        confirmed = set(selected) - set(pending) - rejected
        paths = result.get("body_paths", {})
        checks = {k: result[k] for k in ("publisher_checks", "naver_checks", "fallback_reasons",
                                          "clock_sources", "reporter_sources", "time_notes",
                                          "transport_retries", "recovered_after_retry") if k in result}
        if (not set(pending).issubset(selected) or not rejected.issubset(selected)
                or set(pending) & rejected or not missing.issubset(confirmed)
                or len(confirmed) != result["accepted"]
                or len(selected) != result["processed"] + len(pending)
                or not set(pending.values()) <= REASONS - {"verified", "rejected"}
                or ("body_paths" in result and set(paths) != confirmed)
                or not set(paths.values()) <= BODY_PATHS):
            raise SearchError("inconsistent_verification")
        for j in selected:
            row = rows[mapping[j]]
            status = pending.get(j, "rejected" if j in rejected else "verified")
            if status != "deferred":
                if j in enrich:
                    row["attempts"] += 1
                    if j in confirmed and j not in missing:
                        row["byline"] = True
                    continue
                row.update(status=status, attempts=row["attempts"] + 1,
                           byline=j in confirmed and j not in missing)
                if j in confirmed:
                    row["body_path"] = paths.get(j, "prior_unknown")
    slot = now.astimezone(KST).strftime("%Y-%m-%dT%H:%M")
    entry["slots"] = sorted(set(entry["slots"] + [slot]))
    # 'closed' means that a closing scan completed, not that all articles passed.
    entry["closed"] = close and not any(r["status"] == "deferred" for r in rows)
    entry["last"] = dict(visible=len(groups), new=len(rows)-len(prior),
                         matched=len(groups)-len(rows)+len(prior), selected=len(selected),
                         retry=len(retry), byline_rechecks=len(enrich), checks=checks,
                         search_seconds=report["wall_seconds"])
    return entry


def summary(day, entry):
    rows = entry["rows"]
    rejected = [i for i, r in enumerate(rows) if r["status"] == "rejected"]
    missing = [i for i, r in enumerate(rows) if r["status"] == "verified" and not r["byline"]]
    pending = {i: r["status"] for i, r in enumerate(rows)
               if r["status"] not in ("verified", "rejected")}
    accepted = len(rows) - len(pending) - len(rejected)
    body = dict(state="needs_review" if rejected or pending else "complete",
                processed=len(rows)-len(pending), accepted=accepted,
                rejected=len(rejected), rejected_indices=rejected,
                pending=dict(Counter(pending.values())), pending_indices=list(pending),
                pending_reasons=pending, reporters_found=accepted-len(missing),
                body_sources=dict(Counter(r.get("body_path", "prior_unknown")
                                          for r in rows if r["status"] == "verified")),
                missing_reporter_indices=missing)
    meta = dict(day=str(day), state="complete", completed=20, failed=0, skipped=0,
                unique=len(rows), latest=sum(r["latest"] for r in rows),
                intraday=sum(bool(r["day_keys"]) for r in rows),
                slots=entry["slots"], closed=entry["closed"], **entry["last"])
    return meta, body


def emit(label, obj):
    print(label, json.dumps(obj, ensure_ascii=False, separators=(",", ":")), flush=True)


def emit_day(day, entry):
    meta, body = summary(day, entry)
    emit("TICK", str(day))
    for label in ("latest", "union", "intraday"):
        keys = [r["keys"] for r in entry["rows"] if label == "union" or r["latest"]]
        if label == "intraday":
            keys = [r["day_keys"] for r in entry["rows"] if r["day_keys"]]
        for i in range(0, len(keys), 20):
            emit("KEYS " + label, keys[i:i+20])
    emit("SUMMARY", meta)
    emit("SHADOW", body)
    emit("END_TICK", str(day))


def search(day):
    from functools import partial
    from playwright.sync_api import sync_playwright
    from collector.main import TARGET_SEARCH_QUERIES
    from .browser import fetch_page
    started = time.monotonic()
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        context = browser.new_context(locale="ko-KR", timezone_id="Asia/Seoul")
        report, groups = run_day(partial(fetch_page, context), day, TARGET_SEARCH_QUERIES)
        context.close()
    report["wall_seconds"] = round(time.monotonic() - started, 2)
    for row in report["runs"]:
        emit("QUERY", dict(day=str(day), **row))
    return report, groups


def run(now, fetch, verify, path=STATE, *, trial=False):
    state = read_state(path)
    if state["halted"]:
        emit("INCOMPLETE", {"error": "previous_access_restriction"})
        return 1
    restricted = set(state["restricted"])
    days = target_days(now, state)
    if trial:
        # On Jan 25 the only eligible publication day is Jan 24.
        days = [d for d in days if date(2026,12,27) <= d <= date(2027,1,24)]
    deadline = time.monotonic() + 640
    exit_code = 0
    for day in days:
        started = time.monotonic()
        phase = "search"
        try:
            if started >= deadline:
                raise SearchError("tick_budget_exhausted")
            report, groups = fetch(day)
            if report.get("state") != "complete":
                reasons = [q["error"] for q in report.get("runs", []) if q.get("error")]
                for row in report.get("runs", []):
                    if row.get("error") == "access_restricted":
                        raise AccessRestricted(row.get("stage", "search"), row.get("signal", "unknown"))
                raise SearchError(report.get("error") or next(iter(reasons), "incomplete_search"))
            validate_discovery(day, report, groups)
            phase = "verification"
            # Independent search evidence survives a blocked or timed-out article read.
            # These lines cannot be mistaken for a completed TICK by compare.audit.
            emit("DISCOVERY", dict(day=str(day), completed=report["completed"], unique=len(groups),
                                   latest=report["latest"], recovered_by_oldest=report["recovered_by_oldest"]))
            for i in range(0, len(groups), 20):
                emit("DISCOVERY_KEYS", dict(day=str(day), offset=i, keys=report["union_keys"][i:i+20]))
            entry = merge(state["days"].get(str(day)), report, groups, day, now,
                          verify, restricted, deadline)
            entry["last"]["wall_seconds"] = round(time.monotonic() - started, 2)
            state["days"][str(day)] = entry
            emit_day(day, entry)
        except (SearchError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, SearchError) else "ambiguous_identity"
            info = exc.info if isinstance(exc, AccessRestricted) else {"stage": phase}
            exit_code = 1
            if reason == "access_restricted":
                state["halted"] = True
                state["stop"] = dict(day=str(day), signal=info.get("signal", "unknown"), stage=info["stage"])
                # Commit the stop before emitting output, even on a broken log stream.
                state["restricted"] = sorted(restricted)
                save_state(path, state)
            emit("INCOMPLETE", dict(day=str(day), error=reason, **info))
        finally:
            state["restricted"] = sorted(restricted)
            cutoff = str(now.astimezone(KST).date() - timedelta(days=2))
            state["days"] = {k: v for k, v in state["days"].items() if k >= cutoff}
            save_state(path, state)
        if state["halted"]:
            break
    return exit_code


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--preflight", action="store_true")
    args = parser.parse_args()
    automated = os.getenv("GITHUB_ACTIONS") == "true"
    if args.preflight or automated:
        result = preflight(STATE, hold=automated and os.getenv("PILOT_MODE") != "live")
        emit("PREFLIGHT", result)
        if args.preflight:
            if automated and os.getenv("GITHUB_OUTPUT"):
                with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
                    print("state=" + result["state"], file=f)
                    print("reason=" + result.get("error", "ready"), file=f)
            return 0
        if result["state"] != "ready":
            return 1
    now = datetime.now(KST)
    if automated and not (datetime(2026,12,27,tzinfo=KST) <= now < datetime(2027,1,25,7,tzinfo=KST)):
        emit("SKIP", dict(reason="trial_closed"))
        return 0
    from qa.naver_web_shadow import verify
    return run(now, search, verify, trial=automated)


if __name__ == "__main__":
    raise SystemExit(main())
