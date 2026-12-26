"""Offline Chromium fixtures exercise the same selectors as the real pilot."""
import unittest
from datetime import date

from playwright.sync_api import sync_playwright
from naver_web.browser import read_page
from naver_web.core import SearchError

DAY = date(2026, 12, 26)
Q = '"취재를 종합하면"'
HEADER = f"""<body>
<h1>{Q}이 정확하게 일치한 상세검색 결과입니다.</h1>
<a aria-selected="true">뉴스</a><a aria-selected="true">최신순</a>
<a aria-selected="true">2026.12.26. ~ 2026.12.26.옵션펼치기</a>
"""
FOOTER = "<footer>뉴스 기사와 댓글로 인한 문제 발생시</footer>"
CARD = """
<div style="height:180px">
<a data-heatmap-target=".prof">새 창 열림</a>
<a data-heatmap-target=".prof">시험일보<span>새 창 열림</span></a>
<a data-heatmap-target=".tit" href="https://example.org/?id=1">기사 제목</a>
<a data-heatmap-target=".nav" href="https://n.news.naver.com/article/001/0000123">네이버뉴스</a>
</div>
"""


class RenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)

    def scan(self):
        return read_page(self.page, Q, "latest", DAY, timeout=6, quiet=0.1)

    def test_delayed_next_page_with_existing_footer(self):
        self.page.set_content(HEADER + '<div class="fds-news-item-list-tab">' +
                              (CARD + "<hr>") * 10 + '</div>' +
                              '<div class="_infinite_loading">로딩</div>' + FOOTER + """
        <script>window.addEventListener('scroll', () => setTimeout(() => {
          const list = document.querySelector('.fds-news-item-list-tab');
          const next = list.cloneNode(false);
          next.append(list.firstElementChild.cloneNode(true));
          next.querySelector('[data-heatmap-target=".tit"]').href = "https://example.org/?id=2";
          list.after(next);
          document.querySelector('._infinite_loading').style.display='none';
        }, 850), {once: true});</script>""")
        cards = self.scan()
        self.assertEqual(len(cards), 11)
        self.assertEqual(cards[-1]["publisher"], "시험일보")
        self.assertEqual(cards[-1]["original_url"], "https://example.org/?id=2")
        self.assertTrue(cards[0]["naver_url"].endswith("/001/0000123"))

    def test_card_partial_and_restriction(self):
        self.page.set_content(HEADER + '<div class="fds-news-item-list-tab">' +
                              CARD + '<div>알 수 없는 카드</div></div>' + FOOTER)
        with self.assertRaisesRegex(SearchError, "card_layout_changed"):
            self.scan()
        self.page.set_content("서비스 이용이 제한되었습니다")
        with self.assertRaisesRegex(SearchError, "access_restricted"):
            self.scan()

    def test_empty_screen(self):
        self.page.set_content(HEADER + f"<p>'{Q}'에 대한 검색결과가 없습니다.</p>")
        self.assertEqual(self.scan(), [])
