"""Translate complete web discoveries to the collector's existing input schema."""
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
import re

from .core import KST, SearchError, naver_id, original_key, signature


def timestamp(value):
    """Require real clock metadata. A relative age or a date alone is insufficient."""
    raw = str(value or "").strip()
    if not re.search(r"\d{1,2}:\d{2}", raw):
        return None
    try:
        result = datetime.fromisoformat(raw)
    except ValueError:
        try:
            result = parsedate_to_datetime(raw)
        except (ValueError, TypeError, OverflowError):
            return None
    return (result if result.tzinfo else result.replace(tzinfo=KST)).astimezone(KST)


def labeled_time(soup, url):
    """Use the article's displayed clock, excluding edits, comments and related news."""
    host = urlsplit(url).hostname
    if host in {"www.kukinews.com", "kukinews.com"}:
        selector = ".view-header .publishDate span"
        pattern = r"승인\s*(\d{4}-\d\d-\d\d)\s+(\d\d:\d\d(?::\d\d)?)"
    elif host in {"www.chosun.com", "chosun.com"}:
        selector = ".article-dateline .inputDate"
        pattern = r"(?:입력\s*)?(\d{4}\.\d\d\.\d\d)\.?\s+(\d\d:\d\d)"
    else:
        return None
    for tag in soup.select(selector):
        match = re.fullmatch(pattern, tag.get_text(" ", strip=True))
        if match:
            day, clock = match.groups()
            value = day.replace(".", "-") + " " + clock
            if timestamp(value):
                return value
    return None


def links(group):
    # Keep all observations in the group, including the actual raw tracking URLs.
    original = next((h.original_url for h in group if not naver_id(h.original_url)),
                    group[0].original_url)
    naver = next((h.naver_url for h in group if h.naver_url), "")
    if not naver:
        naver = next((h.original_url for h in group if naver_id(h.original_url)), "")
    return original, naver


def prepare(report, groups, day, resolve_times):
    """resolve_times(original, naver) provides *publication* timestamps, never update times.

    No read or write is performed for an incomplete batch. Review exceptions separately
    before handing the compatible candidates to a future live writer.
    """
    if (report.get("state") != "complete" or report.get("day") != str(day)
            or report.get("completed") != 20 or len(groups) != report.get("unique")
            or report.get("union_keys") != signature(groups)):
        raise SearchError("incomplete_batch")
    candidates, pending = [], []
    for index, group in enumerate(groups):
        original, naver = links(group)
        published, syndicated = map(timestamp, resolve_times(original, naver))
        instant = syndicated or published
        if instant is None:
            pending.append((index, "unverified_time"))
            continue
        if published and syndicated and published.date() != syndicated.date():
            pending.append((index, "date_conflict"))
            continue
        if instant.date() != day:
            pending.append((index, "outside_day"))
            continue
        candidates.append({
            "api_title": group[0].title,
            "api_description": "",
            "api_pubdate": instant.isoformat(),
            "original_url": original_key(original),
            "naver_url": naver,
            "discovery_source": "NAVER_WEB",
            "search_publisher": group[0].publisher,
            "time_source": "naver" if syndicated else "original",
            "observation_index": index,
        })
    return sorted(candidates, key=lambda x: x["api_pubdate"], reverse=True), pending
