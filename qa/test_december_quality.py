"""Offline guard and exact historical body repair regressions."""
import ast
import hashlib
import re
import unittest
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse, parse_qs

from qa.archive_schedule_guard import needs_full_sync


class ScheduleGuard(unittest.TestCase):
    def test_missed_full_schedule_promotes_after_cutoff(self):
        old={"full":{"status":"success","updated_at":"2026-12-02T23:25:06+09:00"}}
        self.assertTrue(needs_full_sync(old,datetime.fromisoformat("2026-12-03T03:00:00+09:00")))
        self.assertFalse(needs_full_sync(old,datetime.fromisoformat("2026-12-03T01:00:00+09:00")))

    def test_success_same_day_no_duplicate(self):
        now=datetime.fromisoformat("2026-12-10T19:00:00+09:00")
        self.assertFalse(needs_full_sync({"full":{"status":"success","updated_at":"2026-12-10T15:49:00+09:00"}},now))
        self.assertTrue(needs_full_sync({"full":{"status":"failure"}},now))
        self.assertFalse(needs_full_sync({"full":{"status":"running"}},now))
        self.assertFalse(needs_full_sync({},now))
        self.assertFalse(needs_full_sync({"full":{"status":"success","updated_at":"bad"}},now))


class RepairKnownPrime(unittest.TestCase):
    def setUp(self):
        source=Path("archive/main.py").read_text(encoding="utf-8")
        tree=ast.parse(source)
        fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef)
                and n.name=="repair_known_prime_short_bodies")
        self.body="본지 취재에 따르면 이 기사는 검증된 원문 내용을 담고 있다. "*30
        self.title="프라임경제 기사 제목"
        self.url="http://www.newsprime.co.kr/news/article.html?no=758236"
        self.final="https://www.newsprime.co.kr/news/article/?no=758236"
        self.result={"body":self.body,"title":self.title,"status_code":200,
                     "error":"","final_url":self.final,
                     "phrase_contexts":[{"text":self.body[:100],"count":1}]}
        self.writes=[]
        self.calls=[]
        parser=SimpleNamespace(
            parse_original=lambda url:(self.calls.append(url) or self.result),
            similarity=lambda a,b:1.0 if a==b else 0.0,
            target_phrase_counts=lambda body:{"취재에 따르면":30},
            secondary_counts=lambda body:{"알려졌다":1},
            subjectless_type_counts=lambda *args:{"출처소거형 / 피동형":1},
            subjectless_candidate_fields=lambda body:{"subjectless_candidate_counts":{}},
        )
        ns={"parser":parser,"body_quality":lambda r:(len(r["body"])>140,""),
            "urlparse":urlparse,"parse_qs":parse_qs,"datetime":datetime,
            "KST":timezone(timedelta(hours=9)),"ARCHIVE_VERSION":"test"}
        exec(compile(ast.Module(body=[fn],type_ignores=[]),"archive/main.py","exec"),ns)
        self.repair=ns["repair_known_prime_short_bodies"]
        self.db=SimpleNamespace(collection=lambda name:SimpleNamespace(
            document=lambda id:SimpleNamespace(update=lambda fields:self.writes.append((id,fields)))))
        self.article={"id":"41e7766eb935ddfbf25c7261afe70911",
                      "_date":"2026-12-08","status":"accepted","content_basis":"ORIGINAL",
                      "archive_body_status":"수집 실패","body_text_private":"취재에 따르면 사진 설명",
                      "original_url":self.url,"title_resolved":self.title}

    def test_repair_preserves_previous_and_updates_analysis(self):
        self.assertEqual(self.repair([self.article],self.db),1)
        self.assertEqual(len(self.writes),1)
        self.assertEqual(self.article["body_text_private"],self.body.strip())
        self.assertEqual(self.article["archive_body_status"],"수집 성공")
        self.assertEqual(self.article["body_repair_20261210_previous"]["body_text_private"],"취재에 따르면 사진 설명")
        self.assertEqual(self.article["phrase_count"],30)
        self.assertEqual(self.article["original_url"],self.url)
        self.assertEqual(self.repair([self.article],self.db),0)

    def test_wrong_redirect_and_successful_archive_not_modified(self):
        self.result["final_url"]=self.final.replace("758236","758182")
        self.assertEqual(self.repair([self.article],self.db),0)
        self.assertFalse(self.writes)
        self.article["archive_body_status"]="수집 성공"
        self.assertEqual(self.repair([self.article],self.db),0)
        self.assertEqual(len(self.calls),1)


def offline_functions(file, names, **env):
    tree = ast.parse(Path(file).read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if
             (isinstance(n,ast.FunctionDef) and n.name in names) or
             (isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id in names for t in n.targets))]
    env.update(re=re,urlparse=urlparse,datetime=datetime,date=date,hashlib=hashlib,KST=timezone(timedelta(hours=9)))
    exec(compile(ast.Module(body=nodes,type_ignores=[]),file,"exec"),env)
    return env


class WeeklyReview(unittest.TestCase):
    def setUp(self):
        self.aid="a"*32
        self.url="http://digitalchosun.dizzo.com/site/data/html_dir/2026/12/01/123.html"
        self.day="2026-12-01"
        self.old="취재를 종합하면 "+"사실관계를 살펴봤다. "*14+"끝."
        self.new=("앞 문단이다. "*45)+"\n"+self.old+"\n"+("뒤 문단이다. "*55).strip()
        labels=("취재를 종합하면","본지 취재 결과","취재에 따르면","취재한 결과","본보 취재 결과","본지 확인 결과")
        parser=SimpleNamespace(doc_id=lambda u:self.aid,SECONDARY_TAXONOMY_VERSION="v",
            target_phrase_counts=lambda s:{k:s.count(k) for k in labels},secondary_counts=lambda s:{},
            subjectless_type_counts=lambda s,e:{},subjectless_candidate_fields=lambda s:{"subjectless_candidate_version":"c"})
        self.ns=offline_functions("archive/main.py",{
            "reviewed_short_plan","reviewed_short_target","reviewed_sheet_matches","reviewed_short_requests",
            "plan_historical_body_repair","repair_normalized","repair_old_content_present","repair_counts_nondecreasing",
            "norm_time","HISTORICAL_REPAIR_MARKER","HISTORICAL_REPAIR_BACKUP"},
            TARGET_PHRASE_LABELS=labels,parser=parser,ARCHIVE_VERSION="x",
            canonical_article_url=lambda u:u,body_quality=lambda r:(True,""))
        self.article=dict(original_url=self.url,api_pubdate=self.day,status="accepted",content_basis="ORIGINAL",
            title_resolved="제목",archive_body_source="원문",archive_body_status="수집 성공",
            body_text_private=self.old,archive_body_text=self.old,phrase_count=1,
            phrase_counts=parser.target_phrase_counts(self.old),secondary_taxonomy_version="v",
            subjectless_candidate_version="c")
        self.result=dict(title="제목",ok=True,status_code=200,body=self.new,final_url=self.url.replace("http:","https:"))
        self.target=self.ns["reviewed_short_target"](self.aid,self.day,self.article)

    def test_review_is_bound_to_the_original_and_full_copy(self):
        plan=self.ns["reviewed_short_plan"]
        changes,why=plan(self.article,self.target,self.result,None)
        self.assertEqual(why,"VERIFIED")
        key=changes["reviewed_short_repair"]["fingerprint"]
        self.assertEqual(changes["reviewed_short_previous"]["archive_body_text"],self.old)
        self.assertEqual(plan(self.article,self.target,self.result,key)[0]["body_text_private"],self.new)
        for change in (dict(title="다른 제목"),dict(body=self.new+" 수정"),dict(final_url=self.url+"?id=1"),
                       dict(body=self.new.replace(self.old,"취재를 종합하면 수정")),dict(body=self.new+" 취재한 결과")):
            self.assertIsNone(plan(self.article,self.target,{**self.result,**change},key)[0])
        self.assertIsNone(plan(self.article,self.target,dict(self.result,body=self.new+" 취재한 결과"),None)[0])

    def test_guarded_selection(self):
        for change in (dict(status="rejected"),dict(original_url=self.url.replace(".com/",".com.evil/")),
                       dict(body_text_private="수정"),dict(naver_url="네이버"),dict(content_basis="NAVER")):
            self.assertIsNone(self.ns["reviewed_short_target"](self.aid,self.day,{**self.article,**change}))
        read=self.ns["reviewed_short_requests"]
        entry=self.aid+":"+self.day
        self.assertEqual(read([entry],False),{self.aid:(self.day,None)})
        self.assertRaises(ValueError,read,[entry],True)
        self.assertRaises(ValueError,read,[entry,entry],False)
        self.assertRaises(ValueError,read,["bad"],False)
        self.assertEqual(len(read([entry+":"+"1"*64],True)),1)

    def test_sheet_must_still_match(self):
        check=self.ns["reviewed_sheet_matches"]
        row=[""]*33
        row[0]=row[26]=self.aid
        row[1]=self.day
        row[6:10]=["제목",1,0,1]
        row[16]="ORIGINAL"
        row[18]=self.url
        row[21:24]=[self.old,"원문","수집 성공"]
        row[29:33]=[0,0,0,0]
        self.assertTrue(check(row,self.aid,self.day,self.article))
        for i in (0,1,6,7,9,16,18,19,21,22,23,26,27,28,29,32):
            bad=row.copy()
            bad[i]="변경"
            self.assertFalse(check(bad,self.aid,self.day,self.article))

    def test_display_names_and_manual_alias(self):
        api=offline_functions("api/main.py",{"normalize_publisher","PUBLISHER_DISPLAY_BY_DOMAIN"})
        archive=offline_functions("archive/main.py",{"display_name","basename","PUBLISHER_DISPLAY_BY_DOMAIN"})
        for name,label in (("www.kwangju.co.kr","광주일보"),("tvdaily.co.kr","티브이데일리")):
            original={"publisher_original":name}
            self.assertEqual(api["normalize_publisher"](name),label)
            self.assertEqual(archive["display_name"](original,{}),label)
            self.assertEqual(archive["display_name"](original,{name:"관리자 지정"}),"관리자 지정")
            self.assertEqual(archive["basename"](original),name)


if __name__=="__main__":
    unittest.main()
