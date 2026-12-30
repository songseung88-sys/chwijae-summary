"""Article identity and access decisions for the isolated publisher check."""
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from .core import original_key


DENIALS = (401, 403, 429)
RUNNER_RESTRICTIONS = {"kukinews.com", "news1.kr", "businesspost.co.kr", "dealsite.co.kr"}
CHALLENGE = ('input[name="captcha" i], iframe[src*="captcha" i], form[action*="captcha" i], '
             'iframe[src*="challenges.cloudflare.com" i], #challenge-form')
COMMENT_ONLY = 'article#reply.article-reply #reply-modal .reply-login #nomember-info input[name="captcha" i]'
RESTRICTION = re.compile(
    r"비정상적인 접근|접근이 제한|접속이 차단|자동입력 방지|로그인이 필요|서비스 이용이 제한|"
    r"로그인 후 (?:이용|열람)|유료회원 전용|구독자만 (?:읽|볼)|access denied|verify you are human", re.I)


def publisher_key(url):
    """Canonicalize only verified same-article routes. Never delete section or article IDs."""
    if not isinstance(url, str):
        raise ValueError("Invalid publisher URL")
    parts = urlsplit(original_key(url))
    host = (parts.hostname or "").lower().rstrip(".").removeprefix("www.")
    if (not host or parts.scheme not in ("http", "https") or parts.username is not None
            or parts.password is not None or parts.port is not None
            or host == "naver.com" or host.endswith(".naver.com")):
        raise ValueError("Invalid publisher URL")
    if host == "biz.sbs.co.kr" and re.fullmatch(r"/article_hub/\d{11}", parts.path, re.ASCII):
        parts = parts._replace(path=parts.path.replace("/article_hub/", "/article/"))
    if host == "seoul.co.kr" and parts.scheme == "https":
        match = re.fullmatch(r"/news/publicnews/(?:[a-z_]+/)+(\d{4})/(\d{2})/(\d{2})/(\d{14})",
                             parts.path, re.ASCII)
        if (match and match[4].startswith("".join(match.groups()[:3]))
                and parts.query in ("", "wlog_tag3=naver")):
            host = "go.seoul.co.kr"
            query = "id=" + match[4] + ("&" + parts.query if parts.query else "")
            parts = parts._replace(path="/news/newsView.php", query=query)
    return parts._replace(netloc=host).geturl()


def same_article(original, destination):
    try:
        return publisher_key(original) == publisher_key(destination)
    except ValueError:
        return False


def publisher_signal(response):
    """Identify gates. Never interact with authentication, CAPTCHA or comment controls."""
    if response.status_code in DENIALS:
        return "restricted"
    if response.status_code != 200:
        return ""
    soup = BeautifulSoup(response.text, "html.parser")
    if soup.select_one('form[action*="login" i] input[type="password" i]') and not soup.select_one(
            '#article-view-content-div, article[itemprop="articleBody"], #articleBody'):
        return "login"
    challenges = soup.select(CHALLENGE)
    if challenges:
        # Some local news CMSs embed a non-member reply form on every story.
        # Only exempt that exact input on an identified, readable public article.
        bodies = soup.select("#article-view-content-div")
        links = soup.select('meta[property="og:url"][content]')
        replies = soup.select(COMMENT_ONLY)
        if (len(bodies) != 1 or len(links) != 1 or not same_article(response.url, links[0]["content"])
                or len(bodies[0].get_text(" ", strip=True)) < 140
                or bodies[0].select_one(CHALLENGE) or bodies[0].find_parent(id="reply")
                or len(challenges) != 1 or len(replies) != 1 or challenges[0] is not replies[0]):
            return "captcha"
    if (urlsplit(response.url).hostname or "").removeprefix("www.") == "sedaily.com":
        article = soup.select_one("#article-body.view")
        if article and len(article.get_text(" ", strip=True)) >= 140:
            # The notification subscription needs a login. Leave any article gate intact.
            for label in soup.select(".alarm-box .alarm-content .alarm-login p"):
                if label.get_text(" ", strip=True) == "알림서비스는 로그인 후 이용 가능합니다":
                    label.extract()
    # A news story can report on access restrictions. Do not read its prose
    # as a service notice. A banner outside it must still stop the request.
    for body in soup.select("#article-view-content-div, #articleBody, #article-body, [itemprop=articleBody]"):
        if len(body.get_text(" ", strip=True)) >= 140:
            body.extract()
    if RESTRICTION.search(soup.get_text(" ", strip=True)[:450]):
        return "restriction_notice"
    return ""
