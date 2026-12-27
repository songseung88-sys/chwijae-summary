"""No credentials, remote network, wall clock or archive required."""
from datetime import date, datetime, timezone
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from naver_web.browser import read_page, check_snapshot
from naver_web.core import (Hit, SearchError, compare, fingerprints, group_hits,
                            naver_id, original_key, run_day, search_url, yesterday)

DAY = date(2026, 12, 26)
QUERIES = tuple(f'"테스트 {i}"' for i in range(10))
Q = QUERIES[0]
U = "https://example.org/a?idxno=170&k=a%20b&empty="
N = "https://n.news.naver.com/mnews/article/023/000001?sid=100"
CARD = dict(title="기사 제목", publisher="시험일보", original_url=U, naver_url=N)


def state(**kwargs):
    base = dict(header=Q + "이 정확하게 일치한 상세검색 결과입니다.",
                selections=["뉴스", "최신순", "2026.12.26. ~ 2026.12.26.옵션펼치기"],
                cards=[CARD], restricted=False, malformed=False, error=False,
                busy=False, hasLoader=True, bottom=True, footer=True)
    base.update(kwargs)
    return base


class WebTests(TestCase):
    def test_kst_rollover(self):
        self.assertEqual(yesterday(datetime(2026, 12, 31, 15, tzinfo=timezone.utc)),
                         date(2026, 12, 31))

    def test_exact_filter_urls(self):
        for order, sort, sort_code in (("latest", "1", "dd"), ("oldest", "2", "r")):
            url = search_url('"취재를 종합하면"', order, DAY)
            self.assertIn("query=%22", url)
            self.assertNotIn("+", url)
            args = parse_qs(urlsplit(url).query)
            self.assertEqual(args["query"], ['"취재를 종합하면"'])
            self.assertEqual(args["sort"], [sort])
            self.assertEqual(args["nso"], [f"so:{sort_code},p:from20261226to20261226"])
            self.assertEqual(args["de"], ["2026.12.26"])
            self.assertEqual(args["de"], args["ds"])
        with self.assertRaises(ValueError):
            search_url("unquoted", "latest", DAY)

    def test_link_rules_and_legacy_naver(self):
        self.assertEqual(original_key(U+"&utm_id=1&MTM_campaign=2"), U)
        self.assertNotEqual(original_key(U+"&ref=1"), U)
        self.assertNotEqual(original_key(U+"#a"), U)
        self.assertEqual(naver_id("https://news.naver.com/read.naver?oid=023&aid=000001"),
                         naver_id(N))
        self.assertFalse(naver_id("https://notnews.naver.com/article/023/000001"))

    def test_bridge_and_same_title(self):
        def hit(url, naver=""):
            return Hit(Q, "latest", 1, "제목", "시험일보", url, naver)
        aliases = [hit(U), hit(U+"1", N), hit(U+"&mtm_a=1", N), hit(U+"2")]
        self.assertEqual(list(map(len, group_hits(aliases))), [3, 1])
        with self.assertRaisesRegex(SearchError, "conflicting_naver_ids"):
            group_hits([hit(U, N), hit(U, N.replace("023", "024"))])

    def test_two_pass_recovery_and_intra_page_duplicate(self):
        called = []
        def fetch(q, order, day):
            called.append((q, order, day))
            if q not in QUERIES[:2]:
                return []
            if order == "latest":
                return [CARD, CARD]
            return [CARD, dict(CARD, original_url=U+"1", naver_url="")]
        report, groups = run_day(fetch, DAY, QUERIES)
        self.assertEqual(len(set(called)), 20)
        self.assertEqual(report["latest"], 1)
        self.assertEqual(report["runs"][0]["duplicates"], 1)
        self.assertEqual(report["recovered_by_oldest"], 1)
        self.assertEqual(len(groups), 2)
        ref = [fingerprints(U, N), fingerprints(U+"1")]
        self.assertEqual(compare(ref, report["latest_keys"])["recovery_pct"], 50)
        self.assertEqual(compare(ref, report["union_keys"])["recovery_pct"], 100)
        self.assertEqual(compare([fingerprints(U+"9", N)], report["latest_keys"])["common"], 1)
        self.assertIsNone(compare([], report["union_keys"])["recovery_pct"])

    def test_no_rolling_limit(self):
        report, groups = run_day(lambda q, *a: [
            dict(CARD, original_url=U+str(i), naver_url="") for i in range(195)
        ] if q == Q else [], DAY, QUERIES)
        self.assertEqual(len(groups), 195)
        self.assertEqual(report["state"], "complete")

    def test_block_stops_all_remaining_requests(self):
        error = Mock(side_effect=SearchError("access_restricted"))
        report, groups = run_day(error, DAY, QUERIES)
        self.assertEqual(error.call_count, 1)
        self.assertEqual(report["skipped"], 19)
        self.assertEqual(report["state"], "incomplete")
        self.assertNotIn("unique", report)
        self.assertNotIn("count", report["runs"][0])
        self.assertFalse(groups)

    def test_partial_or_one_sided_empty_has_no_final_counts(self):
        for fetch in (lambda q, o, d: [CARD] if o == "latest" else [],
                      Mock(side_effect=SearchError("pagination_incomplete"))):
            report, groups = run_day(fetch, DAY, QUERIES)
            self.assertEqual(report["state"], "incomplete")
            self.assertNotIn("unique", report)
            self.assertFalse(groups)

    def test_explicit_empty_only(self):
        page = Mock()
        page.evaluate.return_value = state(cards=[])
        with self.assertRaisesRegex(SearchError, "unrecognized_results"):
            read_page(page, Q, "latest", DAY, quiet=0)
        msg = f"{Q} 가 정확하게 일치한 상세검색 결과입니다.\n'{Q}'에 대한 검색결과가 없습니다."
        page.evaluate.return_value = state(cards=[], header=msg)
        self.assertEqual(read_page(page, Q, "latest", DAY, quiet=0), [])

    def test_changed_page_and_wrong_options(self):
        for changes, reason in ((dict(restricted=True), "access_restricted"),
                                (dict(malformed=True), "card_layout_changed"),
                                (dict(error=True), "load_failure"),
                                (dict(selections=["뉴스", "최신순"]), "filter_mismatch"),
                                (dict(header=Q.replace(" ", "") + "이 정확하게 일치한 상세검색"),
                                 "filter_mismatch")):
            with self.assertRaisesRegex(SearchError, reason):
                check_snapshot(state(**changes), Q, "latest", DAY)
        with self.assertRaisesRegex(SearchError, "filter_mismatch"):
            check_snapshot(state(), Q, "oldest", DAY)

    def test_footer_during_late_append_and_timeout(self):
        page = Mock()
        late = state(cards=[CARD, CARD])
        page.evaluate.side_effect = [state(busy=True), state(busy=True), late, late]
        self.assertEqual(len(read_page(page, Q, "latest", DAY, quiet=0)), 2)
        page.evaluate.side_effect = None
        page.evaluate.return_value = state(busy=True)
        with patch("naver_web.browser.time.monotonic", side_effect=[0, 1, 3]):
            with self.assertRaisesRegex(SearchError, "pagination_incomplete"):
                read_page(page, Q, "latest", DAY, timeout=2)


class AdapterTests(TestCase):
    def setUp(self):
        self.report, self.groups = run_day(
            lambda q, *a: [CARD] if q == Q else [], DAY, QUERIES)

    def test_candidate_handoff_no_invented_api_timestamp(self):
        from naver_web.adapter import prepare
        for value in ("11시간 전", "2026-12-26", "", "수정 2026-12-26 05:20"):
            candidates, pending = prepare(self.report, self.groups, DAY, lambda *_: (value, ""))
            self.assertFalse(candidates)
            self.assertEqual(pending, [(0, "unverified_time")])
        rows, pending = prepare(self.report, self.groups, DAY,
                                lambda *_: ("", "2026-12-25T15:31:00Z"))
        self.assertEqual(rows[0]["api_pubdate"], "2026-12-26T00:31:00+09:00")
        self.assertEqual(rows[0]["time_source"], "naver")
        self.assertEqual(rows[0]["naver_url"], N)
        self.assertFalse(pending)

    def test_wrong_day_or_conflicting_metadata(self):
        from naver_web.adapter import prepare
        older = "2026-12-25T23:59:59+09:00"
        for second, reason in (("", "outside_day"), ("2026-12-26 00:01", "date_conflict")):
            rows, pending = prepare(self.report, self.groups, DAY, lambda *_: (older, second))
            self.assertFalse(rows)
            self.assertEqual(pending, [(0, reason)])

    def test_incomplete_batch_cannot_even_start_lookup(self):
        from naver_web.adapter import prepare
        lookup = Mock()
        for report in (dict(self.report, state="incomplete"), dict(self.report, completed=19),
                       dict(self.report, unique=5), dict(self.report, day="2026-12-25")):
            with self.assertRaisesRegex(SearchError, "incomplete_batch"):
                prepare(report, self.groups, DAY, lookup)
        lookup.assert_not_called()


class PrivateComparisonTests(TestCase):
    def test_verified_coverage_preserves_approved_and_union_indices(self):
        from naver_web.compare import compare_verification
        approved = [fingerprints(U+str(i)) for i in range(3)]
        web = [approved[2], fingerprints(U+"6"), approved[1], approved[0]]
        result = dict(state="needs_review", processed=3, accepted=2, rejected=1,
                      rejected_indices=[3], pending={"unverified_time": 1}, pending_indices=[0])
        view = compare_verification(approved, web, result)
        self.assertEqual(view["common"], 1)
        self.assertEqual(view["recovery_pct"], 33.33)
        self.assertEqual(view["pending_approved_indices"], [2])
        self.assertEqual(view["rejected_approved_indices"], [0])
        self.assertEqual(view["extra_indices"], [1])
        self.assertIsNone(compare_verification([], web, result)["recovery_pct"])
        self.assertIsNone(compare_verification(approved, web, None))
        self.assertIsNone(compare_verification(approved, web, {"state": "incomplete"})["recovery_pct"])
        for invalid in (dict(pending_indices=[3]), dict(pending_indices=[4]), dict(accepted=4),
                        dict(rejected_indices=[]), dict(state="complete")):
            with self.assertRaises(ValueError):
                compare_verification(approved, web, dict(result, **invalid))

    def test_prefixed_log_read_and_sanity_checks(self):
        from naver_web.compare import audit
        from io import StringIO
        import json
        keys = json.dumps([fingerprints(U)])
        log = [f"2026-12-27T01:10:00Z KEYS latest {keys}", f"KEYS union {keys}",
               'SUMMARY {"state":"complete","completed":20,"failed":0,"skipped":0,'
               '"day":"2026-12-26","latest":1,"unique":1}']
        csv = ("날짜,기사 시각,기사 원문 링크,네이버 뉴스 링크\n"
               f"{DAY},{DAY}T07:20:00+09:00,{U},\n")
        self.assertEqual(audit(log, StringIO(csv), 1)["union"]["common"], 1)
        self.assertIsNone(audit(log, StringIO(csv), 1)["body"])
        verified = ['SHADOW {"state":"complete","pending":{},"processed":1,"accepted":1,"rejected":0}']
        self.assertEqual(audit(log + verified, StringIO(csv), 1)["body"]["common"], 1)
        with self.assertRaises(ValueError):
            audit(log + verified + verified, StringIO(csv), 1)
        with self.assertRaises(ValueError):
            audit(log[1:], StringIO(csv), 1)
        with self.assertRaises(ValueError):
            audit(log, StringIO(csv), 2)
        with self.assertRaises(ValueError):
            audit(log, StringIO(csv.replace("07:20:00+09:00", "23:20:00+00:00")), 1)
        with self.assertRaises(ValueError):
            audit(log[:-1], StringIO(csv), 1)


class RepeatRunTests(TestCase):
    def test_previously_approved_tracking_alias_is_not_reprocessed(self):
        from naver_web.adapter import prepare, reuse_approved
        report, groups = run_day(lambda q, *a: [CARD] if q == Q else [], DAY, QUERIES)
        old = dict(id="pre-migration", status="accepted", api_pubdate="2026-12-26T09:15:00+09:00",
                   original_url=U+"&mtm_campaign=naver", naver_url="")
        for row in (old, dict(old, original_url=U+"other", naver_url=N)):
            self.assertEqual(reuse_approved(report, DAY, [row]), {0: "pre-migration"})
            lookup = Mock()
            self.assertEqual(prepare(report, groups, DAY, lookup, approved=[row]), ([], []))
            lookup.assert_not_called()
        with self.assertRaises(ValueError):
            reuse_approved(report, DAY, [old, dict(old, id="duplicate")])
        with self.assertRaises(SearchError):
            reuse_approved(report, DAY, [dict(old, status="rejected")])
