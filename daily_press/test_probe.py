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
        self.cfg=self.rows[1]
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
