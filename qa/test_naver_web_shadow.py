"""Isolated public-page fixtures and production collector handoff."""
from contextlib import redirect_stdout
import io
import os
import unittest
from unittest.mock import Mock, patch

from requests import Request, RequestException, Response
from requests.exceptions import ConnectionError, ReadTimeout, SSLError
from classifier import main as classifier
from qa.naver_web_shadow import PublicSession, verify
from naver_web.content import news1_dateline
from qa.test_collector_run_reliability import Document, FakeDB
from qa.test_target_phrase_expansion import load_targets
from qa.test_naver_web import Q, QUERIES, CARD, DAY
from naver_web.core import AccessRestricted, run_day, SearchError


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
                본보 취재 결과 본지 확인결과 여섯 가지 표현을 모두 포함하는 기사입니다.
                기사 전문이 충분한 길이여야 하고 제목과 요약만으로 승인되는 경우가 없어야 합니다.
                운영 아카이브에 쓰는 본문 확인 절차와 같은 기준을 적용하는 예시입니다.</div>"""
            else:
                html = "<html><h1>원문</h1></html>"
            r = response(url, html)
            session.observe(r)
            return r
        memory = FakeDB()
        with patch.object(PublicSession, "get", get), patch("qa.naver_web_shadow.time.sleep"), \
                patch("qa.naver_web_shadow.FakeDB", return_value=memory):
            result = verify(self.report, self.groups, DAY)
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(result["clock_sources"], {"naver": 1})
        self.assertEqual(result["reporters_found"], 1)
        self.assertEqual(result["phrase_totals"], [1, 1, 1, 1, 1, 1])
        self.assertEqual(result["by_source"], {"NAVER_FALLBACK": 1})
        stored, = (d.data for d in memory.docs.values() if d.exists)
        self.assertEqual(stored["api_pubdate"], "2026-12-26T10:20:00+09:00")
        self.assertIn("취재를 종합하면", stored["body_text_private"])
        self.assertNotEqual(classifier.article_input_hash(stored),
                            classifier.article_input_hash(dict(stored, body_text_private="")))
        archive = load_targets("archive/main.py", {"phrase_counts"})
        self.assertEqual(archive["phrase_counts"](stored), stored["phrase_counts"])
        api = load_targets("api/main.py", {"target_counts_for_article"})
        self.assertEqual(api["target_counts_for_article"](stored), stored["phrase_counts"])

    def test_three_classifier_passes_for_more_than_two_hundred(self):
        # Run real selection and status updates on synthetic articles only.
        docs = [Document(dict(status="accepted", title_resolved="기사", body_text_private="시험"))
                for _ in range(210)] + [Document(dict(status="rejected"))]
        for doc in docs:
            doc.reference = doc
        db = Mock()
        query = db.collection.return_value.order_by.return_value
        query.limit.side_effect = lambda limit: Mock(stream=lambda: docs[:limit])
        model = dict(primary="사회", secondary="교육", tertiary="없음", topic_tags=[],
                     confidence=0.8, reason_short="시험")
        counts = []
        with patch.dict(os.environ, {"OPENAI_API_KEY": "fixture", "CLASSIFY_LIMIT": "100",
                                     "CLASSIFY_FORCE": "false"}, clear=True), \
                patch.object(classifier.firestore, "Client", return_value=db), \
                patch.object(classifier, "call_openai", return_value=(model, "mock", {})), \
                patch("requests.sessions.Session.send", side_effect=AssertionError("No network")), \
                redirect_stdout(io.StringIO()):
            for _ in range(3):
                classifier.main()
                counts.append(sum(d.data.get("taxonomy_version") == classifier.TAXONOMY_VERSION
                                  for d in docs))
        self.assertEqual(counts, [100, 200, 210])
        self.assertFalse(docs[-1].writes)

    def test_access_restriction_stops_before_replay(self):
        def get(session, url, **_):
            session.observe(response("https://n.news.naver.com/", "", 429))
        with patch.object(PublicSession, "get", get), patch("qa.naver_web_shadow.replay") as replay:
            with self.assertRaisesRegex(SearchError, "access_restricted"):
                verify(self.report, self.groups, DAY)
            replay.assert_not_called()

    def test_distinguish_denials_and_redirects_without_logging_content(self):
        url="https://n.news.naver.com/article/001/001?private=secret"
        for code, body, location, reason in (
            (401,"","","http_401"), (403,"","","http_403"), (429,"","","http_429"),
            (302,"","https://nid.naver.com/login?secret","login"),
            (302,"","https://captcha.naver.com/verify","captcha"),
            (200,'<script src="https://captcha.naver.com/a.js"></script>',"","captcha_reference"),
            (200,"<input name='captcha'>","","captcha"),
            (200,"<h1>서비스 이용이 제한되었습니다</h1>","","restriction_notice"),
        ):
            with self.subTest(reason=reason), PublicSession() as session:
                r = response(url,body,code)
                if location:
                    r.headers["Location"]=location
                with self.assertRaises(RequestException):
                    session.observe(r)
                self.assertTrue(session.blocked)
                self.assertEqual(session.signal,reason)
                self.assertFalse(session.responses)
                with patch("socket.getaddrinfo") as dns, self.assertRaises(RequestException):
                    session.send(Request("GET",url).prepare())
                dns.assert_not_called()
        with PublicSession() as session:
            session.observe(response(url,"<div id='dic_area'>서비스 이용이 제한된 사건을 취재했다.</div>"))
            self.assertFalse(session.blocked)

    def test_denied_portal_does_not_fall_back_or_retry(self):
        calls=[]
        def get(session,url,**kwargs):
            calls.append(url)
            session.observe(response(url,"secret input",403))
        with patch.object(PublicSession,"get",get), patch("qa.naver_web_shadow.replay") as replay:
            with self.assertRaises(AccessRestricted) as raised:
                verify(self.report,self.groups,DAY)
            self.assertEqual(raised.exception.info,dict(stage="portal_article",signal="http_403",
                                                         checked_before_stop=0,planned=1))
            self.assertEqual(len(calls),1)
            replay.assert_not_called()

    def test_shared_script_is_not_itself_a_challenge_on_an_article(self):
        from qa.naver_web_shadow import portal_signal
        markup = ('<script src="https://captcha.naver.com/common.js"></script>'
                  '<div id="dic_area">' + '취재를 종합하면 자동입력 방지에 대한 기사다. ' * 9 + '</div>')
        url = CARD["naver_url"]
        self.assertFalse(portal_signal(response(url, markup)))
        for tag in ('<input name="captcha">', '<form action="/captcha"></form>',
                    '<img src="https://captcha.naver.com/image">',
                    '<iframe src="https://captcha.naver.com/challenge"></iframe>'):
            self.assertEqual(portal_signal(response(url, markup + tag)), "captcha")
        login = '<form action="https://nid.naver.com/login"><input type="password"></form>'
        self.assertEqual(portal_signal(response(url, markup + login)), "login")
        notice = '<h1>접근이 제한되었습니다</h1>'
        self.assertEqual(portal_signal(response(url, markup + notice)), "restriction_notice")
        for code in (401, 403, 429):
            self.assertEqual(portal_signal(response(url, markup, code)), f"http_{code}")
        self.assertEqual(portal_signal(response("https://nid.naver.com/", markup)), "login")
        self.assertEqual(portal_signal(response("https://n.news.naver.com/", markup)), "captcha_reference")
        self.assertEqual(portal_signal(response(url, markup.split(">취재")[0])), "captcha_reference")

    def test_short_publisher_clock_never_uses_an_edit_or_footer(self):
        from bs4 import BeautifulSoup
        from naver_web.adapter import labeled_time
        url = "https://www.medigatenews.com/news/123"
        html = """<div class="bbs_view_wrap"><div class="newsinfo"><p class="update">
          <span class="date">기사입력시간 26.12.26 08:15</span>
          <span class="date">최종 업데이트 26.12.27 12:30</span></p></div></div>"""
        self.assertEqual(labeled_time(BeautifulSoup(html, "html.parser"), url), "2026-12-26 08:15")
        for invalid in (html.replace("기사입력시간", "수정"), html.replace("bbs_view_wrap", "footer"),
                        html.replace("12.26", "02.30"), html + html.replace("08:15", "09:15")):
            self.assertIsNone(labeled_time(BeautifulSoup(invalid, "html.parser"), url))

    def test_publisher_paragraphs_must_match_flattened_article_text_and_counts(self):
        from collector import main as collector
        parts = ["취재를 종합하면 첫 문단입니다.", "두 번째 문단입니다. " * 70, "마지막 문단입니다. " * 70]
        parts = [p.strip() for p in parts]
        body = " ".join(parts)
        html = ('<div class="bbs_view_wrap"><div class="content_print"><div class="contarea">'
                + "<br><br>".join(parts) + "</div></div></div>")
        for page, expected in ((html, parts), (html.replace("마지막", "수정"), [body])):
            parsed = dict(body=body, paragraphs=[body], phrase_counts=collector.target_phrase_counts(body),
                          phrase_contexts=collector.phrase_contexts([body]))
            self.assertTrue(collector.suspicious_context(parsed))
            with PublicSession() as session:
                session.observe(response("https://www.medigatenews.com/news/123", page))
                session.publication(parsed)
            self.assertEqual(parsed["paragraphs"], expected)
            self.assertEqual(parsed["phrase_contexts"], collector.phrase_contexts(expected))
            self.assertEqual(parsed["phrase_counts"], collector.target_phrase_counts(body))

    def test_publisher_credits_require_same_article_and_corroboration(self):
        from bs4 import BeautifulSoup
        from qa.naver_web_shadow import publisher_author
        for url, content in (
            ("https://www.newsis.com/view/123", """
              <script type="application/ld+json">
              {"@type":"NewsArticle","url":"https://www.newsis.com/view/123",
               "author":[{"@type":"Person","name":"홍길동 인턴"}]}</script>
              <div class="viewer"><article>[서울=뉴시스]홍길동 인턴 기자 = 기사</article></div>"""),
            ("https://www.bloter.net/news/articleView.html?idxno=123", """
              <meta property="og:article:author" content="홍길동 산업부장(부국장)">
              <header class="article-view-header"><ul class="infomation">
              <li><i>기자명</i> 홍길동 산업부장(부국장)</li></ul></header>"""),
            ("https://www.dailymedi.com/news/news_view.php?wr_id=123", """
              <meta property="og:article:author" content="홍길동">
              <meta name="twitter:creator" content="홍길동">"""),
        ):
            html = f'<meta property="og:url" content="{url}">' + content
            with self.subTest(url=url), PublicSession() as session, patch.object(session, "rendered_response") as js:
                session.observe(response(url, html))
                parsed = dict(ok=True, phrase_count=1)
                if "newsis.com" in url:
                    parsed.update(reporters="인턴", published_at="2026-12-26 08:00")
                session.publication(parsed)
                self.assertEqual(parsed.get("reporters"), "홍길동")
                js.assert_not_called()
                for invalid in (html.replace("123", "456", 1), html.replace("홍길동", "가나다", 1),
                                html.replace("홍길동", "인턴"), html.replace("홍길동", "편집국")):
                    self.assertEqual(publisher_author(BeautifulSoup(invalid, "html.parser"), url), "")

    def test_publisher_only_replay_never_contacts_a_site_or_counts_a_refusal_as_empty(self):
        from qa.naver_web_shadow import replay_publishers
        url = "https://example.org/news?id=12"
        body = ('<meta property="article:published_time" content="2026-12-26T08:00:00+09:00">'
                '<meta name="author" content="홍길동"><h1>시험</h1>'
                '<div id="articleBody"><p>취재를 종합하면 ' + '본문 검증을 위한 예시입니다. ' * 12 + '</p></div>')
        pages = [(url + "&utm_source=test", response(url, body)),
                 (url + "1", response(url + "1", "", 403)),
                 (url + "2", None), (url + "3", response(url, body)),
                 (url + "4", response(CARD["naver_url"], body)),
                 (url + "5", response(url + "5", body.replace("12-26", "12-25")))]
        with patch("socket.getaddrinfo") as dns, patch.object(PublicSession, "rendered_response") as js:
            result = replay_publishers(DAY, pages)
            dns.assert_not_called()
            js.assert_not_called()
        self.assertEqual(result["total"], 6)
        self.assertEqual(result["verified_bodies"], 2)
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(result["reporters_found"], 1)
        self.assertEqual(result["by_source"], {"ORIGINAL": 1})
        self.assertEqual(result["pending"], {"restricted": 1, "not_available": 1,
                                             "article_mismatch": 2, "outside_day": 1})
        self.assertEqual(result["state"], "needs_review")
        self.assertNotIn("홍길동", str(result))
        self.assertNotIn(url, str(result))
        for invalid in ([], [(CARD["naver_url"], None)], [(url, None), (url + "&mtm_x=1", None)]):
            with self.assertRaises(ValueError):
                replay_publishers(DAY, invalid)

    def test_publisher_clock_and_signature_are_header_only(self):
        from naver_web.adapter import labeled_time,header_reporters
        from bs4 import BeautifulSoup
        kw="http://www.kwangju.co.kr/article.php?aid=12"
        html="<div class='Tline'><div class='read_time'>2026년 12월 27일(일) 21:30</div></div>"
        self.assertEqual(labeled_time(BeautifulSoup(html,"html.parser"),kw),"2026-12-27 21:30")
        self.assertIsNone(labeled_time(BeautifulSoup(html.replace("Tline","footer"),"html.parser"),kw))
        self.assertIsNone(labeled_time(BeautifulSoup(html+html.replace("21:30","21:41"),"html.parser"),kw))
        body="""<header class="article-view-header"><section class="article-head-info">
          <div class="info-text"><ul class="no-bullet"><li>가나다 기자</li><li>승인 00:00</li></ul></div>
          </section></header><div class="view-editors">다른이 기자</div>"""
        soup=BeautifulSoup(body,"html.parser")
        self.assertEqual(header_reporters(soup,"https://www.babytimes.co.kr/news/"),"가나다")
        self.assertEqual(header_reporters(soup,"https://notbabytimes.co.kr/news/"),"")

    def test_rolling_selection_and_expired_budget(self):
        from naver_web.rolling import merge, summary
        from naver_web.core import KST
        from datetime import datetime
        now = datetime.combine(DAY, datetime.min.time(), KST)
        alternate = dict(CARD, original_url="https://example.org/b", naver_url="")
        report, groups = run_day(lambda q, *a: [CARD, alternate] if q == Q else [], DAY, QUERIES)
        report["wall_seconds"] = 1
        calls = []
        def get(session, url, **_):
            calls.append(url)
            html = ('<meta property="article:published_time" content="2026-12-26T07:00:00+09:00">'
                    '<div id="articleBody"><p>취재를 종합하면 시험 대상에 해당하는 문구를 포함한 기사입니다. '
                    '기존 본문 수집기가 짧은 안내 문장을 기사로 잘못 분류하지 않도록 하는 길이 조건도 함께 검사합니다. '
                    '이번 시험에서는 두 번째 기사만 확인하고 첫 번째 기사는 저장한 상태를 그대로 유지합니다. '
                    '저장소로 전달되는 글에는 머리말과 문단이 포함되며 미리보기는 사용할 수 없습니다.</p></div>')
            r = response(url, html)
            session.observe(r)
            return r
        with patch.object(PublicSession, "get", get), patch("qa.naver_web_shadow.time.sleep"):
            empty = merge(None, report, groups, DAY, now, verify, set(), 0)
            self.assertFalse(calls)
            self.assertEqual(summary(DAY, empty)[1]["pending"], {"deferred": 2})
            empty["rows"][0].update(status="verified", attempts=1, byline=True)
            full = merge(empty, report, groups, DAY, now, verify, set(), None)
            self.assertEqual(calls, [alternate["original_url"]])
            self.assertEqual(summary(DAY, full)[1]["accepted"], 2)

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

    def test_exclude_captions_before_reading_a_signed_lead(self):
        html = ('<div id="dic_area"><span class="end_photo_org"><em class="img_desc">'
                '(서울=뉴스1) 김사진 기자 = 사진 설명</em></span>'
                '<figure><figcaption>사진 설명</figcaption></figure>'
                '\ufeff(서울=뉴스1) 홍길동 김한글 기자 = 본문입니다.</div>')
        with PublicSession() as session:
            session.observe(response("https://n.news.naver.com/article/421/123", html))
            parsed = {}
            session.publication(parsed, naver=True)
            self.assertNotIn("김사진", parsed["signed_lead"])
            self.assertEqual(news1_dateline(parsed["signed_lead"], "https://news1.kr/local/1"),
                             "홍길동, 김한글")

    def test_only_matching_portal_metadata_can_supply_people_and_publication_time(self):
        url = "https://n.news.naver.com/article/421/00123"
        html = """<script type="application/ld+json">{"@type":"NewsArticle",
                 "url":"https://n.news.naver.com/mnews/article/421/00123?sid=102",
                 "author":[{"@type":"Person","name":"김한글 기자"},
                 {"@type":"Organization","name":"신문사"},{"@type":"Person","name":"홍길동"}],
                 "datePublished":"2026-12-25T23:20:00Z","dateModified":"2026-12-27T12:00:00Z"}
                 </script>"""
        for body, names, clock in (
                (html, "김한글, 홍길동", "2026-12-25T23:20:00Z"),
                (html.replace("00123", "00124"), "", None),
                (html.replace("datePublished", "unrelated"), "김한글, 홍길동", None)):
            with PublicSession() as session:
                session.observe(response(url, body))
                parsed = {}
                self.assertEqual(session.publication(parsed, naver=True), clock)
                self.assertEqual(parsed.get("reporters", ""), names)

    def test_korean_clocks_require_original_input_and_valid_time(self):
        from naver_web.adapter import header_clock
        for raw, expected in (
                ("최초 입력 2026. 1. 2. 오전 12:01", "2026-01-02 00:01"),
                ("입력일시 2026년 12월 23일 (수) 오후 1:01:30 수정 14:00", "2026-12-23 13:01:30"),
                ("입력 2026.12.23. 오후 12:01", "2026-12-23 12:01"),
                ("입력 2026.12.23. 오후 14:01", None), ("입력 2026.02.30 10:00", None),
                ("입력 2026.12.23 24:01", None), ("입력 2026.12.23", None),
                ("수정 2026.12.23 18:00", None), ("입력 1시간 전", None)):
            self.assertEqual(header_clock(raw, "입력"), expected, raw)

    def test_optional_js_byline_cannot_overwrite_article_or_published_time(self):
        url = "https://www.dailymedi.com/news/news_view.php?wr_id=999997"
        raw = '<div id="viewHead"><div class="view_head"><div class="info"><span>2026.12.26 07:12</span></div></div></div>'
        header = '<div id="reporterBox"><div class="report">김한글 기자</div></div>'
        for rendered, author in ((response(url, header), "김한글"),
                                 (response(url.replace("999997", "999998"), header), ""),
                                 (RequestException("timeout"), "")):
            with PublicSession() as session, patch.object(session, "rendered_response", side_effect=[rendered]):
                session.observe(response(url, raw))
                parsed = dict(ok=True, body="원본", phrase_count=1)
                self.assertEqual(session.publication(parsed), "2026-12-26 07:12")
                self.assertEqual(parsed["body"], "원본")
                self.assertEqual(parsed.get("reporters", ""), author)
                session.rendered_response.assert_called_once_with(url, "dailymedi.com")

    def test_optional_byline_does_not_request_a_restricted_site_or_duplicate_a_name(self):
        url = "https://www.dailymedi.com/news/news_view.php?wr_id=999997"
        with PublicSession() as session, patch.object(session, "rendered_response") as view:
            session.observe(response(url, '<div id="reporterBox"><div class="report">김한글 기자</div></div>'))
            session.publication(dict(ok=True, phrase_count=1))
            session.restricted_hosts.add("dailymedi.com")
            session.observe(response(url, ""))
            session.publication(dict(ok=True, phrase_count=1))
            view.assert_not_called()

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

    def test_verified_publisher_clocks_and_joint_bylines(self):
        samples = [
            ("viva100.com", '<div class="news_tit_wrap"><div class="news_date">배포일 2026-12-23 17:00 수정일 2026-12-23 17:01 발행일 2026-12-24 5면</div></div>', "17:00"),
            ("dizzotv.com", '<div class="headline"><div class="input_date"><span>등록 2026.12.23 17:43 / 수정 2026.12.23 19:21</span></div></div>', "17:43"),
            ("dailymedi.com", '<div id="viewHead"><div class="view_head"><div class="info"><span>2026.12.23 12:31</span></div></div></div>', "12:31"),
            ("kyeonggi.com", '<div class="article_tit_wrap"><div class="article_date">승인 <span>2026-12-23 20:38</span></div></div>', "20:38"),
            ("yonhapnewstv.co.kr", '<div id="articleHeader"><div class="reporter-info"><span>입력 2026-12-23 07:23</span></div></div>', "07:23"),
            ("biz.chosun.com", '<div class="article-dateline"><span class="inputDate">입력 2026.12.23. 06:00</span></div>', "06:00"),
            ("mdilbo.com", '<div class="article_head"><span class="info_view"><span class="txt_info">입력 2026. 12. 23. 10:21</span></span></div>', "10:21"),
            ("worklaw.co.kr", '<ul class="view_wrap"><li><p>등록 : 2026-12-23 10:11 <span>수정 2026-12-27 09:00</span></p></li></ul>', "10:11"),
            ("nongmin.com", '<div class="view_cont"><div class="view_data"><div class="inr">입력 2026-12-23 05:35</div></div></div>', "05:35"),
            ("newstomato.com", '<div class="rn_sti_case"><div class="rn_sdate">2026-12-23 00:00:00</div></div>', "00:00:00"),
        ]
        for host, html, clock in samples:
            with self.subTest(host=host), PublicSession() as session:
                session.observe(response("https://"+host+"/1", html))
                self.assertEqual(session.publication({"published_at": "2026-12-22 23:00:00",
                                                      "reporters": "홍길동"}), "2026-12-23 "+clock)
        for url, html, expected in (
            ("https://www.newdaily.co.kr/1", '<div class="article-etc"><ul class="article-reporter"><li>특별취재팀=홍길동 (사회부) 기자</li></ul></div>', "홍길동"),
            ("https://www.greened.kr/1", '<div id="article-view-content-div"><p>김한글 기자</p><p class="auto-martop-20">홍길동 기자 test@example.org</p></div>', "홍길동"),
            ("https://www.kyeonggi.com/1", '<div id="article_wrap"><div class="report_box"><div class="profile_tit"><div>홍길동 기자 foo@example.org</div></div></div></div>', "홍길동"),
            ("https://n.news.naver.com/article/123/00012", '<div class="media_end_head_info_journalist"><em class="media_end_head_journalist_name">홍길동 기자</em><em class="media_end_head_journalist_name">김한글 기자</em></div>', "홍길동, 김한글"),
            ("https://www.greened.kr/1", '<p class="auto-martop-20">홍길동 기자 test@example.org</p>', ""),
            ("https://www.mdilbo.com/1", '<div class="article_head"><span class="info_view">홍길동 기자</span></div>', "홍길동"),
            ("https://worklaw.co.kr/1", '<div class="view_info_wrap"><div class="view_in_name">이지면 기자</div></div>', "이지면"),
            ("https://www.nongmin.com/1", '<div class="news_hawk"><ul class="teb_btn"><li id="writeName">김한글 기자</li></ul></div>', "김한글"),
            ("https://dailymedi.com/1", '<div id="reporterBox"><div class="report">김한글 기자 (<a>test@dailymedi.com</a>)<a>기자의 다른기사보기</a></div></div>', "김한글"),
            ("https://dailymedi.com/1", '<div class="addr"><div>편집국 test@dailymedi.com</div></div>', ""),
            ("https://dailymedi.com/1", '<p>홍길동 test@dailymedi.com</p>', ""),
        ):
            with self.subTest(url=url), PublicSession() as session:
                session.observe(response(url, html))
                parsed = {}
                session.publication(parsed, "naver.com" in url)
                self.assertEqual(parsed.get("reporters", ""), expected)


class PublisherFallbackTests(unittest.TestCase):
    BODY = "취재를 종합하면 " + "발행 시각과 작성자를 각각 확인하고 서로 다른 기사 본문이 섞이지 않도록 점검했다. " * 4
    STAMP = '<span class="_ARTICLE_DATE_TIME" data-date-time="2026-12-26 11:10:00"></span>'
    SIGNED = '<div class="media_end_head_journalist_name">김한글 기자</div>'

    def check(self, nav_html, orig_html=None, card=CARD):
        report, groups = run_day(lambda q, *a: [card] if q == Q else [], DAY, QUERIES)
        seen = []
        def get(session, url, **kwargs):
            seen.append(url)
            naver = "news.naver.com" in url
            body = nav_html if naver else orig_html
            if isinstance(body, list):
                body = body.pop(0)
            if isinstance(body, Exception):
                raise body
            r = response(url, body or "")
            session.observe(r)
            return r
        memory = FakeDB()
        with patch.object(PublicSession, "get", get), patch("qa.naver_web_shadow.time.sleep"), \
                patch("qa.naver_web_shadow.FakeDB", return_value=memory):
            result = verify(report, groups, DAY)
        doc = next((d.data for d in memory.docs.values() if d.exists), None)
        return seen, result, doc

    def original(self):
        return ('<meta property="article:published_time" content="2026-12-26T11:09:00+09:00">'
                '<div class="reporter">홍길동 기자</div><div id="articleBody"><p>' + self.BODY + '</p></div>')

    def test_portal_is_first_and_complete_copy_needs_no_extra_request(self):
        seen, result, doc = self.check(self.STAMP + self.SIGNED + '<div id="dic_area">'+self.BODY+'</div>')
        self.assertEqual(seen, [CARD["naver_url"]])
        self.assertEqual(result["body_sources"], {"naver": 1})
        self.assertEqual(doc["content_basis"], "NAVER")
        self.assertEqual(doc["publisher_original"], CARD["publisher"])

    def test_joint_signature_avoids_a_redundant_request_to_a_restricted_publisher(self):
        card = dict(CARD, original_url="https://www.news1.kr/politics/1", publisher="뉴스1")
        nav = (self.STAMP + '<div id="dic_area"><span class="end_photo_org">사진 설명</span>'
               '(서울=뉴스1) 홍길동 김한글 기자 = ' + self.BODY + '</div>')
        seen, result, doc = self.check(nav, None, card)
        self.assertEqual(seen, [CARD["naver_url"]])
        self.assertEqual(doc["reporters_resolved"], "홍길동, 김한글")
        self.assertEqual(result["publisher_checks"], {"NOT_NEEDED": 1})

    def test_missing_teaser_mismatched_and_timeout_try_publisher_once(self):
        for bad in ("<div>기사 준비 중</div>",
                    '<div id="dic_area">취재를 종합하면 이 글은 예시 미리보기 문장에 해당한다.</div>',
                    '<div id="dic_area">' + ("일반 기사입니다. " * 24) + '</div>',
                    RequestException("offline")):
            with self.subTest(kind=type(bad)):
                seen, result, doc = self.check(bad, self.original())
                self.assertEqual(seen, [CARD["naver_url"], CARD["original_url"]])
                self.assertEqual(result["body_sources"], {"publisher_fallback": 1})
                self.assertEqual(result["accepted"], 1)
                self.assertEqual(doc["content_basis"], "ORIGINAL")
                self.assertEqual(doc["reporters_resolved"], "홍길동")
                self.assertEqual(doc["api_pubdate"], "2026-12-26T11:09:00+09:00")
                self.assertEqual(doc["body_text_private"].strip(), self.BODY.strip())

    def test_original_byline_does_not_replace_successful_naver_body(self):
        nav = self.STAMP + '<div id="dic_area">'+self.BODY+'네이버 전송본의 문장입니다.</div>'
        seen, result, doc = self.check(nav, self.original())
        self.assertEqual(len(seen), 2)
        self.assertEqual(doc["reporters_resolved"], "홍길동")
        self.assertIn("네이버 전송본", doc["body_text_private"])
        self.assertEqual(result["body_sources"], {"naver": 1})
        self.assertEqual(result["reporter_sources"], {"ORIGINAL": 1})
        self.assertEqual(result["clock_sources"], {"naver": 1})

    def test_source_for_clock_is_independent_and_conflicts_stay_pending(self):
        nav = self.SIGNED + '<div id="dic_area">'+self.BODY+'</div>'
        seen, result, doc = self.check(nav, self.original())
        self.assertEqual(result["clock_sources"], {"original": 1})
        self.assertEqual(doc["api_pubdate"], "2026-12-26T11:09:00+09:00")
        self.assertEqual(doc["content_basis"], "NAVER")
        _, result, doc = self.check(self.STAMP, self.original().replace("12-26", "12-25"))
        self.assertIsNone(doc)
        self.assertEqual(result["pending"], {"date_conflict": 1})

    def test_origin_clock_and_byline_do_not_require_a_usable_publisher_body(self):
        nav = '<div id="dic_area">'+self.BODY+'</div>'
        _, result, doc = self.check(nav, self.original().replace(self.BODY, "짧은 요약"))
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(doc["content_basis"], "NAVER")
        self.assertEqual(doc["reporters_resolved"], "홍길동")
        self.assertEqual(doc["api_pubdate"], "2026-12-26T11:09:00+09:00")

    def test_same_article_posted_after_earlier_publisher_edition(self):
        nav = self.STAMP + '<div id="dic_area">'+self.BODY+'</div>'
        orig = self.original().replace("26T11:09", "25T16:24")
        _, result, doc = self.check(nav, orig)
        self.assertEqual(doc["api_pubdate"], "2026-12-26T11:10:00+09:00")
        self.assertEqual(doc["reporters_resolved"], "홍길동")
        self.assertEqual(result["time_notes"], {"earlier_original": 1})
        _, result, doc = self.check(nav, orig.replace("25T16:24", "24T16:24"))
        self.assertEqual(result["pending"], {"date_conflict": 1})
        self.assertIsNone(doc)

    def test_midnight_never_invents_a_clock_or_moves_an_article(self):
        orig = self.original().replace("26T11:09:00", "25T23:58:12")
        _, result, doc = self.check("", orig, dict(CARD, naver_url=""))
        self.assertIsNone(doc)
        self.assertEqual(result["pending"], {"midnight_boundary": 1})

    def test_different_portal_article_redirect_does_not_supply_body_or_time(self):
        def get(session, url, **_):
            if "news.naver.com" in url:
                r = response("https://n.news.naver.com/article/999/99991",
                             self.STAMP + self.SIGNED + '<div id="dic_area">'+self.BODY+'</div>')
            else:
                r = response(url, self.original())
            session.observe(r)
            return r
        report, groups = run_day(lambda q, *a: [CARD] if q == Q else [], DAY, QUERIES)
        with patch.object(PublicSession, "get", get), patch("qa.naver_web_shadow.time.sleep"):
            result = verify(report, groups, DAY)
        self.assertEqual(result["body_sources"], {"publisher_fallback": 1})
        self.assertEqual(result["fallback_reasons"], {"ARTICLE_MISMATCH": 1})
        self.assertEqual(result["clock_sources"], {"original": 1})

    def test_missing_link_and_unverified_bodies(self):
        seen, result, doc = self.check("", self.original(), dict(CARD, naver_url=""))
        self.assertEqual(seen, [CARD["original_url"]])
        self.assertEqual(result["body_sources"], {"publisher_only": 1})
        _, result, doc = self.check(self.STAMP, "<article>취재를 종합하면</article>")
        self.assertIsNone(doc)
        self.assertEqual(result["pending"], {"body_unavailable": 1})

    def test_shadow_handoff_uses_the_same_article_boundaries_as_saved_pages(self):
        fixture = ArticleDomTests
        card = dict(CARD, original_url=fixture.SBS, publisher="SBS Biz", naver_url="")
        html = (f'<link rel="canonical" href="{fixture.SBS}">' + fixture.TIME + fixture.HEADER +
                fixture.ROOT + '<h6>본지 취재 결과</h6>' + self.BODY + '</div></div>')
        seen, result, doc = self.check("", html, card)
        self.assertEqual(seen, [fixture.SBS])
        self.assertEqual(result["phrase_totals"], [1, 0, 0, 0, 0, 0])
        self.assertEqual(result["time_notes"], {"publication_clock_diff": 1})
        self.assertEqual(result["reporters_found"], 1)
        _, result, doc = self.check("", html.replace(fixture.ROOT, "<div><div>"), card)
        self.assertIsNone(doc)
        self.assertEqual(result["pending"], {"body_unavailable": 1})

    def test_a_failed_read_and_a_nonmatch_are_not_a_verified_exclusion(self):
        for text in ("", "본문 준비 중", "본문에서 해당 표현을 확인할 수 없습니다. " * 15):
            _, result, doc = self.check(self.STAMP + '<div id="dic_area">'+text+'</div>',
                                        RequestException("timeout"))
            self.assertEqual(result["pending"], {"body_unavailable": 1})
            self.assertEqual(result["rejected"], 0)
            self.assertIsNone(doc)

    def test_transient_retry_only_when_the_alternate_did_not_resolve_the_article(self):
        seen, result, doc = self.check(ReadTimeout(), self.original())
        self.assertEqual(len(seen), 2)
        self.assertEqual(result["transport_retries"], {})
        self.assertEqual(result["fallback_reasons"], {"TIMEOUT": 1})
        seen, result, doc = self.check("", [ConnectionError(), self.original()], dict(CARD, naver_url=""))
        self.assertEqual(seen, [CARD["original_url"]] * 2)
        self.assertEqual(result["recovered_after_retry"], 1)
        self.assertEqual(result["transport_retries"], {"publisher_CONNECTION_ERROR": 1})
        nav = self.STAMP + self.SIGNED + '<div id="dic_area">'+self.BODY+'</div>'
        seen, result, doc = self.check([ReadTimeout(), nav], RequestException("restricted"))
        self.assertEqual(seen, [CARD["naver_url"], CARD["original_url"], CARD["naver_url"]])
        self.assertEqual(result["body_sources"], {"naver": 1})
        self.assertEqual(result["recovered_after_retry"], 1)

    def test_transport_retry_does_not_repeat_a_tls_or_policy_failure(self):
        for error, count in ((SSLError(), 1), (RequestException("restricted"), 1), (ReadTimeout(), 2)):
            seen, result, doc = self.check("", error, dict(CARD, naver_url=""))
            self.assertEqual(seen, [CARD["original_url"]] * count)
            self.assertEqual(result["recovered_after_retry"], 0)
            self.assertEqual(result["pending"], {"body_unavailable": 1})

    def test_portal_only_card_honors_explicit_publisher_link_without_repeating_portal(self):
        link = '<a class="media_end_head_origin_link" href="https://example.org/story">기사원문</a>'
        seen, result, doc = self.check(link, self.original(), dict(CARD, original_url=CARD["naver_url"]))
        self.assertEqual(seen, [CARD["naver_url"], "https://example.org/story"])
        self.assertEqual(doc["original_url"], "https://example.org/story")
        self.assertEqual(result["body_sources"], {"publisher_fallback": 1})
        seen, result, _ = self.check(self.STAMP, "", dict(CARD, original_url=CARD["naver_url"]))
        self.assertEqual(seen, [CARD["naver_url"]])
        self.assertEqual(result["pending"], {"body_unavailable": 1})

    def test_quality_agrees_with_archive(self):
        from naver_web.content import body_problem, collector
        from qa.test_collector_run_reliability import function
        env = dict(parser=collector, BODY_LIMIT=47500, MAX_BODY_PARTS=3)
        function("archive/main.py", "body_quality", env)
        for body in ("", "취재를 종합하면" + "가" * 40, self.BODY, self.BODY + "__NEXT_DATA__",
                     "가"*200, "취재를 종합하면" + "가"*42000):
            valid, code = env["body_quality"]({"body": body})
            self.assertEqual(body_problem({"body": body}), code)


class PublisherOnlyTests(unittest.TestCase):
    URL = "https://www.example.org/news/articleView.html?idxno=123"
    ARTICLE = ('<meta property="og:url" content="' + URL + '">'
               '<meta property="article:published_time" content="2026-12-26T08:00:00+09:00">'
               '<div id="article-view-content-div"><p>취재를 종합하면 ' + "공개 본문입니다. " * 24 + '</p></div>')
    REPLY = ('<article id="reply" class="article-reply"><div id="reply-modal">'
             '<div class="reply-login"><div id="nomember-info"><input name="captcha">'
             '</div></div></div></article>')
    ALLOW = "User-agent: *\nDisallow: /admin/"

    def test_optional_reply_is_not_an_article_gate(self):
        from naver_web.publisher import publisher_signal
        page = self.ARTICLE + self.REPLY
        self.assertEqual(publisher_signal(response(self.URL, page)), "")
        for text in (self.REPLY, page.replace("123", "456"), page.replace("reply-modal", "login"),
                     page + '<iframe src="/captcha/">', page + '<input name="captcha">',
                     page.replace("공개 본문입니다.", "")):
            self.assertEqual(publisher_signal(response(self.URL, text)), "captcha")
        self.assertEqual(publisher_signal(response(self.URL, page + "<p>접근이 제한되었습니다</p>")),
                         "restriction_notice")
        self.assertEqual(publisher_signal(response(self.URL, page, 429)), "restricted")

    def test_sedaily_alert_is_scoped_and_does_not_cancel_a_real_gate(self):
        from naver_web.publisher import publisher_signal
        url = "https://www.sedaily.com/article/123"
        page = ('<div class="alarm-box"><div class="alarm-content"><div class="alarm-login">'
                '<p>알림서비스는 로그인 후 이용 가능합니다</p></div></div></div>'
                '<div id="article-body" class="view">' + "취재를 종합하면 해당 문구가 있습니다. " * 9 + "</div>")
        self.assertEqual(publisher_signal(response(url, page)), "")
        for html in (page.replace("alarm-box", "paywall"), page + "<p>로그인 후 열람 가능합니다</p>",
                     page.replace("article-body", "short")):
            self.assertEqual(publisher_signal(response(url, html)), "restriction_notice")

    def test_same_article_only_preserves_data_and_domains(self):
        from naver_web.publisher import same_article
        sbs = "https://biz.sbs.co.kr/article_hub/20000000001?division=NAVER"
        seoul = "https://www.seoul.co.kr/news/publicnews/local/2026/12/26/20261226000001?wlog_tag3=naver"
        go = "https://go.seoul.co.kr/news/newsView.php?id=20261226000001&wlog_tag3=naver"
        for a, b in ((sbs, sbs.replace("article_hub", "article")), (seoul, go)):
            self.assertTrue(same_article(a, b))
            self.assertFalse(same_article(a, b.replace("1?", "2?").replace("1&", "2&")))
            self.assertFalse(same_article(a, b.replace("https:", "http:")))
            self.assertFalse(same_article(a, b.replace(".kr/", ".kr.example.org/")))
            self.assertFalse(same_article(a, b + "&ad=2"))
        self.assertFalse(same_article(seoul.replace("12/26", "12/24"), go))
        self.assertFalse(same_article(self.URL, CARD["naver_url"]))

    def test_header_credit_requires_original_url_and_matching_metadata(self):
        from bs4 import BeautifulSoup
        from qa.naver_web_shadow import publisher_author
        for host, raw, line in (("dynews.co.kr", "김한글", '<ul class="infomation"><li>기자명 김한글</li></ul>'),
                                ("babytimes.co.kr", "김한글 대기자",
                                 '<div class="info-text"><ul class="no-bullet"><li>김한글 대기자</li></ul></div>'),
                                ("headlinejeju.co.kr", "김한글 기자", '<div class="info-text"><ul class="no-bullet">'
                                 '<li>김한글 기자 <a>test@example.org</a></li></ul></div>')):
            url = f"https://www.{host}/news/articleView.html?idxno=123"
            html = (f'<meta property="og:url" content="{url}"><meta property="og:article:author" content="{raw}">'
                    f'<meta name="twitter:creator" content="{raw}"><header class="article-view-header">{line}</header>')
            self.assertEqual(publisher_author(BeautifulSoup(html, "html.parser"), url), "김한글")
            for invalid in (html.replace("김한글", "편집국"), html.replace("김한글", "윤가상", 1),
                            html.replace("123", "999"), html.replace("article-view-header", "footer")):
                self.assertEqual(publisher_author(BeautifulSoup(invalid, "html.parser"), url), "")

    def test_timeout_retry_once_and_cache_policy(self):
        from qa.naver_web_publishers import PublisherReader
        policy = response("https://www.example.org/robots.txt", self.ALLOW)
        first = response(self.URL, self.ARTICLE + self.REPLY)
        second = response(self.URL + "4", self.ARTICLE)
        reader = PublisherReader(get=Mock(side_effect=[ReadTimeout(), policy, ReadTimeout(), first, second]))
        with patch("time.sleep"):
            self.assertIs(reader.read(first.url), first)
            self.assertIs(reader.read(second.url), second)
        self.assertEqual(reader.get.call_count, 5)
        self.assertEqual(reader.stats["robots_timeout_retries"], 1)
        self.assertEqual(reader.stats["article_timeout_retries"], 1)

    def test_private_sample_keeps_unavailable_urls_in_denominator_and_omits_contents(self):
        from qa.naver_web_publishers import PublisherReader, check_publishers
        policy = response("https://www.example.org/robots.txt", self.ALLOW)
        public = response(self.URL, self.ARTICLE + self.REPLY)
        blocked = "https://www.news1.kr/articles/123456"
        reader = PublisherReader(get=Mock(side_effect=[policy, public]))
        with patch("time.sleep"), patch("socket.getaddrinfo") as dns:
            result = check_publishers(DAY, [self.URL, blocked], reader=reader)
        dns.assert_not_called()
        self.assertEqual(reader.get.call_count, 2)
        self.assertEqual((result["total"], result["verified_bodies"], result["accepted"]), (2, 1, 1))
        self.assertEqual(result["fetch_errors"], {"restricted_host": 1})
        self.assertEqual(result["state"], "needs_review")
        self.assertNotIn("example.org", str(result))
        self.assertNotIn("공개 본문", str(result))
        self.assertNotIn("news1.kr", str(result))

    def test_policy_errors_and_denials_stop_without_contacting_another_route(self):
        from qa.naver_web_publishers import PublisherReader, Unavailable
        robot = "https://www.example.org/robots.txt"
        ok = response(robot, self.ALLOW)
        for replies in ([ReadTimeout(), ReadTimeout()], [response(robot, "<html>redirect</html>")],
                        [response(robot, "User-agent: *\nDisallow: /news/")], [response(robot, "", 403)],
                        [ok, response(self.URL, self.REPLY)], [ok, response(self.URL, "", 401)],
                        [ok, response(self.URL, "", 429)]):
            reader = PublisherReader(get=Mock(side_effect=replies))
            with patch("time.sleep"):
                for url in (self.URL, self.URL + "7"):
                    with self.assertRaises(Unavailable):
                        reader.read(url)
            self.assertEqual(reader.get.call_count, len(replies))
        reader = PublisherReader(get=Mock())
        for blocked in ("https://www.news1.kr/news/123", CARD["naver_url"], "https://nid.naver.com/login"):
            with self.assertRaises(Unavailable):
                reader.read(blocked)
        reader.get.assert_not_called()

    def test_redirect_target_needs_its_own_permission(self):
        from qa.naver_web_publishers import PublisherReader, Unavailable
        orig = "https://www.seoul.co.kr/news/publicnews/local/2026/12/26/20261226000001"
        target = "https://go.seoul.co.kr/news/newsView.php?id=20261226000001"
        redirect = response(orig, "", 302)
        redirect.headers["Location"] = target
        reader = PublisherReader(get=Mock(side_effect=[
            response("https://www.seoul.co.kr/robots.txt", self.ALLOW), redirect,
            response("https://go.seoul.co.kr/robots.txt", "User-agent: *\nDisallow: /")]))
        with patch("time.sleep"), self.assertRaisesRegex(Unavailable, "robots_disallow"):
            reader.read(orig)
        self.assertEqual(reader.get.call_args.args[0], "https://go.seoul.co.kr/robots.txt")

    def test_render_identified_public_shell_from_saved_document_only(self):
        from qa.naver_web_publishers import PublisherReader
        url = "https://www.chosun.com/news/123/"
        root = "https://www.chosun.com/robots.txt"
        script = "https://www.chosun.com/pf/dist/engine/react.js"
        shell = f'<link rel="canonical" href="{url}"><article></article><script src="{script}"></script>'
        js = response(script, 'document.querySelector("article").innerHTML = '
                      '"<section class=article-body>" + "기사입니다. ".repeat(35) + "</section>";')
        js.headers["Content-Type"] = "application/javascript"
        reader = PublisherReader(get=Mock(side_effect=[response(root, self.ALLOW), response(url, shell), js]))
        with patch("time.sleep"):
            page = reader.read(url)
        self.assertIn("기사입니다.", page.text)
        self.assertEqual([call.args[0] for call in reader.get.call_args_list], [root, url, script])


class ArticleDomTests(unittest.TestCase):
    SBS = "https://biz.sbs.co.kr/article/20000000001"
    HUB = SBS.replace("/article/", "/article_hub/") + "?division=NAVER"
    NEWS = "https://www.news1.kr/test/section/1234567"
    COPY = "공개된 본문 구간과 실제 문단 순서를 확인하기 위한 가상 기사입니다. " * 5
    TIME = '<meta property="article:published_time" content="2026-12-26T07:11:00+09:00">'
    HEADER = ('<div class="article_header"><div class="ah_info">'
              '<span class="ahi_name">홍길동 기자</span>'
              '<span class="ahi_date">입력 2026.12.26.07:15</span></div></div>')
    ROOT = '<div class="article_body"><div id="cnbc-front-articleContent-area-font">'
    BOX = '<article><div id="articleBodyContent" itemprop="articleBody">'
    SIGN = '<div class="box--report-top"><a class="report-by">김한글 기자</a></div>'

    def page(self, url, inner):
        return f'<link rel="canonical" href="{url}"><meta property="og:url" content="{url}">' + self.TIME + inner

    def parse(self, url, html):
        from collector import main
        from naver_web.article_dom import refine_article
        page = response(url, html)
        with patch.object(main.session, "get", side_effect=[page]):
            return refine_article(main.parse_original(url), url, page)

    def saved(self, url, html):
        from qa.naver_web_publishers import replay_saved_html
        with patch("socket.getaddrinfo", side_effect=AssertionError("DNS")), \
                patch("playwright.sync_api.BrowserType.launch", side_effect=AssertionError("JS")):
            return replay_saved_html(DAY, [(url, html)])

    def test_sbs_hub_keeps_br_paragraph_order_and_excludes_caption_and_credit(self):
        html = self.page(self.SBS, self.HEADER + self.ROOT +
                         '<div><h6>사진 취재를 종합하면</h6></div>' + self.COPY + '<br><br>'
                         '<div class="module_ad_w03">본지 확인 결과</div>취재에 <b>따르면</b> 두 번째다.'
                         '</div><p class="article_copy">본지 취재 결과</p></div>')
        parsed = self.parse(self.HUB, html)
        self.assertEqual(parsed["paragraphs"], [self.COPY.strip(), "취재에 따르면 두 번째다."])
        self.assertEqual((parsed["phrase_count"], parsed["phrase_contexts"][0]["paragraph_no"]), (1, 2))
        self.assertEqual(parsed["reporters"], "홍길동")
        self.assertEqual(parsed["published_at"], "2026-12-26T07:11:00+09:00")
        self.assertEqual(parsed["displayed_input"], "2026-12-26T07:15:00+09:00")
        report = self.saved(self.HUB, html)
        self.assertEqual(report["time_notes"], {"publication_clock_diff": 1})
        self.assertEqual((report["accepted"], report["reporters_found"]), (1, 1))
        self.assertEqual(report["phrase_totals"], [0, 0, 1, 0, 0, 0])
        self.assertNotIn("홍길동", str(report))
        self.assertNotIn(self.HUB, str(report))

    def test_news1_valid_negative_is_separate_from_a_failure_or_a_positive(self):
        html = self.page(self.NEWS, self.SIGN + self.BOX +
                         '<figure><figcaption>취재에 따르면</figcaption></figure>'
                         '<div class="ads-article-warp"><p>본지 확인결과</p></div>'
                         '<p style="display: none">취재를 한 결과</p>'
                         '<p>' + self.COPY + '</p><p>work@example.org</p></div>'
                         '<aside><p>본보 취재 결과</p></aside></article>'
                         '<script id="__NEXT_DATA__" type="application/json">'
                         '{"related":{"summary":"취재를 종합하면"}}</script>'
                         '<time id="updated" datetime="2026-12-27T02:00:00+09:00"></time>')
        parsed = self.parse(self.NEWS, html)
        self.assertEqual(parsed["paragraphs"], [self.COPY.strip()])
        self.assertEqual(parsed["reporters"], "김한글")
        self.assertEqual(parsed["phrase_count"], 0)
        report = self.saved(self.NEWS, html)
        self.assertEqual((report["readable_bodies"], report["excluded_no_phrase"]), (1, 1))
        self.assertEqual((report["verified_bodies"], report["accepted"], report["pending"]), (0, 0, {}))
        self.assertEqual((report["scope"], report["state"]), ("saved_html", "complete"))
        positive = html.replace(self.SIGN, "").replace(self.COPY, "(광주=뉴스1) 김한글 기자 = 본지 취재결과 " + self.COPY)
        report = self.saved(self.NEWS, positive)
        self.assertEqual((report["accepted"], report["reporters_found"], report["excluded_no_phrase"]), (1, 1, 0))
        self.assertEqual(report["phrase_totals"], [0, 1, 0, 0, 0, 0])
        self.assertEqual(self.saved(self.NEWS, html.replace(self.TIME, ""))["pending"], {"unverified_time": 1})

    def test_conflicting_news_metadata_cannot_supply_time_or_identity(self):
        data = ('<script type="application/ld+json">{"@type":"NewsArticle","url":"' + self.NEWS +
                '","datePublished":"2026-12-25T22:11:00Z","dateModified":"2026-12-28T10:00:00Z"}</script>')
        html = self.page(self.NEWS, self.BOX + "<p>취재에 따르면 " + self.COPY + "</p></div></article>")
        report = self.saved(self.NEWS, html + data)
        self.assertEqual((report["accepted"], report["time_notes"]), (1, {}))
        conflict = self.saved(self.NEWS, html + data.replace("25T22", "24T22"))
        self.assertEqual(conflict["time_notes"], {"publication_day_conflict": 1})
        self.assertEqual(conflict["pending"], {"unverified_time": 1})
        other = self.saved(self.NEWS, html + data.replace("1234567", "1234568"))
        self.assertEqual(other["pending"], {"ARTICLE_MISMATCH": 1})

    def test_wrong_identity_missing_root_short_body_or_access_gate_never_means_zero(self):
        html = self.page(self.SBS, self.HEADER + self.ROOT + "취재를 종합하면 " + self.COPY + "</div></div>")
        for page, reason in (
                (html.replace("20000000001", "20000000002", 1), "ARTICLE_MISMATCH"),
                (html.replace(self.SBS, self.SBS + "?id=42"), "ARTICLE_MISMATCH"),
                (html.replace(self.ROOT, "<div><div>"), "BODY_NOT_FOUND"),
                (html.replace(self.ROOT, self.ROOT * 2), "BODY_NOT_FOUND"),
                (html.replace('class="article_body"', 'class="article_body" hidden'), "BODY_NOT_FOUND"),
                (html.replace(self.COPY, ""), "BODY_TOO_SHORT"),
                (html.replace("2026.12.26", "2026.12.25"), "unverified_time"),
                (html + '<form action="/login"><input type="password"></form>', "login")):
            with self.subTest(reason=reason):
                result = self.saved(self.HUB, page)
                self.assertEqual(result["pending"], {reason: 1})
                self.assertEqual((result["accepted"], result["excluded_no_phrase"]), (0, 0))
        teaser = self.page(self.NEWS, '<meta property="og:description" content="본지 확인결과 ' +
                           self.COPY + '"><main><p>취재에 따르면 ' + self.COPY + '</p></main>')
        self.assertEqual(self.saved(self.NEWS, teaser)["pending"], {"BODY_NOT_FOUND": 1})

    def test_sbs_public_js_shell_reuses_get_checks_resource_policy_and_waits_for_text(self):
        from qa.naver_web_publishers import PublisherReader, check_publishers
        origin = "https://biz.sbs.co.kr"
        data = "https://static-api.biz.sbs.co.kr"
        script = "/js/cnbc-front-pc-test.js"
        shell = self.page(self.SBS, self.HEADER + '<div id="app-cnbc-front"></div>'
                          f'<script src="{script}"></script>')
        js = response(origin + script, """
            const app = document.getElementById('app-cnbc-front');
            app.innerHTML = '<div class="article_body"><div id="cnbc-front-articleContent-area-font">로딩</div></div>';
            fetch('https://static-api.biz.sbs.co.kr/synthetic').then(r => r.text()).then(t => {
                setTimeout(() => app.firstChild.firstChild.textContent = t, 100);
            });""")
        js.headers["Content-Type"] = "application/javascript"
        answer = response(data + "/synthetic", "본지 확인 결과 " + self.COPY)
        answer.headers["Access-Control-Allow-Origin"] = origin
        pages = [response(origin + "/robots.txt", PublisherOnlyTests.ALLOW), response(self.SBS, shell),
                 js, response(data + "/robots.txt", PublisherOnlyTests.ALLOW), answer]
        reader = PublisherReader(get=Mock(side_effect=pages))
        with patch("time.sleep"):
            report = check_publishers(DAY, [self.SBS], reader=reader)
        self.assertEqual([call.args[0] for call in reader.get.call_args_list], [p.url for p in pages])
        self.assertEqual(report["accepted"], 1)
        self.assertEqual(report["requests"]["rendered"], 1)
        self.assertEqual(self.saved(self.SBS, shell)["pending"], {"BODY_NOT_FOUND": 1})
