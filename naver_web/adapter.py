"""Translate complete web discoveries to the collector's existing input schema."""
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
import re

from .core import (KST, SearchError, fingerprints, matched_indices, naver_id,
                   original_key, signature)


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


HEADER_RULES = {
    # Only a labelled clock inside the article header. Distribution, not print issue date.
    "kyeonggi.com": (".article_tit_wrap .article_date", "승인"),
    "dizzotv.com": (".headline .input_date span", "등록"),
    "viva100.com": (".news_tit_wrap .news_date", "배포일"),
    "dailymedi.com": ("#viewHead .view_head .info > span:first-of-type", ""),
    "yonhapnewstv.co.kr": ("#articleHeader .reporter-info span", "입력"),
    "newdaily.co.kr": (".article-etc .article-date span", "입력"),
    "mdilbo.com": (".article_head .info_view .txt_info", "입력"),
    "worklaw.co.kr": ("ul.view_wrap > li > p", "등록"),
    "nongmin.com": (".view_cont .view_data .inr", "입력"),
    "newstomato.com": (".rn_sti_case .rn_sdate", ""),
    "kwangju.co.kr": (".Tline .read_time", ""),
    "medigatenews.com": (".bbs_view_wrap .newsinfo p.update > span.date", "기사입력시간"),
}


def header_clock(text, label):
    """Read one local header clock, including Korean AM/PM and padded separators."""
    # MEDI:GATE uses a two-digit year on the original entry and adjacent edit.
    # Expand only the labelled input clock, never a generic short date.
    if label == "기사입력시간":
        text = re.sub(r"^(기사입력시간\s+)(?=\d{2}\.\d{2}\.\d{2}\s)", r"\g<1>20", text)
    prefix = (r"(?:기사\s*|최초\s*)?" + re.escape(label) + r"(?:일시|일|시간)?\s*[:：]?\s*"
              if label else "")
    match = re.match(
        prefix + r"(\d{4})\s*[./년-]\s*(\d{1,2})\s*[./월-]\s*(\d{1,2})[.일]?"
        r"(?:\s*\([월화수목금토일]\)\s*|\s+)(?:(오전|오후)\s*)?(\d{1,2}):(\d\d)(:\d\d)?"
        r"(?=\s|$|[/|,·]|수정|발행일)", text)
    if not match:
        return None
    year, month, day, period, hours, minutes, seconds = match.groups()
    hour = int(hours)
    if period:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if period == "오후" else 0)
    value = f"{year}-{month:0>2}-{day:0>2} {hour:02d}:{minutes}{seconds or ''}"
    return value if timestamp(value) else None


def labeled_time(soup, url):
    """Use the article's displayed clock, excluding edits, comments and related news."""
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    if host in HEADER_RULES:
        selector, label = HEADER_RULES[host]
        clocks = {header_clock(tag.get_text(" ", strip=True), label) for tag in soup.select(selector)}
        clocks.discard(None)
        return clocks.pop() if len(clocks) == 1 else None
    elif host == "kukinews.com":
        selector = ".view-header .publishDate span, .view-header .publishDate"
        pattern = r"승인\s*[:：]?\s*(\d{4}-\d\d-\d\d)\s+(\d\d:\d\d(?::\d\d)?)(?=\s|$)"
    elif host in {"chosun.com", "biz.chosun.com"}:
        selector = ".article-dateline .inputDate"
        pattern = r"(?:입력\s*)?(\d{4}\.\d\d\.\d\d)\.?\s+(\d\d:\d\d(?::\d\d)?)(?=\s|$)"
    else:
        # Metadata-poor domestic CMS pages. Only use an explicitly labelled
        # publication clock inside a news header, never the first date on the page.
        selector = (".article-head .info-text, .article-head .information li, "
                    ".article-view-header .info-text, .view-header .info-text, "
                    ".article-head .info-group li, .article-header .info-group li, "
                    "#article-view .article-info li, #article-view .info-text, "
                    "article header time[itemprop=datePublished]")
        pattern = (r"(?:기사\s*|최초\s*)?(?:입력|승인|등록)(?:일시|일)?\s*[:：]?\s*"
                   r"(\d{4}[.-]\d\d[.-]\d\d)\.?\s+(\d\d:\d\d(?::\d\d)?)(?=\s|$)")
    clocks = set()
    for tag in soup.select(selector):
        match = re.match(pattern, tag.get_text(" ", strip=True))
        if match:
            day, clock = match.groups()
            value = day.replace(".", "-") + " " + clock
            if timestamp(value):
                clocks.add(value)
    return clocks.pop() if len(clocks) == 1 else None


def header_reporters(soup, url):
    """Preserve joint bylines. Do not infer a name from the article or a generic footer."""
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    if naver_id(url):
        selector = ".media_end_head_info_journalist .media_end_head_journalist_name"
    elif host == "newdaily.co.kr":
        selector = ".article-etc .article-reporter li"
    elif host == "kyeonggi.com":
        selector = "#article_wrap .report_box .profile_tit > div"
    elif host == "greened.kr":
        selector = "#article-view-content-div > p.auto-martop-20"
    elif host == "mdilbo.com":
        selector = ".article_head .info_view"
    elif host == "worklaw.co.kr":
        selector = ".view_info_wrap .view_in_name"
    elif host == "nongmin.com":
        selector = ".news_hawk .teb_btn #writeName"
    elif host == "dailymedi.com":
        selector = "#reporterBox .report"
    elif host == "babytimes.co.kr":
        selector = "header.article-view-header .article-head-info .info-text > ul.no-bullet > li"
    else:
        return ""
    names = []
    for node in soup.select(selector):
        raw = " ".join(node.stripped_strings)
        if host == "newdaily.co.kr":
            raw = re.sub(r"^(?:특별)?취재팀\s*=\s*", "", raw)
            raw = re.sub(r"\s*\([가-힣]{1,10}부\)\s*", " ", raw)
        match = re.fullmatch(r"([가-힣]{2,4})\s*기자(?:\s+[\w.+-]+@[\w.-]+)?", raw.strip())
        if host == "dailymedi.com" and not match:
            match = re.fullmatch(r"([가-힣]{2,4})\s*기자\s*\(\s*[\w.+-]+@dailymedi\.com\s*\)"
                                 r"(?:\s*기자의\s*다른\s*기사\s*보기)?", raw.strip(), re.I)
        if (match and not match[1].endswith("팀")
                and match[1] not in ("취재", "사진", "기자", "공동", "관리자", "편집부", "편집국", "광고", "제보", "문의")):
            names.append(match[1])
    return ", ".join(dict.fromkeys(names))


def links(group):
    # Keep all observations in the group, including the actual raw tracking URLs.
    original = next((h.original_url for h in group if not naver_id(h.original_url)),
                    group[0].original_url)
    naver = next((h.naver_url for h in group if h.naver_url), "")
    if not naver:
        naver = next((h.original_url for h in group if naver_id(h.original_url)), "")
    return original, naver


def reuse_approved(report, day, approved):
    """Match previously accepted rows before changing any ID, URL, time or byline.

    Caller supplies the complete same-day accepted snapshot including document IDs.
    This read-only plan cannot modify accepted records, even if a publisher edits a story.
    """
    if (report.get("state") != "complete" or report.get("day") != str(day)
            or report.get("completed") != 20 or len(report.get("union_keys", [])) != report.get("unique")):
        raise SearchError("incomplete_batch")
    keys, ids = [], []
    for row in approved:
        dt = timestamp(row.get("api_pubdate"))
        if row.get("status") != "accepted" or not dt or dt.date() != day or not row.get("id"):
            raise SearchError("bad_approved_snapshot")
        ids.append(row["id"])
        keys.append(fingerprints(row.get("original_url"), row.get("naver_url")))
    if len(set(ids)) != len(ids):
        raise SearchError("duplicate_document_id")
    matches = matched_indices(keys, report["union_keys"])
    return {i: ids[j] for i, j in matches.items()}


def prepare(report, groups, day, resolve_times, *, approved=(), selected=None):
    """resolve_times(original, naver) provides *publication* timestamps, never update times.

    No read or write is performed for an incomplete batch. Review exceptions separately
    before handing the compatible candidates to a future live writer.
    """
    if (report.get("state") != "complete" or report.get("day") != str(day)
            or report.get("completed") != 20 or len(groups) != report.get("unique")
            or report.get("union_keys") != signature(groups)):
        raise SearchError("incomplete_batch")
    existing = reuse_approved(report, day, approved)
    candidates, pending = [], []
    indices = list(range(len(groups))) if selected is None else list(selected)
    if (any(type(i) is not int or not 0 <= i < len(groups) for i in indices)
            or len(indices) != len(set(indices))):
        raise SearchError("invalid_selection")
    for index in indices:
        group = groups[index]
        if index in existing:
            continue  # Never create a second document or overwrite a prior approval.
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
