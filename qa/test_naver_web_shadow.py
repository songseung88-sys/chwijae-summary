"""Isolated public-page fixtures and production collector handoff."""
import unittest
from unittest.mock import Mock, patch

from requests import Request, RequestException, Response
from qa.naver_web_shadow import PublicSession, news1_dateline, verify
from qa.test_naver_web import Q, QUERIES, CARD, DAY
from naver_web.core import run_day, SearchError


def response(url, body, status=200):
    result = Response()
    result.status_code = status
    result.url = url
    result._content = body.encode()
    result.encoding = "utf-8"
    return result


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.report, self.groups = run_day(lambda q, *args: [CARD] if q == Q else [],
                                           DAY, QUERIES)

    def test_real_parsers_and_fake_store(self):
        def get(session, url, **_):
            if "n.news.naver.com" in url:
                html = """<span class="_ARTICLE_DATE_TIME" data-date-time="2026-12-26 10:20:00"></span>
                <div class="media_end_head_journalist_name">홍길동 기자</div>
                <div id="dic_area">취재를 종합하면 본지 취재결과 취재에 따르면 취재를 한 결과
                본보 취재 결과 본지 확인결과 여섯 가지 표현을 모두 포함하는 기사입니다.</div>"""
            else:
                html = "<html><h1>원문</h1></html>"
            r = response(url, html)
            session.observe(r)
            return r
        with patch.object(PublicSession, "get", get), patch("qa.naver_web_shadow.time.sleep"):
            result = verify(self.report, self.groups, DAY)
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(result["clock_sources"], {"naver": 1})
        self.assertEqual(result["reporters_found"], 1)
        self.assertEqual(result["phrase_totals"], [1, 1, 1, 1, 1, 1])
        self.assertEqual(result["by_source"], {"NAVER_FALLBACK": 1})

    def test_access_restriction_stops_before_replay(self):
        def get(session, url, **_):
            session.observe(response("https://n.news.naver.com/", "", 429))
        with patch.object(PublicSession, "get", get), patch("qa.naver_web_shadow.replay") as replay:
            with self.assertRaisesRegex(SearchError, "access_restricted"):
                verify(self.report, self.groups, DAY)
            replay.assert_not_called()

    def test_no_private_hosts_or_api(self):
        with PublicSession() as session:
            for url in ("http://127.0.0.1/", "http://169.254.169.254/",
                        "https://naverapihub.apigw.ntruss.com/search/v1/news",
                        "https://firestore.googleapis.com/"):
                with self.assertRaises(RequestException):
                    session.send(Request("GET", url).prepare())

    def test_labeled_clocks_exclude_modified_and_unrelated_times(self):
        cases = (
            ("www.kukinews.com", """<div class="box view-header"><div class="publishDate">
             <span>승인 2026-12-26 20:45:24</span><span>수정 2026-12-27 01:02:03</span>
             </div></div>""", "2026-12-26 20:45:24"),
            ("www.chosun.com", """<div class="article-dateline">
             <span class="inputDate">입력 2026.12.26. 00:35</span>
             <span class="upDate">업데이트 2026.12.26. 08:12</span>
             </div>""", "2026-12-26 00:35"),
        )
        for host, html, stamp in cases:
            with PublicSession() as session:
                session.observe(response("https://"+host+"/news/1", html))
                self.assertEqual(session.publication({"published_at": "2026-12-25T15:35:00"}), stamp)
            with PublicSession() as session:
                session.observe(response("https://other.example.org/", html))
                self.assertIsNone(session.publication({}))

    def test_rendered_publisher_header_read_once(self):
        url = "https://www.kukinews.com/article/view/kuk000"
        with PublicSession() as session:
            session.browser = Mock()
            page = session.browser.new_page.return_value
            page.url = url
            page.goto.return_value.status = 200
            page.locator.return_value.first.is_visible.return_value = False
            page.content.return_value = """<div class="view-header">
            <div class="publishDate">승인 <span>2026-12-26 20:45:24</span> 수정 2026-12-27 00:12</div></div>"""
            session.rendered_response(url, "kukinews.com")
            self.assertEqual(session.publication({}), "2026-12-26 20:45:24")
            page.goto.assert_called_once()
            page.close.assert_called_once()
            page.goto.return_value.status = 403
            with self.assertRaises(RequestException):
                session.rendered_response(url, "kukinews.com")
            page.content.assert_called_once()

    def test_dateline_not_body_mentions(self):
        url = "https://www.news1.kr/news/123"
        line = "(서울=뉴스1) 홍길동 김한글 기자 = 기사 본문"
        self.assertEqual(news1_dateline(line, url), "홍길동, 김한글")
        self.assertEqual(news1_dateline("사진 설명\n" + line, url), "홍길동, 김한글")
        self.assertFalse(news1_dateline(line + "\n" + line, url))
        self.assertFalse(news1_dateline(line, "https://www.example.org"))
        self.assertFalse(news1_dateline("본문 인용 " + line, url))
        self.assertFalse(news1_dateline("(서울=뉴스1) 공동 취재팀 기자 = 기사", url))

    def test_no_retries_after_publisher_restriction(self):
        url = "https://www.example.org/story"
        with PublicSession() as session, patch("socket.getaddrinfo") as dns:
            with self.assertRaises(RequestException):
                session.observe(response(url, "", 403))
            with self.assertRaises(RequestException):
                session.send(Request("GET", url + "2").prepare())
            self.assertFalse(session.blocked)
            dns.assert_not_called()

    def test_structured_time_only_for_an_unambiguous_header(self):
        header = '<div class="article-head"><span class="info-text">입력 2026.12.26 16:10</span></div>'
        update = header.replace("입력", "수정").replace("16:10", "16:15")
        for body, expected in ((header + update, "2026-12-26 16:10"), (update, None),
                               (header + header.replace("16:10", "17:00"), None),
                               (header.replace("article-head", "comments"), None)):
            with PublicSession() as session:
                session.observe(response("https://www.example.org/1", body))
                self.assertEqual(session.publication({}), expected)
