import unittest
from datetime import datetime, timedelta, timezone
from archive.bootstrap import can_acquire, needs_full_sync

class ArchiveScheduler(unittest.TestCase):
    def test_lease_expiry(self):
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        self.assertTrue(can_acquire({}, now))
        self.assertFalse(can_acquire({"owner":"a","expires_at":now+timedelta(seconds=1)}, now))
        self.assertTrue(can_acquire({"owner":"a","expires_at":now}, now))
        self.assertFalse(can_acquire({"owner":"a","expires_at":"bad"}, now))

    def test_catch_up_after_cutoff(self):
        before = datetime.fromisoformat("2026-12-10T02:15:59+09:00")
        after = datetime.fromisoformat("2026-12-10T02:16:00+09:00")
        self.assertFalse(needs_full_sync({}, before))
        self.assertTrue(needs_full_sync({}, after))
        self.assertTrue(needs_full_sync({"status":"started"}, after))
        self.assertTrue(needs_full_sync({"status":"failure"}, after))
        self.assertTrue(needs_full_sync({"status":"success","updated_at":"2026-12-09T23:00:00+09:00"}, after))
        self.assertFalse(needs_full_sync({"status":"success","updated_at":"2026-12-10T02:16:00+09:00"}, after))

        self.assertTrue(needs_full_sync({"status":"success","updated_at":"2026-12-10T00:01:00+09:00"}, after))
        self.assertFalse(needs_full_sync({"status":"success","updated_at":"2026-12-10T02:16:00+09:00"}, datetime.fromisoformat("2026-12-10T02:46:00+09:00")))
        self.assertTrue(needs_full_sync({"status":"success","updated_at":"2026-12-10T02:16:00+09:00"}, datetime.fromisoformat("2026-12-11T02:16:00+09:00")))

    def test_scheduler_budget_and_payload(self):
        from pathlib import Path
        script = Path("infra/setup_archive_scheduler.sh").read_text()
        self.assertIn('NAME="chwijae-archive-half-hourly"', script)
        self.assertEqual(script.count("gcloud scheduler jobs create http"), 1)
        self.assertIn('--schedule="16,46 * * * *"', script)
        self.assertIn('"--mode","logs","--days","2","--scheduled"', script)
        self.assertIn("--billing-account-has-free-slot", script)
        self.assertNotIn("gcloud scheduler jobs resume", script)
