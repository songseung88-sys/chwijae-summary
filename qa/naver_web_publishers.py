"""Private, read-only QA for already known original URLs. No discovery or storage."""
from collections import Counter
import ipaddress
import re
import socket
import time
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from protego import Protego
import requests

from naver_web.article_dom import ROOTS, SBS, identified
from naver_web.publisher import (DENIALS, RUNNER_RESTRICTIONS, publisher_key,
                                 publisher_signal, same_article)


AGENT = "ChwijaeStudy"
HOLD = RUNNER_RESTRICTIONS | {"jeonmin.co.kr"}


class Unavailable(Exception):
    """No response, with a fixed reason code suitable for aggregate diagnostics."""


def public_get(url, timeout):
    """One unauthenticated public GET. Inspect each redirect before following it."""
    target = urlsplit(url)
    try:
        addresses = socket.getaddrinfo(target.hostname, target.port or
                                       (443 if target.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError:
        raise Unavailable("dns_error") from None
    if not addresses or not all(ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise Unavailable("nonpublic")
    with requests.Session() as client:
        client.trust_env = False
        client.headers["User-Agent"] = AGENT + "/1.0 (non-commercial article quality check)"
        with client.get(url, timeout=timeout, allow_redirects=False, stream=True) as r:
            if r.status_code == 200:
                parts = []
                size = 0
                for chunk in r.iter_content(65536):
                    size += len(chunk)
                    if size > 4 * 1024 * 1024:
                        raise Unavailable("oversized")
                    parts.append(chunk)
                r._content = b"".join(parts)
                r._content_consumed = True
                if not r.encoding or r.encoding.lower() == "iso-8859-1":
                    r.encoding = r.apparent_encoding or "utf-8"
            return r


class PublisherReader:
    """Use one instance per sample. Keep denials, policy results and delays per site."""

    def __init__(self, *, get=public_get, held=()):
        self.get = get
        self.held = HOLD | set(held)
        self.policies = {}
        self.last = {}
        self.delay = {}
        self.stats = Counter()

    def _request(self, url, kind):
        host = urlsplit(url).hostname.removeprefix("www.")
        if host in self.held:
            raise Unavailable("restricted_host")
        for attempt in range(2):
            wait = self.last.get(host, 0) + self.delay.get(host, 2) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.stats[kind + "_requests"] += 1
            try:
                result = self.get(url, timeout=(12, 35))
            except requests.Timeout:
                if attempt or self.stats[kind + "_timeout_retries"] >= 5:
                    raise Unavailable(kind + "_timeout") from None
                self.stats[kind + "_timeout_retries"] += 1
                continue
            except requests.RequestException:
                raise Unavailable(kind + "_transport_error") from None
            finally:
                self.last[host] = time.monotonic()
            if result.status_code in DENIALS:
                self.held.add(host)
                raise Unavailable(f"{kind}_http_{result.status_code}")
            if result.history:
                raise Unavailable("unexpected_redirect")
            return result

    def _check_policy(self, url):
        target = urlsplit(url)
        host = target.hostname.removeprefix("www.")
        if host in self.held:
            raise Unavailable("restricted_host")
        root = target._replace(path="/robots.txt", query="", fragment="").geturl()
        if root not in self.policies:
            # Never infer permission from a timeout, a login page or a server error.
            self.policies[root] = None
            res = self._request(root, "robots")
            if res.status_code in (404, 410):
                raw = ""
            elif res.status_code == 200:
                raw = res.content.decode("utf-8-sig", "replace")
                if re.search(r"<(?:!doctype|html|head|body|script)\b", raw, re.I):
                    raise Unavailable("robots_not_text")
                if (any(s.strip() and not s.lstrip().startswith("#") for s in raw.splitlines())
                        and not re.search(r"(?im)^\s*(?:user-agent|sitemap)\s*:", raw)):
                    raise Unavailable("robots_unknown")
            else:
                raise Unavailable(f"robots_http_{res.status_code}")
            rules = Protego.parse(raw)
            rate = rules.request_rate(AGENT)
            interval = rate.seconds / rate.requests if rate and rate.requests else 0
            self.delay[host] = max(self.delay.get(host, 2), rules.crawl_delay(AGENT) or 0, interval)
            self.policies[root] = rules
        policy = self.policies[root]
        if policy is None:
            raise Unavailable("robots_unknown")
        if not policy.can_fetch(url, AGENT):
            raise Unavailable("robots_disallow")

    def _render_article(self, response):
        """Render a recognized JS news shell from the original GET, never an access gate."""
        from playwright.sync_api import Error, sync_playwright
        origin = urlsplit(response.url)
        host = origin.hostname.removeprefix("www.")
        selector = ROOTS[SBS] if host == SBS else "article section.article-body"
        blocked = []
        resources = {}

        def route_request(route):
            request = route.request
            if request.url == response.url and request.resource_type == "document":
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=response.text)
                return
            dest = urlsplit(request.url)
            # Only the page itself may initiate a public data request. Check this
            # separate publisher origin's policy too, and preserve browser CORS.
            sbs_data = (host == SBS and dest[:2] == ("https", "static-api.biz.sbs.co.kr")
                        and request.resource_type in {"xhr", "fetch"})
            if (blocked or request.method != "GET" or (dest[:2] != origin[:2] and not sbs_data)
                    or request.resource_type not in {"script", "stylesheet", "xhr", "fetch"}):
                route.abort()
                return
            if request.url not in resources:
                if len(resources) >= 32:
                    route.abort()
                    return
                try:
                    self._check_policy(request.url)
                    resource = self._request(request.url, "resource")
                except Unavailable as exc:
                    blocked.append(str(exc))
                    route.abort()
                    return
                if resource.status_code != 200:
                    route.abort()
                    return
                resources[request.url] = resource
            resource = resources[request.url]
            headers = {"Content-Type": resource.headers.get("Content-Type", "application/octet-stream")}
            if sbs_data:
                for key in ("Access-Control-Allow-Origin", "Access-Control-Allow-Credentials"):
                    if key in resource.headers:
                        headers[key] = resource.headers[key]
            route.fulfill(status=200, headers=headers, body=resource.content)

        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(locale="ko-KR", timezone_id="Asia/Seoul", service_workers="block",
                                        user_agent=AGENT + "/1.0 (non-commercial article quality check)")
                page.route("**/*", route_request)
                page.goto(response.url, wait_until="domcontentloaded", timeout=120000)
                page.locator(selector).first.wait_for(state="visible", timeout=12000)
                if host == SBS:
                    page.wait_for_function(
                        """selector => {
                            const body = document.querySelector(selector);
                            return body && body.innerText.trim().length >= 140;
                        }""", arg=selector, timeout=12000)
                if blocked or not same_article(response.url, page.url):
                    raise Unavailable(blocked[0] if blocked else "render_mismatch")
                if len(page.locator(selector).first.inner_text().strip()) < 140:
                    raise Unavailable("render_incomplete")
                result = requests.Response()
                result.status_code, result.url, result.encoding = 200, page.url, "utf-8"
                result._content = page.content().encode("utf-8")
                browser.close()
        except Error:
            raise Unavailable(blocked[0] if blocked else "render_incomplete") from None
        signal = publisher_signal(result)
        if signal:
            self.held.add(host)
            raise Unavailable(signal)
        self.stats["rendered"] += 1
        return result

    def read(self, original):
        """Only fetch a reviewed publisher link. Never contact NAVER or submit a form."""
        try:
            publisher_key(original)
        except ValueError:
            raise Unavailable("invalid_link") from None
        url = original
        seen = set()
        for _ in range(3):
            parts = urlsplit(url)
            if (parts.hostname != parts.netloc or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", parts.netloc)
                    or not same_article(original, url) or url in seen):
                raise Unavailable("unverified_redirect")
            seen.add(url)
            self._check_policy(url)
            response = self._request(url, "article")
            if response.is_redirect:
                try:
                    url = urljoin(url, response.headers["Location"])
                except ValueError:
                    raise Unavailable("unverified_redirect") from None
                continue
            if response.status_code != 200:
                raise Unavailable(f"article_http_{response.status_code}")
            if not same_article(original, response.url):
                raise Unavailable("article_mismatch")
            signal = publisher_signal(response)
            if signal:
                self.held.add(parts.hostname.removeprefix("www."))
                raise Unavailable(signal)
            if parts.netloc == "www.chosun.com" and parts.scheme == "https":
                soup = BeautifulSoup(response.text, "html.parser")
                canonical = soup.select_one('link[rel="canonical"][href]')
                if (canonical and same_article(url, canonical["href"])
                        and soup.select_one('script[src*="/pf/dist/engine/"]')
                        and not soup.select_one("article section.article-body")
                        and len(soup.get_text(" ", strip=True)) < 140):
                    return self._render_article(response)
            if parts.netloc == SBS and parts.scheme == "https":
                soup = BeautifulSoup(response.text, "html.parser")
                body = soup.select_one(ROOTS[SBS])
                if (soup.select_one("#app-cnbc-front") and not (body and body.get_text(strip=True))
                        and soup.select_one('script[src^="/js/cnbc-front-pc-"]')
                        and identified(soup, url, {}) and len(soup.get_text(" ", strip=True)) < 140):
                    return self._render_article(response)
            return response
        raise Unavailable("redirect_limit")


def check_publishers(day, urls, *, reader=None):
    """Local known-link audit. Pass only reviewed public URLs, in approval-list order."""
    from qa.naver_web_shadow import replay_publishers
    reader = reader or PublisherReader()
    urls = list(urls)
    if not urls or len({publisher_key(url) for url in urls}) != len(urls):
        raise ValueError("Missing or duplicate sample")
    reasons = Counter()
    pages = []
    for url in urls:
        try:
            response = reader.read(url)
        except Unavailable as exc:
            reasons[str(exc)] += 1
            response = None
        pages.append((url, response))
    # Acquisition must end before replay disables all network transports.
    result = replay_publishers(day, pages)
    result.update(fetch_errors=dict(reasons), requests=dict(reader.stats))
    return result


def replay_saved_html(day, articles):
    """Offline (expected URL, rendered HTML text) pairs, never passed to the browser."""
    from qa.naver_web_shadow import replay_publishers

    def pages():
        for url, html in articles:
            if urlsplit(publisher_key(url)).hostname not in ROOTS or not isinstance(html, str):
                raise ValueError("Expected publisher URL and saved article HTML")
            response = requests.Response()
            response.url, response.status_code, response.encoding = url, 200, "utf-8"
            response._content = html.encode("utf-8")
            yield url, response

    return dict(replay_publishers(day, pages()), scope="saved_html")
