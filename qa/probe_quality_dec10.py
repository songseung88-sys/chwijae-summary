"""Bounded read-only probes for verified public article URLs. No data writes."""
import json, ssl, socket
from urllib.parse import urlparse
import requests
from bs4 import BeautifulSoup
from collector import main as c

cases = {
    "idomin": "https://www.idomin.com/news/articleView.html?idxno=2021734",
    "metro": "https://www.metroseoul.co.kr/article/20261209501012",
    "prime-legacy-1": "http://www.newsprime.co.kr/news/article.html?no=758236",
    "prime-current-1": "https://www.newsprime.co.kr/news/article/?no=758236",
    "prime-legacy-2": "http://www.newsprime.co.kr/news/article.html?no=758182",
    "prime-current-2": "https://www.newsprime.co.kr/news/article/?no=758182",
    "naver-sports": "https://m.sports.naver.com/basketball/article/065/0000305485",
}
for name,url in cases.items():
    record={"case":name}
    try:
        result=c.parse_original(url)
        record.update(status=result.get("status_code"), error=result.get("error"),
            body_chars=len(result.get("body") or ""), phrases=result.get("phrase_count"),
            publisher=result.get("publisher"), final_url=result.get("final_url"))
        r=c.session.get(url,timeout=12,allow_redirects=True)
        if r.ok:
            s=BeautifulSoup(r.text,"html.parser")
            candidates=[]
            for node in s.find_all(["div","article","section","main"]):
                if not c.valid_body_container(node): continue
                if not (node.get("id") or node.get("class")): continue
                txt=node.get_text(" ",strip=True)
                if 140 <=len(txt)<=20000 and c.contains_target_phrase(txt):
                    candidates.append({"tag":node.name,"id":node.get("id"),
                        "class":node.get("class"),"chars":len(txt),
                        "p":len(node.find_all("p"))})
            record["body_candidates"]=sorted(candidates,key=lambda x:(-x["p"],x["chars"]))[:10]
            record["og_site_name"]=c.meta(s,"og:site_name")
            record["jsonld_publisher"]=c.news_jsonld(s).get("publisher")
    except requests.RequestException as e:
        record["network_error"]=type(e).__name__
        record["detail"]=str(e)[:380]
    except Exception as e:
        record["probe_error"]=type(e).__name__+":"+str(e)[:160]
    print("QUALITY_PROBE "+json.dumps(record,ensure_ascii=False,default=str),flush=True)
# Compare normal TLS verification using the platform trust store, not verify=False.
for host in ("www.idomin.com","vop.co.kr","www.metroseoul.co.kr"):
    try:
        with socket.create_connection((host,443),timeout=8) as conn:
            with ssl.create_default_context().wrap_socket(conn,server_hostname=host) as tls:
                cert=tls.getpeercert()
                result={"host":host,"verified":True,"notAfter":cert.get("notAfter")}
    except Exception as e:
        result={"host":host,"verified":False,"error":type(e).__name__,"detail":str(e)[:250]}
    print("TLS_PROBE "+json.dumps(result),flush=True)
