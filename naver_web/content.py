"""Pilot content selection. Same quality gate as archive/main.py:body_quality."""
from urllib.parse import urlsplit

from collector import main as collector
from .adapter import timestamp
from .core import naver_id


def body_problem(parsed):
    """Retain the archive checks without importing its DB, credentials or writer."""
    body = (parsed.get("body") or "").strip()
    if len(body) < 140:
        return "BODY_TOO_SHORT"
    if not collector.contains_target_phrase(body):
        return "TARGET_PHRASE_NOT_CONFIRMED"
    if collector.suspicious_body(body):
        return "SCRIPT_OR_STRUCTURED_DATA"
    if "\n" not in body and len(body) > 40000:
        return "LONG_UNSTRUCTURED_TEXT"
    if body.count("{") > 40 and body.count('":') > 20:
        return "SERIALIZED_METADATA"
    if len(body) > 47500 * 3:
        return "SHEETS_LENGTH_LIMIT"
    return ""


def usable(parsed):
    """The legacy collector tests phrase_count. Never pass a teaser as a valid body."""
    problem = body_problem(parsed)
    if not problem and parsed.get("ok") and parsed.get("phrase_count", 0) > 0:
        return parsed
    return dict(parsed, ok=False, body="", paragraphs=[], phrase_count=0, phrase_counts={},
                phrase_contexts=[], secondary={}, error=parsed.get("error") or problem or "PARSE_ERROR")


def status(parsed):
    """Only bounded reason codes may be logged. Transport errors can include URLs."""
    if not parsed:
        return "NO_LINK"
    err = parsed.get("error") or ""
    if not err and parsed.get("ok"):
        return "OK"
    if err.startswith("REQUEST_ERROR:"):
        return "TIMEOUT" if "Timeout" in err else "REQUEST_ERROR"
    if err.startswith("HTTP_") and err[5:].isdecimal() and len(err) == 8:
        return err
    if err in {"PUBLISHER_RESTRICTED", "BODY_NOT_FOUND", "PHRASE_NOT_FOUND", "BODY_TOO_SHORT", "ARTICLE_MISMATCH",
               "TARGET_PHRASE_NOT_CONFIRMED", "SCRIPT_OR_STRUCTURED_DATA", "LONG_UNSTRUCTURED_TEXT",
               "SERIALIZED_METADATA", "NOT_NEEDED", "NO_LINK", "SHEETS_LENGTH_LIMIT"}:
        return err
    return "PARSE_ERROR"


def publisher_link(url, copy):
    if url and not naver_id(url):
        return url
    link = copy.get("linked_original", "")
    if not link:
        return ""
    try:
        parts = urlsplit(link)
        host = (parts.hostname or "").lower()
        if (not host or parts.scheme not in ("http", "https") or parts.username or parts.password
                or parts.port not in (None, 80, 443) or host == "naver.com" or host.endswith(".naver.com")):
            return ""
    except ValueError:
        return ""
    return link


def resolve_sources(url, nav, publisher, day, parse):
    """Prefer a complete NAVER article. Read the publisher only for a real gap."""
    copy, sent = ({}, None)
    if nav:
        raw, sent = parse(collector.parse_naver, nav, True)
        copy = usable(raw)
    primary = publisher_link(url, copy)
    need_body = not copy.get("ok")
    when = timestamp(sent)
    need_header = not copy.get("reporters") or not when or when.date() != day
    source = dict(ok=False, error="NO_LINK" if not primary else "NOT_NEEDED",
                  title="", publisher="", reporters="", body="", phrase_count=0)
    published = None
    if primary and (need_body or need_header):
        raw, published = parse(collector.parse_original, primary)
        source = usable(raw)
    if not source.get("publisher"):
        host = urlsplit(primary).hostname if primary else ""
        source["publisher"] = collector.normalize_publisher(publisher, host)
    if not need_body and source.get("ok"):
        # Author or time supplementation must not change the analytic body.
        source.update(body="", phrase_count=0, phrase_counts={}, phrase_contexts=[], secondary={})
    return source, published, copy, sent


def selection(source, copy):
    if copy.get("ok"):
        return "naver"
    if source.get("ok"):
        return "publisher_fallback" if copy else "publisher_only"
    return "unresolved"
