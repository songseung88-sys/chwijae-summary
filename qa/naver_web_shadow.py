"""One-process read-only rehearsal. No production client, datastore or API credentials.

Use the exact collector functions. Substitute the candidate source, cached parser
responses and an in-memory sink in this QA process only. Never log article content.
"""
from collections import Counter
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta
import io
import ipaddress
import hashlib
import os
import re
import socket
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup
import requests

from collector import main as collector
from naver_web.adapter import HEADER_RULES, header_reporters, labeled_time, prepare, timestamp
from naver_web.article_dom import ROOTS, refine_article
from naver_web.core import AccessRestricted, KST, SearchError, naver_id, original_key
from naver_web.content import confirmed_absence, publisher_link, resolve_sources, selection, status, usable
from naver_web.publisher import DENIALS, RUNNER_RESTRICTIONS, publisher_key, publisher_signal, same_article
from qa.test_collector_run_reliability import FakeDB


RENDER_HEADERS = {
    "kukinews.com": ".view-header .publishDate",
    "chosun.com": ".article-dateline .inputDate",
    "biz.chosun.com": ".article-dateline .inputDate",
}
BYLINE_HEADERS = {"dailymedi.com": "#reporterBox .report"}
PORTAL_GATES = {"nid.naver.com": "login", "captcha.naver.com": "captcha"}


def portal_signal(response):
    """Inspect a received response, never request a challenge or follow a login."""
    host = urlsplit(response.url).hostname
    if response.status_code in DENIALS:
        return f"http_{response.status_code}"
    if host in PORTAL_GATES:
        return PORTAL_GATES[host]
    if response.is_redirect:
        target = urlsplit(urljoin(response.url, response.headers["Location"])).hostname
        if target in PORTAL_GATES:
            return PORTAL_GATES[target]
    reference = b"captcha.naver.com" in response.content[:20000].lower()
    if response.status_code == 200:
        soup = BeautifulSoup(response.content, "html.parser")
        if soup.select_one('iframe[src*="captcha" i], input[name="captcha" i], '
                           'form[action*="captcha" i], img[src*="captcha.naver.com" i]'):
            return "captcha"
        if soup.select_one('form[action*="nid.naver.com" i] input[type="password" i]'):
            return "login"
        # Inspect notices outside the article. An article can itself report
        # on bot protection, and ordinary pages can load a shared script.
        article = soup.select_one("#dic_area") or soup.select_one("#newsct_article")
        valid_text = False
        if article is not None:
            article.extract()
            valid_text = bool(naver_id(response.url) and len(article.get_text(" ", strip=True)) >= 140)
        if re.search(r"자동입력 방지|비정상적인 접근|서비스 이용이 제한|접근이 제한|"
                     r"자동화된 요청|unusual traffic|access denied", soup.get_text(" ", strip=True)[:1200], re.I):
            return "restriction_notice"
        if valid_text:
            return ""
    return "captcha_reference" if reference else ""


def host_key(host):
    return hashlib.sha256(host.lower().removeprefix("www.").encode()).hexdigest()[:32]


def publisher_author(soup, url):
    """Fill a missing byline only when two article-specific signals agree."""
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    if host not in {"newsis.com", "bloter.net", "dailymedi.com", "dynews.co.kr",
                    "babytimes.co.kr", "headlinejeju.co.kr"}:
        return ""

    def single(selector):
        values = {(tag.get("content") or "").strip() for tag in soup.select(selector)}
        return values.pop() if len(values) == 1 else ""

    if single('meta[property="og:url"]') != original_key(url):
        return ""
    if host == "newsis.com":
        data = collector.news_jsonld(soup)
        authors = data.get("author")
        if (data.get("url") != original_key(url) or not isinstance(authors, list)
                or len(authors) != 1 or not isinstance(authors[0], dict)
                or authors[0].get("@type") != "Person"):
            return ""
        # The role "인턴" can otherwise be mistaken for a two-letter name.
        match = re.fullmatch(r"([가-힣]{2,4})\s+인턴", str(authors[0].get("name", "")))
        article = soup.select_one(".viewer > article")
        if not match or not article:
            return ""
        name = match[1]
        lead = " ".join(article.stripped_strings)[:600]
        if not re.search(r"\[[^\[\]]{1,20}=뉴시스\]\s*" + name + r"\s+인턴\s*기자\s*=", lead):
            return ""
    elif host == "bloter.net":
        signature = single('meta[property="og:article:author"]')
        match = re.fullmatch(r"([가-힣]{2,4})\s+[가-힣]{1,8}부장(?:\(부국장\))?", signature)
        lines = soup.select("header.article-view-header ul.infomation > li")
        if not match or not any(" ".join(tag.stripped_strings) == "기자명 " + signature for tag in lines):
            return ""
        name = match[1]
    elif host in {"dynews.co.kr", "babytimes.co.kr", "headlinejeju.co.kr"}:
        signature = single('meta[property="og:article:author"]')
        if not signature or signature != single('meta[name="twitter:creator"]'):
            return ""
        if host == "dynews.co.kr":
            selector = "header.article-view-header ul.infomation > li:first-child"
            credit = "기자명 " + signature
            match = re.fullmatch(r"([가-힣]{2,4})(?:\s+기자)?", signature)
        else:
            selector = "header.article-view-header .info-text ul.no-bullet > li:first-child"
            credit = signature
            match = re.fullmatch(r"([가-힣]{2,4})\s+(?:대기자|기자)", signature)
        lines = soup.select(selector)
        if not match or len(lines) != 1:
            return ""
        shown = " ".join(lines[0].stripped_strings)
        if re.sub(r"\s+[\w.+-]+@[\w.-]+$", "", shown) != credit:
            return ""
        name = match[1]
    else:
        name = single('meta[property="og:article:author"]')
        if name != single('meta[name="twitter:creator"]'):
            return ""
    if (not re.fullmatch("[가-힣]{2,4}", name) or name.endswith("팀")
            or name in {"인턴", "취재", "사진", "기자", "편집부", "편집국", "관리자", "뉴시스", "블로터",
                        "데일리메디", "동양일보", "공동", "대기자", "제보", "광고"}):
        return ""
    return name


def restore_medigate_paragraphs(soup, parsed):
    """Replace a flattened share field only when the visible article is the same text."""
    nodes = soup.select(".bbs_view_wrap .content_print .contarea")
    if len(nodes) != 1 or not parsed.get("body") or not collector.suspicious_context(parsed):
        return
    for br in nodes[0].select("br"):
        br.replace_with("\n")
    parts = [collector.clean_text(line) for line in nodes[0].get_text().splitlines()]
    parts = [line for line in parts if line]
    if " ".join(parts) != parsed["body"]:
        return
    body = "\n".join(parts)
    contexts = collector.phrase_contexts(parts)
    if (collector.target_phrase_counts(body) == parsed.get("phrase_counts")
            and not collector.suspicious_context({"phrase_contexts": contexts})):
        parsed.update(body=body, paragraphs=parts, phrase_contexts=contexts,
                      secondary=collector.secondary_counts(body))


def portal_metadata(soup, url):
    """Allow author and clock metadata only for the current identified article."""
    data = collector.news_jsonld(soup)
    article_id = naver_id(url)
    if not article_id:
        return "", None
    entity = data.get("mainEntityOfPage")
    if isinstance(entity, dict):
        entity = entity.get("@id")
    ids = [x for x in (data.get("url"), entity) if isinstance(x, str) and x]
    try:
        matches_article = ids and all(naver_id(candidate) == article_id for candidate in ids)
    except ValueError:
        return "", None
    if not matches_article:
        return "", None
    raw = data.get("author")
    authors = raw if isinstance(raw, list) else [raw]
    names = []
    for author in authors:
        if not isinstance(author, dict) or author.get("@type") != "Person":
            continue
        match = re.fullmatch(r"([가-힣]{2,4}?)(?:\s*기자)?", str(author.get("name") or "").strip())
        if match and match[1] not in ("편집국", "편집부", "취재", "사진", "기자") and not match[1].endswith("팀"):
            names.append(match[1])
    return ", ".join(dict.fromkeys(names)), data.get("datePublished")


class PublicSession(requests.Session):
    """Restrict parser requests, including redirects, to the public web."""
    def __init__(self):
        super().__init__()
        self.headers.update(collector.session.headers)
        self.trust_env = False
        self.responses = []
        self.blocked = False
        self.signal = "unknown"
        self.stack = ExitStack()
        self.browser = None
        self.rendered = Counter()
        self.restricted_hosts = set(RUNNER_RESTRICTIONS) if os.getenv("GITHUB_ACTIONS") == "true" else set()
        self.restricted_keys = set()
        self.restricted = False
        self.hooks["response"].append(self.observe)

    def publisher_restricted(self, host):
        self.restricted_hosts.add(host.removeprefix("www."))
        self.restricted_keys.add(host_key(host))
        self.restricted = True
        raise requests.RequestException("publisher access restricted")

    def portal_restricted(self, signal):
        self.blocked = True
        self.signal = signal
        raise requests.RequestException("access restricted")

    def close(self):
        self.stack.close()
        super().close()

    def rendered_response(self, url, host):
        """Read a JS publisher header and article together in one ordinary page view."""
        from playwright.sync_api import Error, TimeoutError, sync_playwright
        if not self.browser:
            pw = self.stack.enter_context(sync_playwright())
            self.browser = self.stack.enter_context(pw.chromium.launch())
        page = self.browser.new_page(locale="ko-KR", timezone_id="Asia/Seoul")

        def stop(signal):
            self.rendered["restricted"] += 1
            target = urlsplit(page.url).hostname or ""
            if target == "naver.com" or target.endswith(".naver.com"):
                self.portal_restricted(signal)
            self.publisher_restricted(host)

        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=20000)
            destination = (urlsplit(page.url).hostname or "").removeprefix("www.")
            if response and response.status in DENIALS:
                stop(f"http_{response.status}")
            if destination in PORTAL_GATES:
                stop(PORTAL_GATES[destination])
            if not response or destination != host:
                self.rendered["unexpected_page"] += 1
                raise requests.RequestException("publisher redirect")
            if response.status == 200:
                try:
                    page.locator(BYLINE_HEADERS.get(host) or RENDER_HEADERS[host]).first.wait_for(
                        state="visible", timeout=5000)
                    self.rendered["header"] += 1
                except TimeoutError:
                    self.rendered["no_header"] += 1
                if page.locator('iframe[src*="captcha"], input[name=captcha]').first.is_visible():
                    stop("captcha")
            result = requests.Response()
            result.status_code = response.status
            result.url = page.url
            result.encoding = "utf-8"
            result._content = page.content().encode("utf-8")
            self.observe(result)
            return result
        except Error as exc:
            self.rendered["load_failure"] += 1
            raise requests.RequestException("publisher page load failed") from exc
        finally:
            page.close()

    def send(self, request, **kwargs):
        u = urlsplit(request.url)
        host = u.hostname or ""
        if (request.method != "GET" or u.scheme not in ("http", "https")
                or u.port not in (None, 80, 443) or u.username or u.password
                or host.endswith((".googleapis.com", ".ntruss.com", ".internal"))
                or host in ("search.naver.com", "metadata.google.internal")
                or self.blocked):
            raise requests.RequestException("unapproved destination")
        publisher = host.removeprefix("www.")
        if host in PORTAL_GATES:
            self.portal_restricted(PORTAL_GATES[host])
        if publisher in self.restricted_hosts or host_key(publisher) in self.restricted_keys:
            self.publisher_restricted(host)
        answers = socket.getaddrinfo(host, u.port or 443, type=socket.SOCK_STREAM)
        if not answers or any(not ipaddress.ip_address(a[4][0]).is_global for a in answers):
            raise requests.RequestException("nonpublic destination")
        if publisher in RENDER_HEADERS and u.scheme == "https":
            return self.rendered_response(request.url, publisher)
        return super().send(request, **kwargs)

    def observe(self, response, **_):
        host = urlsplit(response.url).hostname or ""
        if host == "naver.com" or host.endswith(".naver.com"):
            signal = portal_signal(response)
            if signal:
                self.portal_restricted(signal)
        elif publisher_signal(response):
            self.publisher_restricted(host)
        if response.status_code == 200:
            self.responses.append(response)

    def supplement_byline(self, response, host):
        """A slow script must not discard a publisher body already read successfully."""
        from playwright.sync_api import Error as RenderError
        url = urlsplit(response.url)
        ids = parse_qs(url.query).get("wr_id", [])
        if (host not in BYLINE_HEADERS or url.scheme != "https" or url.path != "/news/news_view.php"
                or len(ids) != 1 or not ids[0].isdecimal() or host in self.restricted_hosts
                or host_key(host) in self.restricted_keys or self.blocked):
            return ""
        try:
            rendered = self.rendered_response(response.url, host)
        except (requests.RequestException, RenderError):
            if self.blocked:
                raise AccessRestricted("byline_redirect", self.signal)
            self.rendered["byline_unavailable"] += 1
            return ""
        target = urlsplit(rendered.url)
        if (rendered.status_code != 200 or target.path != url.path or
                (target.hostname or "").removeprefix("www.") != host or
                parse_qs(target.query).get("wr_id") != ids):
            self.rendered["byline_unavailable"] += 1
            return ""
        return header_reporters(BeautifulSoup(rendered.text, "html.parser"), rendered.url)

    def publication(self, parsed, naver=False):
        metadata = parsed.get("published_at")
        if not self.responses:
            return metadata
        response = self.responses[-1]
        host = (urlsplit(response.url).hostname or "").removeprefix("www.")
        if not naver and host in ROOTS:
            # Never restore a discarded or conflicting clock from the same page.
            return metadata
        if not naver and host == "newsis.com" and parsed.get("reporters") == "인턴":
            parsed["reporters"] = ""
        if (not naver and timestamp(metadata) and parsed.get("reporters")
                and host not in RENDER_HEADERS and host not in HEADER_RULES):
            return metadata
        soup = BeautifulSoup(response.text, "html.parser")
        names = header_reporters(soup, response.url)
        if not naver and host == "medigatenews.com":
            restore_medigate_paragraphs(soup, parsed)
        if (not naver and parsed.get("ok") and parsed.get("phrase_count")
                and not names and not parsed.get("reporters")):
            names = publisher_author(soup, response.url)
            if not names and host in BYLINE_HEADERS:
                names = self.supplement_byline(response, host)
        if names and (not parsed.get("reporters") or naver):
            parsed["reporters"] = names
        if naver:
            origin = soup.select_one("a.media_end_head_origin_link[href]")
            if origin:
                parsed["linked_original"] = urljoin(response.url, origin["href"])
            author, structured_time = portal_metadata(soup, response.url)
            if author and not parsed.get("reporters"):
                parsed["reporters"] = author
            # The generic collector may discard short datelines or photo captions.
            article = soup.select_one("#dic_area") or soup.select_one("#newsct_article")
            if article and not parsed.get("reporters"):
                for child in article.select(".end_photo_org, .img_desc, figure, figcaption, .media_end_summary"):
                    child.decompose()
                parsed["signed_lead"] = article.get_text("\n", strip=True)[:750]
        shown = labeled_time(soup, response.url)
        if shown:
            return shown
        if timestamp(metadata):
            return metadata
        if naver:
            stamp = soup.select_one("._ARTICLE_DATE_TIME[data-date-time]")
            if stamp and timestamp(stamp["data-date-time"]):
                return stamp["data-date-time"]
            if timestamp(structured_time):
                return structured_time
        for selector, attr in (('meta[property="article:published_time"]', "content"),
                               ('meta[name="datePublished"]', "content"),
                               ('meta[property="og:article:published_time"]', "content"),
                               ('time[itemprop="datePublished"]', "datetime")):
            node = soup.select_one(selector)
            if node and timestamp(node.get(attr)):
                return node.get(attr)
        return None


def replay(candidates, day, originals, copies):
    # This function has no live DB argument or persistence mode. A second call
    # to either parser during the replay can only read from the local caches.
    db = FakeDB()
    def skip(*_args):
        pass

    with patch.multiple(collector,
                        backfill_subjectless_once=skip,
                        backfill_subjectless_candidates_batch=skip,
                        repair_etoday_reporters_once=skip,
                        collect_target_candidates=lambda *_: (candidates, list(collector.TARGET_SEARCH_QUERIES)),
                        parse_original=originals.__getitem__, parse_naver=copies.__getitem__), \
            patch.object(collector.firestore, "Client", side_effect=AssertionError("No cloud writes")), \
            patch.object(collector, "fetch_candidates", side_effect=AssertionError("No API")), \
            redirect_stdout(io.StringIO()):
        collector.collect_job(db, db.run_ref, datetime.combine(day, datetime.min.time(), KST),
                              None, None, True, len(candidates))
    docs = [x.data for x in db.docs.values() if x.data is not None]
    if len(docs) != len(candidates):
        raise SearchError("legacy_document_id_collision")
    accepted = [d for d in docs if d["status"] == "accepted"]
    by_index = {c["observation_index"]: db.docs[collector.doc_id(c["original_url"])].data
                for c in candidates}
    return dict(processed=len(docs), accepted=len(accepted),
                rejected=len(docs)-len(accepted),
                rejected_indices=sorted(i for i, d in by_index.items() if d["status"] != "accepted"),
                reporters_found=sum(bool(d["reporters_resolved"]) for d in accepted),
                reporter_sources=dict(Counter(d["reporter_source"] for d in accepted)),
                missing_reporter_indices=sorted(i for i, d in by_index.items()
                                                if d["status"] == "accepted" and not d["reporters_resolved"]),
                by_source=dict(Counter(d["final_source"] for d in docs)),
                phrase_totals=[sum(d["phrase_counts"][p] for d in accepted)
                               for p in collector.TARGET_PHRASES])


def replay_publishers(day, pages):
    """Check independent (original URL, saved response or None) pairs offline.

    This is a known-link coverage check. It has no search result, cache or
    recovery rate and cannot clear the scheduled portal stop.
    """
    seen, originals, candidates, pending = set(), {}, [], {}
    verified_bodies = readable_bodies = excluded_no_phrase = 0
    time_notes = Counter()
    with PublicSession() as session, \
            patch.object(session, "supplement_byline", return_value=""), \
            patch.object(collector, "cpbc_public_article", return_value=None), \
            patch.object(requests.Session, "send", side_effect=AssertionError("offline only")):
        for index, (url, response) in enumerate(pages):
            key = publisher_key(url)
            if key in seen:
                raise ValueError("Duplicate publisher URL")
            seen.add(key)
            if response is None or response.status_code != 200:
                pending[index] = ("restricted" if response is not None and response.status_code in DENIALS
                                  else "not_available")
                continue
            if not same_article(url, response.url):
                pending[index] = "article_mismatch"
                continue
            signal = publisher_signal(response)
            if signal:
                pending[index] = signal
                continue
            with patch.object(collector.session, "get", side_effect=[response]):
                raw = refine_article(collector.parse_original(url), url, response)
            if raw.get("clock_note"):
                time_notes[raw["clock_note"]] += 1
            if raw.get("scoped_body") and raw.get("error") == "PHRASE_NOT_FOUND":
                readable_bodies += 1
                stamp = timestamp(raw.get("published_at"))
                if not stamp or stamp.date() != day:
                    pending[index] = "outside_day" if stamp else "unverified_time"
                else:
                    excluded_no_phrase += 1
                continue
            parsed = usable(raw)
            if not parsed.get("ok"):
                pending[index] = status(parsed)
                continue
            session.responses = [response]
            stamp = timestamp(session.publication(parsed))
            if collector.suspicious_context(parsed):
                pending[index] = "context_unverified"
                continue
            verified_bodies += 1
            readable_bodies += 1
            if not stamp or stamp.date() != day:
                pending[index] = "outside_day" if stamp else "unverified_time"
                continue
            primary = original_key(url)
            originals[primary] = parsed
            candidates.append(dict(original_url=primary, naver_url="", observation_index=index,
                                   api_title=parsed.get("title", ""), api_description="",
                                   api_pubdate=stamp.isoformat()))
        if not seen:
            raise ValueError("Missing publisher sample")
        result = replay(candidates, day, originals, {})
    result.update(scope="known_publishers", total=len(seen), verified_bodies=verified_bodies,
                  readable_bodies=readable_bodies,
                  excluded_no_phrase=excluded_no_phrase, time_notes=dict(time_notes),
                  pending=dict(Counter(pending.values())),
                  state="needs_review" if pending or result["rejected"] else "complete")
    return result


def verify(report, groups, day, *, selected=None, restricted=None, deadline=None):
    started = time.monotonic()
    originals, copies = {}, {}
    indices = list(range(len(groups))) if selected is None else list(selected)
    diagnostics = {}
    routes = {}
    resolved_links = {}
    time_notes = Counter()
    transport_retries = Counter()
    retried = set()
    near_midnight = set()
    order = iter(indices)
    deferred = set()
    with PublicSession() as session, patch.object(collector, "session", session):
        if restricted is not None:
            session.restricted_keys = restricted
        def parse(fn, url, is_naver=False):
            session.responses.clear()
            session.restricted = False
            try:
                result = fn(url)
            except requests.RequestException:
                if not session.blocked:
                    raise
            if session.blocked:
                raise AccessRestricted("portal_article" if is_naver else "publisher_redirect",
                                       session.signal, finished=len(routes), planned=len(indices))
            if session.restricted:
                result["error"] = "PUBLISHER_RESTRICTED"
                return result, None
            if is_naver and session.responses and naver_id(session.responses[-1].url) != naver_id(url):
                return dict(ok=False, error="ARTICLE_MISMATCH"), None
            if not is_naver and session.responses:
                result = refine_article(result, url, session.responses[-1])
                if result.get("clock_note"):
                    time_notes[result["clock_note"]] += 1
            return result, session.publication(result, is_naver)

        def source_state(data, stamp):
            return [status(data), bool(timestamp(stamp)), bool(data.get("reporters"))]

        def resolve(url, nav):
            index = next(order)
            if deadline is not None and time.monotonic() >= deadline:
                deferred.add(index)
                diagnostics[index] = ["deferred", "deferred"]
                return None, None
            reads = {}

            def read(fn, link, is_naver=False):
                if link not in reads:
                    reads[link] = parse(fn, link, is_naver)
                data, stamp = reads[link]
                return dict(data), stamp

            args = (url, nav, groups[index][0].publisher, day, read)
            source, published, copy, sent = resolve_sources(*args)
            stamp = timestamp(sent) or timestamp(published)
            # First try the other source. Retry at most one transient transport
            # failure per article, never an HTTP refusal or a TLS/parse failure.
            if ((not source.get("ok") and not copy.get("ok")) or not stamp or stamp.date() != day):
                for kind, link in (("publisher", publisher_link(url, copy)), ("naver", nav)):
                    if link not in reads:
                        continue
                    reason = status(reads[link][0])
                    if reason not in ("TIMEOUT", "CONNECTION_ERROR"):
                        continue
                    if len(retried) >= 5 or (deadline is not None and time.monotonic() + 25 >= deadline):
                        break
                    time.sleep(1.5)
                    retried.add(index)
                    transport_retries[kind + "_" + reason] += 1
                    del reads[link]
                    source, published, copy, sent = resolve_sources(*args)
                    break
            primary = publisher_link(url, copy) or url
            resolved_links[index] = original_key(primary)
            originals[resolved_links[index]] = source
            if nav:
                copies[nav] = copy
            diagnostics[index] = [source_state(source, published), source_state(copy, sent)]
            routes[index] = selection(source, copy)
            first, posted = timestamp(published), timestamp(sent)
            midnight = datetime.combine(day, datetime.min.time(), KST)
            if (not posted and first and midnight - timedelta(minutes=10) <= first < midnight):
                near_midnight.add(index)
            # A valid portal article was read in full. A byline-only lookup may show
            # an earlier print edition. Keep the explicit NAVER posting clock.
            if (copy.get("ok") and posted and posted.date() == day and first
                    and first.date() < day and posted - first <= timedelta(days=1)):
                time_notes["earlier_original"] += 1
                published = None
            time.sleep(0.5)
            return published, sent

        candidates, pending = prepare(report, groups, day, resolve, selected=indices)
    def hold(i, reason):
        if i in deferred:
            return "deferred"
        if reason == "outside_day" and i in near_midnight:
            return "midnight_boundary"
        if reason != "unverified_time":
            return reason
        original, naver = diagnostics[i]
        if original[0] == "PUBLISHER_RESTRICTED" and naver[0] == "NO_LINK":
            return "publisher_restricted"
        if routes[i] == "unresolved":
            return "body_unavailable"
        return reason

    pending = [(i, hold(i, reason)) for i, reason in pending]
    # A failed HTTP read with a valid clock is not an editorial rejection.
    retained = []
    for candidate in candidates:
        i = candidate["observation_index"]
        candidate["original_url"] = resolved_links[i]
        if routes[i] == "unresolved" and not confirmed_absence(diagnostics[i]):
            pending.append((i, "body_unavailable"))
        else:
            retained.append(candidate)
    candidates = retained
    result = replay(candidates, day, originals, copies)
    accepted = {c["observation_index"] for c in candidates} - set(result["rejected_indices"])
    paths = {i: routes[i] for i in sorted(accepted)}
    flagged = sorted({i for i, _ in pending} | set(result["missing_reporter_indices"])
                     | set(result["rejected_indices"]))
    result.update(state="needs_review" if pending or result["rejected"] else "complete",
                  pending=dict(Counter(reason for _, reason in pending)),
                  pending_indices=[i for i, _ in pending],
                  pending_reasons=dict(pending),
                  render_counts=dict(session.rendered),
                  time_notes=dict(time_notes),
                  transport_retries=dict(transport_retries), recovered_after_retry=len(accepted & retried),
                  body_paths=paths, body_sources=dict(Counter(paths.values())),
                  publisher_checks=dict(Counter(diagnostics[i][0][0] for i in routes)),
                  naver_checks=dict(Counter(diagnostics[i][1][0] for i in routes)),
                  fallback_reasons=dict(Counter(diagnostics[i][1][0] for i in paths
                                                if paths[i] == "publisher_fallback")),
                  diagnostics={i: diagnostics[i] for i in flagged},
                  clock_sources=dict(Counter(c["time_source"] for c in candidates
                                             if c["observation_index"] in accepted)),
                  seconds=round(time.monotonic()-started, 2))
    return result


if __name__ == "__main__":
    from naver_web.__main__ import main
    raise SystemExit(main(verify))
