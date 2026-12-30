"""News discovery and private comparison. No browser or cloud dependencies."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import hashlib
import re
from urllib.parse import parse_qs, quote, unquote_plus, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
ORDERS = {"latest": ("1", "dd", "최신순"), "oldest": ("2", "r", "오래된순")}


class SearchError(Exception):
    """Stable, log-safe reason. Never include page text, cookies or response bodies."""


class AccessRestricted(SearchError):
    """One stop condition with a small, explicitly public diagnostic vocabulary."""
    STAGES = {"search_page", "search_resource", "portal_article", "publisher_redirect",
              "byline_redirect", "verification", "search"}
    SIGNALS = {"http_401", "http_403", "http_429", "login", "captcha", "captcha_reference",
               "restriction_notice", "unexpected_destination", "unknown"}

    def __init__(self, stage, signal, *, finished=None, planned=None):
        super().__init__("access_restricted")
        self.info = {"stage": stage if stage in self.STAGES else "verification",
                     "signal": signal if signal in self.SIGNALS else "unknown"}
        if type(finished) is int and type(planned) is int and 0 <= finished <= planned:
            self.info.update(checked_before_stop=finished, planned=planned)


def yesterday(now=None):
    return (now or datetime.now(KST)).astimezone(KST).date() - timedelta(days=1)


def search_url(query, order, day: date):
    if not re.fullmatch(r'"[^"]+"', query):
        raise ValueError("Expected an exact quoted query")
    sort, key, _ = ORDERS[order]
    d = day.strftime("%Y.%m.%d")
    y = day.strftime("%Y%m%d")
    params = dict(ssc="tab.news.all", query=query, sm="tab_opt", sort=sort,
                  photo=0, field=0, pd=3, ds=d, de=d, docid="", qdt=1,
                  related=0, mynews=0, office_type=0, office_section_code=0,
                  news_office_checked="", nso=f"so:{key},p:from{y}to{y}",
                  is_sug_officeid=0, office_category=0, service_area=0)
    return "https://search.naver.com/search.naver?" + urlencode(params, quote_via=quote)


def original_key(url):
    """Drop only known campaign parameters. Retain ordering, escapes and article IDs."""
    parts = urlsplit(url.strip())
    keep = [pair for pair in parts.query.split("&")
            if not unquote_plus(pair.partition("=")[0]).lower().startswith(("utm_", "mtm_"))]
    return urlunsplit(parts._replace(query="&".join(keep)))


def naver_id(url):
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not any(host == h or host.endswith("." + h)
               for h in ("news.naver.com", "sports.naver.com", "entertain.naver.com")):
        return ""
    path = re.search(r"/article/([0-9]+)/([0-9]+)(?:/|$)", parts.path)
    if path:
        return "/".join(path.groups())
    qs = parse_qs(parts.query)
    oid, aid = (qs.get(k, [""])[0] for k in ("oid", "aid"))
    return f"{oid}/{aid}" if re.fullmatch("[0-9]+", oid) and re.fullmatch("[0-9]+", aid) else ""


def identity_keys(url, naver=""):
    keys = set()
    for value in (url, naver):
        if not value:
            continue
        try:
            u = urlsplit(value)
            if u.scheme not in ("https", "http") or not u.hostname or u.username or u.password:
                raise SearchError("invalid_link")
            nid = naver_id(value)
        except ValueError as exc:
            raise SearchError("invalid_link") from exc
        if nid:
            keys.add("n:" + nid)
        elif value == url:
            keys.add("u:" + original_key(value))
        else:
            raise SearchError("unrecognized_naver_link")
    if not keys:
        raise SearchError("missing_link")
    return keys


@dataclass(frozen=True)
class Hit:
    query: str
    order: str
    rank: int
    title: str
    publisher: str
    original_url: str
    naver_url: str = ""


def components(keysets):
    """Resolve transitive aliases, e.g. U1, (U1,N1), (U2,N1). Never match titles."""
    index, groups = {}, {}
    for i, keys in enumerate(keysets):
        if not keys:
            raise SearchError("missing_link")
        prior = {index[key] for key in keys if key in index}
        group = min(prior, default=i)
        indices = groups.setdefault(group, [])
        for other in prior - {group}:
            moved = groups.pop(other)
            indices.extend(moved)
            for old in moved:
                for key in keysets[old]:
                    index[key] = group
        indices.append(i)
        for key in keys:
            index[key] = group
    return [sorted(indices) for indices in groups.values()]


def group_hits(hits):
    keys = [identity_keys(h.original_url, h.naver_url) for h in hits]
    result = []
    for group in components(keys):
        aliases = set().union(*(keys[i] for i in group))
        if sum(k.startswith("n:") for k in aliases) > 1:
            raise SearchError("conflicting_naver_ids")
        result.append([hits[i] for i in group])
    return result


def fingerprints(url, naver=""):
    # Public search keys leave the test runner. Private approved rows stay local.
    return sorted(k[:2] + hashlib.sha256(k.encode()).hexdigest()[:32]
                  for k in identity_keys(url, naver))


def signature(groups):
    return [sorted({k for h in group for k in fingerprints(h.original_url, h.naver_url)})
            for group in groups]


def matched_indices(approved, web):
    """Return a one-to-one map of web index to existing index or fail on ambiguity."""
    n = len(approved)
    both = {}
    keys = approved + web
    groups = components(keys)
    for group in groups:
        if sum(i < n for i in group) > 1 or sum(i >= n for i in group) > 1:
            raise ValueError("ambiguous or non-unique reference/observations")
        if len({k for i in group for k in keys[i] if k.startswith("n:")}) > 1:
            raise ValueError("conflicting Naver IDs")
        if len(group) == 2:
            both[group[1]-n] = group[0]
    return both


def compare(approved, web):
    """Both inputs are lists of article fingerprint lists, scoped to one day."""
    n = len(approved)
    both = matched_indices(approved, web)
    common = len(both)
    found = set(both.values())
    return dict(approved=n, web=len(web), common=common,
                approved_only=n-common, web_only=len(web)-common,
                recovery_pct=round(100 * common / n, 2) if n else None,
                missing_indices=[i for i in range(n) if i not in found],
                extra_indices=[i for i in range(len(web)) if i not in both])


def run_day(fetch, day, queries):
    """Run all exact terms in both orders, without the rolling API run's 160 cap."""
    import time
    queries = tuple(queries)
    if len(queries) != 10 or len(set(queries)) != 10:
        raise ValueError("Expected the collector's ten distinct queries")
    started = time.monotonic()
    runs, hits = [], []
    for query in queries:
        for order in ORDERS:
            begin = time.monotonic()
            record = dict(query=query, order=order)
            runs.append(record)
            try:
                cards = fetch(query, order, day)
                rows = [Hit(query, order, rank, **card) for rank, card in enumerate(cards, 1)]
                unique = len(group_hits(rows))
                record.update(status="ok" if rows else "empty", count=len(rows),
                              unique=unique, duplicates=len(rows)-unique)
                hits.extend(rows)
            except SearchError as exc:
                record.update(status="error", error=str(exc))
                if isinstance(exc, AccessRestricted):
                    record.update(exc.info)
            record["seconds"] = round(time.monotonic()-begin, 2)
            if record.get("error") == "access_restricted":
                break
        if runs[-1].get("error") == "access_restricted":
            break

    errors = [r for r in runs if r["status"] == "error"]
    report = dict(day=str(day), state="incomplete", planned=20, attempted=len(runs),
                  completed=len(runs)-len(errors), failed=len(errors), skipped=20-len(runs),
                  error_pct=round(100*len(errors)/len(runs), 2),
                  seconds=round(time.monotonic()-started, 2), runs=runs)
    if errors or len(runs) != 20:
        return report, []
    if any((a["count"] == 0) != (b["count"] == 0) for a, b in zip(runs[::2], runs[1::2])):
        report["error"] = "one_sided_empty"
        return report, []
    try:
        latest = group_hits([h for h in hits if h.order == "latest"])
        oldest = group_hits([h for h in hits if h.order == "oldest"])
        union = group_hits(hits)
    except SearchError as exc:
        report["error"] = str(exc)
        return report, []
    report.update(state="complete", appearances=len(hits), latest=len(latest),
                  oldest=len(oldest), unique=len(union),
                  recovered_by_oldest=sum(all(h.order == "oldest" for h in g) for g in union),
                  latest_keys=signature(latest), union_keys=signature(union))
    return report, union
