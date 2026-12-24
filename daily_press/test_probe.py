import csv
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch
import probe as p

class Tests(unittest.TestCase):
    def setUp(self):
        with (p.HERE/'publishers.tsv').open(encoding='utf-8') as f:
            self.rows=list(csv.DictReader(f,delimiter='\t'))
        self.cfg=dict(self.rows[1],page_key='')
        self.hosts={self.cfg['host']}
        self.base=self.cfg['entry']
    def test_routes(self):
        self.assertEqual(len(self.rows),100)
        self.assertEqual(len({r['host'] for r in self.rows}),100)
        for r in self.rows:
            self.assertFalse(p.BLOCK.search(r['entry']))
            self.assertTrue(p.re.compile(r['article_regex']))
            self.assertTrue(r['entry'].startswith('https://'))
    def test_safe(self):
        for u in ['//example.net/','https://127.0.0.1/','/rss/','/sitemap.xml','/login/','javascript:go(2)','/atom','/feed','/logout', 'http://user@www.incheonilbo.com/']:
            self.assertFalse(p.link(self.base,u,self.hosts))
    def test_list(self):
        root=p.read_html(b'<a href="/news/articleView.html?idxno=9876">a</a><a href="/news/articleView.html?idxno=9876&utm_source=z">b</a><a href="?page=2">2</a>', '')
        urls,nxt,_=p.listing(root,self.base,self.cfg,self.hosts)
        self.assertEqual(len(urls),1)
        self.assertEqual(nxt,self.base+'?page=2')
    def test_date(self):
        self.assertEqual(p.parse_date('2026-12-22T18:12:00+00:00'),'2026-12-23')
        self.assertEqual(p.parse_date('2026. 2. 31'),'')
    def test_phrase(self):
        for i,s in enumerate(['취재를 종합하면','본지취재결과','취재에 따르면','취재를 한 결과','본보 취재결과','본지 확인결과']):
            self.assertTrue(p.RULES[i].search(s))
    def test_body(self):
        for enc in ('utf-8','cp949'):
            txt='<html><head><meta property="article:published_time" content="2026-12-23T01:01:01+09:00"></head><body><div id="article-view-content-div">'+('기사 내용입니다. '*30)+'<aside>취재를 종합하면</aside></div></body></html>'
            d,s,b=p.extract(p.read_html(txt.encode(enc),'text/html; charset='+enc),self.cfg)
            self.assertEqual(d,'2026-12-23')
            self.assertTrue(b)
            self.assertNotIn('종합하면',b)
    def test_pipeline(self):
        def page(_,url):
            if 'idxno=' in url:
                data='<html><body><time datetime="2026-12-23"></time><div id="article-view-content-div">'+url.split('=')[-1]+('별도 시험 본문입니다. '*24)+'본지 취재결과</div></body></html>'
            else:
                start=4 if 'page=2' in url else 1
                data='<html><body>'+''.join(f'<a href="/news/articleView.html?idxno={i}">제목</a>' for i in range(start,start+3))+'<a href="?page=2">2</a></body></html>'
            return url,p.read_html(data.encode(),'')
        with tempfile.TemporaryDirectory() as td,patch.object(p.Client,'get',page),redirect_stdout(StringIO()):
            r=p.run(self.cfg,6,2,'2026-12-23',Path(td))
            self.assertEqual((r['body'],r['day_hits'],r['state']),(6,6,'PASS'))
            self.assertNotIn('별도 시험',next(Path(td).glob('*.json')).read_text())
    def test_policy(self):
        with tempfile.TemporaryDirectory() as td,patch.object(p.Client,'raw',return_value=('',b'User-agent: *\nDisallow: /news/','text/plain')),redirect_stdout(StringIO()):
            r=p.run(self.cfg,6,2,'2026-12-23',Path(td))
            self.assertEqual(r['state'],'HOLD')
            self.assertEqual(r['tries'],0)
    def test_repeated_page_is_replaced(self):
        def listing_page(u):
            lo=10 if u.endswith('page=2') else 1
            src=''.join(f'<a href="/news/articleView.html?idxno={i}">Test</a>' for i in range(lo,lo+4))
            return u,p.read_html(('<div>'+src+'</div>').encode(),'')
        client=p.Client(self.cfg,{})
        self.addCleanup(client.client.close)
        original=listing_page(self.base)
        seen={p.article_id(u) for u in p.listing(original[1],self.base,self.cfg,self.hosts)[0]}
        row={'trace':[]}
        with patch.object(client,'get',side_effect=listing_page):
            _,fresh,_=p.page_after(client,self.cfg,self.base,self.base+'?wrong=1',set(),seen,2,row)
        self.assertFalse(seen.intersection(map(p.article_id,fresh)))
        self.assertEqual([x[-1] for x in row['trace']],[0,4])
        self.assertEqual(row['strategy'],'page')
    def test_dont_retry_forbidden(self):
        client=p.Client(self.cfg,{})
        self.addCleanup(client.client.close)
        with patch.object(client,'get',side_effect=p.Stop('HTTP403')) as call:
            with self.assertRaisesRegex(p.Stop,'HTTP403'):
                p.page_after(client,self.cfg,self.base,self.base+'?x=1',set(),set(),2,{'trace':[]})
            self.assertEqual(call.call_count,1)
    def test_related_cards_are_excluded(self):
        src='<div id="section-list">'+''.join(f'<a href="/news/articleView.html?idxno={i}">a</a>' for i in range(5))+'</div><a href="/news/articleView.html?idxno=87">ad</a>'
        self.assertEqual(len(p.listing(p.read_html(src.encode(),''),self.base,self.cfg,self.hosts)[0]),5)
    def test_article_keys_across_pages(self):
        a='https://www.incheonilbo.com/news/articleView.html?idxno=104'
        self.assertEqual(p.article_id(a),p.article_id(a+'&page=2'))
        self.assertNotEqual(p.article_id(a),p.article_id(a+'9'))
    def test_list_counter(self):
        root=p.read_html('<h1>전체기사 목록 ( 총 : 1,104,025건)</h1>'.encode(),'')
        self.assertEqual(p.list_total(root),'1104025')
    def test_direct_numeric_page(self):
        cfg=dict(self.cfg,page_key='direct')
        client=p.Client(cfg,{})
        self.addCleanup(client.client.close)
        page=p.read_html(b'<a href="/news/articleView.html?idxno=111">A</a>','')
        with patch.object(client,'get',return_value=(self.base+'?page=2',page)) as call:
            p.page_after(client,cfg,self.base,self.base+'?wrong=2',set(),set(),2,{'trace':[]})
            call.assert_called_once_with(self.base+'?page=2')
    def test_front_page_never_passes(self):
        def front(_,u):
            if 'articleView' in u:
                return u,p.read_html(('<html><time datetime="2026-12-23"></time><div id="article-view-content-div">'+u+('홈 화면 기사입니다. '*25)+'</div></html>').encode(),'')
            return 'https://'+self.cfg['host']+'/',p.read_html((''.join(f'<a href="/news/articleView.html?idxno={n}">기사</a>' for n in range(5))).encode(),'')
        with tempfile.TemporaryDirectory() as td,patch.object(p.Client,'get',front),redirect_stdout(StringIO()):
            r=p.run(self.cfg,6,2,'2026-12-23',Path(td))
            self.assertEqual(r['body'],3)
            self.assertEqual(r['state'],'CHECK')
            self.assertEqual(r['reason'],'HOME_ONLY')
    def test_menu_without_script(self):
        root=p.read_html('<button data-url="/news/articleList.html">전체뉴스 보기</button>'.encode(),'')
        self.assertTrue(p.listing(root,'https://'+self.cfg['host']+'/',self.cfg,self.hosts)[2])
