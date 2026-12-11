"""Offline regressions for the explicit historical body repair."""
import ast
import re
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace

tree=ast.parse(Path("archive/main.py").read_text(encoding="utf-8"))
names={"repair_normalized","repair_old_content_present","repair_counts_nondecreasing","plan_historical_body_repair"}
constants={"HISTORICAL_BODY_TARGETS","HISTORICAL_REPAIR_MARKER","HISTORICAL_REPAIR_BACKUP"}
nodes=[n for n in tree.body if (isinstance(n,ast.FunctionDef) and n.name in names)
       or (isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id in constants for t in n.targets))]
def counts(body):
    return {"취재를 종합하면":body.count("취재를 종합하면")}
def secondary(body):
    return {"알려졌다":body.count("알려졌다")}
p=SimpleNamespace(target_phrase_counts=counts,secondary_counts=secondary,
    subjectless_candidate_fields=lambda b:{"subjectless_candidate_version":"candidate-v1","subjectless_candidate_counts":{}},
    subjectless_type_counts=lambda b,e:{"피동형":e["알려졌다"]},
    SECONDARY_TAXONOMY_VERSION="paper-table3-v2")
ns={"re":re,"datetime":datetime,"KST":timezone(timedelta(hours=9)),
    "ARCHIVE_VERSION":"test","norm_time":datetime.fromisoformat,
    "canonical_article_url":lambda x:x,"parser":p,"body_quality":lambda r:(True,"")}
exec(compile(ast.Module(body=nodes,type_ignores=[]),"archive/main.py","exec"),ns)

class HistoricalRepair(unittest.TestCase):
    def setUp(self):
        self.old="취재를 종합하면 해당 기사에 담긴 검증된 내용이다. "+("과거 보도에 담긴 사실을 설명한다. "*12)
        self.new=self.old+"\n"+("취재를 종합하면 추가 확인된 사실이 알려졌다. "*30)
        self.url="https://example.org/article/123"
        self.target=["2026-10-20",self.url,"",len(self.old),"기존 기사 제목","바뀐 기사 제목",500,"ORIGINAL"]
        self.article={"api_pubdate":"2026-10-20T12:00:00+09:00","status":"accepted","content_basis":"ORIGINAL",
            "archive_body_status":"수집 성공","archive_body_source":"원문","original_url":self.url,"naver_url":"",
            "title_resolved":"기존 기사 제목","archive_body_text":self.old,"body_text_private":self.old,
            "secondary_taxonomy_version":"paper-table3-v2","subjectless_candidate_version":"candidate-v1",
            "phrase_counts":counts(self.old),"secondary_expressions":secondary(self.old),
            "subjectless_type_counts":{"피동형":0},"subjectless_candidate_counts":{}}
        self.result={"ok":True,"error":"","title":"바뀐 기사 제목","body":self.new,
            "status_code":200,"final_url":self.url,"phrase_contexts":[{"text":"검증된 문맥"}]}
    def plan(self):
        return ns["plan_historical_body_repair"](self.article,self.target,self.result)
    def test_allowlist_is_exact(self):
        self.assertEqual(len(ns["HISTORICAL_BODY_TARGETS"]),7)
    def test_changed_title_with_exact_identity_and_old_text(self):
        changes,reason=self.plan()
        self.assertEqual(reason,"VERIFIED")
        self.assertEqual(changes["body_text_private"],self.new.strip())
        self.assertEqual(changes["archive_body_text"],self.new.strip())
        self.assertEqual(changes["phrase_count"],31)
        self.assertEqual(changes["secondary_expressions"]["알려졌다"],30)
        self.assertEqual(changes[ns["HISTORICAL_REPAIR_BACKUP"]]["body_text_private"],self.old)
        self.assertNotIn("title_resolved",changes)
        self.assertNotIn("original_url",changes)
        self.assertTrue(changes[ns["HISTORICAL_REPAIR_MARKER"]]["analysis_changed"])
    def test_archive_only_does_not_rewrite_analysis(self):
        self.article["body_text_private"]=self.new
        self.article["phrase_counts"]=counts(self.new)
        changes,reason=self.plan()
        self.assertEqual(reason,"VERIFIED")
        self.assertNotIn("body_text_private",changes)
        self.assertNotIn("phrase_counts",changes)
        self.assertFalse(changes[ns["HISTORICAL_REPAIR_MARKER"]]["analysis_changed"])
    def test_wrong_url_and_wrong_title(self):
        self.result["final_url"]=self.url.replace("123","456")
        self.assertEqual(self.plan()[1],"SOURCE_URL_MISMATCH")
        self.result["final_url"]=self.url
        self.result["title"]="전혀 다른 기사"
        self.assertEqual(self.plan()[1],"SOURCE_NOT_VERIFIED")
    def test_noncontained_original_not_overwritten(self):
        self.result["body"]="다른 기사의 취재를 종합하면 사실이 알려졌다. "*100
        self.assertEqual(self.plan()[1],"ARCHIVE_CONTENT_NOT_CONTAINED")
    def test_preserve_when_analysis_has_different_version(self):
        self.article["body_text_private"]="다른 분석 본문이다. "*80
        self.assertEqual(self.plan()[1],"ANALYSIS_CONTENT_NOT_CONTAINED")
    def test_count_regression_rejected(self):
        self.article["phrase_counts"]={"취재를 종합하면":99}
        self.assertEqual(self.plan()[1],"ANALYSIS_VERSION_OR_COUNT_REGRESSION")
    def test_wrong_saved_length_rejected(self):
        self.article["archive_body_text"]+="변경"
        self.assertEqual(self.plan()[1],"STORED_BODY_CHANGED")

if __name__=="__main__":
    unittest.main()
