"""One regular browser, sequential searches. No authentication, challenge or retry paths."""
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from .core import AccessRestricted, ORDERS, SearchError, search_url

SNAPSHOT = Path(__file__).with_name("snapshot.js").read_text(encoding="utf-8")


def check_snapshot(state, query, order, day):
    if state["restricted"]:
        raise AccessRestricted("search_page", "restriction_notice")
    if state["error"]:
        raise SearchError("load_failure")
    header = re.sub(r"\s+", " ", state["header"])
    q = query
    date = day.strftime("%Y.%m.%d.")
    picks = [re.sub(r"\s+", "", x) for x in state["selections"]]
    if not (re.search(re.escape(q) + r"\s*[이가]\s*정확하게\s*일치한\s*상세검색", header)
            and ORDERS[order][2] in picks and "뉴스" in picks
            and any(x.startswith(date + "~" + date) for x in picks)):
        raise SearchError("filter_mismatch")
    if state["malformed"]:
        raise SearchError("card_layout_changed")
    empty = bool(re.search("'" + re.escape(q) + r"'\s*에\s*대한\s*검색결과가\s*없습니다", header))
    if empty and state["cards"]:
        raise SearchError("inconsistent_results")
    return empty


def read_page(page, query, order, day, *, network_error=lambda: None,
              timeout=90, quiet=1.6):
    deadline = time.monotonic() + timeout
    prior = []
    stable_since = None
    while time.monotonic() < deadline:
        state = page.evaluate(SNAPSHOT)
        issue = network_error()
        if issue:
            raise issue if isinstance(issue, SearchError) else SearchError(issue)
        empty = check_snapshot(state, query, order, day)
        cards = state["cards"]
        if cards[:len(prior)] != prior:
            raise SearchError("results_replaced")
        # The footer is present even on intermediate pages. Require the loader
        # to finish and the actual document bottom to stay stable.
        if not cards and not empty and not state["busy"]:
            raise SearchError("unrecognized_results")
        at_end = (empty or (cards and state["footer"] and state["bottom"]
                            and (state["hasLoader"] or len(cards) < 10)))
        if at_end and not state["busy"] and cards == prior:
            if stable_since is None:
                stable_since = time.monotonic()
            if time.monotonic() - stable_since >= quiet:
                return cards
        else:
            stable_since = None
        if not empty and (not state["bottom"] or len(cards) > len(prior)):
            page.mouse.wheel(0, 3200)
        prior = cards
        page.wait_for_timeout(300)
    raise SearchError("pagination_incomplete")


def fetch_page(context, query, order, day):
    from playwright.sync_api import Error, TimeoutError
    page = context.new_page()
    problem = None

    def relevant(request):
        host = urlsplit(request.url).hostname or ""
        return (request.resource_type in ("xhr", "fetch") and
                (host == "search.naver.com" or host.endswith(".search.naver.com")))

    def response_seen(response):
        nonlocal problem
        if relevant(response.request) and response.status >= 400:
            if response.status in (401, 403, 429):
                problem = AccessRestricted("search_resource", f"http_{response.status}")
            else:
                problem = problem or SearchError("load_failure")

    def request_failed(request):
        nonlocal problem
        if relevant(request):
            problem = problem or SearchError("load_failure")

    page.on("response", response_seen)
    page.on("requestfailed", request_failed)
    try:
        response = page.goto(search_url(query, order, day),
                             wait_until="domcontentloaded", timeout=30000)
        if response and response.status in (401, 403, 429):
            raise AccessRestricted("search_page", f"http_{response.status}")
        if isinstance(problem, AccessRestricted):
            raise problem
        if not response or response.status >= 400:
            raise SearchError("load_failure")
        host = urlsplit(page.url).hostname
        if host != "search.naver.com":
            signal = {"nid.naver.com": "login", "captcha.naver.com": "captcha"}.get(host)
            raise AccessRestricted("search_page", signal or "unexpected_destination")
        page.wait_for_function("""() => {
          const t = document.body?.innerText || '';
          return document.querySelector('.fds-news-item-list-tab a[data-heatmap-target=".tit"]')
              || /검색결과가 없습니다|서비스 이용이 제한|비정상적인 접근|자동입력 방지|일시적인 오류|접근이 제한|captcha|access denied/i.test(t);
        }""", timeout=12000)
        return read_page(page, query, order, day, network_error=lambda: problem)
    except TimeoutError as exc:
        if problem:
            raise problem from exc
        try:
            state = page.evaluate(SNAPSHOT)
        except Error:
            raise SearchError("navigation_timeout") from exc
        if state["restricted"]:
            raise AccessRestricted("search_page", "restriction_notice") from exc
        if state["busy"] or not state["header"] or state["error"]:
            raise SearchError("load_timeout") from exc
        raise SearchError("unrecognized_results") from exc
    except Error as exc:
        raise (problem or SearchError("browser_error")) from exc
    finally:
        page.close()
