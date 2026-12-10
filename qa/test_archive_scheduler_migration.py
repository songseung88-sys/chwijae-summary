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
        before = datetime.fromisoformat("2026-12-10T02:12:00+09:00")
        after = datetime.fromisoformat("2026-12-10T02:16:00+09:00")
        self.assertFalse(needs_full_sync({}, before))
        self.assertTrue(needs_full_sync({}, after))
        self.assertTrue(needs_full_sync({"status":"started"}, after))
        self.assertTrue(needs_full_sync({"status":"failure"}, after))
        self.assertTrue(needs_full_sync({"status":"success","updated_at":"2026-12-09T23:00:00+09:00"}, after))
        self.assertFalse(needs_full_sync({"status":"success","updated_at":"2026-12-10T02:15:00+09:00"}, after))
