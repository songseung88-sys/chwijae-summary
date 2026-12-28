"""Incremental, idempotent Firestore -> Google Sheets archive.

Cloud Run runtime identity must be granted edit access to the spreadsheet.
No publisher is excluded. Full-body copies remain in a private spreadsheet
and Firestore; link to the publisher for publication, not republishing.
"""
import argparse
import collections
import hashlib
import json
import os
import re
import time
import random
from datetime import datetime, timedelta, date
from urllib.parse import urlparse, parse_qs
from article_identity import canonical_article_url, unique_articles
from zoneinfo import ZoneInfo

import google.auth
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from google.cloud import firestore
import collector_parser as parser

KST=ZoneInfo("Asia/Seoul")
SHEET_ID=os.environ["ARCHIVE_SPREADSHEET_ID"]
PROJECT_ID=os.environ.get("GCP_PROJECT_ID") or None
ARCHIVE_VERSION="sheets-v3-20261109-collector-cache"
CANDIDATE_VERSION="subjectless-candidate-v1-20261028"
# Stable phrase columns: historical H/I and publisher F:I never change meaning.
# New phrase columns are appended after existing sync keys and body chunks.
TARGET_PHRASE_RULES=(
    ("취재를 종합하면",r"취재를 종합하면"),
    ("본지 취재 결과",r"본지\s*취재\s*결과"),
    ("취재에 따르면",r"취재에\s*따르면"),
    ("취재한 결과",r"취재(?:를\s*)?한\s*결과"),
    ("본보 취재 결과",r"본보\s*취재\s*결과"),
    ("본지 확인 결과",r"본지\s*확인\s*결과"),
)
TARGET_PHRASE_COMPILED=tuple((label,re.compile(regex)) for label,regex in TARGET_PHRASE_RULES)
TARGET_PHRASE_LABELS=tuple(label for label,_ in TARGET_PHRASE_RULES)
NEW_TARGET_PHRASE_LABELS=TARGET_PHRASE_LABELS[2:]

CANDIDATE_SUBTYPE={
    "우려가 나온다":"자생발생형", "목소리가 나온다":"자생발생형",
    "의견이 나온다":"자생발생형", "평가가 나온다":"자생발생형",
    "전망이 나온다":"자생발생형", "지적된다":"피동형",
}
BODY_LIMIT=47500
MAX_BODY_PARTS=3
MAX_ARTICLE_FETCH=int(os.environ.get("MAX_ARCHIVE_BODY_FETCH","100"))
# Two overlapping archive jobs can share the Sheets per-user write quota.
SHEETS_MIN_WRITE_INTERVAL_SECONDS=2.2
SHEETS_MAX_RATE_LIMIT_RETRIES=8
SHEET_HEADERS={
    "일별 통계":750549775,"언론사별":201,"기자별":202,
    "주제별":203,"무주체형 표현":204,"기사 목록":205,
    "동기화 기록":206,"30분 수집 로그":207,"언론사 수집 진단":208,
    "의견 보내기":209,
}
KEY_COL={
    "일별 통계":14,"언론사별":10,"기자별":6,"주제별":7,
    "무주체형 표현":8,"기사 목록":26,"동기화 기록":7,
    "30분 수집 로그":16,"언론사 수집 진단":12,"의견 보내기":0,
}
# Google Sheets stores strings with a per-cell 50K limit.
# Keep the logical body in column V, overflow in AB/AC without silent truncation.
def body_parts(text):
    text=str(text or "")
    if len(text)>BODY_LIMIT*MAX_BODY_PARTS:
        return None
    return [text[i*BODY_LIMIT:(i+1)*BODY_LIMIT] for i in range(MAX_BODY_PARTS)]

def norm_time(value):
    if isinstance(value,datetime):
        return value.astimezone(KST) if value.tzinfo else value.replace(tzinfo=KST)
    if not value: return None
    try:
        result=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        return result.astimezone(KST) if result.tzinfo else result.replace(tzinfo=KST)
    except (TypeError,ValueError):return None

def safe(v):
    if v is None:return ""
    if isinstance(v,bool):return v
    if isinstance(v,(int,float)):return v
    if isinstance(v,(dict,list)):v=json.dumps(v,ensure_ascii=False,separators=(",",":"))
    v=str(v)
    # Values are passed as raw stringValue CellData, never USER_ENTERED formulas.
    return v[:49000]

def value(v):
    v=safe(v)
    if isinstance(v,bool):return {"userEnteredValue":{"boolValue":v}}
    if isinstance(v,(int,float)):return {"userEnteredValue":{"numberValue":v}}
    return {"userEnteredValue":{"stringValue":v}}

def basename(article):
    return re.sub(r"\s+"," ",str(article.get("publisher_original") or urlparse(article.get("original_url") or "").hostname or "미확인")).strip()

PUBLISHER_DISPLAY_BY_DOMAIN={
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

def display_name(article,aliases):
    name=basename(article)
    if name in aliases:return aliases[name]
    if name.casefold() in ("m.sports.naver.com", "네이버 스포츠", "네이버스포츠", "미확인"):
        parsed=urlparse(article.get("original_url") or article.get("naver_url") or "")
        if parsed.hostname=="m.sports.naver.com" and re.fullmatch(r"/[a-z0-9_-]+/article/065/[0-9]+/?",parsed.path):
            return aliases.get("m.sports.naver.com/065") or "점프볼"
    domain=name.casefold().removeprefix("www.")
    for publisher_host, publisher_label in PUBLISHER_DISPLAY_BY_DOMAIN.items():
        if domain==publisher_host or domain.endswith("."+publisher_host):
            return publisher_label
    if name.lower() in ("etoday","e-today"):return "이투데이"
    if re.match(r"^중부일보\s*[-–—]\s*.+",name):return "중부일보"
    return name

def reporters(article):
    text=str(article.get("reporters_resolved") or article.get("reporters_original") or "")
    result=[]
    for part in re.split(r"[,/·|]",text):
        part=re.sub(r"\s*(기자|특파원|논설위원|에디터|PD)$","",part).strip()
        if part == "이투데이" or part == display_name(article,{}):continue
        if re.fullmatch(r"[가-힣]{2,4}",part) and part not in result:result.append(part)
    return result

def phrase_counts(article):
    """Match public API counts: full analyzed private body when present,
    otherwise fall back to versioned saved counts (no network backfill).
    Return every target category independently, including new-only articles.
    """
    body=article.get("body_text_private")
    if isinstance(body,str) and body:
        return {label:len(pattern.findall(body))
                for label,pattern in TARGET_PHRASE_COMPILED}
    saved=article.get("phrase_counts") or {}
    return {label:max(0,int(saved.get(label) or 0))
            for label in TARGET_PHRASE_LABELS}

def only_new_target_phrases(counts):
    return (not any(counts.get(label) for label in TARGET_PHRASE_LABELS[:2])
            and any(counts.get(label) for label in NEW_TARGET_PHRASE_LABELS))

def body_quality(result):
    text=str(result.get("body") or "").strip()
    if len(text)<140:return False,"BODY_TOO_SHORT"
    if not parser.contains_target_phrase(text):return False,"TARGET_PHRASE_NOT_CONFIRMED"
    if parser.suspicious_body(text):return False,"SCRIPT_OR_STRUCTURED_DATA"
    if text.count("\n")<1 and len(text)>40000:return False,"LONG_UNSTRUCTURED_TEXT"
    if text.count("{")>40 and text.count('":')>20:return False,"SERIALIZED_METADATA"
    if len(text)>BODY_LIMIT*MAX_BODY_PARTS:return False,"SHEETS_LENGTH_LIMIT"
    return True,""

def collector_body_candidate(article):
    """Validated full body already extracted by the ingestion pipeline.

    A search hit's title/description or a phrase context is not enough:
    only the original full-body Firestore field with explicit provenance
    may seed the private Sheets archive.
    """
    basis = article.get("content_basis")
    if basis not in ("NAVER", "ORIGINAL"):
        return None
    body = article.get("body_text_private")
    if not isinstance(body, str) or not body.strip():
        return None
    body = body.strip()
    valid, _reason = body_quality({"body": body})
    if not valid:
        return None
    return body, ("네이버뉴스" if basis == "NAVER" else "원문")


def archive_body_needs_network(article):
    """Count only articles that may actually require an HTTP request.

    Collector-cached NAVER text is already our preferred source. Collector
    original text is sufficient if no NAVER copy is linked. If both URLs
    exist, still try NAVER before using the saved original as fallback.
    """
    candidate = collector_body_candidate(article)
    if candidate and (candidate[1] == "네이버뉴스" or not article.get("naver_url")):
        return False
    return bool(article.get("naver_url") or article.get("original_url"))


def save_archive_body(article, db, body, source, provenance):
    checked = datetime.now(KST).isoformat()
    db.collection("articles").document(article["id"]).set({
        "archive_body_text": body,
        "archive_body_source": source,
        "archive_body_status": "수집 성공",
        "archive_body_error": "",
        "archive_body_checked_at": checked,
        "archive_body_provenance": provenance,
        "archive_version": ARCHIVE_VERSION,
    }, merge=True)
    return body, source, "수집 성공", "", checked


def archive_body(article,db):
    """Reuse a validated collector body, preserving NAVER-first preference.

    Existing successful archives never change. New archives use an already
    extracted NAVER body without HTTP, otherwise try a NAVER URL first. If
    NAVER cannot provide a valid body, reuse the collector's verified
    original rather than making a redundant publisher request.
    """
    cached_text=article.get("archive_body_text")
    cached_source=article.get("archive_body_source")
    if cached_text and article.get("archive_body_status")=="수집 성공" and cached_source in ("원문","네이버뉴스"):
        return cached_text,cached_source,"수집 성공","",article.get("archive_body_checked_at") or ""

    candidate=collector_body_candidate(article)
    if candidate and (candidate[1]=="네이버뉴스" or not article.get("naver_url")):
        return save_archive_body(article,db,candidate[0],candidate[1],"collector_cache")

    checks=[]
    for label,url,extract in [
        ("네이버뉴스",article.get("naver_url"),parser.parse_naver),
        ("원문",article.get("original_url"),parser.parse_original),
    ]:
        if not url:
            checks.append(label+":URL 없음")
            continue
        if label=="원문" and candidate and candidate[1]=="원문":
            return save_archive_body(article,db,candidate[0],candidate[1],"collector_cache_fallback")
        result=extract(url)
        good,reason=body_quality(result)
        if good:
            return save_archive_body(article,db,result["body"].strip(),label,"archive_http")
        checks.append(label+":"+(result.get("error") or reason or "품질 검사 실패"))

    checked=datetime.now(KST).isoformat()
    reason="; ".join(checks)[:1000]
    db.collection("articles").document(article["id"]).set({
        "archive_body_source":"",
        "archive_body_status":"수집 실패",
        "archive_body_error":reason,
        "archive_body_checked_at":checked,
        "archive_version":ARCHIVE_VERSION,
    },merge=True)
    return "수집 실패","","수집 실패",reason,checked

def repair_known_prime_short_bodies(articles, db):
    """Repair only two verified caption-only accepted documents, preserving provenance.

    The legacy parser captured the figure caption (100/114 chars) but not
    the rest of the public article. Never create an article or overwrite a
    successful archive. Retain the former body and analysis in a repair
    snapshot; recalculate expression features from the recovered full body.
    """
    targets = {
        "41e7766eb935ddfbf25c7261afe70911": "758236",
        "471ecfcb196a4a3043641f06759be244": "758182",
    }
    repaired = 0
    for article in articles:
        number = targets.get(article.get("id"))
        old = article.get("body_text_private") or ""
        if (number is None or article.get("_date") != "2026-12-08"
                or article.get("status") != "accepted"
                or article.get("content_basis") != "ORIGINAL"
                or article.get("archive_body_status") == "수집 성공"
                or not isinstance(old, str) or not 0 < len(old.strip()) < 140
                or article.get("body_repair_20261210_previous")):
            continue
        url = article.get("original_url") or ""
        parsed = urlparse(url)
        if (parsed.hostname != "www.newsprime.co.kr"
                or parsed.path not in ("/news/article.html", "/news/article/")
                or parse_qs(parsed.query).get("no") != [number]):
            continue
        result = parser.parse_original(url)
        final_url = urlparse(result.get("final_url") or "")
        body = (result.get("body") or "").strip()
        title = article.get("title_resolved") or article.get("api_title") or ""
        title_match = parser.similarity(title, result.get("title") or "")
        good, _reason = body_quality(result)
        if (not good or len(body) < 500 or result.get("status_code") != 200
                or result.get("error") or not title_match or title_match < 0.80
                or final_url.scheme != "https" or final_url.hostname != "www.newsprime.co.kr"
                or final_url.path not in ("/news/article.html", "/news/article/")
                or parse_qs(final_url.query).get("no") != [number]):
            print("PRIME_REPAIR_NOT_VERIFIED", article["id"], flush=True)
            continue
        checked = datetime.now(KST).isoformat()
        counts = parser.target_phrase_counts(body)
        expressions = parser.secondary_counts(body)
        changes = {
            "body_text_private": body,
            "phrase_counts": counts,
            "phrase_count": sum(counts.values()),
            "phrase_contexts": result.get("phrase_contexts") or [],
            "secondary_expressions": expressions,
            "subjectless_type_counts": parser.subjectless_type_counts(body, expressions),
            **parser.subjectless_candidate_fields(body),
            "archive_body_text": body,
            "archive_body_source": "원문",
            "archive_body_status": "수집 성공",
            "archive_body_error": "",
            "archive_body_checked_at": checked,
            "archive_body_provenance": "verified_prime_body_repair_20261210",
            "archive_version": ARCHIVE_VERSION,
            "body_repair_20261210_at": checked,
        }
        changes["body_repair_20261210_previous"] = {
            key: article[key] for key in changes if key in article
        }
        db.collection("articles").document(article["id"]).update(changes)
        article.update(changes)
        repaired += 1
        print("PRIME_REPAIRED", article["id"], "old_chars", len(old),
              "new_chars", len(body), "target_phrases", sum(counts.values()), flush=True)
    return repaired


# Explicit historical repair allowlist, verified against the private archive
# and public diagnostic run 48704498322. No broad automatic historical rewrite.
HISTORICAL_BODY_TARGETS = {
    "3548f93ac19fc71113e279cb442a054e": ["2026-10-20","https://www.newsis.com/view/NISX20261020_0003833999","https://n.news.naver.com/mnews/article/003/0014267066?sid=102",273,"경찰, '민주당 전대 여론조사 허위응답 유도' 유튜버 압수수색","경찰, '민주당 전대 여론조사 허위응답 유도' 유튜버 압수수색",900,"NAVER"],
    "fff7ffa2b66a3dcf5f5bc629c6ec00e1": ["2026-10-25","https://www.kbmaeil.com/article/20261025500214","",162,"짓지도 않을 땅 사놓고… 영덕군, 테니스장에 35억 ‘혈세 탕진’","짓지도 않을 땅 사놓고… 영덕군, 테니스장에 35억 ‘혈세 탕진’",1000,"ORIGINAL"],
    "8885f539227cd1e6cda906f1c139edfe": ["2026-10-26","https://www.kbmaeil.com/article/20261026500120","",257,"셔터 내리고 1000만원 합의?... 울릉도 폄훼한 ‘유튜브 자작극’ 파문","“울릉도를 ‘협박, 감금의 섬’으로 만들다니…”한 유트브의 ‘자작극’ 영상본 주민들 경악",1400,"ORIGINAL"],
    "072d9cf77036f02bccfe4741e5d1ffe5": ["2026-10-29","https://www.jjan.kr/article/20261029500498","",152,"14개월 수장 공백에 공무원 ‘정거장’ 된 군산문화관광재단","14개월 수장 공백에 공무원 ‘정거장’ 된 군산문화관광재단",1500,"ORIGINAL"],
    "bab8c3115baf02f607bf2639e687b07a": ["2026-11-02","https://www.news2day.co.kr/article/20261102500092","",150,"경북 의성문화원 인사 논란 확산…원장 아들·사무국장 모두 퇴사","경북 의성문화원 인사 논란 확산…원장 아들·사무국장 모두 퇴사",1100,"ORIGINAL"],
    "68cebe7ec70912aae341c9b251273d58": ["2026-11-02","https://www.kbmaeil.com/article/20261102500667","",170,"‘탁상행정이 부른 혈세 낭비’... 한국공항공사 울릉 사택 부지 국감서 철퇴","한국공항공사 60억원 넣은 울릉 사택 부지 무용지물, 국정감사서 된서리",1200,"ORIGINAL"],
    "5c9ba081c21b472ef4e1e030d0f49c6e": ["2026-11-09","https://www.jjan.kr/article/20261109500438","",269,"직함은 상임이사, 권한은 기관장…고창문화관광재단 청문회 회피","직함은 상임이사, 권한은 기관장…고창문화관광재단 청문회 미개최",1200,"ORIGINAL"],
}
HISTORICAL_REPAIR_MARKER = "body_repair_20261211"
HISTORICAL_REPAIR_BACKUP = "body_repair_20261211_previous"


def repair_normalized(text):
    return re.sub(r"\s+", "", str(text or ""))


def repair_old_content_present(old, new):
    """All old substantive text must be present, in original order.
    Whitespace is the only normalization; no fuzzy content substitution.
    """
    haystack = repair_normalized(new)
    needle = repair_normalized(old)
    if len(needle) < 80:
        return False
    if needle in haystack:
        return True
    paragraphs = [repair_normalized(p) for p in str(old).splitlines() if p.strip()]
    if not paragraphs or any(len(p) < 12 for p in paragraphs):
        return False
    pos = 0
    for p in paragraphs:
        start = haystack.find(p, pos)
        if start < 0:
            return False
        pos = start + len(p)
    return True


def repair_counts_nondecreasing(old, new):
    return all(int(new.get(k, 0) or 0) >= int(v or 0)
               for k, v in (old or {}).items())


def plan_historical_body_repair(article, target, result, *, reviewed=False):
    """Pure planner: identity, exact known titles, saved length and content
    overlap must all pass. Archive-only repairs never touch analysis fields.
    """
    day, original, naver, old_len, old_title, current_title, minimum, basis = target
    stamp = norm_time(article.get("api_pubdate"))
    if (not stamp or str(stamp.date()) != day or article.get("status") != "accepted"
            or article.get("content_basis") != basis
            or article.get("archive_body_status") != "수집 성공"
            or article.get("archive_body_source") != "원문"
            or article.get("original_url") != original
            or (article.get("naver_url") or "") != naver
            or repair_normalized(article.get("title_resolved") or article.get("api_title")) != repair_normalized(old_title)):
        return None, "STORED_IDENTITY_MISMATCH"
    old_archive = article.get("archive_body_text") or ""
    old_analysis = article.get("body_text_private") or ""
    new = (result.get("body") or "").strip()
    if len(old_archive) != old_len or not old_analysis:
        return None, "STORED_BODY_CHANGED"
    if (result.get("error") or not result.get("ok")
            or repair_normalized(result.get("title")) != repair_normalized(current_title)
            or not body_quality(result)[0] or len(new) < minimum
            or len(new) < 3 * old_len):
        return None, "SOURCE_NOT_VERIFIED"
    final = result.get("final_url") or ""
    same_url = canonical_article_url(final) == canonical_article_url(original)
    if reviewed:
        same_url = final == original or (original.startswith("http://") and final == "https://" + original[7:])
    if basis == "ORIGINAL" and (result.get("status_code") != 200 or not same_url):
        return None, "SOURCE_URL_MISMATCH"
    if not repair_old_content_present(old_archive, new):
        return None, "ARCHIVE_CONTENT_NOT_CONTAINED"
    analysis_changed = repair_normalized(old_analysis) != repair_normalized(new)
    if analysis_changed and (len(old_analysis) >= len(new)
            or not repair_old_content_present(old_analysis, new)):
        return None, "ANALYSIS_CONTENT_NOT_CONTAINED"
    checked = datetime.now(KST).isoformat()
    changes = {
        "archive_body_text": new,
        "archive_body_source": "네이버뉴스" if basis == "NAVER" else "원문",
        "archive_body_status": "수집 성공",
        "archive_body_error": "",
        "archive_body_checked_at": checked,
        "archive_body_provenance": "verified_historical_short_body_repair_20261211",
        "archive_version": ARCHIVE_VERSION,
    }
    if analysis_changed:
        counts = parser.target_phrase_counts(new)
        expressions = parser.secondary_counts(new)
        candidates = parser.subjectless_candidate_fields(new)
        groups = parser.subjectless_type_counts(new, expressions)
        if (article.get("secondary_taxonomy_version") != parser.SECONDARY_TAXONOMY_VERSION
                or article.get("subjectless_candidate_version") != candidates.get("subjectless_candidate_version")
                or not repair_counts_nondecreasing(article.get("phrase_counts"), counts)
                or not repair_counts_nondecreasing(parser.target_phrase_counts(old_analysis), counts)
                or not repair_counts_nondecreasing(article.get("secondary_expressions"), expressions)
                or not repair_counts_nondecreasing(article.get("subjectless_type_counts"), groups)
                or not repair_counts_nondecreasing(article.get("subjectless_candidate_counts"), candidates.get("subjectless_candidate_counts") or {})):
            return None, "ANALYSIS_VERSION_OR_COUNT_REGRESSION"
        changes.update({
            "body_text_private": new, "phrase_counts": counts,
            "phrase_count": sum(counts.values()),
            "phrase_contexts": result.get("phrase_contexts") or [],
            "secondary_expressions": expressions, "subjectless_type_counts": groups,
            **candidates,
        })
    changes[HISTORICAL_REPAIR_BACKUP] = {k: article[k] for k in changes if k in article}
    changes[HISTORICAL_REPAIR_MARKER] = {
        "at": checked, "analysis_changed": analysis_changed, "old_archive_chars": old_len,
        "new_chars": len(new), "old_analysis_chars": len(old_analysis),
        "old_title": old_title, "verified_source_title": current_title,
        "source_url": naver if basis == "NAVER" else original,
        "previously_absent_fields": [k for k in changes if k not in article and k != HISTORICAL_REPAIR_BACKUP],
    }
    return changes, "VERIFIED"


def reviewed_short_target(aid, day, article):
    """Opt-in only. Never take fetch URLs or titles from command arguments."""
    url = article.get("original_url") or ""
    old = article.get("archive_body_text") or ""
    title = article.get("title_resolved") or article.get("api_title") or ""
    stamp = norm_time(article.get("api_pubdate"))
    if (not re.fullmatch(
            r"https?://(?:www\.datanews\.co\.kr/news/article\.html\?no=[0-9]+"
            r"|www\.(?:metroseoul|asiatime)\.co\.kr/article/[0-9]+"
            r"|digitalchosun\.dizzo\.com/site/data/html_dir/[0-9]{4}/[0-9]{2}/[0-9]{2}/[0-9]+\.html)", url)
            or parser.doc_id(url) != aid or not stamp or str(stamp.date()) != day
            or not title or article.get("naver_url") or article.get("status") != "accepted"
            or article.get("content_basis") != "ORIGINAL" or article.get("archive_body_source") != "원문"
            or article.get("archive_body_status") != "수집 성공" or not 140 <= len(old) < 300
            or len(old.splitlines()) != 1 or old != article.get("body_text_private")):
        return None
    return (day, url, "", len(old), title, title, 700, "ORIGINAL")


def reviewed_short_plan(article, target, result, expected):
    """Bind approval to the exact old paragraph and reviewed full text."""
    old = article["archive_body_text"]
    new = (result.get("body") or "").strip()
    counts = parser.target_phrase_counts(new)
    if (old not in new.splitlines() or len(new.splitlines()) < 3
            or target[4] != result.get("title") or parser.target_phrase_counts(old) != counts
            or article.get("phrase_counts") != counts or article.get("phrase_count") != sum(counts.values())):
        return None, "REVIEW_TEXT_OR_COUNTS_CHANGED"
    digest = hashlib.sha256("\n".join((target[0],target[1],target[4],old,new)).encode()).hexdigest()
    if expected and digest != expected:
        return None, "REVIEW_FINGERPRINT_CHANGED"
    changes, reason = plan_historical_body_repair(article, target, result, reviewed=True)
    if not changes:
        return None, reason
    changes["archive_body_provenance"] = "reviewed_single_paragraph_repair"
    changes["reviewed_short_previous"] = changes.pop(HISTORICAL_REPAIR_BACKUP)
    changes["reviewed_short_repair"] = dict(changes.pop(HISTORICAL_REPAIR_MARKER), fingerprint=digest)
    return changes, reason


def reviewed_short_requests(entries, apply):
    requests = {}
    for entry in entries:
        match = re.fullmatch(r"([0-9a-f]{32}):([0-9]{4}-[0-9]{2}-[0-9]{2})(?::([0-9a-f]{64}))?", entry)
        if not match or match[1] in requests or (apply and not match[3]):
            raise ValueError("Expected a unique ID:YYYY-MM-DD and a dry-run digest for apply")
        requests[match[1]] = (date.fromisoformat(match[2]).isoformat(),match[3])
    return requests


def reviewed_sheet_matches(row, aid, day, article):
    cells = list(row) + [""] * 33
    previous = article.get("reviewed_short_previous") or {}
    current = article.get("archive_body_text") or ""
    return (cells[0] == cells[26] == aid and cells[1] == day
            and cells[6] == (article.get("title_resolved") or article.get("api_title"))
            and cells[16] == "ORIGINAL" and cells[18] == article.get("original_url") and not cells[19]
            and cells[21] and cells[21] in (current, previous.get("archive_body_text"))
            and cells[22:24] == ["원문","수집 성공"] and not any(cells[27:29])
            and cells[7:10]+cells[29:33] == [
                (article.get("phrase_counts") or {}).get(k) if k else article.get("phrase_count")
                for k in (*TARGET_PHRASE_LABELS[:2],None,*TARGET_PHRASE_LABELS[2:])])


def historical_update_fields(db, ref, snapshot, changes):
    # Never overwrite a concurrent collector update or create a missing doc.
    @firestore.transactional
    def apply(tx):
        current = ref.get(transaction=tx)
        if not current.exists or current.update_time != snapshot.update_time:
            return False
        tx.update(ref, changes)
        return True
    return apply(db.transaction())


def repair_historical_short_bodies(db, writer, apply, reviewed=None):
    """Explicit one-off operation under archive writer lease, resumable after
    a Sheets failure. Do not touch normal full/log heartbeats or other dates.
    """
    # --reviewed-short ID:YYYY-MM-DD prints a fingerprint on dry-run.
    # Add :FINGERPRINT to each entry on apply. Never include legacy targets.
    selected = reviewed_short_requests(reviewed or [], apply)
    targets = selected if reviewed is not None else HISTORICAL_BODY_TARGETS
    marker = "reviewed_short_repair" if selected else HISTORICAL_REPAIR_MARKER
    backup = "reviewed_short_previous" if selected else HISTORICAL_REPAIR_BACKUP
    keys = writer.keys(["기사 목록","일별 통계","언론사별","무주체형 표현"])
    article_keys = keys["기사 목록"]
    planned = {}
    repaired = {}
    for aid, target in targets.items():
        ref = db.collection("articles").document(aid)
        snap = ref.get()
        if not snap.exists or aid not in article_keys:
            print("HISTORICAL_REPAIR_SKIP", aid, "MISSING_DOCUMENT_OR_SHEET_ROW", flush=True)
            continue
        article = snap.to_dict() or {}
        if selected:
            row_index = article_keys[aid] + 1
            sheet = writer.api.values().get(spreadsheetId=writer.id,
                range=f"'기사 목록'!A{row_index}:AG{row_index}",valueRenderOption="UNFORMATTED_VALUE").execute()
            row = (sheet.get("values") or [[]])[0]
            if not reviewed_sheet_matches(row, aid, target[0], article):
                print("HISTORICAL_REPAIR_SKIP",aid,"SHEET_CONTENT_MISMATCH",flush=True)
                continue
        if article.get(marker):
            if selected and (not article.get(backup) or (apply and article[marker].get("fingerprint") != target[1])):
                print("HISTORICAL_REPAIR_SKIP",aid,"PRIOR_REPAIR_MISMATCH",flush=True)
                continue
            repaired[aid] = article
            print("HISTORICAL_REPAIR_ALREADY_APPLIED", aid, flush=True)
            continue
        if selected:
            target = reviewed_short_target(aid, target[0], article)
            if not target or article.get(backup):
                print("HISTORICAL_REPAIR_SKIP",aid,"INELIGIBLE_FOR_REVIEW",flush=True)
                continue
        source = target[2] if target[7] == "NAVER" else target[1]
        result = parser.parse_naver(source) if target[7] == "NAVER" else parser.parse_original(source)
        if selected:
            changes, reason = reviewed_short_plan(article,target,result,selected[aid][1])
        else:
            changes, reason = plan_historical_body_repair(article,target,result)
        if not changes:
            print("HISTORICAL_REPAIR_SKIP", aid, reason, flush=True)
            continue
        planned[aid] = (ref,snap,article,changes)
        details = changes[marker]
        if selected:
            details = {key:details[key] for key in ("old_archive_chars","new_chars","fingerprint")}
        print("HISTORICAL_REPAIR_PLAN", aid, json.dumps(details,ensure_ascii=False), flush=True)
    if not apply:
        print("HISTORICAL_REPAIR_DRY_RUN",len(planned),"already_applied",len(repaired),flush=True)
        return
    # Ensure all affected dates and publisher rows exist and agree with
    # current deduplicated accepted document counts before touching Firestore.
    pending = set(planned) | set(repaired)
    if not pending:
        print("HISTORICAL_REPAIR_NO_VERIFIED_TARGETS",flush=True)
        return
    dates = {date.fromisoformat(targets[i][0]) for i in pending}
    raw = scan_articles(db,dates)
    raw_by_id = {a["id"]:a for a in raw}
    aliases_doc = db.collection("site_config").document("publisher_aliases").get()
    aliases = (aliases_doc.to_dict() or {}).get("aliases",{}) if aliases_doc.exists else {}
    daily_counts = collections.Counter(a["_date"] for a in raw)
    publisher_counts = collections.Counter((a["_date"],basename(a)) for a in raw)
    for aid in list(pending):
        day = targets[aid][0]
        a = raw_by_id.get(aid)
        if a is None or day not in keys["일별 통계"] or day+"|"+basename(a) not in keys["언론사별"]:
            print("HISTORICAL_REPAIR_SKIP",aid,"AGGREGATE_IDENTITY_MISSING",flush=True)
            pending.remove(aid)
            continue
        daily_row = keys["일별 통계"][day]+1
        pub_row = keys["언론사별"][day+"|"+basename(a)]+1
        ranges = [f"'일별 통계'!A{daily_row}:B{daily_row}",f"'언론사별'!A{pub_row}:D{pub_row}"]
        rows = writer.api.values().batchGet(spreadsheetId=writer.id,ranges=ranges,valueRenderOption="UNFORMATTED_VALUE").execute().get("valueRanges",[])
        drow = rows[0].get("values",[[]])[0]
        prow = rows[1].get("values",[[]])[0]
        if (len(drow)<2 or len(prow)<4 or str(drow[0])!=day or str(prow[0])!=day
                or str(prow[1])!=basename(a) or int(drow[1])!=daily_counts[day]
                or int(prow[3])!=publisher_counts[(day,basename(a))]):
            print("HISTORICAL_REPAIR_SKIP",aid,"AGGREGATE_COUNT_MISMATCH",flush=True)
            pending.remove(aid)
    for aid in sorted(pending & set(planned)):
        ref,snap,a,changes = planned[aid]
        if historical_update_fields(db,ref,snap,changes):
            a.update(changes)
            repaired[aid] = a
            print("HISTORICAL_REPAIR_APPLIED",aid,flush=True)
        else:
            print("HISTORICAL_REPAIR_SKIP",aid,"CONCURRENT_UPDATE",flush=True)
    repaired = {i:a for i,a in repaired.items() if i in pending}
    if not repaired:
        return
    for aid,a in repaired.items():
        raw_by_id[aid].update(a)
    now = datetime.now(KST).isoformat()
    rows,_ = collect_rows(raw,aliases,now,0,read_only_bodies=True)
    changed = {i:a for i,a in repaired.items() if a[marker]["analysis_changed"]}
    changed_days = {targets[i][0] for i in changed}
    changed_publishers = {targets[i][0]+"|"+basename(a) for i,a in changed.items()}
    # Only expression terms whose counts changed are rewritten/inserted.
    changed_terms = set()
    for aid,a in changed.items():
        day = targets[aid][0]
        before = a[backup]
        for field,version in [("secondary_expressions","paper-table3-v2"),("subjectless_candidate_counts",CANDIDATE_VERSION)]:
            old = before.get(field) or {}
            new = a.get(field) or {}
            for term in set(old)|set(new):
                if old.get(term,0)!=new.get(term,0):
                    changed_terms.add("|".join((day,version,"셈이다" if term=="한 셈이다" else term)))
    # Preserve unrelated sheet cells and all original article metadata.
    requests = []
    expected = []
    def patch_columns(name,row,cols):
        idx = keys[name][str(row[KEY_COL[name]])]
        for start,end in cols:
            expected.append((f"'{name}'!{writer.col_name(start)}{idx+1}:{writer.col_name(end-1)}{idx+1}",[safe(v) for v in row[start:end]]))
            requests.append({"updateCells":{"range":{"sheetId":SHEET_HEADERS[name],"startRowIndex":idx,"endRowIndex":idx+1,"startColumnIndex":start,"endColumnIndex":end},"rows":[{"values":[value(v) for v in row[start:end]]}],"fields":"userEnteredValue"}})
    for row in rows["기사 목록"]:
        aid = str(row[0])
        if aid in repaired:
            cols = [(20,26),(27,29)]
            if aid in changed:
                cols += [(7,10),(17,18),(29,33)]
            patch_columns("기사 목록",row,cols)
    for row in rows["일별 통계"]:
        if row[0] in changed_days:
            patch_columns("일별 통계",row,[(6,10),(12,14),(15,27)])
    for row in rows["언론사별"]:
        if row[10] in changed_publishers:
            patch_columns("언론사별",row,[(5,10),(11,21)])
    new_terms = []
    for row in rows["무주체형 표현"]:
        if row[8] in changed_terms:
            if row[8] in keys["무주체형 표현"]:
                patch_columns("무주체형 표현",row,[(5,8)])
            else:
                new_terms.append(row)
    for start in range(0,len(requests),150):
        writer.write_batch_with_retry(requests[start:start+150],start//150+1,(len(requests)+149)//150)
    if new_terms:
        writer.write({"무주체형 표현":new_terms})
        term_keys=writer.keys(["무주체형 표현"])["무주체형 표현"]
        for row in new_terms:
            idx=term_keys[row[8]]+1
            expected.append((f"'무주체형 표현'!A{idx}:I{idx}",[safe(v) for v in row]))
    # Read back every changed range, including newly added expression rows.
    for offset in range(0,len(expected),50):
        group=expected[offset:offset+50]
        actual=writer.api.values().batchGet(spreadsheetId=writer.id,ranges=[x[0] for x in group],valueRenderOption="UNFORMATTED_VALUE").execute().get("valueRanges",[])
        if len(actual)!=len(group):
            raise RuntimeError("HISTORICAL_REPAIR_READBACK_RANGE_COUNT")
        for (range_name,wanted),response in zip(group,actual):
            got=(response.get("values") or [[]])[0]
            got=got+[""]*(len(wanted)-len(got))
            if got!=wanted:
                raise RuntimeError("HISTORICAL_REPAIR_READBACK_MISMATCH:"+range_name)
    print("HISTORICAL_REPAIR_SHEETS_OK",json.dumps({"article_ids":sorted(repaired),"analysis_changed":sorted(changed),"archive_only":sorted(set(repaired)-set(changed)),"changed_days":sorted(changed_days),"cell_range_updates":len(requests),"new_expression_rows":len(new_terms)},ensure_ascii=False),flush=True)


def scan_articles(db,dates):
    start=min(dates)
    stream=db.collection("articles").order_by("api_pubdate",direction=firestore.Query.DESCENDING).stream()
    rows=[]
    for snap in stream:
        doc=snap.to_dict() or {}
        d=norm_time(doc.get("api_pubdate"))
        if d is not None and d.date()<start:break
        if not d or d.date() not in dates or doc.get("status")!="accepted":continue
        doc["id"]=snap.id
        doc["_date"]=str(d.date())
        rows.append(doc)
    return unique_articles(rows)

def scan_runs(db,mode,dates):
    cap=120 if mode=="logs" else 2000
    start=min(dates)
    rows=[]
    stream=db.collection("collector_runs").order_by("started_at",direction=firestore.Query.DESCENDING).limit(cap).stream()
    for snap in stream:
        obj=snap.to_dict() or {}
        stamp=norm_time(obj.get("started_at"))
        if stamp and stamp.date()<start:break
        if stamp and stamp.date() in dates:
            obj["id"]=snap.id
            rows.append(obj)
    return rows

def collect_rows(articles,aliases,now,max_fetch,read_only_bodies=False):
    out={name:[] for name in SHEET_HEADERS}
    bydate=collections.defaultdict(list)
    for a in articles:bydate[a["_date"]].append(a)
    new_fetches=0
    for day,group in sorted(bydate.items()):
        publ=collections.defaultdict(list)
        pub_reporter=collections.Counter()
        topics=collections.Counter()
        secondary=collections.Counter()
        secondary_docs=collections.Counter()
        candidates=collections.Counter()
        candidate_docs=collections.Counter()
        n_exclusive=0
        n_primary=0
        n_additional=0
        phrase1=0
        phrase2=0
        new_phrase_articles=collections.Counter()
        new_phrase_occurrences=collections.Counter()
        new_only_articles=0
        all_reporters=set()
        ai_done=0
        for a in group:
            src=basename(a);label=display_name(a,aliases)
            publ[(src,label)].append(a)
            names=reporters(a)
            all_reporters.update((label,r) for r in names)
            for reporter in names:pub_reporter[(src,label,reporter)]+=1
            counts=phrase_counts(a)
            c1=counts["취재를 종합하면"]
            c2=counts["본지 취재 결과"]
            n_primary+=c1>0
            n_additional+=c2>0
            phrase1+=c1;phrase2+=c2
            new_only_articles+=only_new_target_phrases(counts)
            # Never reuse the publisher display 'label' for phrase labels:
            # it is needed unchanged in the article archive row below.
            for phrase_label in NEW_TARGET_PHRASE_LABELS:
                n=counts[phrase_label]
                new_phrase_articles[phrase_label]+=bool(n)
                new_phrase_occurrences[phrase_label]+=n
            exclusive=bool(a.get("is_exclusive_strict"))
            n_exclusive+=exclusive
            if a.get("taxonomy_version")=="0.3" and a.get("category_secondary"):
                ai_done+=1
                topics[(a.get("category_primary") or "기타",a.get("category_secondary") or "",a.get("category_tertiary") or "")]+=1
            if a.get("secondary_taxonomy_version")=="paper-table3-v2":
                for term,count in (a.get("secondary_expressions") or {}).items():
                    term="셈이다" if term=="한 셈이다" else term
                    n=int(count or 0)
                    if n>0:secondary[term]+=n;secondary_docs[term]+=1
            if a.get("subjectless_candidate_version")==CANDIDATE_VERSION:
                for term,count in (a.get("subjectless_candidate_counts") or {}).items():
                    if term not in CANDIDATE_SUBTYPE:continue
                    n=max(0,int(count or 0))
                    if n>0:candidates[term]+=n;candidate_docs[term]+=1
            body=a.get("archive_body_text") if a.get("archive_body_status")=="수집 성공" else None
            if body:
                body=body.strip()
                source=a.get("archive_body_source") or ""
                status="수집 성공";error="";checked=a.get("archive_body_checked_at") or ""
            elif read_only_bodies:
                body="수집 대기";source="";status="수집 대기";error="";checked=""
            else:
                # A cached, verified body needs no HTTP and must not consume
                # the per-execution network budget. This prevents the archive
                # backlog from growing faster than the 100-article HTTP cap.
                requires_http=archive_body_needs_network(a)
                if not requires_http or new_fetches<max_fetch:
                    body,source,status,error,checked=archive_body(a,DB)
                    new_fetches+=int(requires_http)
                else:
                    body="수집 대기";source="";status="수집 대기"
                    error="이번 실행 본문 확인 한도";checked=""
            chunks=body_parts(body)
            if chunks is None:
                chunks=["수집 실패","",""]
                source=""
                status="수집 실패";error="SHEETS_LENGTH_LIMIT"
            p1,p2,p3=chunks
            excerpt=(a.get("phrase_contexts") or [{}])[0]
            if not isinstance(excerpt,dict):excerpt={}
            original=a.get("title_resolved") or a.get("title_original") or a.get("api_title") or ""
            row=[
                a["id"],day,a.get("api_pubdate") or "",src,label,", ".join(names),
                original,c1,c2,sum(counts.values()),exclusive,a.get("category_primary") or "",
                a.get("category_secondary") or "",a.get("category_tertiary") or "",
                a.get("taxonomy_version") or "",a.get("secondary_taxonomy_version") or "",
                a.get("content_basis") or a.get("final_source") or "",excerpt.get("text") or "",
                a.get("original_url") or "",a.get("naver_url") or "",now,
                p1,source,status,error,checked,a["id"],p2,p3,
                *(counts[label] for label in NEW_TARGET_PHRASE_LABELS),
            ]
            out["기사 목록"].append(row)
        out["일별 통계"].append([
            day,len(group),len(set(k[1] for k in publ)),len(all_reporters),
            n_exclusive,round(n_exclusive/len(group),5),n_primary,n_additional,
            phrase1,phrase2,ai_done,len(group)-ai_done,sum(secondary.values()),now,day,
            *(new_phrase_articles[label] for label in NEW_TARGET_PHRASE_LABELS),
            *(new_phrase_occurrences[label] for label in NEW_TARGET_PHRASE_LABELS),
            phrase1+phrase2+sum(new_phrase_occurrences.values()),
            new_only_articles,sum(candidates.values()),
            sum(secondary.values())+sum(candidates.values()),
        ])
        for (src,label),a_list in sorted(publ.items()):
            c=[phrase_counts(a) for a in a_list]
            out["언론사별"].append([
                day,src,label,len(a_list),sum(bool(a.get("is_exclusive_strict")) for a in a_list),
                sum(x["취재를 종합하면"]>0 for x in c),
                sum(x["본지 취재 결과"]>0 for x in c),
                sum(x["취재를 종합하면"] for x in c),
                sum(x["본지 취재 결과"] for x in c),
                now,day+"|"+src,
                *(sum(x[label]>0 for x in c) for label in NEW_TARGET_PHRASE_LABELS),
                *(sum(x[label] for x in c) for label in NEW_TARGET_PHRASE_LABELS),
                sum(sum(x.values()) for x in c),
                sum(only_new_target_phrases(x) for x in c),
            ])
        for (src,label,reporter),n in sorted(pub_reporter.items()):
            out["기자별"].append([day,src,label,reporter,n,now,day+"|"+src+"|"+reporter])
        for (first,second,third),n in sorted(topics.items()):
            key="|".join((day,"0.3",first,second,third))
            out["주제별"].append([day,"0.3",first,second,third,n,now,key])
        rules={term:(major,sub) for major,sub,term,*_ in parser.SUBJECTLESS_RULES+parser.SUBJECTLESS_OTHER_RULES}
        for term,n in sorted(secondary.items()):
            major,sub=rules.get(term,("기타","기타"))
            key="|".join((day,"paper-table3-v2",term))
            out["무주체형 표현"].append([day,"paper-table3-v2",major,sub,term,n,secondary_docs[term],now,key])
        # Store exploratory lexical candidates under their own version in the
        # existing research archive. Do not add them to paper-derived totals.
        for term,n in sorted(candidates.items()):
            sub=CANDIDATE_SUBTYPE[term]
            key="|".join((day,CANDIDATE_VERSION,term))
            out["무주체형 표현"].append([
                day,CANDIDATE_VERSION,"출처소거형",sub,term,
                n,candidate_docs[term],now,key,
            ])
    return out,new_fetches

def collect_run_rows(runs,now):
    out={"30분 수집 로그":[],"언론사 수집 진단":[]}
    for run in runs:
        rid=run["id"]
        errors=run.get("errors") or {}
        entries=run.get("rejected_examples") or []
        out["30분 수집 로그"].append([
            rid,run.get("target_date") or "",run.get("started_at") or "",
            run.get("finished_at") or "",run.get("candidates") or 0,run.get("accepted") or 0,
            run.get("new_accepted") or 0,run.get("existing_accepted") or 0,
            run.get("rejected") or 0,run.get("original_success") or 0,
            run.get("naver_fallback") or 0,run.get("naver_preferred_diff") or 0,
            errors,len(entries),("실패" if run.get("state") == "failed" else
                                  "완료" if run.get("finished_at") else "미완료"),
            now,rid,
            *(run.get(k) if run.get(k) is not None else ""
              for k in ("first_excluded", "repeat_excluded", "recovered")),
        ])
        diagnostics=run.get("domain_diagnostics") or {}
        if not diagnostics:
            for example in entries:
                host=example.get("domain") or "미확인"
                row=diagnostics.setdefault(host,{"seen":0,"accepted":0,"rejected":0,"original_errors":0,"naver_errors":0,"errors":{},"examples":[]})
                row["rejected"]+=1
                row["seen"]+=1
                row["examples"].append(str(example.get("title") or "")[:70])
                for kind,key in [("original_error","original_errors"),("naver_error","naver_errors")]:
                    e=example.get(kind)
                    if e:
                        row[key]+=1
                        row["errors"][kind+":"+str(e)]=row["errors"].get(kind+":"+str(e),0)+1
            basis="과거 로그 예시(전체 실패 기사 아님)"
        else:
            basis="전체 후보 도메인 진단"
        for host,v in sorted(diagnostics.items()):
            key=rid+"|"+host
            out["언론사 수집 진단"].append([
                rid,run.get("started_at") or "",host,v.get("seen") or 0,
                v.get("accepted") or 0,v.get("rejected") or 0,
                v.get("original_errors") or 0,v.get("naver_errors") or 0,
                v.get("errors") or {}, "; ".join((v.get("examples") or [])[:3])[:1200],
                basis,now,key,
                *(v.get(k) if v.get(k) is not None else ""
                  for k in ("first_excluded", "repeat_excluded", "recovered")),
            ])
    return out

def include_pending_feedback(db, rows):
    """Retry submissions which the public API could not confirm in Sheets."""
    refs = []
    incoming = []
    for snap in db.collection("visitor_feedback").where("status", "==", "pending").limit(100).stream():
        record = snap.to_dict() or {}
        message = record.get("message")
        if not isinstance(message, str) or not message.strip() or len(message) > 3000:
            continue
        incoming.append([snap.id, record.get("submitted_at", ""), message, "", ""])
        refs.append(snap.reference)
    rows["의견 보내기"] = incoming
    return refs


def mark_feedback_delivered(refs):
    for ref in refs:
        ref.update({"status": "saved", "reconciled_at": datetime.now(KST).isoformat()})


class SheetWriter:
    def __init__(self,sheet_id):
        creds,_=google.auth.default(scopes=["https://www.googleapis.com/auth/spreadsheets"])
        self.api=build("sheets","v4",credentials=creds,cache_discovery=False).spreadsheets()
        self.id=sheet_id
        self._last_write_attempt=None
        self.article_url_keys={}
        meta=self.api.get(spreadsheetId=self.id,fields="sheets(properties(sheetId,title,gridProperties(rowCount)))").execute()
        self.grids={s["properties"]["title"]:s["properties"]["gridProperties"]["rowCount"] for s in meta["sheets"]}

    def keys(self,names):
        letters=lambda i:"" if i<0 else self.col_name(i)
        ranges=["'"+name.replace("'","''")+"'!"+letters(KEY_COL[name])+"2:"+letters(KEY_COL[name])
                for name in names]
        values=self.api.values().batchGet(spreadsheetId=self.id,ranges=ranges,valueRenderOption="UNFORMATTED_VALUE").execute()
        existing={}
        for name,v in zip(names,values.get("valueRanges") or []):
            mapping={}
            for row_index,row in enumerate(v.get("values") or [],start=1):
                if row and str(row[0]).strip():mapping[str(row[0])]=row_index
            existing[name]=mapping
        # Historic article IDs differ only because Nocut UTM parameters were
        # hashed. Match on semantic identity too, so a corrected ID updates
        # the existing row instead of being appended again.
        if "기사 목록" in names:
            links=self.api.values().get(
                spreadsheetId=self.id,range="'기사 목록'!S2:S",
                valueRenderOption="UNFORMATTED_VALUE"
            ).execute().get("values") or []
            for pos,row in enumerate(links,start=1):
                if not row or not row[0]:
                    continue
                key=canonical_article_url(row[0])
                if key:
                    self.article_url_keys.setdefault(key,pos)
        return existing

    @staticmethod
    def col_name(index):
        s="";index+=1
        while index:
            index,rem=divmod(index-1,26)
            s=chr(65+rem)+s
        return s

    def write_batch_with_retry(self,batch,number,total):
        """Retry only definitive Sheets quota rejections; never replay an
        ambiguous 5xx for appendCells (which could append twice)."""
        for attempt in range(SHEETS_MAX_RATE_LIMIT_RETRIES+1):
            if self._last_write_attempt is not None:
                remaining=SHEETS_MIN_WRITE_INTERVAL_SECONDS-(time.monotonic()-self._last_write_attempt)
                if remaining>0:
                    time.sleep(remaining)
            self._last_write_attempt=time.monotonic()
            try:
                self.api.batchUpdate(spreadsheetId=self.id,body={"requests":batch}).execute()
                print(f"[SHEETS] batch {number}/{total}, operations={len(batch)}, "
                      f"quota_retries={attempt}",flush=True)
                return
            except HttpError as exc:
                code=int(getattr(getattr(exc,"resp",None),"status",0))
                if code!=429 or attempt>=SHEETS_MAX_RATE_LIMIT_RETRIES:
                    raise
                backoff=min(120.0,5.0*(2**attempt))+random.uniform(0.0,2.0)
                print(f"[SHEETS] quota 429, batch={number}/{total}, "
                      f"retry={attempt+1}/{SHEETS_MAX_RATE_LIMIT_RETRIES}, "
                      f"sleep={backoff:.1f}s",flush=True)
                time.sleep(backoff)

    def write(self,out):
        names=[name for name,rows in out.items() if rows]
        if not names:return 0
        existing=self.keys(names)
        requests=[];n=0
        for name in names:
            rows=out[name];sid=SHEET_HEADERS[name];index=existing[name]
            maxrow=max(index.values(),default=0)+1  # sheet coordinates: data starts at rowIndex=1
            appended=[];updated=[]
            for row in rows:
                key=str(row[KEY_COL[name]])
                canonical = (canonical_article_url(row[18])
                             if name == "기사 목록" and len(row)>18 else "")
                matching_row = (index.get(key) if key in index
                                else self.article_url_keys.get(canonical) if canonical else None)
                if matching_row is not None:
                    if name == "의견 보내기":
                        # Never overwrite mail alert timestamps or private notes.
                        continue
                    updated.append((matching_row,row))
                else:
                    appended.append(row)
            required=maxrow+len(appended)
            capacity=self.grids.get(name,1000)
            if required>capacity:
                growth=max(required-capacity,1000)
                requests.append({"appendDimension":{"sheetId":sid,"dimension":"ROWS","length":growth}})
                self.grids[name]=capacity+growth
            for idx,row in updated:
                requests.append({"updateCells":{"start":{"sheetId":sid,"rowIndex":idx,"columnIndex":0},
                  "rows":[{"values":[value(v) for v in row]}],"fields":"userEnteredValue"}})
                n+=1
            if appended:
                requests.append({"appendCells":{"sheetId":sid,
                  "rows":[{"values":[value(v) for v in row]} for row in appended],
                  "fields":"userEnteredValue"}})
                n+=len(appended)
        # One batchUpdate is one Sheets write quota unit, but full 14-day
        # synchronizations can produce dozens of batches. Pace them to stay
        # below the per-user 60/min limit; retry a rejected 429 with backoff.
        total=(len(requests)+149)//150
        for start in range(0,len(requests),150):
            batch=requests[start:start+150]
            self.write_batch_with_retry(batch,start//150+1,total)
        return n

def publish_daily_article_counts(db, articles, dates, checked_at):
    """Materialize exact unique accepted totals for a fast 14-day public chart.

    The input has already been deduplicated and filtered by scan_articles().
    Publish only after the Sheets archive update succeeds, preserving the
    private daily archive as the authoritative research record.
    """
    daily = collections.Counter(a["_date"] for a in articles)
    batch = db.batch()
    for day in sorted(dates):
        batch.set(
            db.collection("daily_article_counts").document(str(day)),
            {"count": int(daily[str(day)]),
             "version": "unique-accepted-v1",
             "source": "archive_scan_unique_accepted",
             "updated_at": checked_at},
            merge=True,
        )
    batch.commit()


def ranking_source_name(article):
    """Match the API's raw publisher identity, before display aliases."""
    raw = article.get("publisher_original")
    if not raw:
        raw = (urlparse(article.get("original_url") or "").hostname or "").lower().removeprefix("www.")
    raw = re.sub(r"\s+", " ", str(raw or "")).strip() or "미확인"
    if raw.casefold() in ("m.sports.naver.com", "네이버 스포츠", "네이버스포츠", "미확인"):
        parsed=urlparse(article.get("original_url") or article.get("naver_url") or "")
        if parsed.hostname=="m.sports.naver.com" and re.fullmatch(r"/[a-z0-9_-]+/article/065/[0-9]+/?",parsed.path):
            return "m.sports.naver.com/065"
    return raw


def publish_daily_ranking_summaries(db, articles, dates, checked_at):
    """Uncapped accepted, canonical-unique rankings, keyed by calendar day.

    Keep original publisher names and byline strings, so display aliases and
    reporter-name validation can be applied dynamically by the public API.
    This corpus is scan_articles()'s same deduplicated source as the Sheets
    article archive. No articles, bylines or aliases are rewritten.
    """
    grouped = collections.defaultdict(list)
    for article in articles:
        grouped[article["_date"]].append(article)

    batch = db.batch()
    for day in sorted(dates):
        daily_articles = grouped[str(day)]
        publisher_counts = collections.Counter()
        byline_counts = collections.Counter()
        for article in daily_articles:
            raw_publisher = ranking_source_name(article)
            publisher_counts[raw_publisher] += 1
            raw_byline = str(article.get("reporters_resolved") or
                             article.get("reporters_original") or "").strip()
            if raw_byline:
                byline_counts[(raw_publisher, raw_byline)] += 1

        payload = {
            "version": "raw-publisher-byline-v1",
            "date": str(day),
            "article_count": len(daily_articles),
            "publisher_counts": [
                {"publisher_original": name, "count": count}
                for name, count in sorted(publisher_counts.items())
            ],
            "byline_counts": [
                {"publisher_original": pub, "byline": byline, "count": count}
                for (pub, byline), count in sorted(byline_counts.items())
            ],
            "source": "archive_scan_unique_accepted",
            "updated_at": checked_at,
        }
        # Firestore document limit is 1 MiB; fail explicitly rather than
        # publishing a truncated leaderboard if unusually large.
        if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > 900_000:
            raise ValueError("RANKING_SUMMARY_TOO_LARGE:" + str(day))
        batch.set(db.collection("daily_ranking_summaries").document(str(day)),
                  payload, merge=False)
    batch.commit()


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--mode",choices=["full","logs","repair-short"],default="full")
    ap.add_argument("--repair-apply",action="store_true")
    ap.add_argument("--reviewed-short",action="append",metavar="ID:DATE[:DIGEST]",
                    help="Only the named single-paragraph originals, repeat once per article. Apply requires a dry-run digest.")
    ap.add_argument("--days",type=int,default=7)
    args=ap.parse_args()
    if (args.repair_apply or args.reviewed_short) and args.mode!="repair-short":
        ap.error("--repair-apply and --reviewed-short require --mode repair-short")
    now=datetime.now(KST)
    dates={now.date()-timedelta(days=i) for i in range(max(1,min(args.days,90)))}
    global DB
    DB=firestore.Client(project=PROJECT_ID)
    now_iso=now.isoformat()
    writer=SheetWriter(SHEET_ID)
    if args.mode=="repair-short":
        repair_historical_short_bodies(DB,writer,args.repair_apply,args.reviewed_short)
        return
    run_rows=collect_run_rows(scan_runs(DB,args.mode,dates),now_iso)
    pending_refs=include_pending_feedback(DB,run_rows)
    if args.mode=="logs":
        written=writer.write(run_rows)
        mark_feedback_delivered(pending_refs)
        print(json.dumps({"mode":"logs","rows_written":written,"runs":len(run_rows["30분 수집 로그"])}))
        return
    raw=scan_articles(DB,dates)
    repair_known_prime_short_bodies(raw,DB)
    aliases_doc=DB.collection("site_config").document("publisher_aliases").get()
    aliases=(aliases_doc.to_dict() or {}).get("aliases",{}) if aliases_doc.exists else {}
    out,count=collect_rows(raw,aliases,now_iso,MAX_ARTICLE_FETCH)
    out.update(run_rows)
    try:
        written=writer.write(out)
        publish_daily_article_counts(DB,raw,dates,now_iso)
        publish_daily_ranking_summaries(DB,raw,dates,now_iso)
        mark_feedback_delivered(pending_refs)
        status="성공"
        detail="정상 완료"
    except Exception as exc:
        written=0;status="실패";detail=str(exc)[:350]
        raise
    finally:
        if status=="성공":
            writer.write({"동기화 기록":[[
                str(now.date()),now_iso,len(raw),written,status,detail,ARCHIVE_VERSION,
                now_iso,
            ]]})
    print(json.dumps({"mode":"full","articles":len(raw),"body_attempts":count,"rows_written":written,
        "runs":len(run_rows["30분 수집 로그"]),"status":status},ensure_ascii=False))

def record_run_status(mode,status,detail):
    """Operational status in private Firestore, independent of log-viewer IAM."""
    db=firestore.Client(project=PROJECT_ID)
    db.collection("archive_status").document(mode).set({
        "mode":mode,"status":status,
        "detail":str(detail)[:300],
        "updated_at":datetime.now(KST).isoformat(),
        "archive_version":ARCHIVE_VERSION,
    },merge=True)


if __name__=="__main__":
    import sys
    mode=(sys.argv[sys.argv.index("--mode")+1] if "--mode" in sys.argv and sys.argv.index("--mode")+1<len(sys.argv) else "full")
    try:
        main()
        record_run_status(mode,"success","Completed")
    except Exception as exc:
        try:
            record_run_status(mode,"failure",type(exc).__name__+": "+str(exc))
        except Exception:
            pass
        raise
