"""Offline guard and exact historical body repair regressions."""
import ast
import re
import unittest
from datetime import datetime, timezone, timedelta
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


if __name__=="__main__":
    unittest.main()
