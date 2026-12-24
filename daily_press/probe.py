"""Read-only direct HTML news sampling. Never send credentials or save page text."""
import argparse
import csv
import hashlib
import ipaddress
import json
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode
from urllib.robotparser import RobotFileParser

import httpx
from lxml import html

HERE = Path(__file__).resolve().parent
KST = timezone(timedelta(hours=9))
BOT = 'ChwijaeResearch'
UA = BOT + '/0.1 (+https://based-on-our-reporting.com/)'
RULES = tuple(re.compile(x) for x in (
    r'취재를 종합하면', r'본지\s*취재\s*결과', r'취재에\s*따르면',
    r'취재(?:를\s*)?한\s*결과', r'본보\s*취재\s*결과', r'본지\s*확인\s*결과'))
BLOCK = re.compile(r'(?:sitemap|\.xml(?:$|\?)|/(?:rss|atom|feed)(?:[./?]|$)|/(?:login|logout|signin|member|admin)(?:[./?]|$)|[?&](?:token|auth|session|password|keyid|signature)=)', re.I)
TRACK = re.compile(r'^(?:utm_.*|fbclid|gclid|referrer|naver|from|wlog_tag\d*)$', re.I)
MENU = ['전체기사','전체기사보기','최신기사','최신뉴스','전체뉴스','뉴스전체','기사전체','실시간뉴스','전체기사목록','실시간','속보']
HARD = {'ROBOTS','POLICY','HTTP401','HTTP403','HTTP429','UNSAFE','CHALLENGE','DELAY'}
MIN_CHARS = 180
MAX_BYTES = 5_000_000

class Stop(Exception):
    pass

def clean(s):
    return ' '.join((s or '').split())

def link(base, raw, hosts):
    raw = (raw or '').strip()
    if not raw or raw.startswith('#') or '\\' in raw or len(raw) > 1500:
        return ''
    try:
        u = urlsplit(urljoin(base, raw))
        if (u.hostname not in hosts or u.port not in (None,443) or u.username is not None
                or u.scheme not in ('http','https') or BLOCK.search(u.geturl())):
            return ''
        q = [(k,v) for k,v in parse_qsl(u.query,keep_blank_values=True) if not TRACK.match(k)]
        return urlunsplit(('https', u.hostname, u.path or '/', urlencode(q), ''))
    except (ValueError, UnicodeError):
        return ''

def public(host):
    if not re.fullmatch(r'[a-z0-9.-]+\.(kr|com|net|org|co|news|tv)', host):
        raise Stop('UNSAFE')
    addrs = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addrs or any(not ipaddress.ip_address(a[4][0]).is_global for a in addrs):
        raise Stop('UNSAFE')

def read_html(raw, ctype):
    enc = re.search(rb'charset\s*=\s*["\']?([\w-]+)',raw[:4096],re.I)
    name = (enc[1].decode('ascii','ignore') if enc else ctype.partition('charset=')[2].split(';')[0]).lower()
    if name in ('euc-kr','ks_c_5601-1987','cp949','ksc5601'):
        s = raw.decode('cp949','replace')
    else:
        try:
            s = raw.decode('utf-8-sig')
        except UnicodeError:
            s = raw.decode('cp949','replace')
    if not s.strip():
        raise Stop('EMPTY')
    root = html.fromstring(s, parser=html.HTMLParser(no_network=True, recover=True))
    if re.search(r'just a moment|captcha|access denied|로봇이 아닙니다|접근이 차단',root.findtext('.//title') or '',re.I):
        raise Stop('CHALLENGE')
    return root

class Client:
    def __init__(self, cfg, result):
        h, e = cfg['host'], urlsplit(cfg['entry']).hostname
        self.hosts = {h, e, h.removeprefix('www.'), e.removeprefix('www.')}
        if not h.startswith('www.') and h.count('.') <= 2:
            self.hosts.add('www.'+h)
        self.stats = result
        self.policies = {}
        self.delay = 1.25
        self.after = 0
        self.client = httpx.Client(verify=True, follow_redirects=False, trust_env=False,
                                   headers={'User-Agent':UA, 'Accept':'text/html,text/plain;q=0.8',
                                            'Accept-Language':'ko','Accept-Encoding':'gzip, deflate'},
                                   timeout=httpx.Timeout(9,connect=5))
    def raw(self, u, robots=False):
        public(urlsplit(u).hostname)
        time.sleep(max(0,self.after-time.monotonic()))
        self.stats['requests'] += 1
        self.client.cookies.clear()
        with self.client.stream('GET',u) as r:
            self.after = time.monotonic()+self.delay
            status = r.status_code
            if robots and status in (404,410):
                return '', b'', ''
            if status in (301,302,303,307,308):
                target = link(u,r.headers.get('location'),self.hosts)
                if not target:
                    raise Stop('REDIRECT')
                return target, b'', ''
            if status != 200:
                raise Stop('HTTP'+str(status))
            ct = r.headers.get('content-type','').lower()
            if not robots and ('html' not in ct or 'xml' in ct and 'xhtml' not in ct):
                raise Stop('NONHTML')
            buf = bytearray()
            for part in r.iter_bytes(32768):
                if len(buf)+len(part) > (520000 if robots else MAX_BYTES):
                    raise Stop('LARGE')
                buf.extend(part)
            self.stats['kb'] += (r.num_bytes_downloaded+1023)//1024
            return '', bytes(buf), ct
    def policy(self, u):
        host = urlsplit(u).hostname
        if host not in self.policies:
            try:
                loc = 'https://'+host+'/robots.txt'
                for _ in range(4):
                    dest, data, _ = self.raw(loc,True)
                    if not dest:
                        break
                    if urlsplit(dest).path != '/robots.txt':
                        raise Stop('POLICY')
                    loc = dest
                else:
                    raise Stop('POLICY')
                body = data.decode('utf-8-sig','replace')
                if '<html' in body.lower() or '<!doctype' in body.lower():
                    raise Stop('POLICY')
                rp = RobotFileParser()
                rp.parse(body.splitlines())
                rate = rp.request_rate(BOT)
                self.delay = max(self.delay,rp.crawl_delay(BOT) or 0,rate.seconds/max(1,rate.requests) if rate else 0)
                if self.delay > 8:
                    raise Stop('DELAY')
                self.after = max(self.after,time.monotonic()+self.delay)
                # Also honor wildcard disallows that Python 3.12 robotparser misses.
                patterns, agents, seen = [], [], False
                for line in body.splitlines():
                    key, _, val = line.split('#',1)[0].partition(':')
                    key, val = key.strip().lower(),val.strip()
                    if key == 'user-agent':
                        if seen:
                            agents = []
                        agents.append(val.lower())
                        seen = False
                    if key in ('allow','disallow'):
                        seen = True
                        if key == 'disallow' and val and ('*' in agents or BOT.lower() in agents):
                            patterns.append(re.escape(val).replace(r'\*','.*').replace(r'\$','$'))
                self.policies[host] = rp,patterns
            except Stop as ex:
                raise Stop('POLICY' if str(ex) not in HARD else str(ex)) from None
        rp,patterns = self.policies[host]
        if not rp.can_fetch(BOT,u) or any(re.match(p,u.split(host,1)[1]) for p in patterns):
            raise Stop('ROBOTS')
    def get(self,u):
        for _ in range(4):
            if not link(u,u,self.hosts):
                raise Stop('UNSAFE')
            self.policy(u)
            dest,data,ct = self.raw(u)
            if not dest:
                return u,read_html(data,ct)
            u = dest
        raise Stop('REDIRECT')

def listing(root, url, cfg, hosts, number=1):
    rx = re.compile(cfg['article_regex'], re.I)
    nav, found, more = [],{},[]
    for a in root.xpath('//a[@href or @data-href or @data-url] | //button[@data-url or @data-href]'):
        u = next((v for v in (link(url,a.get(k),hosts) for k in ('href','data-url','data-href')) if v), '')
        if not u or u==url:
            continue
        label = ''.join(a.text_content().split())
        for attr in ('title','aria-label'):
            alt = ''.join((a.get(attr) or '').split())
            if alt in MENU:
                label = alt
        if label.endswith('바로가기'):
            label = label[:-4]
        if re.fullmatch(r'(전체기사|최신기사|최신뉴스|전체뉴스|실시간뉴스)(더보기|보기|목록|[>+›→])+',label):
            label = re.match(r'(전체기사|최신기사|최신뉴스|전체뉴스|실시간뉴스)',label)[1]
        if re.fullmatch(r'/(?:all-news|latest|latest-news|breakingnews|newest/articles|news/all|news/latest|news/list|news/section_list_all\.html)/?',urlsplit(u).path,re.I):
            nav.append((20,u))
        if label in MENU and not rx.search(u):
            nav.append((MENU.index(label),u))
        elif re.fullmatch(r'(?:뉴스|기사)?(?:전체|최신|실시간|속보)(?:뉴스|기사|글)?(?:더)?(?:보기|모아보기|목록)?[→+>›]*',label) and not rx.search(u):
            nav.append((12,u))
        elif re.search(r'/(?:latest(?:[-_]?(?:news|article|list))?|news(?:all|[-_]?(?:list|flash))|all[-_]?(?:news|articles)|breaking[-_]?news|list/all)(?:\.\w+)?/?$',urlsplit(u).path,re.I) and not rx.search(u):
            nav.append((15,u))
        if rx.search(u) and not a.xpath('ancestor::aside|ancestor::footer|ancestor::nav|ancestor::header'):
            found.setdefault(u,None)
        elif (label==str(number+1) or 'next' in (a.get('rel') or '').split()
                or label in ('다음','다음페이지','Next','next','>','›')):
            if urlsplit(url).path.rstrip('/') == urlsplit(u).path.rstrip('/') or (
                urlsplit(url).path!='/' and urlsplit(u).path.startswith(urlsplit(url).path.rstrip('/')+'/')):
                more.append((0 if label==str(number+1) else 1,u))
    # Prefer the main list to sticky sidebar cards. Retain old behaviour as fallback.
    if urlsplit(url).path.lower()=='/news/articlelist.html':
        stream = root.xpath('//*[@id="section-list" or @id="article-list" or @id="section-list-content" or @id="article-list-content"]')
        for box in stream:
            scoped = dict.fromkeys(link(url,v,hosts) for v in box.xpath('.//a/@href'))
            selected = [v for v in scoped if v in found]
            if len(selected)>=3:
                found = dict.fromkeys(selected)
                break
    return list(found), min(more,default=(9,''))[1], sorted(set(nav))

def article_id(url):
    """A publisher article key is independent of the referring list and its page."""
    u=urlsplit(url)
    if u.path.lower()=='/news/articleview.html':
        for k,v in parse_qsl(u.query):
            if k.lower()=='idxno' and v.isdigit():
                return u.hostname + '/idxno/' + v
    return url

def list_total(root):
    for value in root.xpath('//input[@name="total"]/@value'):
        if re.fullmatch(r'\d{2,9}',value):
            return value
    match = re.search(r'총\s*[:：]?\s*([\d,]+)\s*건',clean(' '.join(root.itertext()))[:9000])
    return match[1].replace(',','') if match else ''

def news_list_url(url, page, view=''):
    u = urlsplit(url)
    if u.path.lower()!='/news/articlelist.html':
        return ''
    params = dict(parse_qsl(u.query,keep_blank_values=False))
    params['page']=str(page)
    if view:
        params['view_type']=view
    return urlunsplit(('https',u.netloc,u.path,urlencode(params),''))

def page_after(client, cfg, base, nxt, visited, seen, p, row):
    direct = news_list_url(base,p)
    options = [('link',nxt),('page',direct),('compact',news_list_url(base,p,'sm'))]
    if direct and cfg.get('page_key')=='extended':
        clean_page = news_list_url(cfg['entry'],p)
        total = cfg.get('_total','')
        options = [('ordered',clean_page+'&sc_order_by=E&view_type=tm')]
        if total:
            options.insert(0,('total',clean_page+'&total='+total+'&view_type=sm'))
        options.append(('link',nxt))
    elif direct and cfg.get('page_key')=='direct':
        options = [('page',news_list_url(cfg['entry'],p)),('link',nxt)]
    if not direct and cfg.get('page_key') and cfg.get('page_key') not in ('direct','extended'):
        u = urlsplit(base)
        params = dict(parse_qsl(u.query))
        params[cfg['page_key']]=str(p)
        options.append(('parameter',urlunsplit(('https',u.netloc,u.path,urlencode(params),''))))
    tried = set()
    best = None
    for kind,target in options:
        if not target or target in tried or target in visited:
            continue
        tried.add(target)
        try:
            resolved,root = client.get(target)
        except Stop as exc:
            if str(exc) in HARD or str(exc) not in ('HTTP404','HTTP400'):
                raise
            row['trace'].append([p,kind,get_path(target),str(exc),0,0])
            continue
        links,after,_ = listing(root,resolved,cfg,client.hosts,p)
        fresh = len({article_id(v) for v in links}-seen)
        row['trace'].append([p,kind,get_path(target),get_path(resolved),len(links),fresh])
        if best is None or fresh>best[0]:
            best = fresh,resolved,links,after,kind
        if fresh>=max(1,len(links)*0.5) or not direct:
            break
    if best is None:
        raise Stop('PAGER')
    fresh,resolved,links,after,kind = best
    row['strategy'] = kind
    if not fresh:
        raise Stop('REPEAT')
    if fresh<len(links)*0.5:
        row['weak'] = True
    return resolved,links,after

IDS = ('article-view-content-div','articleBody','article_body','article-body','news_body_area',
       'article_body_area','article-body-content','articleText','article_txt','view_con','newsEndContents',
       'article-view-content','news_body','contentBody','newsct_article','content_view','articleBodyContents',
       'article_body_content','textBody','newsEndContents','article-body-text','articleView','articleContent',
       'article-view-content-div','articlebody','newsContent','articleBodyArea','article_body_area')
CLASSES = ('article_txt_container','news_content','view_con_wrap','view_con','story-news','article-body',
           'article_text','article-text','article_body','articleBody','news_body','news-body','article_txt',
           'article-view-content','view_cont','view-content','article-view','article_view','art_body',
           'article-body__content','article-body-content','newsct_article','article-contents','art_txt',
           'article_content','news_text','article-content','story-body','news_view','txt_area','read_body',
           'article-body-container','view_txt','articleBodyContents','article_text_body','article_view_cont')
DATE_KEYS = ('article:published_time','datepublished','date','pubdate','pub_date','publishdate','dc.date',
             'dcterms.created','article:published','og:article:published_time','article:published_date',
             'article:publishedtime','createdate','rdate','publication_date','datepublishedtime')
def parse_date(s):
    m = re.search(r'(20\d{2})\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})',str(s))
    if m:
        try:
            x = datetime.fromisoformat(str(s).strip())
            return (x.astimezone(KST) if x.tzinfo else x).date().isoformat()
        except ValueError:
            try:
                return date(*map(int,m.groups())).isoformat()
            except ValueError:
                return ''
    return ''

def extract(root, cfg):
    dates, candidates = [], []
    for node in root.xpath('//script[@type="application/ld+json"]'):
        try:
            obj = json.loads(node.text or '')
            rows = obj if isinstance(obj,list) else obj.get('@graph',[obj])
            for x in rows:
                if isinstance(x,dict) and 'article' in str(x.get('@type','')).lower():
                    dates.append(x.get('datePublished'))
                    candidates.append(('JSON-LD',clean(str(x.get('articleBody') or ''))))
        except (ValueError,TypeError,AttributeError):
            pass
    for tag in root.xpath('//meta[@content]'):
        if any((tag.get(k) or '').lower() in DATE_KEYS for k in ('property','itemprop','name')):
            dates.append(tag.get('content'))
    dates.extend(root.xpath('//*[@itemprop="datePublished"]/@datetime|//time[not(contains(@class,"modif"))]/@datetime'))
    dates.extend(root.xpath('//*[@itemprop="datePublished"]/text()|//*[@class="date-published"]/text()|//meta[@name="article:published_time"]/@content'))
    for bad in root.xpath('//script|//style|//nav|//footer|//aside|//figure|//noscript|//iframe|//form|//button|//svg'):
        bad.drop_tree()
    for node in root.xpath('//*[@class or @id]'):
        token = (node.get('class','')+' '+node.get('id','')).lower()
        if node.getparent() is not None and re.search(r'(^|[ _-])(ad|ads|advert|recommend|related|copyright|reporter-box|share|adbox|comment|banner|promotion|ranking|other-news)([ _-]|$)',token):
            node.drop_tree()
    if cfg.get('body_xpath'):
        for tag in root.xpath(cfg['body_xpath']):
            candidates.insert(0,('custom',clean(' '.join(tag.itertext()))))
    nodes = []
    for tag in root.xpath('//*[@id or @class or @itemprop] | //article'):
        c = tag.get('class','').split()
        if 'articleBody' in (tag.get('itemprop') or ''):
            nodes.append((0,'itemprop',tag))
        elif tag.get('id') in IDS:
            nodes.append((1,'#'+tag.get('id'),tag))
        elif any(v in CLASSES for v in c):
            name = min((v for v in c if v in CLASSES),key=CLASSES.index)
            nodes.append((2+CLASSES.index(name),'.'+name,tag))
        elif tag.tag=='article':
            nodes.append((100,'article p',tag))
    for _,name,tag in sorted(nodes,key=lambda v:v[0]):
        if name=='article p':
            body = ' '.join(t.text_content() for t in tag.xpath('.//p'))
        else:
            body = ' '.join(tag.itertext())
        candidates.append((name,clean(body)))
    if not any(parse_date(d) for d in dates):
        dates.extend(re.findall(r'(?:기사입력|등록|입력|승인|게재|발행)\s*[:：]?\s*(20\d\d\s*[-./년]\s*\d\d?\s*[-./월]\s*\d\d?)',clean(' '.join(root.itertext()))[:6500]))
    stamp = next((parse_date(x) for x in dates if parse_date(x)), '')
    for kind,body in candidates:
        if len(body)>=MIN_CHARS and len(re.findall('[가-힣]',body))>=60:
            return stamp,kind,body
    return stamp,'',''

def get_list(client,cfg):
    entry = cfg['entry']
    home = 'https://'+urlsplit(entry).hostname+'/'
    attempted = set()
    reason = 'MENU'
    fallback = None
    for url in dict.fromkeys((entry,home)):
        if url in attempted:
            continue
        attempted.add(url)
        try:
            base,root = client.get(url)
        except Stop as exc:
            reason = str(exc)
            if reason in HARD:
                raise
            continue
        found,nxt,menus = listing(root,base,cfg,client.hosts)
        if urlsplit(base).path=='/' and not urlsplit(base).query:
            cfg['_home'] = len(found)
            cfg['_menus'] = len(menus)
            cfg['_anchors'] = len(root.xpath('//a[@href]'))
            if found:
                fallback = (base,found,'')
        if found and (urlsplit(base).path!='/' or urlsplit(base).query):
            cfg['_total']=list_total(root)
            return base,found,nxt
        reason = 'MENU' if base.rstrip('/')==home.rstrip('/') else 'LINKS'
        for _,u in [item for item in menus if item[1] not in attempted][:2]:
            attempted.add(u)
            try:
                page,root = client.get(u)
                found,nxt,_ = listing(root,page,cfg,client.hosts)
                if found and (urlsplit(page).path!='/' or urlsplit(page).query):
                    cfg['_total']=list_total(root)
                    return page,found,nxt
                reason = 'LINKS'
            except Stop as exc:
                if str(exc) in HARD:
                    raise
                reason = str(exc)
    if fallback:
        cfg['_only_home'] = True
        return fallback
    if '_home' in cfg:
        if cfg['_anchors']<5:
            reason='SPARSE'
        elif not cfg['_home']:
            reason='LINKS'
    raise Stop(reason)

def get_path(url):
    u = urlsplit(url)
    params = [(k,v) for k,v in parse_qsl(u.query) if re.fullmatch('[a-zA-Z0-9_-]{1,28}',v) and
              k.lower() in ('page','p','pg','pageno','pagenum','pagenumber','pageindex','pn','catid','total','sc_order_by','command','ac','type','mode','ca','section','category','code','view_type','sc_section_code')]
    return urlunsplit(('https',u.hostname,u.path,urlencode(params),''))[:220]

def run(cfg, limit, pages, day, out):
    t = time.monotonic()
    row = dict(id=int(cfg['id']),state='CHECK',reason='',requests=0,kb=0,links=0,new=0,
               pages=0,tries=0,body=0,dated=0,hits=0,day_body=0,day_hits=0,old=0,entry='',selector='')
    details, issues = [], []
    row.update(trace=[],strategy='',weak=False)
    seen, hashes, visited = set(),set(),set()
    client = Client(cfg,row)
    try:
        base,found,nxt = get_list(client,cfg)
        row['entry'] = get_path(base)
        if cfg.get('_only_home'):
            issues.append('HOME_ONLY')
        for p in range(1,pages+1):
            if p>1:
                if cfg.get('_only_home'):
                    break
                base,found,nxt = page_after(client,cfg,base,nxt,visited,seen,p,row)
            visited.add(base)
            fresh = []
            for u in found:
                key=article_id(u)
                if key not in seen:
                    fresh.append(u)
                    seen.add(key)
            row['pages'] += 1
            row['links' if p==1 else 'new'] += len(fresh)
            if not fresh:
                issues.append('REPEAT')
                break
            n = min(limit-row['tries'], len(fresh))
            if pages==2:
                n = min(n,(limit+1)//2)
            picks = fresh[:n]
            if pages==2 and n>=2 and len(fresh)>n:
                picks = [fresh[i*(len(fresh)-1)//(n-1)] for i in range(n)]
            span = []
            for url in picks:
                row['tries'] += 1
                try:
                    final,root = client.get(url)
                    if not re.search(cfg['article_regex'],final,re.I):
                        issues.append('REDIRECT')
                        continue
                    stamp,selector,body = extract(root,cfg)
                    del root
                    if not body:
                        issues.append('BODY')
                        continue
                    digest = hashlib.sha256(body.encode()).digest()
                    if digest in hashes:
                        issues.append('DUPLICATE')
                        continue
                    hashes.add(digest)
                    row['body'] += 1
                    if not row['selector']:
                        row['selector'] = selector
                    if not stamp or stamp>datetime.now(KST).date().isoformat():
                        issues.append('DATE')
                        stamp = ''
                    else:
                        row['dated'] += 1
                        span.append(stamp)
                        row['old'] += int(stamp<day)
                    counts = [len(rx.findall(body)) for rx in RULES]
                    hit = int(any(counts))
                    row['hits'] += hit
                    row['day_body'] += int(stamp==day)
                    row['day_hits'] += int(stamp==day)*hit
                    details.append(dict(id=row['id'],url=final,date=stamp,chars=len(body),rule=selector,counts=counts))
                    del body
                except Stop as exc:
                    if str(exc) in HARD:
                        raise
                    issues.append(str(exc))
            if pages>2 and len(span)==len(fresh) and max(span)<day:
                row['past_day'] = True
                break
            if row['tries']>=limit:
                break
        if pages>2 and not row.get('past_day'):
            issues.append('LIMIT')
        if row['weak']:
            issues.append('OVERLAP')
        if row['body']>=2 and row['body']==row['tries']==row['dated'] and row['new'] and not issues:
            row['state']='PASS'
        elif not row['body']:
            row['state']='NO_BODY'
    except Stop as exc:
        issues.insert(0,str(exc))
        row['state'] = 'HOLD' if str(exc) in HARD else 'CHECK'
    except (httpx.TimeoutException, TimeoutError):
        issues.insert(0,'TIMEOUT')
    except (httpx.HTTPError,OSError) as exc:
        issues.insert(0,'NETWORK' if not isinstance(exc,socket.gaierror) else 'DNS')
    except Exception as exc:
        issues.insert(0,'PARSER_'+type(exc).__name__)
    finally:
        client.client.close()
    for k in ('home','menus','anchors'):
        if '_'+k in cfg:
            row[k]=cfg['_'+k]
    row['reason'] = ','.join(dict.fromkeys(issues))[:90]
    if row['weak'] and 'OVERLAP' not in row['reason']:
        row['reason'] += ',OVERLAP'
    row['seconds'] = round(time.monotonic()-t,2)
    # Only public article links, date and derived metrics. No HTML, text, titles, or author data.
    (out/f"{row['id']:03}.json").write_text(json.dumps({'summary':row,'items':details},ensure_ascii=False),encoding='utf-8')
    print('PRESS '+json.dumps({k:v for k,v in row.items() if k!='trace'},ensure_ascii=True,separators=(',',':')),flush=True)
    return row

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--start',type=int,default=1)
    parser.add_argument('--end',type=int,default=100)
    parser.add_argument('--ids',default='')
    parser.add_argument('--pages',type=int,default=2,choices=range(2,101))
    parser.add_argument('--limit',type=int,default=6,choices=range(2,2001))
    parser.add_argument('--workers',type=int,default=6,choices=range(1,17))
    parser.add_argument('--day',type=date.fromisoformat,default=datetime.now(KST).date()-timedelta(days=1))
    parser.add_argument('--out',type=Path,default=Path('probe-results'))
    args = parser.parse_args()
    only = {int(x) for x in args.ids.split(',') if x}
    args.out.mkdir(exist_ok=True,parents=True)
    with (HERE/'publishers.tsv').open(encoding='utf-8') as file:
        data = [x for x in csv.DictReader(file,delimiter='\t') if args.start<=int(x['id'])<=args.end and (not only or int(x['id']) in only)]
    assert data and len({x['host'] for x in data})==len(data)
    with ThreadPoolExecutor(args.workers) as pool:
        results = list(pool.map(lambda x:run(x,args.limit,args.pages,args.day.isoformat(),args.out),data))
    print('TOTAL',len(results),sum(r['body'] for r in results),sum(r['hits'] for r in results))

if __name__=='__main__':
    main()
