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

    def initialize(self):
        self.ledger.replace_from_recovery({
            "version": 1, "timezone": "Europe/London", "generation": 0, "days": {},
        })

    def test_uk_date_changes_at_local_midnight(self):
        before = datetime(2026, 11, 28, 23, 59, 59, tzinfo=timezone.utc)
        after = datetime(2026, 11, 29, 0, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(self.ledger.day_key(before), "2026-11-28")
        self.assertEqual(self.ledger.day_key(after), "2026-11-29")

    def test_success_records_confirmed_id_and_blocks_second_upload(self):
        self.initialize()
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

    def test_morning_and_evening_are_independent_but_each_slot_is_once_only(self):
        self.initialize()
        day = "2026-11-29"
        for slot, run, video_id in (
            ("morning", "morning-run", "abcdefghijk"),
            ("evening", "evening-run", "lmnopqrstuv"),
        ):
            self.ledger.reserve_run(day, run, [], slot=slot)
            self.ledger.begin_upload(day, run, [], {"title": slot}, slot=slot)
            self.ledger.mark_succeeded(day, run, video_id, {"source": "test"}, slot=slot)

        self.assertEqual(self.ledger.entry(day, "morning")["video_id"], "abcdefghijk")
        self.assertEqual(self.ledger.entry(day, "evening")["video_id"], "lmnopqrstuv")
        with self.assertRaises(DailyUploadBlocked):
            self.ledger.begin_upload(day, "morning-retry", [], {"title": "again"}, slot="morning")

    def test_interrupted_before_upload_can_be_re_reserved_after_reconciliation(self):
        self.initialize()
        day = "2026-11-29"
        self.ledger.reserve_run(day, "first", ["video-1"])
        self.ledger.mark_failed_before_upload(day, "first", "interrupted before uploader")
        entry = self.ledger.reserve_run(day, "second", ["video-1"])
        self.assertEqual(entry["run_id"], "second")
        self.assertIsNone(entry["upload_attempt"])

    def test_unknown_upload_outcome_cannot_be_retried(self):
        self.initialize()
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

    def test_missing_primary_recovers_from_checksummed_backup(self):
        self.initialize()
        self.ledger.reserve_run("2026-11-29", "run-a", ["old-video"])
        self.ledger.path.unlink()
        health = self.ledger.recovery_status()
        self.assertTrue(health["recovery_required"])
        self.assertFalse(health["fatal"])
        self.assertEqual(health["state"]["days"]["2026-11-29"]["run_id"], "run-a")

    def test_equal_generation_state_reset_is_detected_by_marker_hash(self):
        self.initialize()
        self.ledger.reserve_run("2026-11-29", "run-a", ["old-video"])
        reset = {"version": 1, "timezone": "Asia/Kathmandu", "generation": 2, "days": {}}
        self.ledger.path.write_text(json.dumps(reset), encoding="utf-8")
        self.ledger.backup_path.write_text(json.dumps({
            "version": 1, "generation": 2, "sha256": self.ledger._digest(reset),
            "state": reset,
        }), encoding="utf-8")
        health = self.ledger.recovery_status()
        self.assertTrue(health["recovery_required"])
        self.assertTrue(health["fatal"])

    def test_both_copies_missing_with_marker_is_unrecoverable_locally(self):
        self.initialize()
        self.ledger.path.unlink()
        self.ledger.backup_path.unlink()
        health = self.ledger.recovery_status()
        self.assertTrue(health["recovery_required"])
        self.assertTrue(health["fatal"])

    def test_remote_history_consumes_day_when_local_entry_is_missing(self):
        self.initialize()
        entry = self.ledger.record_history_observation("2026-11-29", ["abcdefghijk"])
        self.assertEqual(entry["status"], "succeeded")
        self.assertEqual(entry["video_id"], "abcdefghijk")
        with self.assertRaises(DailyUploadBlocked):
            self.ledger.begin_upload("2026-11-29", "another-run", [], {"title": "retry"})

    def test_legacy_nepal_ledger_is_migrated_to_uk_slots_before_writes(self):
        self.ledger.replace_from_recovery({
            "version": 1, "timezone": "Asia/Kathmandu", "generation": 0,
            "days": {
                "2026-11-29": {
                    "status": "succeeded", "run_id": "old-run", "video_id": "abcdefghijk",
                    "confirmed_at": "2026-11-29T04:30:00+05:45",
                    "baseline_video_ids": [], "upload_attempt": None,
                },
            },
        })

        health = self.ledger.recovery_status()
        self.assertTrue(health["recovery_required"])
        self.assertFalse(health["fatal"])
        self.assertEqual(health["state"]["timezone"], "Europe/London")
        self.assertEqual(health["state"]["days"]["2026-11-28#evening"]["video_id"], "abcdefghijk")


if __name__ == "__main__":
    unittest.main()
