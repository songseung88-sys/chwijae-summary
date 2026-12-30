"""Publisher-specific article boundaries for the isolated reader. Never run page code."""
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from collector import main as collector
from .adapter import header_clock, timestamp
from .content import body_problem, news1_dateline
from .publisher import publisher_key, same_article


SBS = "biz.sbs.co.kr"
NEWS1 = "news1.kr"
ROOTS = {
    SBS: ".article_body #cnbc-front-articleContent-area-font",
    NEWS1: 'article #articleBodyContent[itemprop="articleBody"]',
}
BYLINES = {
    SBS: ".article_header .ah_info .ahi_name",
    NEWS1: ".box--report-top a.report-by",
}
EXTRAS = (
    "script, style, noscript, template, iframe, figure, figcaption, aside, nav, footer, "
    "button, [hidden], [aria-hidden=true], .related, .article_copy, .ads-article-warp, "
    ".module_ad_w03, .img-caption, #cnbc-front-articleContent-area-relReporter"
)
HIDDEN = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.I)


def _document_id(url):
    """Compare declared document URLs only. Do not rewrite the stored publisher link."""
    parts = urlsplit(publisher_key(url))
    if parts.hostname == SBS and re.fullmatch(r"/article/[0-9]{11}", parts.path):
        # The portal hub keeps this referral value but the page's canonical URL omits it.
        if parts.query == "division=NAVER":
            parts = parts._replace(query="")
    elif parts.hostname != NEWS1 or not re.fullmatch(r"/(?:[\w-]+/)+[0-9]+", parts.path):
        raise ValueError("Unrecognized article path")
    return parts


def identified(soup, url, data):
    refs = [n["href"] for n in soup.select('link[rel="canonical"][href]')]
    refs.extend(n["content"] for n in soup.select('meta[property="og:url"][content]'))
    if data.get("url"):
        refs.append(data["url"])
    entity = data.get("mainEntityOfPage")
    if isinstance(entity, dict) and entity.get("@id"):
        refs.append(entity["@id"])
    try:
        key = _document_id(url)
        return bool(refs) and all(_document_id(ref) == key for ref in refs)
    except ValueError:
        return False


def _paragraphs(root, host):
    for extra in root.select(EXTRAS + (", h6" if host == SBS else "")):
        extra.decompose()
    for extra in root.find_all(style=HIDDEN):
        extra.decompose()
    for br in root.select("br"):
        br.replace_with("\n")
    if host == NEWS1:
        # News1 interleaves direct editorial paragraphs with nested ads and photos.
        blocks = root.find_all("p", recursive=False)
    else:
        # SBS Biz uses bare text and BR pairs. Keep inline emphasis within a sentence.
        for p in root.select("p"):
            p.insert_before("\n")
            p.insert_after("\n")
        blocks = [root]
    paragraphs = []
    for block in blocks:
        for line in block.get_text().splitlines():
            line = collector.clean_text(line)
            if line and not re.fullmatch(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", line):
                paragraphs.append(line)
    return paragraphs


def _publication(soup, data, host):
    clocks = [timestamp(value) for value in (data.get("datePublished"),
              collector.meta(soup, "article:published_time"))]
    display = None
    if host == SBS:
        node = soup.select_one(".article_header .ah_info .ahi_date")
        if node:
            label = re.sub(r"(?<=\d)\.(?=\d{1,2}:)", " ", node.get_text(" ", strip=True))
            display = timestamp(header_clock(label, "입력"))
    # Ignore update clocks. Different KST days need review even around midnight.
    times = [t for t in (*clocks, display) if t]
    if len({t.date() for t in times}) > 1:
        return "", display, "publication_day_conflict"
    first = times[0] if times else None
    note = "publication_clock_diff" if len({t.replace(second=0, microsecond=0) for t in times}) > 1 else ""
    return first.isoformat() if first else "", display, note


def refine_article(parsed, url, response):
    """Replace all generic body fields together after the caller's access checks."""
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    if host not in ROOTS or response.status_code != 200:
        return parsed
    clean = dict(parsed, ok=False, reporters="", published_at="", body="", paragraphs=[],
                 phrase_count=0, phrase_counts={}, phrase_contexts=[], secondary={})
    soup = BeautifulSoup(response.text, "html.parser")
    data = collector.news_jsonld(soup)
    if not same_article(url, response.url) or not identified(soup, url, data):
        return dict(clean, error="ARTICLE_MISMATCH", title="", modified_at="")
    stamp, display, note = _publication(soup, data, host)
    clean.update(published_at=stamp, displayed_input=display.isoformat() if display else "",
                 clock_note=note)
    roots = soup.select(ROOTS[host])
    if len(roots) != 1 or any(node.has_attr("hidden") or node.get("aria-hidden") == "true"
                              or HIDDEN.search(node.get("style", ""))
                              for node in (roots[0], *roots[0].parents)):
        return dict(clean, error="BODY_NOT_FOUND")
    paragraphs = _paragraphs(roots[0], host)
    body = "\n".join(paragraphs)
    problem = body_problem({"body": body}, require_phrase=False) if body else "BODY_NOT_FOUND"
    if problem:
        return dict(clean, error=problem)
    byline = ", ".join(n.get_text(" ", strip=True) for n in soup.select(BYLINES[host]))
    author = collector.author_name(data.get("author"))
    names = (collector.normalize_reporter_text(byline, clean.get("publisher"), host)
             or collector.normalize_reporter_text(author, clean.get("publisher"), host)
             or news1_dateline(paragraphs[0], url))
    counts = collector.target_phrase_counts(body)
    total = sum(counts.values())
    return dict(clean, ok=True, body=body, paragraphs=paragraphs, reporters=names,
                scoped_body=True, phrase_counts=counts, phrase_count=total,
                phrase_contexts=collector.phrase_contexts(paragraphs),
                secondary=collector.secondary_counts(body), error="" if total else "PHRASE_NOT_FOUND")
