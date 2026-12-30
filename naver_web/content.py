"""Pilot content selection. Same quality gate as archive/main.py:body_quality."""
import re
from urllib.parse import urlsplit

from collector import main as collector
from .adapter import timestamp
from .core import naver_id


def news1_dateline(body, url):
    """Only accept a signed News1 dateline at the beginning of the article."""
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    if host != "news1.kr":
        return ""
    # The portal can prepend image captions. Never search the rest of the body.
    lead = re.sub(r"[\u200b\u2060\ufeff]", "", body or "")
    matches = re.findall(
        r"^\s*\([^()\n]{1,24}\s*=\s*뉴스1\s*\)\s*"
        r"([가-힣]{2,4}(?:[ ,·ㆍ]+[가-힣]{2,4}){0,4}?)\s+기자\s*=",
        "\n".join(lead[:600].splitlines()[:3]), flags=re.MULTILINE,
    )
    if len(matches) != 1:
        return ""
    names = re.split(r"[ ,·ㆍ]+", matches[0])
    if any(name in ("취재", "사진", "공동", "뉴스", "현장") or name.endswith("팀") for name in names):
        return ""
    return collector.normalize_reporter_text(", ".join(names), "뉴스1", host)


def body_problem(parsed, *, require_phrase=True):
    """Retain the archive checks without importing its DB, credentials or writer."""
    body = (parsed.get("body") or "").strip()
    if len(body) < 140:
        return "BODY_TOO_SHORT"
    if require_phrase and not collector.contains_target_phrase(body):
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
    error = parsed.get("error")
    if error == "PHRASE_NOT_FOUND" and problem == "BODY_TOO_SHORT":
        error = problem
    return dict(parsed, ok=False, body="", paragraphs=[], phrase_count=0, phrase_counts={},
                phrase_contexts=[], secondary={}, error=error or problem or "PARSE_ERROR")


def confirmed_absence(diagnostics):
    """An unreadable source cannot establish that the phrase is absent."""
    missing = {"PHRASE_NOT_FOUND", "TARGET_PHRASE_NOT_CONFIRMED"}
    outcomes = {row[0] for row in diagnostics} - {"NO_LINK", "NOT_NEEDED"}
    return bool(outcomes) and outcomes <= missing


def status(parsed):
    """Only bounded reason codes may be logged. Transport errors can include URLs."""
    if not parsed:
        return "NO_LINK"
    err = parsed.get("error") or ""
    if not err and parsed.get("ok"):
        return "OK"
    if err.startswith("REQUEST_ERROR:"):
        kind = err.split(":", 1)[1]
        if kind in ("ConnectTimeout", "ReadTimeout", "Timeout"):
            return "TIMEOUT"
        if kind in ("ConnectionError", "ChunkedEncodingError"):
            return "CONNECTION_ERROR"
        if kind in ("SSLError", "TooManyRedirects"):
            return "TLS_ERROR" if kind == "SSLError" else "REDIRECT_ERROR"
        return "REQUEST_ERROR"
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
    # Use a verified signed lead before deciding whether the publisher needs a request.
    if copy and not copy.get("reporters"):
        copy["reporters"] = news1_dateline(copy.get("signed_lead", copy.get("body")), primary)
    need_body = not copy.get("ok")
    when = timestamp(sent)
    need_header = not copy.get("reporters") or not when or when.date() != day
    source = dict(ok=False, error="NO_LINK" if not primary else "NOT_NEEDED",
                  title="", publisher="", reporters="", body="", phrase_count=0)
    published = None
    if primary and (need_body or need_header):
        raw, published = parse(collector.parse_original, primary)
        source = usable(raw)
        if not source.get("reporters") and not copy.get("reporters"):
            source["reporters"] = news1_dateline(source.get("body"), primary)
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
