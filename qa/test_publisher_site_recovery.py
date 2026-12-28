"""Tests for site-specific public-body extraction with fake network responses."""
import unittest
from unittest.mock import patch
from bs4 import BeautifulSoup
from collector import main as c

URL="https://www.businesspost.co.kr/BP?command=article_view&num=448697"
MOBILE="https://m.businesspost.co.kr/BP?command=article_view&num=448697"
BP_TEXT="6일 업계 취재를 종합하면 해당 기업은 추가적인 데이터 분석을 진행했다. " * 4
VIVA_TEXT="20일 브릿지경제 취재를 종합하면 해당 기관은 새로운 지원 사업을 준비 중이다. " * 4
KBSM_TEXT="21일 취재를 종합하면 당국은 관련 사건을 조사하고 있는 것으로 알려졌다. " * 4

class FakeResponse:
    def __init__(self,status,url,body=""):
        self.status_code=status
        self.url=url
        self.text=body
        self.content=body.encode()
        self.encoding="utf-8"
        self.apparent_encoding="utf-8"

class PublisherSiteRecovery(unittest.TestCase):
    def test_mobile_url_exact_allowlist(self):
        self.assertEqual(c.official_businesspost_mobile_url(URL),MOBILE)
        for path in (
            "http://www.businesspost.co.kr/BP?command=article_view&num=448697",
            "https://m.businesspost.co.kr/BP?command=article_view&num=448697",
            "https://evil.businesspost.co.kr/BP?command=article_view&num=448697",
            "https://www.businesspost.co.kr/BP?command=article_view&num=bad",
            "https://www.businesspost.co.kr/news/articleView.html?num=448697",
        ):
            self.assertEqual(c.official_businesspost_mobile_url(path),"")

    def test_businesspost_public_mobile_recovery(self):
        html="<html><body><div id='article-body-content'><p>"+BP_TEXT+"</p></div></body></html>"
        with patch.object(c.session,"get",side_effect=[FakeResponse(403,URL),FakeResponse(200,MOBILE,html)]) as get:
            result=c.parse_original(URL)
        self.assertEqual(get.call_count,2)
        self.assertEqual(result["fetch_variant"],"OFFICIAL_MOBILE")
        self.assertEqual(result["final_url"],MOBILE)
        self.assertEqual(result["phrase_count"],4)
        self.assertIn("취재를 종합하면",result["body"])

    def test_wrong_article_or_homepage_is_rejected(self):
        html="<div id='article-body-content'><p>"+BP_TEXT+"</p></div>"
        wrong="https://m.businesspost.co.kr/BP?command=article_view&num=1234"
        with patch.object(c.session,"get",side_effect=[FakeResponse(403,URL),FakeResponse(200,wrong,html)]) as get:
            result=c.parse_original(URL)
        self.assertEqual(get.call_count,2)
        self.assertEqual(result["error"],"HTTP_403")
        self.assertEqual(result["phrase_count"],0)

    def test_businesspost_no_fallback_when_original_works(self):
        html="<div id='article-body-content'><p>"+BP_TEXT+"</p></div>"
        with patch.object(c.session,"get",return_value=FakeResponse(200,URL,html)) as get:
            result=c.parse_original(URL)
        self.assertEqual(get.call_count,1)
        self.assertEqual(result["fetch_variant"],"ORIGINAL")
        self.assertEqual(result["phrase_count"],4)

    def test_viva100_body_selector(self):
        html="<html><body><div class='news_content'><p>"+VIVA_TEXT+"</p></div></body></html>"
        soup=BeautifulSoup(html,"html.parser")
        node=c.choose_body_container(soup,"www.viva100.com")
        self.assertIsNotNone(node)
        self.assertEqual(node.get("class"),["news_content"])
        with patch.object(c.session,"get",return_value=FakeResponse(
            200,"https://www.viva100.com/article/20261020500664",html)):
            record=c.parse_original("https://www.viva100.com/article/20261020500664")
        self.assertEqual(record["phrase_count"],4)

    def test_kbsm_malformed_article_body_in_head(self):
        html=("<html><head><title>경북신문</title><div itemprop='articleBody'><p>"+
              KBSM_TEXT+"</p></div></head><body><div>메뉴</div></body></html>")
        soup=BeautifulSoup(html,"html.parser")
        node=soup.select_one('[itemprop="articleBody"]')
        self.assertIsNotNone(node.find_parent("head"))
        self.assertFalse(c.valid_body_container(node))
        self.assertIs(c.choose_body_container(soup,"www.kbsm.net"),node)
        self.assertIsNone(c.choose_body_container(soup,"www.unrelated.co.kr"))
        with patch.object(c.session,"get",return_value=FakeResponse(
            200,"https://www.kbsm.net/news/view.php?idx=538427",html)):
            record=c.parse_original("https://www.kbsm.net/news/view.php?idx=538427")
        self.assertEqual(record["phrase_count"],4)

    def test_kbmaeil_reported_missing_article_has_verifiable_body(self):
        main_url="https://www.kbmaeil.com/article/20261117500786"
        content="취재를 종합하면 농해수위 여야 의원들이 현장을 방문해 현황을 점검했다. " * 5
        html=("<div class='article_area'><div class='news_content'><p>"+
              content+"</p></div></div><article class='related_news'>"+
              "관련 기사 추천 영역입니다. " * 10+"</article>")
        with patch.object(c.session,"get",return_value=FakeResponse(200,main_url,html)):
            result=c.parse_original(main_url)
        self.assertGreater(len(result["body"]), 100)
        self.assertEqual(result["phrase_count"], 5)
        self.assertEqual(result["error"], "")
        self.assertIn("농해수위", result["body"])
        self.assertNotIn("관련 기사 추천", result["body"])

    def test_news2day_related_news_is_not_the_article(self):
        main_url="https://www.news2day.co.kr/article/20261118500006"
        content="취재에 따르면 증권사들이 모바일 자산관리 서비스 경쟁을 벌이고 있다. " * 6
        related="관련 기사 내용만 담긴 잘못된 영역. " * 9
        html=("<article class='related_news'>"+related+"</article>"+
              "<div class='view_con cf'><div class='view_con_wrap'><p>"+
              content+"</p></div></div>")
        with patch.object(c.session,"get",return_value=FakeResponse(200,main_url,html)):
            result=c.parse_original(main_url)
        self.assertGreater(len(result["body"]), 100)
        self.assertEqual(result["phrase_counts"]["취재에 따르면"], 6)
        self.assertNotIn("관련 기사 내용", result["body"])
        self.assertEqual(result["error"], "")

    def test_jjan_article_and_amp_article_body_only(self):
        content="전북일보 취재를 종합하면 현장 관계자들이 사업 타당성을 검토하고 있다. " * 5
        urls_and_html=[
            ("https://www.jjan.kr/article/20260128500447",
             "<div class='article_txt_container'><p>"+content+"</p></div>"),
            ("https://www.jjan.kr/articleAmp/20260705500138",
             "<div id='amp_article'><p>"+content+"</p></div>"),
        ]
        for url,html in urls_and_html:
            with self.subTest(url=url):
                with patch.object(c.session,"get",return_value=FakeResponse(200,url,html)):
                    result=c.parse_original(url)
                self.assertEqual(result["phrase_count"], 5)
                self.assertEqual(result["error"], "")
                self.assertGreater(len(result["body"]), 100)

    def test_missing_phrase_is_not_false_body_extraction_failure(self):
        # Readable official body without the source-expression lexicon must be
        # PHRASE_NOT_FOUND, never BODY_NOT_FOUND or silently accepted.
        for host,selector in [
            ("www.jjan.kr", "article_txt_container"),
            ("www.kbmaeil.com", "news_content"),
            ("www.news2day.co.kr", "view_con_wrap"),
        ]:
            url=f"https://{host}/article/20261120500011"
            html=("<div class='"+selector+"'><p>"+
                  ("이 기사는 실제로 읽을 수 있지만 연구 대상 검색표현은 포함하지 않는다. " * 7)+
                  "</p></div>")
            with self.subTest(host=host):
                with patch.object(c.session,"get",return_value=FakeResponse(200,url,html)):
                    result=c.parse_original(url)
                self.assertGreater(len(result["body"]), 100)
                self.assertEqual(result["phrase_count"], 0)
                self.assertEqual(result["error"], "PHRASE_NOT_FOUND")

    def test_site_selectors_do_not_match_other_publishers(self):
        article="취재에 따르면 새로운 기획이 발표됐다는 소식이다. " * 9
        soup=BeautifulSoup("<div class='view_con_wrap'>"+article+"</div>","html.parser")
        self.assertIsNone(c.publisher_body_node(soup,"evil.example.net"))

    def test_scripts_cannot_fake_news2day_body_phrase(self):
        good="대상 검색표현 없이도 본문은 실제로 게시돼 있어야 한다. " * 6
        spoof="취재에 따르면 광고 문구가 표시된다. " * 8
        url="https://www.news2day.co.kr/article/20261118500006"
        html="<div class='view_con_wrap'><script>"+spoof+"</script><p>"+good+"</p></div>"
        with patch.object(c.session,"get",return_value=FakeResponse(200,url,html)):
            result=c.parse_original(url)
        self.assertEqual(result["phrase_count"],0)
        self.assertEqual(result["error"],"PHRASE_NOT_FOUND")

    def test_prime_caption_does_not_hide_br_separated_full_body(self):
        url="https://www.newsprime.co.kr/news/article/?no=758236"
        caption="본지 취재에 따르면 공개된 사진 설명입니다. " * 3
        body="기업은 추가 사업을 검토하는 것으로 알려졌다. " * 20
        html="<div id='news_body_area'><p>"+caption+"</p>"+body+"<br>"+body+"</div>"
        with patch.object(c.session,"get",return_value=FakeResponse(200,url,html)):
            result=c.parse_original(url)
        self.assertGreater(len(result["body"]),500)
        self.assertIn("추가 사업",result["body"])
        self.assertEqual(result["phrase_count"],3)

    def test_naver_sports_provider_not_platform(self):
        url="https://m.sports.naver.com/basketball/article/065/0000305485"
        html="<article><p>"+BP_TEXT+"</p></article>"
        with patch.object(c.session,"get",return_value=FakeResponse(200,url,html)):
            self.assertEqual(c.parse_original(url)["publisher"],"점프볼")
        unknown=url.replace("/065/","/999/")
        with patch.object(c.session,"get",return_value=FakeResponse(200,unknown,html)):
            self.assertNotEqual(c.parse_original(unknown)["publisher"],"점프볼")
        self.assertFalse(c.is_naver_news_url("https://n.news.naver.com.evil.example/article/065/1"))
        self.assertTrue(c.is_naver_news_url("https://n.news.naver.com/mnews/article/001/1"))

    def test_script_and_meta_not_treated_as_body(self):
        html=("<html><head><script>"+KBSM_TEXT+"</script>"+
              "<meta itemprop='articleBody' content='"+KBSM_TEXT+"'></head><body></body></html>")
        self.assertIsNone(c.publisher_body_node(BeautifulSoup(html,"html.parser"),"www.kbsm.net"))


    def test_idomin_missing_intermediate_is_narrow_and_verified(self):
        import requests
        url="https://www.idomin.com/news/articleView.html?idxno=2021734"
        issuer_error=requests.exceptions.SSLError("unable to get local issuer certificate")
        self.assertTrue(c.idomin_missing_issuer(url,issuer_error))
        for wrong in (
            "https://evil.idomin.com/news/articleView.html?idxno=2021734",
            "https://www.idomin.com.evil.net/news/articleView.html?idxno=2021734",
            "http://www.idomin.com/news/articleView.html?idxno=2021734",
            "https://www.idomin.com/news/articleView.html?idxno=x",
            "https://www.idomin.com:444/news/articleView.html?idxno=2021734",
        ):
            self.assertFalse(c.idomin_missing_issuer(wrong,issuer_error))
        self.assertFalse(c.idomin_missing_issuer(url,requests.exceptions.SSLError("certificate has expired")))
        self.assertFalse(c.idomin_missing_issuer(url,requests.exceptions.SSLError("hostname mismatch")))
        text="경남도민일보 취재를 종합하면 해당 사안에 대한 조사 결과가 나왔다. " * 5
        html="<article><p>"+text+"</p></article>"
        with patch.object(c.session,"get",side_effect=issuer_error), patch.object(c,"fetch_idomin_with_intermediate",return_value=FakeResponse(200,url,html)) as fetch:
            result=c.parse_original(url)
        fetch.assert_called_once_with(url)
        self.assertEqual(result["fetch_variant"],"VERIFIED_INTERMEDIATE")
        self.assertEqual(result["phrase_count"],5)
        with patch.object(c.session,"get",side_effect=issuer_error), patch.object(c,"fetch_idomin_with_intermediate",side_effect=Exception("chain failed")):
            self.assertEqual(c.parse_original(url)["error"],"REQUEST_ERROR:SSLError")

    def test_idomin_context_keeps_root_and_hostname_verification(self):
        import ssl
        from types import SimpleNamespace
        url="https://www.idomin.com/news/articleView.html?idxno=2021734"
        with patch("urllib3.PoolManager") as factory:
            factory.return_value.request.return_value=SimpleNamespace(status=200,data=b"public html",headers={"Content-Type":"text/html"})
            r=c.fetch_idomin_with_intermediate(url)
            ctx=factory.call_args.kwargs["ssl_context"]
            self.assertEqual(ctx.verify_mode,ssl.CERT_REQUIRED)
            self.assertTrue(ctx.check_hostname)
            if hasattr(ssl,"VERIFY_X509_PARTIAL_CHAIN"):
                self.assertFalse(ctx.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN)
            self.assertFalse(factory.return_value.request.call_args.kwargs["redirect"])
            self.assertEqual(r.content,b"public html")
            factory.return_value.clear.assert_called_once()

    def test_thebell_article_main_mixed_br_and_paragraphs(self):
        url="https://www.thebell.co.kr/front/newsview.asp?code=0405&key=202612081206319960103889"
        text="취재를 종합하면 회사는 신규 계약의 구체적인 내용을 검토 중인 것으로 알려졌다. " * 3
        tail="계약 이후 생산 준비와 연구 개발 투자가 이어질 예정이다. " * 20
        html="<div id='article_main' class='viewSection'><p class='tip'>공개 안내입니다.</p><p>"+text+"</p>"+tail+"<br>"+tail+"<div class='article_content_banner'>관련 기사 취재를 종합하면 광고 문구입니다.</div></div>"
        with patch.object(c.session,"get",return_value=FakeResponse(200,url,html)):
            result=c.parse_original(url)
        self.assertGreater(len(result["body"]),500)
        self.assertIn("생산 준비",result["body"])
        self.assertEqual(result["phrase_count"],3)
        self.assertNotIn("광고 문구",result["body"])
        self.assertNotIn("공개 안내",result["body"])
        self.assertIsNone(c.publisher_body_node(BeautifulSoup(html,"html.parser"),"another.example.com"))


    def test_cpbc_public_frontend_payload_identity_and_full_body(self):
        url="https://news.cpbc.co.kr/article/1177541"
        endpoint="https://apis.cpbc.co.kr/play-api/1.0/sbs_newsmedia/1177541"
        title="동시대 선교사들, 브뤼기에르 묘소 찾아 애덕 기렸다"
        shell="<meta property='og:title' content='"+title+"'><div id='app-cnbc-front'></div>"
        content="<p>"+("본지 취재 결과 실제 공개된 본문에서 연구 대상 표현을 확인했다. " * 5)+"</p><div>"+("관련 설명에 관한 구체적인 사실을 보도했다. " * 20)+"</div>"
        api=FakeResponse(200,endpoint)
        info={"mediaid":"1177541","isuse":True,"title":title,"contentdata":content,"synopsis":"취재를 종합하면 요약 문구는 세지 않는다.","reportername":"이학주"}
        api.json=lambda:{"clip":{"info":info}}
        with patch.object(c.session,"get",side_effect=[FakeResponse(200,url,shell),api]) as get:
            result=c.parse_original(url)
        self.assertEqual(get.call_count,2)
        self.assertEqual(get.call_args.args[0],endpoint)
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertEqual(result["fetch_variant"],"PUBLIC_FRONTEND_API")
        self.assertEqual(result["phrase_count"],5)
        self.assertEqual(result["phrase_counts"]["취재를 종합하면"],0)
        self.assertIn("구체적인 사실",result["body"])
        self.assertEqual(result["reporters"],"이학주")
        self.assertEqual(result["final_url"],url)
        for key,value in (("mediaid","9999999"),("isuse",False),("title","다른 제목의 기사"),("contentdata","")):
            before=info[key];info[key]=value
            with patch.object(c.session,"get",side_effect=[FakeResponse(200,url,shell),api]):
                bad=c.parse_original(url)
            self.assertEqual(bad["error"],"BODY_NOT_FOUND")
            info[key]=before

    def test_cpbc_public_payload_only_for_valid_shell_and_host(self):
        title="실제 공개 기사"
        for url in ("https://evil.news.cpbc.co.kr/article/1177541","https://news.cpbc.co.kr.evil.net/article/1177541","http://news.cpbc.co.kr/article/1177541","https://news.cpbc.co.kr/article/not_an_id"):
            with patch.object(c.session,"get") as get:
                self.assertIsNone(c.cpbc_public_article(url,title))
                get.assert_not_called()
        url="https://news.cpbc.co.kr/article/1177541"
        with patch.object(c.session,"get",return_value=FakeResponse(403,url)) as get:
            self.assertEqual(c.parse_original(url)["error"],"HTTP_403")
            get.assert_called_once()

class WeeklyArticleQuality(unittest.TestCase):
    def parse(self,host,html,status=200):
        url="https://"+host+"/article/123"
        with patch.object(c.session,"get",return_value=FakeResponse(status,url,html)) as get:
            result=c.parse_original(url)
            get.assert_called_once()
            return result

    def test_complete_text_around_long_matching_paragraph(self):
        match="취재를 종합하면 "+"해당 자료를 확인했다. "*16
        middle="<p>"+match+"</p><aside>본지 확인 결과 광고</aside>"
        first="<p>첫 <strong>문장</strong>이다.</p>"
        last="<div>다음 문장.<br>끝이다.</div><div class='related'>취재한 결과 관련기사</div>"
        for host,tag in c.EDITORIAL_BLOCKS.items():
            if host in ("digitalchosun.dizzo.com","dizzotv.com"):
                html="<div id='article'><ul>"+"".join(
                    "<li class='par'><div class='cont_body'>"+part+"</div></li>"
                    for part in (first,middle,last))+"</ul></div>"
            else:
                attr="id" if tag.startswith("#") else "class"
                html=f"<div {attr}='{tag[1:]}'>"+first+middle+last+"</div>"
            with self.subTest(host=host):
                result=self.parse(host if host.startswith("digital") else "www."+host,
                                  html+"<p>취재에 따르면 페이지 하단</p>")
                self.assertEqual(result["paragraphs"],["첫 문장이다.",match.strip(),"다음 문장.","끝이다."])
                self.assertEqual(result["phrase_count"],1)
                self.assertEqual(result["error"],"")

    def test_unknown_layout_and_unrelated_widgets_never_pass(self):
        html=('<script type="application/ld+json">{"@type":"NewsArticle",'
              '"articleBody":"취재에 따르면 요약"}</script><p>'+BP_TEXT+'</p>')
        for host in c.EDITORIAL_BLOCKS:
            self.assertEqual(self.parse(host,html)["error"],"BODY_LAYOUT_CHANGED")
        self.assertIsNone(c.editorial_paragraphs(BeautifulSoup(html,"html.parser"),"notdizzotv.com"))
        self.assertEqual(self.parse("asiatime.co.kr","<div id='articleContent'><p>별도 기사</p>"
                                    "<figure>취재한 결과</figure></div>")["error"],"PHRASE_NOT_FOUND")

    def test_photo_caption_is_not_the_report(self):
        html=("<div class='viewer'><article><div class='thumCont'><p>"+BP_TEXT+
              "</p></div>취재에 따르면 기사다.<br>마지막이다.<br>◎공감언론 뉴시스</article></div>")
        self.assertEqual(self.parse("www.newsis.com",html)["paragraphs"],
                         ["취재에 따르면 기사다.","마지막이다."])

    def test_notice_is_not_a_missing_selector(self):
        for host,text,error in (
            ("www.kgnews.co.kr","기사번호가 누락되어 있거나 잘못된 접근입니다","PUBLISHER_INVALID_REQUEST"),
            ("www.bzeronews.com","노출대기중인 기사입니다","PUBLICATION_PENDING"),
            ("www.thepowernews.co.kr","삭제된 기사입니다","ARTICLE_REMOVED"),
            ("www.labortoday.co.kr","존재하지 않는 링크 입니다","ARTICLE_LINK_NOT_FOUND"),
        ):
            html="<script>alert('"+text.encode("unicode_escape").decode()+"');</script>"
            self.assertEqual(self.parse(host,html)["error"],error)
            self.assertEqual(self.parse(host,html,403)["error"],"HTTP_403")
            self.assertEqual(c.publisher_notice(BeautifulSoup(html+"<p>본문</p>","html.parser"),host),"")
            self.assertEqual(c.publisher_notice(BeautifulSoup(html,"html.parser"),host+".other"),"")

    def test_diagnostic_examples_never_copy_arbitrary_queries(self):
        url="https://www.kgnews.co.kr/news/article.html?no=123"
        self.assertIn(url,c.diagnostic_example("기사",url))
        for other in (url+"&token=x",url.replace("kgnews","other"),url.replace("123","abc")):
            self.assertEqual(c.diagnostic_example("기사",other),"기사")

    def test_aliases_do_not_replace_fetch_url_and_preserve_naver_copy(self):
        url="http://www.jmbc.co.kr/news/view_breakingnews/123"
        other=url.replace("view_breakingnews","view")
        copy="https://n.news.naver.com/mnews/article/123/0123456789"
        items=[dict(original_url=url,naver_url="",api_pubdate="2026-12-28"),
               dict(original_url=other,naver_url=copy,api_pubdate="2026-12-28")]
        with patch.object(c,"fetch_candidates",return_value=items):
            found,_=c.collect_target_candidates("","","2026-12-28",100)
        self.assertEqual(len(found),1)
        self.assertEqual(found[0]["original_url"],url)
        self.assertEqual(found[0]["naver_url"],copy)
        self.assertEqual(found[0]["_intake_key"],other)
        self.assertEqual(found[0]["_previous_keys"],[url])

    def test_publisher_host_boundary(self):
        for host,label in (("tvdaily.co.kr","티브이데일리"),("kwangju.co.kr","광주일보")):
            self.assertEqual(c.normalize_publisher("","www."+host),label)
            self.assertEqual(c.normalize_publisher("원명","fake"+host),"원명")


if __name__=="__main__":
    unittest.main()
