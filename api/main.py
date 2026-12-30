#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import ast
import base64
import binascii
import hmac
import json
import os
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from google.cloud import firestore
from feedback_store import clean_feedback, new_timestamp, save_feedback_to_sheet
from phrase_position import summarize_core_phrase_positions
from article_identity import unique_articles

from bigkinds_content import (SOURCE as BIGKINDS_SOURCE, default_about_layout,
                              validate_about_layout, validate_history)

from share_thumbnail import (
    DEFAULT_OG_TITLE, DEFAULT_OG_DESCRIPTION, InvalidThumbnail, MAX_UPLOAD_BYTES,
    image_url, image_version, process_thumbnail, render_preview_html,
    validate_preview_copy,
)

PROJECT_ID = os.getenv("GCP_PROJECT_ID", "").strip() or None
KST = ZoneInfo("Asia/Seoul")
PHRASE = "취재를 종합하면"
ADDITIONAL_PHRASE = "본지 취재 결과"

TARGET_PHRASE_VERSION = "evidence-v2-20261028"
TARGET_PHRASE_RULES = (
    (PHRASE, r"취재를 종합하면"),
    (ADDITIONAL_PHRASE, r"본지\s*취재\s*결과"),
    ("취재에 따르면", r"취재에\s*따르면"),
    ("취재한 결과", r"취재(?:를\s*)?한\s*결과"),
    ("본보 취재 결과", r"본보\s*취재\s*결과"),
    ("본지 확인 결과", r"본지\s*확인\s*결과"),
)
TARGET_PHRASE_COMPILED = tuple(
    (label, re.compile(pattern)) for label, pattern in TARGET_PHRASE_RULES
)
LEGACY_TARGET_PHRASES = (PHRASE, ADDITIONAL_PHRASE)

def target_counts_for_article(article):
    """Use the analyzed body, not search-result snippets. Older accepted
    articles are counted when their private body is already available; no
    historical back-search is implied by the result."""
    body = article.get("body_text_private")
    if isinstance(body, str) and body:
        return {label: len(pattern.findall(body))
                for label, pattern in TARGET_PHRASE_COMPILED}
    saved = article.get("phrase_counts") or {}
    return {label: max(0, int(saved.get(label) or 0))
            for label, _ in TARGET_PHRASE_COMPILED}

ADMIN_EDITOR_PASSWORD = os.getenv("ADMIN_EDITOR_PASSWORD", "")
# Canonical paper Table 3 lexical labels; guard against stale legacy tags.
PAPER_SUBJECTLESS_LABELS = {
    "알려졌다", "전해졌다", "했다고 한다",
    "지적이 나온다", "해석이 나온다", "분석이 나온다",
    "우려가 제기된다", "풀이된다", "해석된다", "보인다",
    "거론된다", "셈이다", "대목이다", "관측이다",
    "법조계에 따르면", "파악됐다", "확인됐다",
}

SUBJECTLESS_CANDIDATE_VERSION = "subjectless-candidate-v1-20261028"
SUBJECTLESS_CANDIDATE_RULES = (
    ("출처소거형", "자생발생형", "우려가 나온다",
     r"(?<![가-힣])우려(?:가|도)\s+나(?:온다|왔다|오고|오면서|오는|왔으며|왔지만|올)"),
    ("출처소거형", "자생발생형", "목소리가 나온다",
     r"(?<![가-힣])목소리(?:가|도)\s+나(?:온다|왔다|오고|오면서|오는|왔으며|왔지만|올)"),
    ("출처소거형", "자생발생형", "의견이 나온다",
     r"(?<![가-힣])의견(?:이|도)\s+나(?:온다|왔다|오고|오면서|오는|왔으며|왔지만|올)"),
    ("출처소거형", "자생발생형", "평가가 나온다",
     r"(?<![가-힣])평가(?:가|도)\s+나(?:온다|왔다|오고|오면서|오는|왔으며|왔지만|올)"),
    ("출처소거형", "자생발생형", "전망이 나온다",
     r"(?<![가-힣])전망(?:이|도)\s+나(?:온다|왔다|오고|오면서|오는|왔으며|왔지만|올)"),
    ("출처소거형", "피동형", "지적된다",
     r"(?<![가-힣])지적(?:된다|됐다|되었다|되고|되면서|되는|됐으며|됐지만|될)"),
)
SUBJECTLESS_CANDIDATE_COMPILED = tuple(
    (label, re.compile(pattern)) for _, _, label, pattern in SUBJECTLESS_CANDIDATE_RULES
)
SUBJECTLESS_CANDIDATE_LABELS = {rule[2] for rule in SUBJECTLESS_CANDIDATE_RULES}


def public_subjectless_candidate_counts(article):
    """Lexical candidates, not an attribution judgment; keep legacy data intact.

    Use versioned stored matches where present. For earlier article dates not
    yet processed by the incremental collector backfill, use the already-stored
    body in memory (no extra fetching/writes), following its paragraph rules.
    '업계에서는' is not assumed to identify a specific accountable source.
    """
    if article.get("subjectless_candidate_version") == SUBJECTLESS_CANDIDATE_VERSION:
        saved = article.get("subjectless_candidate_counts")
        if isinstance(saved, dict):
            return {label: max(0, int(saved.get(label) or 0))
                    for label in SUBJECTLESS_CANDIDATE_LABELS}
    body = article.get("body_text_private") or article.get("archive_body_text") or ""
    if not isinstance(body, str):
        return {}
    counts = Counter()
    for paragraph in (line.strip() for line in body.splitlines()):
        if not paragraph:
            continue
        for label, pattern in SUBJECTLESS_CANDIDATE_COMPILED:
            count = len(pattern.findall(paragraph))
            if count:
                counts[label] += count
    return dict(counts)

db = firestore.Client(project=PROJECT_ID)

DEFAULT_SITE_CONFIG = {
    "hero_description": "한국 언론의 기사에서 “취재를 종합하면”이 어떻게 쓰이는지 기록합니다.",
    "card_today_label": "오늘의 '취재 종합'",
    "card_publisher_label": "오늘의 최다 '취재 종합' 언론사",
    "card_reporter_label": "오늘 가장 많이 '취재 종합'한 기자",
    "card_exclusive_label": "[단독] 동반 비율",
    "section_publisher_title": "최근 7일 가장 많이 '취재 종합'한 언론사",
    "section_reporter_title": "최근 7일 가장 많이 '취재 종합'한 기자",
    "section_category_title": "원문 기사 분류",
    "section_secondary_title": "함께 쓰인 무주체형 표현",
    "topic_primary_caption": "1차 분류",
    "topic_secondary_caption": "2차 분류별 비중",
    "section_history_title": "최근 14일",
    "section_articles_title": "오늘의 '취재 종합' 문장들",
    "group_usage_title": "누가 사용하는가",
    "group_analysis_title": "어디에서 어떻게 쓰이는가",
    "ranking_view_all_text": "자세히 보기",
    "ranking_collapse_text": "접기",
    "paragraph_toggle_text": "문단 보기",
    "original_link_text": "원문 보기",
    "naver_link_text": "네이버 뉴스에서 보기",
    "articles_more_text": "더 보기",
    "about_body": "",
}

app = FastAPI(
    title="취재를 종합하면 API",
    version="0.2.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["*"],
)

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Fixed on-screen wording is a separate, editable content layer. It never edits
# published articles, category assignments or calculated statistics.
with open(os.path.join(STATIC_DIR, "ui-copy-fields.json"), encoding="utf-8") as _f:
    UI_COPY_FIELDS = json.load(_f)
DEFAULT_UI_COPY = {item["key"]: item["default"] for item in UI_COPY_FIELDS}
LEGACY_UI_COPY_KEYS = set(DEFAULT_SITE_CONFIG) & set(DEFAULT_UI_COPY)



def serialize_value(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, dict):
        return {k: serialize_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [serialize_value(v) for v in value]
    return value


def doc_to_dict(doc):
    data = doc.to_dict() or {}
    data["id"] = doc.id
    return serialize_value(data)


def domain_of(url):
    return (urlparse(url or "").hostname or "").lower().removeprefix("www.")


def recent_article_docs(limit=1200):
    return list(
        db.collection("articles")
        .order_by("api_pubdate", direction=firestore.Query.DESCENDING)
        .limit(limit)
        .stream()
    )


def parse_kst(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)
        return dt.astimezone(KST)
    except Exception:
        return None


def clean_category(value):
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith("[") and text.endswith("]"):
        try:
            values = ast.literal_eval(text)
            if isinstance(values, list):
                return " · ".join(str(x).strip() for x in values if str(x).strip())
        except Exception:
            pass
    return text


PUBLISHER_DISPLAY_BY_DOMAIN = {
    "kgnews.co.kr": "경기신문",
    "tvdaily.co.kr": "티브이데일리",
    "kwangju.co.kr": "광주일보",
    "tvchosun.com": "TV조선",
    "ilyosisa.co.kr": "일요시사",
    "hankookilbo.com": "한국일보",
    "weeklytrade.co.kr": "한국무역신문",
    "geconomy.co.kr": "지이코노미",
    "wowtv.co.kr": "한국경제TV",
    "osen.co.kr": "OSEN",
    "m-economynews.com": "M이코노미뉴스",
    "ddanzi.com": "딴지일보",
    "yakup.com": "약업신문",
    "joseilbo.com": "조세일보",
    "dizzo.com": "디지틀조선일보",
    "theguru.co.kr": "더구루",
    "journalist.or.kr": "한국기자협회",
    "inews24.com": "아이뉴스24",
    "tfmedia.co.kr": "조세금융신문",
    "medigatenews.com": "메디게이트뉴스",
    "jibs.co.kr": "JIBS",
    "kado.net": "강원도민일보",
    "kr.people.com.cn": "인민망 한국어판",
    "cfnews.kr": "유교신문",
    "jumpball.co.kr": "점프볼",
    "news1.kr": "뉴스1",
}

def normalize_publisher(value):
    """Normalize display and ranking labels without changing archived source metadata."""
    name = re.sub(r"\s+", " ", str(value or "")).strip()
    if not name:
        return "미확인"
    if name.casefold() == "m.sports.naver.com/065":
        return "점프볼"
    domain=name.casefold().removeprefix("www.")
    for publisher_host, publisher_label in PUBLISHER_DISPLAY_BY_DOMAIN.items():
        if domain==publisher_host or domain.endswith("."+publisher_host):
            return publisher_label
    if name.casefold() in {"etoday", "e-today"}:
        return "이투데이"
    if re.match(r"^중부일보\s*[-–—]\s*.+$", name):
        return "중부일보"
    return name


def publisher_source_name(article):
    """Unmodified source label (apart from whitespace), separate from display alias."""
    value = article.get("publisher_original") or domain_of(article.get("original_url"))
    return re.sub(r"\s+", " ", str(value or "")).strip() or "미확인"


def get_publisher_aliases():
    """Display-only overrides. Do not mutate article metadata or classification data."""
    snap = db.collection("site_config").document("publisher_aliases").get()
    stored = (snap.to_dict() or {}).get("aliases") if snap.exists else None
    if not isinstance(stored, dict):
        return {}
    return {
        key: value for key, value in stored.items()
        if isinstance(key, str) and isinstance(value, str) and key.strip() and value.strip()
    }


def publisher_display(article, aliases=None):
    raw = publisher_source_name(article)
    if raw.casefold() in ("m.sports.naver.com", "네이버 스포츠", "네이버스포츠", "미확인"):
        parsed = urlparse(article.get("original_url") or article.get("naver_url") or "")
        if parsed.hostname == "m.sports.naver.com" and re.fullmatch(r"/[a-z0-9_-]+/article/065/[0-9]+/?", parsed.path):
            return (aliases or {}).get(raw) or (aliases or {}).get("m.sports.naver.com/065") or "점프볼"
    if raw.casefold() == "m.sports.naver.com/065":
        return (aliases or {}).get(raw) or (aliases or {}).get("m.sports.naver.com") or "점프볼"
    default = normalize_publisher(raw)
    return (aliases or {}).get(raw) or default


def latest_successful_collection():
    runs = (
        db.collection("collector_runs")
        .order_by("started_at", direction=firestore.Query.DESCENDING)
        .limit(8)
        .stream()
    )
    for doc in runs:
        run = doc.to_dict() or {}
        if run.get("finished_at"):
            return {
                "finished_at": run["finished_at"],
                "target_date": run.get("target_date"),
                "new_accepted": int(run.get("new_accepted") or 0),
                "accepted": int(run.get("accepted") or 0),
                "candidates": int(run.get("candidates") or 0),
            }
    return None


def split_reporters(value, people_only=False, publisher=""):
    value = str(value or "").strip()
    if not value:
        return []
    if value.startswith("http://") or value.startswith("https://"):
        return []
    out = []
    for part in re.split(r"[,/·|]", value):
        part = re.sub(r"\s*(기자|특파원|논설위원|에디터|PD)$", "", part).strip()
        # Do not elevate a publisher/agency name into the journalist leaderboard.
        # Some Etoday CMS pages expose '이투데이' as generic author metadata.
        if part == publisher or part == "이투데이":
            continue
        if re.fullmatch(r"[가-힣]{2,4}", part):
            out.append(part)
        elif not people_only and re.fullmatch(r"[가-힣A-Za-z0-9]{2,10}팀", part):
            out.append(part)
    return list(dict.fromkeys(out))


def context_sentence(paragraph):
    paragraph = re.sub(r"\s+", " ", str(paragraph or "")).strip()
    if not paragraph:
        return ""
    sentences = re.split(r"(?<=[.!?。])\s+|(?<=다\.)\s+", paragraph)
    for sentence in sentences:
        if PHRASE in sentence:
            return sentence.strip()
    pos = paragraph.find(PHRASE)
    if pos < 0:
        return paragraph[:180]
    start = max(0, pos - 90)
    end = min(len(paragraph), pos + len(PHRASE) + 110)
    excerpt = paragraph[start:end]
    if start:
        excerpt = "…" + excerpt
    if end < len(paragraph):
        excerpt += "…"
    return excerpt


def archived_daily_counts(start_day, end_day):
    """Exact daily counts of unique accepted articles from the archive job.

    A fixed-size recent-article list is appropriate for article preview cards,
    not for 14-day trend metrics as the corpus keeps growing. Read just one
    small Firestore summary document per calendar day instead of downloading
    all article bodies on every public dashboard request. Missing documents
    can occur during initial deployment; the caller uses the old recent-list
    fallback only for those dates.
    """
    days = (end_day - start_day).days + 1
    refs = [
        db.collection("daily_article_counts").document(str(start_day + timedelta(days=i)))
        for i in range(days)
    ]
    counts = {}
    for snap in db.get_all(refs):
        if not snap.exists:
            continue
        data = snap.to_dict() or {}
        count = data.get("count")
        if data.get("version") != "unique-accepted-v1" or type(count) is not int or count < 0:
            continue
        counts[snap.id] = count
    return counts


def accepted_ranking_articles_for_day(day):
    """Fetch one full calendar date, with no global recent-article limit.

    All article api_pubdate values are stored as ISO 8601 date-prefixed KST
    strings. Query this field's lexical [dateT, next-dateT) range, then verify
    parsed dates and collapse historical canonical-URL duplicates.
    """
    start = str(day) + "T"
    stop = str(day + timedelta(days=1)) + "T"
    stream = (db.collection("articles")
              .where("api_pubdate", ">=", start)
              .where("api_pubdate", "<", stop).stream())
    accepted = []
    for doc in stream:
        article = doc.to_dict() or {}
        if article.get("status") != "accepted":
            continue
        article["id"] = doc.id
        dt = parse_kst(article.get("api_pubdate"))
        if dt and dt.date() == day:
            article["_dt"] = dt
            accepted.append(article)
    return unique_articles(accepted)


def complete_weekly_rankings(start_day, end_day, aliases, live_day=None):
    """Uncapped weekly publisher and reporter counters.

    The successful archive scans all accepted articles and stores a separate
    summary for each day, retaining raw publisher names and raw bylines. We
    apply current aliases and reporter validation here, not at write time.
    Today is read directly from the collection to include new arrivals since
    the last archive sync. Missing/malformed summaries use an exact date
    query; they never borrow incomplete recent-1,200-article previews.
    """
    days = [start_day + timedelta(days=i)
            for i in range((end_day - start_day).days + 1)]
    refs = [db.collection("daily_ranking_summaries").document(str(d))
            for d in days]
    summaries = {}
    for snap in db.get_all(refs):
        if not snap.exists:
            continue
        obj = snap.to_dict() or {}
        publishers = obj.get("publisher_counts")
        bylines = obj.get("byline_counts")
        total = obj.get("article_count")
        if (obj.get("version") != "raw-publisher-byline-v1" or
                type(total) is not int or total < 0 or
                not isinstance(publishers, list) or
                not isinstance(bylines, list)):
            continue
        def valid(row, fields):
            return (isinstance(row, dict) and
                    all(isinstance(row.get(k), str) and row[k].strip()
                        for k in fields) and
                    type(row.get("count")) is int and row["count"] > 0)
        if (any(not valid(x, ("publisher_original",)) for x in publishers) or
                any(not valid(x, ("publisher_original", "byline")) for x in bylines) or
                sum(x["count"] for x in publishers) != total):
            continue
        summaries[snap.id] = (publishers, bylines)

    publisher_counts = Counter()
    reporter_counts = Counter()
    for day in days:
        stored = summaries.get(str(day))
        if stored is None or day == live_day:
            # Precise per-day query, not capped to 1,200 recent articles.
            for article in accepted_ranking_articles_for_day(day):
                publisher = publisher_display(article, aliases)
                publisher_counts[publisher] += 1
                byline = article.get("reporters_resolved") or article.get("reporters_original")
                for reporter in split_reporters(byline, people_only=True,
                                                publisher=publisher):
                    reporter_counts[(reporter, publisher)] += 1
            continue
        publishers, bylines = stored
        for row in publishers:
            publisher = publisher_display(
                {"publisher_original": row["publisher_original"]}, aliases)
            publisher_counts[publisher] += row["count"]
        for row in bylines:
            publisher = publisher_display(
                {"publisher_original": row["publisher_original"]}, aliases)
            for reporter in split_reporters(
                    row["byline"], people_only=True, publisher=publisher):
                reporter_counts[(reporter, publisher)] += row["count"]
    return publisher_counts, reporter_counts


def accepted_articles(limit=1200):
    out = []
    for doc in recent_article_docs(limit):
        data = doc.to_dict() or {}
        if data.get("status") != "accepted":
            continue
        data["id"] = doc.id
        data["_dt"] = parse_kst(data.get("api_pubdate"))
        data["category_original"] = clean_category(data.get("category_original"))
        out.append(data)
    return unique_articles(out)


def get_site_config():
    config = dict(DEFAULT_SITE_CONFIG)
    snap = db.collection("site_config").document("public").get()
    if snap.exists:
        stored = snap.to_dict() or {}
        for key in DEFAULT_SITE_CONFIG:
            value = stored.get(key)
            if key == "about_body" and isinstance(value, str):
                config[key] = value
            elif isinstance(value, str) and value.strip():
                config[key] = value.strip()
    # Newer block layout overrides the legacy single introduction paragraph.
    stored_layout = (snap.to_dict() or {}).get("about_layout") if snap.exists else None
    try:
        config["about_layout"] = validate_about_layout(stored_layout)
    except ValueError:
        config["about_layout"] = default_about_layout(config["about_body"])
    legacy = {key: config[key] for key in LEGACY_UI_COPY_KEYS}
    # Honor the preexisting administrator overrides before the unified editor
    # has saved any new values. Empty strings are intentional hide requests.
    copy = {**DEFAULT_UI_COPY, **legacy}
    overrides = (snap.to_dict() or {}).get("ui_copy") if snap.exists else None
    if isinstance(overrides, dict):
        for key, value in overrides.items():
            if key in DEFAULT_UI_COPY and isinstance(value, str) and len(value) <= 800:
                copy[key] = value
    config["ui_copy"] = copy
    for key in LEGACY_UI_COPY_KEYS:
        config[key] = copy[key]
    # Preserve customized labels; migrate only the old built-in category title.
    if config.get("section_category_title") == "원문 기사 분류" and not (isinstance(overrides, dict) and "section_category_title" in overrides):
        config["section_category_title"] = "기사 주제별 사용량"
        config["ui_copy"]["section_category_title"] = "기사 주제별 사용량"
    # Migrate the previous built-in text even if it was saved by the editor.
    # Other administrator customizations remain untouched.
    if config.get("ranking_view_all_text") == "전체 보기":
        config["ranking_view_all_text"] = "자세히 보기"
    # Transition existing administrator-edited period labels without overriding
    # their chosen wording. Only the time-period prefix is changed.
    old_reporter = config.get("card_reporter_label", "")
    if old_reporter.startswith("이번 주"):
        label = "오늘" + old_reporter[len("이번 주"):]
        config["card_reporter_label"] = label
        config["ui_copy"]["card_reporter_label"] = label
    old_publisher = config.get("section_publisher_title", "")
    if old_publisher == "오늘의 최다 '취재 종합' 언론사":
        label = "최근 7일 가장 많이 '취재 종합'한 언론사"
    elif old_publisher.startswith("오늘 가장 많이"):
        label = "최근 7일" + old_publisher[len("오늘"):]
    else:
        label = None
    if label is not None:
        config["section_publisher_title"] = label
        config["ui_copy"]["section_publisher_title"] = label
    # Only update obsolete time-period prefixes, including old admin-edited
    # labels. Preserve all other wording and never rewrite Firestore originals.
    for key in ("section_publisher_title", "section_reporter_title"):
        previous = config.get(key, "")
        for old_prefix in ("이번 주", "지난 7일"):
            if previous.startswith(old_prefix):
                updated = "최근 7일" + previous[len(old_prefix):]
                config[key] = updated
                config["ui_copy"][key] = updated
                break
    return config


def require_admin(password):
    if not ADMIN_EDITOR_PASSWORD:
        raise HTTPException(status_code=503, detail="관리자 비밀번호가 아직 설정되지 않았습니다.")
    if not password or not hmac.compare_digest(password, ADMIN_EDITOR_PASSWORD):
        raise HTTPException(status_code=401, detail="관리자 비밀번호가 올바르지 않습니다.")


@app.get("/admin")
def admin_page():
    return FileResponse(os.path.join(STATIC_DIR, "admin.html"))


@app.get("/api/config")
def public_config():
    return get_site_config()


@app.put("/api/admin/config")
def update_site_config(payload: dict, x_admin_password: str | None = Header(default=None)):
    require_admin(x_admin_password)
    updates = {}
    for key in DEFAULT_SITE_CONFIG:
        value = payload.get(key)
        if key == "about_body" and isinstance(value, str):
            updates[key] = value[:30000]
        elif isinstance(value, str) and value.strip():
            updates[key] = value.strip()
    if not updates:
        raise HTTPException(status_code=400, detail="저장할 문구가 없습니다.")
    updates["updated_at"] = firestore.SERVER_TIMESTAMP
    db.collection("site_config").document("public").set(updates, merge=True)
    return {"ok": True, "config": get_site_config()}


@app.put("/api/admin/ui-copy")
def update_public_ui_copy(payload: dict, x_admin_password: str | None = Header(default=None)):
    require_admin(x_admin_password)
    incoming = payload.get("texts")
    if not isinstance(incoming, dict) or not incoming:
        raise HTTPException(status_code=400, detail="수정할 문구를 입력해주세요.")
    if len(incoming) > len(DEFAULT_UI_COPY):
        raise HTTPException(status_code=400, detail="저장할 문구 수가 올바르지 않습니다.")
    cleaned = {}
    for key, value in incoming.items():
        if key not in DEFAULT_UI_COPY or not isinstance(value, str) or len(value) > 800:
            raise HTTPException(status_code=400, detail="문구는 항목별 800자 이하로 입력해주세요.")
        cleaned[key] = value
    ref = db.collection("site_config").document("public")
    current = ref.get()
    stored = (current.to_dict() or {}).get("ui_copy") if current.exists else None
    existing = {key: val for key, val in (stored or {}).items()
                if key in DEFAULT_UI_COPY and isinstance(val, str)} if isinstance(stored, dict) else {}
    existing.update(cleaned)
    ref.set({"ui_copy": existing, "updated_at": firestore.SERVER_TIMESTAMP}, merge=True)
    return {"ok": True, "texts": get_site_config()["ui_copy"]}


@app.put("/api/admin/about-layout")
def admin_update_about_layout(payload: dict, x_admin_password: str | None = Header(default=None)):
    require_admin(x_admin_password)
    try:
        blocks = validate_about_layout(payload.get("blocks"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.collection("site_config").document("public").set({
        "about_layout": blocks, "updated_at": firestore.SERVER_TIMESTAMP,
    }, merge=True)
    return {"ok": True, "blocks": blocks}


@app.patch("/api/admin/about-block")
def admin_update_single_about_block(payload: dict, x_admin_password: str | None = Header(default=None)):
    require_admin(x_admin_password)
    index = payload.get("index")
    expected = payload.get("expected_text")
    value = payload.get("text")
    if (type(index) is not int or index < 0 or index > 21 or
            not isinstance(expected, str) or not isinstance(value, str) or len(value) > 30000):
        raise HTTPException(status_code=400, detail="소개글 저장 정보가 올바르지 않습니다.")

    ref = db.collection("site_config").document("public")

    @firestore.transactional
    def update_one(transaction):
        snap = ref.get(transaction=transaction)
        saved = snap.to_dict() or {} if snap.exists else {}
        try:
            blocks = validate_about_layout(saved.get("about_layout"))
        except ValueError:
            blocks = default_about_layout(saved.get("about_body", ""))
        if index >= len(blocks) or blocks[index].get("type") != "text":
            raise HTTPException(status_code=409, detail="소개글 배치가 변경됐습니다. 다시 불러와주세요.")
        if blocks[index]["text"] != expected:
            raise HTTPException(status_code=409, detail="해당 소개글이 다른 곳에서 수정됐습니다. 다시 불러와주세요.")
        blocks[index] = {"type": "text", "text": value}
        try:
            blocks = validate_about_layout(blocks)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        transaction.set(ref, {"about_layout": blocks, "updated_at": firestore.SERVER_TIMESTAMP}, merge=True)
        return blocks[index]

    result = update_one(db.transaction())
    return {"ok": True, "block": result}


@app.get("/api/bigkinds-history")
def public_bigkinds_history():
    snap = db.collection("site_config").document("bigkinds_history").get()
    if snap.exists:
        try:
            data = validate_history(snap.to_dict() or {})
            return JSONResponse(data, headers={"Cache-Control": "no-store, max-age=0"})
        except ValueError:
            # The original user-supplied dataset is a verified safe fallback.
            pass
    return JSONResponse(validate_history(BIGKINDS_SOURCE), headers={"Cache-Control": "no-store, max-age=0"})


@app.put("/api/admin/bigkinds-history")
def admin_update_bigkinds_history(payload: dict, x_admin_password: str | None = Header(default=None)):
    require_admin(x_admin_password)
    try:
        dataset = validate_history(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.collection("site_config").document("bigkinds_history").set({
        **dataset, "updated_at": firestore.SERVER_TIMESTAMP,
    })
    return {"ok": True, "data": dataset}


@app.post("/api/feedback")
def submit_visitor_feedback(payload: dict):
    # No user account or contact details are collected.
    # The unobtrusive honeypot absorbs basic form-filling bots.
    try:
        ident, message, honeypot = clean_feedback(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if honeypot:
        return {"ok": True}

    document = db.collection("visitor_feedback").document(ident)
    today = datetime.now(KST).strftime("%Y-%m-%d")
    quota_ref = db.collection("feedback_limits").document(today)

    @firestore.transactional
    def reserve(transaction):
        existing = document.get(transaction=transaction)
        if existing.exists:
            record = existing.to_dict() or {}
            if record.get("message") != message:
                raise HTTPException(status_code=409, detail="이미 사용된 전송 식별자입니다.")
            return record
        quota = quota_ref.get(transaction=transaction)
        count = int((quota.to_dict() or {}).get("count", 0)) if quota.exists else 0
        if count >= 150:
            raise HTTPException(status_code=429, detail="오늘은 의견 접수가 많습니다. 내일 다시 시도해주세요.")
        submitted = new_timestamp()
        record = {"message": message, "submitted_at": submitted, "status": "pending"}
        transaction.create(document, record)
        transaction.set(quota_ref, {"count": count + 1}, merge=True)
        return record

    try:
        record = reserve(db.transaction())
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail="잠시 후 다시 전송해주세요.") from exc

    if record.get("status") == "saved":
        return {"ok": True}
    try:
        save_feedback_to_sheet(ident, record["submitted_at"], message)
        document.update({"status": "saved", "sheet_saved_at": new_timestamp()})
    except Exception as exc:
        # Keep pending submissions in private Firestore for archive-job recovery.
        raise HTTPException(
            status_code=503, detail="의견 전송 확인이 지연되고 있습니다. 잠시 후 다시 눌러주세요."
        ) from exc
    return {"ok": True}


@app.get("/api/admin/publishers")
def list_publisher_names(x_admin_password: str | None = Header(default=None)):
    require_admin(x_admin_password)
    aliases = get_publisher_aliases()
    counts = Counter(publisher_source_name(article) for article in accepted_articles(1200))
    for source in aliases:
        counts.setdefault(source, 0)
    return {
        "scope": "최근 승인 기사 최대 1,200건 + 저장된 이름 변경 항목",
        "publishers": [
            {
                "source": source,
                "default_name": normalize_publisher(source),
                "display_name": aliases.get(source) or normalize_publisher(source),
                "is_custom": source in aliases,
                "article_count": count,
            }
            for source, count in sorted(
                counts.items(), key=lambda item: (-item[1], item[0].casefold())
            )
        ],
    }


@app.put("/api/admin/publishers")
def update_publisher_names(payload: dict, x_admin_password: str | None = Header(default=None)):
    require_admin(x_admin_password)
    updates = payload.get("updates")
    if not isinstance(updates, list) or not 1 <= len(updates) <= 200:
        raise HTTPException(status_code=400, detail="수정 항목을 1~200개 전달해주세요.")

    validated = []
    seen = set()
    for entry in updates:
        if not isinstance(entry, dict):
            raise HTTPException(status_code=400, detail="잘못된 언론사 이름 형식입니다.")
        source = entry.get("source")
        name = entry.get("display_name")
        if not isinstance(source, str) or not isinstance(name, str):
            raise HTTPException(status_code=400, detail="언론사 이름은 문자열이어야 합니다.")
        source = re.sub(r"\s+", " ", source).strip()
        name = re.sub(r"\s+", " ", name).strip()
        if not source or len(source) > 180 or len(name) > 80:
            raise HTTPException(status_code=400, detail="언론사 이름은 80자 이하로 입력해주세요.")
        if source in seen:
            raise HTTPException(status_code=400, detail="중복된 언론사 수정 요청입니다.")
        seen.add(source)
        validated.append((source, name))

    ref = db.collection("site_config").document("publisher_aliases")
    aliases = get_publisher_aliases()
    for source, name in validated:
        if not name or name == normalize_publisher(source):
            aliases.pop(source, None)
        else:
            aliases[source] = name
    if len(aliases) > 1000:
        raise HTTPException(status_code=400, detail="저장 가능한 이름 변경 항목의 한도를 초과했습니다.")
    ref.set({"aliases": aliases, "updated_at": firestore.SERVER_TIMESTAMP}, merge=True)
    return {"ok": True, "updated": len(validated)}


def current_thumbnail():
    snap = db.collection("site_config").document("social_preview").get()
    data = snap.to_dict() or {} if snap.exists else {}
    version = data.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"[a-f0-9]{64}", version):
        version = None
    title = data.get("title", DEFAULT_OG_TITLE)
    description = data.get("description", DEFAULT_OG_DESCRIPTION)
    # Preserve the last valid stored metadata even if a future writer is faulty.
    try:
        title, description = validate_preview_copy(title, description)
    except ValueError:
        title, description = DEFAULT_OG_TITLE, DEFAULT_OG_DESCRIPTION
    updated = data.get("updated_at")
    return {
        "version": version,
        "url": image_url(version),
        "title": title,
        "description": description,
        "updated_at": updated.isoformat() if hasattr(updated, "isoformat") else updated,
    }


@app.get("/api/admin/thumbnail")
def admin_thumbnail(x_admin_password: str | None = Header(default=None)):
    require_admin(x_admin_password)
    return current_thumbnail()


@app.put("/api/admin/thumbnail/metadata")
def update_thumbnail_metadata(payload: dict, x_admin_password: str | None = Header(default=None)):
    require_admin(x_admin_password)
    try:
        title, description = validate_preview_copy(payload.get("title"), payload.get("description"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.collection("site_config").document("social_preview").set({
        "title": title,
        "description": description,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }, merge=True)
    return {"ok": True, "title": title, "description": description}


@app.put("/api/admin/thumbnail")
def upload_thumbnail(payload: dict, x_admin_password: str | None = Header(default=None)):
    require_admin(x_admin_password)
    encoded = payload.get("image_base64")
    if not isinstance(encoded, str) or not encoded:
        raise HTTPException(status_code=400, detail="등록할 이미지가 없습니다.")
    # Prevent oversized requests from being decoded in 256 MiB Cloud Run.
    if len(encoded) > ((MAX_UPLOAD_BYTES + 2) // 3) * 4 + 16:
        raise HTTPException(status_code=413, detail="이미지는 5MB 이하여야 합니다.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise HTTPException(status_code=400, detail="이미지 인코딩이 올바르지 않습니다.") from exc
    try:
        jpeg = process_thumbnail(raw)
    except InvalidThumbnail as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    version = image_version(jpeg)
    # Immutable content-addressed documents mean old social previews still load
    # after a new image is selected. Never store blobs in the ephemeral container.
    db.collection("share_images").document(version).set({
        "jpeg_base64": base64.b64encode(jpeg).decode("ascii"),
        "media_type": "image/jpeg",
        "width": 1200,
        "height": 630,
        "size_bytes": len(jpeg),
        "created_at": firestore.SERVER_TIMESTAMP,
    })
    db.collection("site_config").document("social_preview").set({
        "version": version, "updated_at": firestore.SERVER_TIMESTAMP,
    }, merge=True)
    return {"ok": True, "version": version, "url": image_url(version),
            "width": 1200, "height": 630, "size_bytes": len(jpeg)}


@app.delete("/api/admin/thumbnail")
def reset_thumbnail(x_admin_password: str | None = Header(default=None)):
    require_admin(x_admin_password)
    # Reset the image without discarding the separately saved OG copy.
    db.collection("site_config").document("social_preview").set({
        "version": None, "updated_at": firestore.SERVER_TIMESTAMP,
    }, merge=True)
    return {"ok": True, "url": image_url()}


@app.get("/share-images/{version}.jpg")
def public_thumbnail(version: str):
    if not re.fullmatch(r"[a-f0-9]{64}", version):
        raise HTTPException(status_code=404, detail="이미지가 없습니다.")
    snap = db.collection("share_images").document(version).get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="이미지가 없습니다.")
    encoded = (snap.to_dict() or {}).get("jpeg_base64", "")
    if not isinstance(encoded, str):
        raise HTTPException(status_code=404, detail="이미지가 없습니다.")
    data = base64.b64decode(encoded)
    return Response(
        content=data, media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=31536000, immutable",
                 "X-Content-Type-Options": "nosniff"},
    )


@app.get("/")
def dashboard_page():
    html = open(os.path.join(STATIC_DIR, "index.html"), encoding="utf-8").read()
    current = current_thumbnail()
    html = render_preview_html(
        html, current["url"], current["title"], current["description"]
    )
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-cache, max-age=0"},
    )


@app.get("/about")
def about_page():
    return FileResponse(os.path.join(STATIC_DIR, "about.html"))


@app.get("/api")
def api_root():
    return {
        "service": "취재를 종합하면 API",
        "version": "0.2.0",
        "endpoints": [
            "/health",
            "/api/dashboard",
            "/api/status",
            "/api/diagnostics",
            "/api/articles",
        ],
    }


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/dashboard")
def dashboard(target_date: str | None = Query(default=None, alias="date")):
    if target_date:
        try:
            selected = date.fromisoformat(target_date)
        except ValueError:
            selected = datetime.now(KST).date()
    else:
        selected = datetime.now(KST).date()

    # Recent seven calendar days, including the selected day (up to the
    # latest collection when viewing today) and the six preceding dates.
    # A historical selected date uses the same inclusive seven-day window.
    week_end = selected
    week_start = selected - timedelta(days=6)
    all_articles = accepted_articles(1200)

    today_articles = [
        a for a in all_articles
        if a.get("_dt") and a["_dt"].date() == selected
    ]
    publisher_aliases = get_publisher_aliases()
    publisher_counts = Counter(publisher_display(a, publisher_aliases) for a in today_articles)
    publisher_counts_week, reporter_counts = complete_weekly_rankings(
        week_start, week_end, publisher_aliases,
        live_day=datetime.now(KST).date(),
    )

    reporter_counts_today = Counter()
    for article in today_articles:
        publisher = publisher_display(article, publisher_aliases)
        for reporter in split_reporters(
            article.get("reporters_resolved") or article.get("reporters_original"),
            people_only=True, publisher=publisher,
        ):
            reporter_counts_today[(reporter, publisher)] += 1

    category_counts = Counter(
        a.get("category_original") or "미분류"
        for a in today_articles
    )

    # A common, AI-generated secondary category is the public topic statistic.
    # Unclassified articles remain in today's total, but not in topic rankings.
    topic_counts = Counter()
    primary_counts = Counter()
    hierarchy = {}
    for article in today_articles:
        if article.get("taxonomy_version") != "0.3" or not article.get("category_secondary"):
            continue
        primary = article.get("category_primary") or "기타"
        secondary = article["category_secondary"]
        tertiary = article.get("category_tertiary") or ""
        topic_counts[secondary] += 1
        primary_counts[primary] += 1
        node = hierarchy.setdefault(primary, {})
        leaf = node.setdefault(secondary, {"count": 0, "tertiary": Counter()})
        leaf["count"] += 1
        if tertiary:
            leaf["tertiary"][tertiary] += 1
    topic_classified_count = sum(primary_counts.values())
    category_hierarchy = [
        {
            "primary": primary,
            "count": total,
            "secondaries": [
                {
                    "secondary": secondary,
                    "count": data["count"],
                    "tertiaries": [
                        {"name": label, "count": n}
                        for label, n in data["tertiary"].most_common()
                    ],
                }
                for secondary, data in sorted(hierarchy[primary].items(),
                    key=lambda x: (-x[1]["count"], x[0]))
            ],
        }
        for primary, total in primary_counts.most_common()
    ]

    paper_secondary_counts = Counter()
    candidate_secondary_counts = Counter()
    for article in today_articles:
        # Preserve the accepted 2026 Table 3 extraction as a separate stream.
        if article.get("secondary_taxonomy_version") == "paper-table3-v2":
            for exp, count in (article.get("secondary_expressions") or {}).items():
                canonical = "셈이다" if exp == "한 셈이다" else exp
                if canonical in PAPER_SUBJECTLESS_LABELS:
                    paper_secondary_counts[canonical] += max(0, int(count or 0))
        # New user-approved expressions enter the public chart, but retain
        # their own version and separate audit counts.
        for exp, count in public_subjectless_candidate_counts(article).items():
            if exp in SUBJECTLESS_CANDIDATE_LABELS:
                candidate_secondary_counts[exp] += max(0, int(count or 0))
    secondary_counts = paper_secondary_counts + candidate_secondary_counts

    # Breakdown is measured per unique article; the same article can appear
    # in several phrase groups, but it never adds twice to today's headline.
    article_target_counts = {
        a.get("id"): target_counts_for_article(a) for a in today_articles
    }
    target_breakdown = []
    for label, _pattern in TARGET_PHRASE_COMPILED:
        occurrences = sum(counts.get(label, 0)
                          for counts in article_target_counts.values())
        target_breakdown.append({
            "name": label,
            "article_count": sum(bool(counts.get(label)) for counts in article_target_counts.values()),
            "occurrence_count": occurrences,
        })
    additional_article_count = next(
        (entry["article_count"] for entry in target_breakdown
         if entry["name"] == ADDITIONAL_PHRASE), 0
    )
    legacy_today_count = sum(
        any(article_target_counts.get(a.get("id"), {}).get(label)
            for label in LEGACY_TARGET_PHRASES)
        for a in today_articles
    )
    exclusive_count = sum(bool(a.get("is_exclusive_strict")) for a in today_articles)

    # Keep recent-article cards limited to 1,200, but never use that limit
    # to infer zero or partial values for old days in the 14-day trend.
    daily_counts = archived_daily_counts(selected - timedelta(days=13), selected)
    preview_daily_counts = Counter(
        str(a["_dt"].date()) for a in all_articles
        if a.get("_dt") and selected - timedelta(days=13) <= a["_dt"].date() <= selected
    )
    for day_key, count in preview_daily_counts.items():
        daily_counts.setdefault(day_key, count)
    # Today is still accumulating; the archival snapshot may be hours old.
    # Show the current collector data until the day closes.
    if selected == datetime.now(KST).date():
        daily_counts[str(selected)] = len(today_articles)

    top_publisher = publisher_counts.most_common(1)
    top_reporter_today = reporter_counts_today.most_common(1)
    top_reporter = reporter_counts.most_common(1)
    config = get_site_config()
    last_collection = latest_successful_collection()

    # Today's first-phrase analysis retains its own selected-day-inclusive 7-day range.
    position_period_start = selected - timedelta(days=6)
    position_articles = [
        a for a in all_articles
        if a.get("_dt") and position_period_start <= a["_dt"].date() <= selected
    ]
    first_phrase_position = summarize_core_phrase_positions(position_articles)
    first_phrase_position["period_start"] = str(position_period_start)
    first_phrase_position["period_end"] = str(selected)

    article_rows = []
    for a in sorted(
        today_articles,
        key=lambda x: x.get("_dt") or datetime.min.replace(tzinfo=KST),
        reverse=True,
    ):
        contexts = a.get("phrase_contexts") or []
        first_context = contexts[0].get("text", "") if contexts else ""
        article_rows.append({
            "id": a.get("id"),
            "title": a.get("title_resolved") or a.get("title_original") or a.get("title_naver") or a.get("api_title"),
            "publisher": publisher_display(a, publisher_aliases),
            "reporters": split_reporters(a.get("reporters_resolved") or a.get("reporters_original"),
                                      publisher=publisher_display(a, publisher_aliases)),
            "published_at": a.get("api_pubdate"),
            "category_original": a.get("category_original") or "미분류",
            "category_primary": a.get("category_primary") if a.get("taxonomy_version") == "0.3" else None,
            "category_secondary": a.get("category_secondary") if a.get("taxonomy_version") == "0.3" else None,
            "category_tertiary": a.get("category_tertiary") if a.get("taxonomy_version") == "0.3" else None,
            "topic_tags": a.get("topic_tags") or [] if a.get("taxonomy_version") == "0.3" else [],
            "is_exclusive": bool(a.get("is_exclusive_strict")),
            "phrase_count": sum(article_target_counts.get(a.get("id"), {}).values()),
            "target_phrase_counts": article_target_counts.get(a.get("id"), {}),
            "context_sentence": context_sentence(first_context),
            "context_paragraph": first_context,
            "secondary_expressions": a.get("secondary_expressions") or {},
            "original_url": a.get("original_url"),
            "naver_url": a.get("naver_url"),
        })

    return {
        "date": str(selected),
        "week_start": str(week_start),
        "week_end": str(week_end),
        "last_successful_collection": last_collection,
        "today_count": len(today_articles),
        "additional_phrase_article_count": additional_article_count,
        "legacy_today_count": legacy_today_count,
        "target_phrase_version": TARGET_PHRASE_VERSION,
        "target_phrase_breakdown": target_breakdown,
        "first_phrase_position": first_phrase_position,
        "exclusive_count": exclusive_count,
        "exclusive_ratio": round(exclusive_count / len(today_articles), 4) if today_articles else 0,
        "top_publisher": (
            {"name": top_publisher[0][0], "count": top_publisher[0][1]}
            if top_publisher else None
        ),
        "top_reporter_today": (
            {
                "name": top_reporter_today[0][0][0],
                "publisher": top_reporter_today[0][0][1],
                "count": top_reporter_today[0][1],
            }
            if top_reporter_today else None
        ),
        "top_reporter_week": (
            {
                "name": top_reporter[0][0][0],
                "publisher": top_reporter[0][0][1],
                "count": top_reporter[0][1],
            }
            if top_reporter else None
        ),
        "publisher_ranking": [
            {"name": name, "count": count}
            for name, count in publisher_counts.most_common()
        ],
        "publisher_ranking_week": [
            {"name": name, "count": count}
            for name, count in publisher_counts_week.most_common()
        ],
        "reporter_ranking_week": [
            {"name": key[0], "publisher": key[1], "count": count}
            for key, count in reporter_counts.most_common()
        ],
        "category_ranking_original": [
            {"name": name, "count": count}
            for name, count in category_counts.most_common()
        ],
        "category_ranking_ai": [
            {"name": name, "count": count}
            for name, count in topic_counts.most_common()
        ],
        "category_primary_ranking": [
            {"name": name, "count": count}
            for name, count in primary_counts.most_common()
        ],
        "category_hierarchy": category_hierarchy,
        "category_classified_count": topic_classified_count,
        "category_unclassified_count": len(today_articles) - topic_classified_count,
        "secondary_expressions": [
            {"name": name, "count": count}
            for name, count in secondary_counts.most_common() if count > 0
        ],
        "secondary_expressions_paper": [
            {"name": name, "count": count}
            for name, count in paper_secondary_counts.most_common() if count > 0
        ],
        "secondary_expressions_extension": [
            {"name": name, "count": count}
            for name, count in candidate_secondary_counts.most_common() if count > 0
        ],
        "secondary_methodology": {
            "version": "paper-table3-v2+subjectless-candidate-v1-20261028",
            "paper_version": "paper-table3-v2",
            "extension_version": SUBJECTLESS_CANDIDATE_VERSION,
            "basis": "송승환·임소영(2026), Table 3 + 승인된 신규 표현 6개",
            "measure": "정규표현식 기반 출현 빈도(문맥 판별 아님)",
            "scope": "확보한 승인 기사 본문 기반. 신규 표현은 과거 본문이 있으면 소급 계수",
        },
        "daily_counts_14d": [
            {
                "date": str(selected - timedelta(days=offset)),
                "count": daily_counts.get(str(selected - timedelta(days=offset)), 0),
            }
            for offset in range(13, -1, -1)
        ],
        "articles": article_rows,
        "site_config": config,
        "methodology": {
            "query": "10개 검색식: 기존 3개 + 취재 근거 표현 7개",
            "target_phrase_version": TARGET_PHRASE_VERSION,
            "target_phrase_expanded_since": "2026-10-28",
            "target_phrase_note": "새 표현의 과거 기사 소급 검색은 하지 않았습니다. 적용 이전과 총계를 단순 비교하지 마세요.",
            "source_priority": "언론사 원문 우선, NAVER 전송본 비교",
            "refresh": "30분 간격",
            "category_note": "기사 주제는 AI 공통분류의 2차 범주이며, 미분류 기사는 주제 순위에서 제외됩니다.",
        },
    }


@app.get("/api/status")
def status():
    runs = (
        db.collection("collector_runs")
        .order_by("started_at", direction=firestore.Query.DESCENDING)
        .limit(10)
        .stream()
    )
    run_list = [doc_to_dict(doc) for doc in runs]

    article_docs = recent_article_docs(300)

    total_seen = 0
    accepted = 0
    rejected = 0
    source_counts = Counter()
    category_available = 0
    accepted_category_available = 0
    exclusive = 0
    accepted_exclusive = 0
    wire_reprint = 0
    accepted_wire_reprint = 0

    for doc in article_docs:
        total_seen += 1
        data = doc.to_dict() or {}
        state = data.get("status")
        if state == "accepted":
            accepted += 1
        elif state == "rejected":
            rejected += 1

        source_counts[data.get("final_source") or "UNKNOWN"] += 1

        if data.get("category_original"):
            category_available += 1
            if state == "accepted":
                accepted_category_available += 1
        if data.get("is_exclusive_strict"):
            exclusive += 1
            if state == "accepted":
                accepted_exclusive += 1
        if data.get("is_wire_reprint_suspected"):
            wire_reprint += 1
            if state == "accepted":
                accepted_wire_reprint += 1

    return {
        "latest_run": run_list[0] if run_list else None,
        "recent_runs": run_list,
        "recent_article_snapshot": {
            "sample_size": total_seen,
            "accepted": accepted,
            "rejected": rejected,
            "source_counts": dict(source_counts),
            "category_original_available": category_available,
            "accepted_category_original_available": accepted_category_available,
            "exclusive_strict_all_candidates": exclusive,
            "exclusive_strict_accepted": accepted_exclusive,
            "exclusive_ratio_among_accepted": (
                round(accepted_exclusive / accepted, 4) if accepted else None
            ),
            "wire_reprint_suspected": wire_reprint,
            "accepted_wire_reprint_suspected": accepted_wire_reprint,
        },
    }


@app.get("/api/archive-sync-status")
def archive_sync_status():
    """Sanitized operational heartbeat. Does not reveal raw articles or credentials."""
    result={}
    for mode in ("full","logs"):
        snap=db.collection("archive_status").document(mode).get()
        obj=snap.to_dict() if snap.exists else {}
        result[mode]={
            "status":obj.get("status") or "not_run",
            "detail":obj.get("detail") or "",
            "updated_at":obj.get("updated_at"),
        }
    return result


@app.get("/api/diagnostics")
def diagnostics():
    docs = recent_article_docs(300)

    by_domain = defaultdict(lambda: {
        "total": 0,
        "accepted": 0,
        "rejected": 0,
        "category_available": 0,
        "has_naver_url": 0,
        "naver_verified": 0,
    })
    rejection_reasons = Counter()
    accepted_original_errors = Counter()
    metadata_quality = Counter()
    paragraph_quality = Counter()

    reporter_missing_samples = []
    category_missing_samples = []
    publisher_missing_samples = []
    suspicious_reporter_samples = []
    reporter_fallback_samples = []
    team_byline_remaining_samples = []
    paragraph_issue_samples = []
    comparison_warning_samples = []
    accepted_samples = []
    rejected_samples = []

    suspicious_context_markers = [
        '"description":',
        '{"description"',
        '"pageProps":',
        '{"props":',
        "__NEXT_DATA__",
        "Fusion.spa",
        '"contentArrange":',
        "var messageText =",
    ]

    for doc in docs:
        data = doc.to_dict() or {}
        state = data.get("status") or "unknown"
        domain = domain_of(data.get("original_url")) or "(unknown)"
        stats = by_domain[domain]
        stats["total"] += 1
        stats[state] = stats.get(state, 0) + 1

        if data.get("category_original"):
            stats["category_available"] += 1
        if data.get("naver_url"):
            stats["has_naver_url"] += 1
        if data.get("naver_url") and not data.get("naver_parse_error"):
            stats["naver_verified"] += 1

        original_error = data.get("original_parse_error") or ""
        naver_error = data.get("naver_parse_error") or ""

        if state == "accepted":
            resolved_reporter = data.get("reporters_resolved") or data.get("reporters_original")
            reporters = split_reporters(resolved_reporter)
            raw_reporter = str(data.get("reporters_original") or "")
            publisher = data.get("publisher_original") or ""
            category = clean_category(data.get("category_original"))

            reporter_source = data.get("reporter_source") or ("ORIGINAL" if raw_reporter else "NONE")
            metadata_quality[f"reporter_source_{reporter_source.lower()}"] += 1

            if reporters:
                metadata_quality["reporter_available"] += 1
                if any(reporter.endswith("팀") for reporter in reporters):
                    team_byline_remaining_samples.append({
                        "title": (data.get("title_resolved") or data.get("title_original") or data.get("title_naver") or data.get("api_title")),
                        "domain": domain,
                        "publisher": publisher,
                        "reporters": reporters,
                        "reporter_source": reporter_source,
                        "original_url": data.get("original_url"),
                    })
                if reporter_source == "NAVER":
                    reporter_fallback_samples.append({
                        "title": (data.get("title_resolved") or data.get("title_original") or data.get("title_naver") or data.get("api_title")),
                        "domain": domain,
                        "publisher": publisher,
                        "reporters": reporters,
                        "reporters_original": raw_reporter,
                        "reporters_naver": data.get("reporters_naver") or "",
                        "original_url": data.get("original_url"),
                        "naver_url": data.get("naver_url"),
                    })
                if any(
                    reporter in {"시민", "무산", "비상", "사회", "정치", "경제", "뉴스"}
                    for reporter in reporters
                ):
                    suspicious_reporter_samples.append({
                        "title": (data.get("title_resolved") or data.get("title_original") or data.get("title_naver") or data.get("api_title")),
                        "domain": domain,
                        "publisher": publisher,
                        "reporters": reporters,
                        "raw_reporter": raw_reporter,
                        "reporters_naver": data.get("reporters_naver") or "",
                        "reporter_source": reporter_source,
                        "original_url": data.get("original_url"),
                    })
            else:
                metadata_quality["reporter_missing"] += 1
                reporter_missing_samples.append({
                    "title": (data.get("title_resolved") or data.get("title_original") or data.get("title_naver") or data.get("api_title")),
                    "domain": domain,
                    "publisher": publisher,
                    "raw_reporter": raw_reporter,
                    "reporters_naver": data.get("reporters_naver") or "",
                    "reporter_source": reporter_source,
                    "original_url": data.get("original_url"),
                    "naver_url": data.get("naver_url"),
                })

            if publisher:
                metadata_quality["publisher_available"] += 1
            else:
                metadata_quality["publisher_missing"] += 1
                publisher_missing_samples.append({
                    "title": (data.get("title_resolved") or data.get("title_original") or data.get("title_naver") or data.get("api_title")),
                    "domain": domain,
                    "original_url": data.get("original_url"),
                })

            if category:
                metadata_quality["category_available"] += 1
            else:
                metadata_quality["category_missing"] += 1
                category_missing_samples.append({
                    "title": (data.get("title_resolved") or data.get("title_original") or data.get("title_naver") or data.get("api_title")),
                    "domain": domain,
                    "publisher": publisher,
                    "reporters": reporters,
                    "original_url": data.get("original_url"),
                    "naver_url": data.get("naver_url"),
                })

            contexts = data.get("phrase_contexts") or []
            context_texts = [
                str(item.get("text") or "")
                for item in contexts
                if isinstance(item, dict)
            ]
            max_context = max(context_texts, key=len, default="")
            max_context_length = len(max_context)
            body_text = str(data.get("body_text_private") or "")
            body_length = len(body_text)
            context_body_ratio = (
                round(max_context_length / body_length, 4)
                if body_length else None
            )

            issues = []
            markers_found = [
                marker for marker in suspicious_context_markers
                if marker in max_context
            ]
            if markers_found:
                issues.append("SCRIPT_OR_JSON_MARKER")
                paragraph_quality["script_or_json_marker"] += 1
            if max_context_length >= 1200:
                issues.append("VERY_LONG_CONTEXT")
                paragraph_quality["very_long_context"] += 1
            if (
                context_body_ratio is not None
                and body_length >= 1000
                and context_body_ratio >= 0.75
            ):
                issues.append("CONTEXT_LOOKS_LIKE_WHOLE_BODY")
                paragraph_quality["context_looks_like_whole_body"] += 1

            context_similarity = data.get("phrase_context_similarity")
            if (
                isinstance(context_similarity, (int, float))
                and context_similarity < 0.75
            ):
                paragraph_quality["low_original_naver_context_similarity"] += 1
                comparison_warning_samples.append({
                    "title": (data.get("title_resolved") or data.get("title_original") or data.get("title_naver") or data.get("api_title")),
                    "domain": domain,
                    "publisher": publisher,
                    "final_source": data.get("final_source"),
                    "phrase_context_similarity": context_similarity,
                    "context_length": max_context_length,
                    "context_preview": max_context[:240],
                    "original_url": data.get("original_url"),
                    "naver_url": data.get("naver_url"),
                })

            if data.get("final_source") == "ORIGINAL_LOW_QUALITY":
                issues.append("ORIGINAL_LOW_QUALITY_SOURCE")
                paragraph_quality["original_low_quality_source"] += 1

            if not context_texts:
                issues.append("NO_CONTEXT")
                paragraph_quality["no_context"] += 1

            if issues:
                paragraph_issue_samples.append({
                    "title": (data.get("title_resolved") or data.get("title_original") or data.get("title_naver") or data.get("api_title")),
                    "domain": domain,
                    "publisher": publisher,
                    "final_source": data.get("final_source"),
                    "issues": issues,
                    "context_length": max_context_length,
                    "body_length": body_length,
                    "context_body_ratio": context_body_ratio,
                    "phrase_context_similarity": context_similarity,
                    "markers_found": markers_found,
                    "context_preview": max_context[:240],
                    "original_url": data.get("original_url"),
                    "naver_url": data.get("naver_url"),
                })

        if state == "rejected":
            reason = original_error or "UNKNOWN_REJECTION"
            rejection_reasons[reason] += 1
            if len(rejected_samples) < 25:
                rejected_samples.append({
                    "title": (data.get("title_resolved") or data.get("title_original") or data.get("title_naver") or data.get("api_title")),
                    "domain": domain,
                    "original_url": data.get("original_url"),
                    "naver_url": data.get("naver_url"),
                    "category_original": clean_category(data.get("category_original")),
                    "original_parse_error": original_error,
                    "naver_parse_error": naver_error,
                })
        elif state == "accepted":
            if original_error:
                accepted_original_errors[original_error] += 1
            if len(accepted_samples) < 20:
                accepted_samples.append({
                    "title": (data.get("title_resolved") or data.get("title_original") or data.get("title_naver") or data.get("api_title")),
                    "domain": domain,
                    "publisher": data.get("publisher_original"),
                    "reporters": split_reporters(
                        data.get("reporters_resolved") or data.get("reporters_original")
                    ),
                    "category_original": clean_category(data.get("category_original")),
                    "is_exclusive_strict": data.get("is_exclusive_strict"),
                    "phrase_count": data.get("phrase_count"),
                    "final_source": data.get("final_source"),
                    "body_similarity_original_vs_naver": data.get("body_similarity_original_vs_naver"),
                    "phrase_context_similarity": data.get("phrase_context_similarity"),
                    "original_url": data.get("original_url"),
                    "naver_url": data.get("naver_url"),
                })

    domain_rows = []
    for domain, stats in by_domain.items():
        row = {"domain": domain, **stats}
        row["success_rate"] = round(
            stats["accepted"] / stats["total"], 4
        ) if stats["total"] else None
        domain_rows.append(row)

    domain_rows.sort(key=lambda x: (-x["total"], x["domain"]))
    paragraph_issue_samples.sort(
        key=lambda x: (
            -len(x["issues"]),
            -(x["context_length"] or 0),
        )
    )

    return {
        "article_count_scanned": len(docs),
        "rejection_reasons": dict(rejection_reasons),
        "accepted_original_errors": dict(accepted_original_errors),
        "metadata_quality": dict(metadata_quality),
        "metadata_issues": {
            "reporter_missing": reporter_missing_samples,
            "category_missing": category_missing_samples,
            "publisher_missing": publisher_missing_samples,
            "suspicious_reporter": suspicious_reporter_samples,
            "reporter_fallback": reporter_fallback_samples,
            "team_byline_remaining": team_byline_remaining_samples,
        },
        "paragraph_quality": dict(paragraph_quality),
        "paragraph_issues": paragraph_issue_samples[:50],
        "comparison_warnings": comparison_warning_samples[:50],
        "domains": domain_rows,
        "accepted_samples": accepted_samples,
        "rejected_samples": rejected_samples,
    }


@app.get("/api/classification-test")
def classification_test():
    runs = (
        db.collection("classifier_runs")
        .order_by("started_at", direction=firestore.Query.DESCENDING)
        .limit(5)
        .stream()
    )
    run_list = [doc_to_dict(doc) for doc in runs]

    docs = recent_article_docs(300)
    primary_counts = Counter()
    secondary_counts = Counter()
    tertiary_counts = Counter()
    classified = []
    low_confidence = []

    for doc in docs:
        data = doc.to_dict() or {}
        if data.get("status") != "accepted":
            continue
        if data.get("taxonomy_version") != "0.3":
            continue

        primary = data.get("category_primary")
        secondary = data.get("category_secondary")
        tertiary = data.get("category_tertiary")
        confidence = data.get("classification_confidence")

        if primary:
            primary_counts[primary] += 1
        if secondary:
            secondary_counts[secondary] += 1
        if tertiary:
            tertiary_counts[tertiary] += 1

        row = {
            "id": doc.id,
            "title": (
                data.get("title_resolved")
                or data.get("title_original")
                or data.get("title_naver")
                or data.get("api_title")
            ),
            "publisher": data.get("publisher_original"),
            "primary": primary,
            "secondary": secondary,
            "tertiary": tertiary,
            "topic_tags": data.get("topic_tags") or [],
            "confidence": confidence,
            "reason_short": data.get("classification_reason_short"),
            "category_original": clean_category(data.get("category_original")),
            "classifier_model": data.get("classifier_model"),
            "classifier_prompt_version": data.get("classifier_prompt_version"),
        }
        classified.append(row)
        if isinstance(confidence, (int, float)) and confidence < 0.75:
            low_confidence.append(row)

    classified.sort(
        key=lambda x: (
            x.get("secondary") or "",
            x.get("title") or "",
        )
    )
    low_confidence.sort(key=lambda x: x.get("confidence") or 0)

    return {
        "latest_run": run_list[0] if run_list else None,
        "recent_runs": run_list,
        "classified_count": len(classified),
        "primary_ranking": [
            {"name": name, "count": count}
            for name, count in primary_counts.most_common()
        ],
        "secondary_ranking": [
            {"name": name, "count": count}
            for name, count in secondary_counts.most_common()
        ],
        "tertiary_ranking": [
            {"name": name, "count": count}
            for name, count in tertiary_counts.most_common()
        ],
        "low_confidence_below_0_75": low_confidence,
        "articles": classified,
    }


@app.get("/api/articles")
def articles(
    limit: int = Query(default=30, ge=1, le=100),
    accepted_only: bool = True,
):
    scan_limit = min(max(limit * 4, 100), 400)
    docs = (
        db.collection("articles")
        .order_by("api_pubdate", direction=firestore.Query.DESCENDING)
        .limit(scan_limit)
        .stream()
    )

    safe_fields = {
        "status",
        "final_source",
        "api_title",
        "title_original",
        "title_naver",
        "title_resolved",
        "api_description",
        "api_pubdate",
        "original_url",
        "naver_url",
        "publisher_original",
        "reporters_original",
        "reporters_naver",
        "reporters_resolved",
        "reporter_source",
        "published_at_original",
        "modified_at_original",
        "category_original",
        "is_exclusive_strict",
        "phrase",
        "phrase_count",
        "phrase_contexts",
        "secondary_expressions",
        "original_parse_error",
        "naver_parse_error",
        "body_similarity_original_vs_naver",
        "phrase_context_similarity",
        "wire_source_detected",
        "is_wire_reprint_suspected",
        "collector_version",
    }

    out = []
    for doc in docs:
        data = doc.to_dict() or {}
        if accepted_only and data.get("status") != "accepted":
            continue

        item = {"id": doc.id}
        for key in safe_fields:
            if key in data:
                item[key] = serialize_value(data[key])
        out.append(item)

        if len(out) >= limit:
            break

    return {
        "count": len(out),
        "articles": out,
    }
