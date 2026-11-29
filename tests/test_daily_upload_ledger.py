import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from daily_upload_ledger import (
    DailyLedgerError,
    DailyUploadBlocked,
    DailyUploadLedger,
)


class DailyUploadLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.ledger = DailyUploadLedger(self.base)

    def tearDown(self):
        self.temp.cleanup()

    def test_nepal_date_changes_at_utc_1815(self):
        before = datetime(2026, 11, 28, 18, 14, 59, tzinfo=timezone.utc)
        after = datetime(2026, 11, 28, 18, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(self.ledger.day_key(before), "2026-11-28")
        self.assertEqual(self.ledger.day_key(after), "2026-11-29")

    def test_success_records_confirmed_id_and_blocks_second_upload(self):
        day, run = "2026-11-29", "run-a"
        self.ledger.reserve_run(day, run, ["old-video"])
        self.ledger.begin_upload(day, run, ["old-video"], {
            "artifact_sha256": "a" * 64, "title": "Topic", "description": "Desc",
            "publish_at": "2026-11-29T12:15:00Z",
        })
        self.ledger.mark_succeeded(day, run, "abcdefghijk", {"source": "YouTube videos.list"})
        saved = json.loads((self.base / "daily_uploads.json").read_text())
        self.assertEqual(saved["days"][day]["status"], "succeeded")
        self.assertEqual(saved["days"][day]["video_id"], "abcdefghijk")
        self.assertEqual((self.base / "daily_uploads.json").stat().st_mode & 0o777, 0o600)
        with self.assertRaises(DailyUploadBlocked):
            self.ledger.begin_upload(day, "run-b", [], {"title": "second"})

    def test_interrupted_before_upload_can_be_re_reserved_after_reconciliation(self):
        day = "2026-11-29"
        self.ledger.reserve_run(day, "first", ["video-1"])
        self.ledger.mark_failed_before_upload(day, "first", "interrupted before uploader")
        entry = self.ledger.reserve_run(day, "second", ["video-1"])
        self.assertEqual(entry["run_id"], "second")
        self.assertIsNone(entry["upload_attempt"])

    def test_unknown_upload_outcome_cannot_be_retried(self):
        day, run = "2026-11-29", "run-a"
        self.ledger.reserve_run(day, run, ["baseline"])
        self.ledger.begin_upload(day, run, ["baseline"], {
            "artifact_sha256": "b" * 64, "title": "Topic", "description": "Desc",
            "publish_at": "2026-11-29T12:15:00Z",
        })
        self.ledger.mark_uncertain(day, run, "timeout during resumable upload")
        with self.assertRaises(DailyUploadBlocked):
            self.ledger.begin_upload(day, run, ["baseline"], {"title": "Topic"})

    def test_concurrent_run_lock_allows_only_one_owner(self):
        entered = threading.Event()
        release = threading.Event()
        result = []

        def holder():
            with self.ledger.run_lock():
                entered.set()
                release.wait(timeout=2)

        thread = threading.Thread(target=holder)
        thread.start()
        self.assertTrue(entered.wait(timeout=2))
        try:
            with self.assertRaises(DailyUploadBlocked):
                with self.ledger.run_lock():
                    pass
        finally:
            release.set()
            thread.join(timeout=2)
        self.assertFalse(thread.is_alive())

    def test_malformed_ledger_fails_closed_without_replacing_file(self):
        path = self.base / "daily_uploads.json"
        path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(DailyLedgerError):
            self.ledger.snapshot()
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")

    def test_malformed_success_entry_fails_closed(self):
        path = self.base / "daily_uploads.json"
        path.write_text(json.dumps({"version": 1, "timezone": "Asia/Kathmandu", "days": {
            "2026-11-29": {"status": "succeeded"}
        }}))
        with self.assertRaises(DailyLedgerError):
            self.ledger.snapshot()


if __name__ == "__main__":
    unittest.main()
