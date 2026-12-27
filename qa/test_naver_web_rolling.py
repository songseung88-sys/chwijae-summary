"""Synthetic KST ticks. No browser, publisher, model or production data."""
from contextlib import redirect_stdout
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from naver_web.compare import audit
from naver_web.core import KST, SearchError, run_day
from naver_web.rolling import run, read_state, target_days, blank
from qa.test_naver_web import Q, QUERIES, CARD, U, N

NOW = datetime(2026, 12, 26, 21, 53, tzinfo=KST)


def discovery(day, *ids, order=None):
    def collect(q, direction, _):
        if q != Q:
            return []
        return [dict(CARD, original_url=U+str(n), naver_url=N.replace("000001", str(n)))
                for n in ids if order is None or order[n] == direction]
    r, g = run_day(collect, day, QUERIES)
    return dict(r, wall_seconds=1), g


def accepted(report, groups, day, *, selected, restricted, deadline):
    return dict(processed=len(selected), accepted=len(selected), pending_reasons={},
                rejected_indices=[], missing_reporter_indices=[])


class RollingTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "pilot.json"

    def tick(self, now, fetch, verify=accepted, code=0):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(run(now, fetch, verify, self.path), code)
        return stdout.getvalue()

    def test_rescan_with_disappearing_rows_and_separate_midnight_closure(self):
        check = Mock(side_effect=accepted)
        self.tick(NOW - timedelta(hours=3), lambda day: discovery(day, 1, 2), check)
        self.tick(NOW, lambda day: discovery(day, 2, 3), check)
        self.assertEqual([c.kwargs["selected"] for c in check.call_args_list], [[0, 1], [1]])
        self.tick(NOW, lambda day: discovery(day, 2, 3), check)
        self.assertEqual(check.call_count, 2)
        log = self.tick(NOW + timedelta(hours=3),
                        lambda day: discovery(day, 2, 3, 4) if day == NOW.date() else discovery(day, 5), check)
        self.assertEqual(check.call_args_list[-2].kwargs["selected"], [2])
        self.assertEqual(check.call_args_list[-1].kwargs["selected"], [0])
        self.assertNotIn("example.org", self.path.read_text() + log)
        self.assertNotIn(CARD["title"], self.path.read_text() + log)
        state = read_state(self.path)
        self.assertEqual(target_days(NOW+timedelta(hours=6), state), [NOW.date()+timedelta(days=1)])
        refs = "날짜,기사 시각,기사 원문 링크,네이버 뉴스 링크\n" + "".join(
            f"2026-12-26,2026-12-26T21:00:00+09:00,{U}{i},\n" for i in range(1, 5))
        result = audit(io.StringIO(log), io.StringIO(refs), 4, NOW.date())
        self.assertEqual(result["intraday"]["common"], 3)
        self.assertEqual(result["union"]["common"], 4)
        self.assertEqual(result["body"]["common"], 4)
        self.assertEqual(len(result["slots"]), 2)
        self.assertTrue(result["closed"])
        with self.assertRaises(ValueError):
            audit(io.StringIO(log), io.StringIO(refs), 4)
        with self.assertRaises(ValueError):
            audit(io.StringIO(log.split("END_TICK")[0]), io.StringIO(refs), 4, NOW.date())

    def test_incomplete_or_access_restricted_does_not_empty_prior_day(self):
        self.tick(NOW, lambda day: discovery(day, 1))
        prior = read_state(self.path)["days"]
        for failure in ("load_failure", "access_restricted"):
            check = Mock()
            partial = self.tick(NOW, lambda _: (dict(state="incomplete", runs=[dict(error=failure)]), []),
                                check, code=1)
            self.assertNotIn("SUMMARY", partial)
            self.assertIn(failure, partial)
            check.assert_not_called()
            self.assertEqual(read_state(self.path)["days"], prior)
        blocked = Mock()
        self.tick(NOW, blocked, code=1)
        blocked.assert_not_called()

    def test_only_recheck_unresolved_once_and_never_retry_denied_publisher(self):
        def first(*args, **kwargs):
            kwargs["restricted"].add("b"*32)
            return dict(processed=2, accepted=1,
                        pending_reasons={0: "publisher_restricted", 2: "unverified_time"},
                        rejected_indices=[3], missing_reporter_indices=[1])
        self.tick(NOW, lambda d: discovery(d, 1, 2, 3, 4), first)
        next_check = Mock(side_effect=accepted)
        self.tick(NOW + timedelta(minutes=7), lambda d: discovery(d, 1, 2, 3, 4), next_check)
        next_check.assert_not_called()
        self.tick(NOW + timedelta(hours=3),
                  lambda d: discovery(d, 1, 2, 3, 4) if d == NOW.date() else discovery(d), next_check)
        self.assertEqual(next_check.call_count, 1)
        self.assertEqual(next_check.call_args.kwargs["restricted"], {"b"*32})
        self.assertEqual(next_check.call_args.kwargs["selected"], [1, 2, 3])
        rows = read_state(self.path)["days"][str(NOW.date())]["rows"]
        self.assertEqual([r["attempts"] for r in rows], [1, 2, 2, 2])
        self.assertTrue(rows[1]["byline"])
        self.assertEqual(rows[0]["status"], "publisher_restricted")

    def test_failed_byline_enrichment_cannot_erase_prior_approval(self):
        def source(*args, **kwargs):
            return dict(processed=1, accepted=1, pending_reasons={}, rejected_indices=[],
                        body_paths={0: "publisher_fallback"}, missing_reporter_indices=[0])
        def transient(*args, **kwargs):
            return dict(processed=0, accepted=0, pending_reasons={0: "body_unavailable"},
                        body_paths={}, rejected_indices=[], missing_reporter_indices=[])
        self.tick(NOW, lambda d: discovery(d, 1), source)
        log = self.tick(NOW + timedelta(hours=3),
                        lambda d: discovery(d, 1) if d == NOW.date() else discovery(d), transient)
        old = read_state(self.path)["days"][str(NOW.date())]["rows"][0]
        self.assertEqual(old["status"], "verified")
        self.assertEqual(old["body_path"], "publisher_fallback")
        self.assertFalse(old["byline"])
        self.assertIn('"publisher_fallback":1', log)

    def test_old_clock_and_reporter_cache_get_one_retry_without_deleting_a_good_body(self):
        def previous(*args, **kw):
            return dict(processed=2, accepted=2, pending_reasons={0: "outside_day"},
                        rejected_indices=[], missing_reporter_indices=[1])
        discover = lambda d: discovery(d, 1, 2, 3)
        self.tick(NOW, discover, previous)
        data = read_state(self.path)
        entry = data["days"][str(NOW.date())]
        del entry["last"]["checks"]
        for row in entry["rows"]:
            row.pop("body_path", None)
        self.path.write_text(json.dumps(data))
        check = Mock(side_effect=accepted)
        self.tick(NOW, discover, check)
        self.tick(NOW, discover, check)
        self.assertEqual(check.call_count, 1)
        self.assertEqual(check.call_args.kwargs["selected"], [0, 1])
        self.assertTrue(all(r["byline"] for r in read_state(self.path)["days"][str(NOW.date())]["rows"]))

    def test_midnight_rollover_empty_prior_and_cache_validation(self):
        now = datetime(2027, 1, 1, 0, 53, tzinfo=KST)
        self.assertEqual(list(map(str, target_days(now, blank()))), ["2026-12-31", "2027-01-01"])
        log = self.tick(now, lambda d: discovery(d))
        self.assertEqual(log.count("END_TICK"), 2)
        state = read_state(self.path)
        state["version"] += 1
        self.path.write_text(json.dumps(state))
        with self.assertRaises(SearchError):
            read_state(self.path)

    def test_deferred_batch_is_not_counted_as_verified(self):
        def defer(*args, **kwargs):
            return dict(processed=0, accepted=0, rejected_indices=[], pending_reasons={0: "deferred"},
                        missing_reporter_indices=[])
        self.tick(NOW, lambda d: discovery(d, 7), defer)
        row = read_state(self.path)["days"][str(NOW.date())]["rows"][0]
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(row["status"], "deferred")
        check = Mock(side_effect=accepted)
        self.tick(NOW + timedelta(minutes=15), lambda d: discovery(d, 7), check)
        check.assert_called_once()
