import json
import contextlib
import io
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from daily_upload_ledger import DailyLedgerError, DailyUploadBlocked, DailyUploadLedger
from scripts import daily_youtube
from scripts.daily_youtube import _reconcile, _state_from_upload_history


class FakeVideos:
    def __init__(self, values):
        self.values = values
        self.requested_id = None

    def list(self, **kwargs):
        self.requested_id = kwargs.get("id")
        return self

    def execute(self):
        return {"items": [item for item in self.values if item.get("id") == self.requested_id]}


class FakeYouTube:
    def __init__(self, values):
        self.service = FakeVideos(values)

    def videos(self):
        return self.service


class DailyReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ledger = DailyUploadLedger(Path(self.temp.name))
        self.ledger.replace_from_recovery({
            "version": 1, "timezone": "Europe/London", "generation": 0, "days": {},
        })

    def tearDown(self):
        self.temp.cleanup()

    def test_uncertain_upload_reconciles_video_id_from_youtube(self):
        day, run = "2026-11-29", "run-a"
        self.ledger.reserve_run(day, run, ["old-id"])
        self.ledger.begin_upload(day, run, ["old-id"], {
            "title": "Known title", "description": "Known description",
            "publish_at": "2026-11-29T12:15:00Z", "artifact_sha256": "c" * 64,
        })
        video = {"id": "abcdefghijk",
                 "snippet": {"title": "Known title", "description": "Known description"},
                 "status": {"privacyStatus": "private", "publishAt": "2026-11-29T12:15:00Z"}}
        _reconcile(self.ledger, FakeYouTube([video]), [video])
        entry = self.ledger.entry(day)
        self.assertEqual(entry["status"], "succeeded")
        self.assertEqual(entry["video_id"], "abcdefghijk")

    def test_unknown_upload_without_remote_match_remains_blocked(self):
        day, run = "2026-11-29", "run-a"
        self.ledger.reserve_run(day, run, ["old-id"])
        self.ledger.begin_upload(day, run, ["old-id"], {
            "title": "Known title", "description": "Known description",
            "publish_at": "2026-11-29T12:15:00Z", "artifact_sha256": "d" * 64,
        })
        youtube = FakeYouTube([])
        _reconcile(self.ledger, youtube, [])
        self.assertEqual(self.ledger.entry(day)["status"], "uncertain")
        with self.assertRaises(DailyUploadBlocked):
            self.ledger.begin_upload(day, "run-b", ["old-id"], {"title": "retry"})

    def test_interruption_before_upload_with_unchanged_remote_state_is_retryable(self):
        day, run = "2026-11-29", "run-a"
        self.ledger.reserve_run(day, run, ["old-id"])
        _reconcile(self.ledger, FakeYouTube([]), [])
        self.assertEqual(self.ledger.entry(day)["status"], "failed")
        self.assertEqual(self.ledger.reserve_run(day, "run-b", ["old-id"])["run_id"], "run-b")

    def test_malformed_attempt_record_is_not_treated_as_no_attempt(self):
        day, run = "2026-11-29", "run-a"
        self.ledger.reserve_run(day, run, ["old-id"])
        self.ledger.begin_upload(day, run, ["old-id"], {
            "title": "Known title", "description": "Known description",
            "publish_at": "2026-11-29T12:15:00Z", "artifact_sha256": "e" * 64,
        })
        self.ledger.mark_uncertain(day, run, "upload result unknown")
        _reconcile(self.ledger, FakeYouTube([]), [])
        self.assertEqual(self.ledger.entry(day)["status"], "uncertain")


class DailyLedgerRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ledger = DailyUploadLedger(Path(self.temp.name))
        self.day = DailyUploadLedger.day_key()

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def _video(video_id, title, description, publish_at, published_at):
        return {"id": video_id,
                "snippet": {"title": title, "description": description,
                            "publishedAt": published_at},
                "status": {"privacyStatus": "private", "publishAt": publish_at}}

    def _run_mocked(self, remote, subprocess_result=None, ledger=None, history_error=None,
                    slot="morning"):
        fake_youtube = FakeYouTube(remote)
        module = SimpleNamespace(
            get_youtube=lambda: fake_youtube,
            recent_channel_videos=(lambda _youtube: (_ for _ in ()).throw(history_error))
            if history_error else (lambda _youtube: remote),
        )
        fake_process = subprocess_result or SimpleNamespace(returncode=1, stdout="")
        output = io.StringIO()
        with patch.object(daily_youtube, "LEDGER", ledger or self.ledger), \
             patch.object(daily_youtube, "_ready", return_value=[]), \
             patch.dict("sys.modules", {"youtube_scheduler": module}), \
             patch.dict("os.environ", {"HERMES_DAILY_UPLOAD_SLOT": slot}), \
             patch.object(daily_youtube.subprocess, "run", return_value=fake_process) as run_process, \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = daily_youtube.run_daily()
        return code, run_process, output.getvalue()

    def test_deleted_primary_is_restored_from_backup_and_reconciled(self):
        run_id = "interrupted-run"
        video = self._video("abcdefghijk", "Known title", "Known description",
                            "2026-11-29T12:15:00Z", "2026-11-29T00:30:00Z")
        self.ledger.replace_from_recovery({
            "version": 1, "timezone": "Europe/London", "generation": 0, "days": {},
        })
        self.ledger.reserve_run(self.day, run_id, ["old-video"])
        self.ledger.begin_upload(self.day, run_id, ["old-video"], {
            "title": "Known title", "description": "Known description",
            "publish_at": "2026-11-29T12:15:00Z", "artifact_sha256": "f" * 64,
        })
        self.ledger.path.unlink()
        code, production, output = self._run_mocked([video])
        self.assertEqual(code, 0)
        self.assertIn("DAILY_LEDGER_RECOVERY=COMPLETED", output)
        self.assertEqual(self.ledger.entry(self.day)["video_id"], "abcdefghijk")
        production.assert_not_called()

    def test_corrupt_primary_uses_valid_backup_after_remote_reconciliation(self):
        self.ledger.replace_from_recovery({
            "version": 1, "timezone": "Europe/London", "generation": 0, "days": {},
        })
        self.ledger.reserve_run(self.day, "reserved", ["old-video"])
        self.ledger.path.write_text("{corrupt", encoding="utf-8")
        code, production, output = self._run_mocked([])
        self.assertEqual(code, 1)  # mocked production stops before upload
        self.assertIn("DAILY_LEDGER_RECOVERY=COMPLETED", output)
        self.assertEqual(self.ledger.entry(self.day)["status"], "failed")
        production.assert_called_once()

    def test_both_copies_lost_with_marker_blocks_after_history_query(self):
        self.ledger.replace_from_recovery({
            "version": 1, "timezone": "Europe/London", "generation": 0,
            "days": {self.day: {"status": "succeeded", "run_id": "prior",
                                "video_id": "abcdefghijk"}},
        })
        self.ledger.path.unlink()
        self.ledger.backup_path.unlink()
        code, production, output = self._run_mocked([])
        self.assertEqual(code, 3)
        self.assertIn("BLOCKED_LEDGER_RESET", output)
        production.assert_not_called()

    def test_first_bootstrap_uses_uk_morning_slot_to_block_today(self):
        uploaded_now = datetime.now(ZoneInfo("Europe/London")).replace(
            hour=9, minute=0, second=0, microsecond=0
        ).isoformat()
        video = self._video("abcdefghijk", "Existing upload", "Description", None,
                            uploaded_now)
        code, production, output = self._run_mocked([video])
        self.assertEqual(code, 0)
        self.assertIn("RECONCILED_SUCCESS", output)
        self.assertEqual(self.ledger.entry(self.day)["video_id"], "abcdefghijk")
        production.assert_not_called()

    def test_first_bootstrap_with_no_today_upload_runs_pipeline_only_after_history_check(self):
        uploaded_yesterday = (datetime.now(ZoneInfo("Europe/London"))
                              - timedelta(days=1)).replace(
                                  hour=9, minute=0, second=0, microsecond=0
                              ).isoformat()
        yesterday = self._video("oldvideo1234", "Old", "Description", None,
                                uploaded_yesterday)
        code, production, output = self._run_mocked([yesterday])
        self.assertEqual(code, 1, output)
        self.assertIn("DAILY_UPLOAD=PRODUCTION_STARTED", output)
        production.assert_called_once()
        self.assertEqual(self.ledger.entry(self.day)["status"], "failed")

    def test_unavailable_history_leaves_ledger_unrepaired_and_never_starts_production(self):
        code, production, output = self._run_mocked([], history_error=RuntimeError("offline"))
        self.assertEqual(code, 2)
        self.assertIn("RECONCILIATION_ERROR", output)
        self.assertFalse(self.ledger.path.exists())
        production.assert_not_called()

    def test_malformed_history_timestamp_blocks_bootstrap(self):
        video = self._video("abcdefghijk", "Old", "Description", None, "not-a-date")
        code, production, output = self._run_mocked([video])
        self.assertEqual(code, 3)
        self.assertIn("HISTORY_INCOMPLETE", output)
        self.assertFalse(self.ledger.path.exists())
        production.assert_not_called()

    def test_history_recovery_uses_uk_date_boundary_and_two_slots(self):
        video = self._video("abcdefghijk", "Existing upload", "Description", None,
                            "2026-11-28T08:30:00Z")
        next_day = self._video("lmnopqrstuv", "Next day", "Description", None,
                               "2026-11-28T18:00:00Z")
        state = _state_from_upload_history([video, next_day], "2026-11-28")
        self.assertIn("2026-11-28", state["days"])
        self.assertIn("2026-11-28#evening", state["days"])

    def test_multiple_same_day_uploads_during_bootstrap_block_another_attempt(self):
        now = datetime.now(ZoneInfo("Europe/London")).replace(
            hour=9, minute=0, second=0, microsecond=0
        ).isoformat()
        videos = [
            self._video("abcdefghijk", "Existing one", "Description", None, now),
            self._video("lmnopqrstuv", "Existing two", "Description", None, now),
        ]
        code, production, output = self._run_mocked(videos)
        self.assertEqual(code, 3)
        self.assertIn("BLOCKED_UNCERTAIN", output)
        self.assertEqual(self.ledger.entry(self.day)["status"], "uncertain")
        production.assert_not_called()

    def test_unresolved_upload_does_not_become_retryable_when_history_has_no_match(self):
        self.ledger.replace_from_recovery({
            "version": 1, "timezone": "Europe/London", "generation": 0, "days": {},
        })
        self.ledger.reserve_run(self.day, "uncertain-run", ["old-video"])
        self.ledger.begin_upload(self.day, "uncertain-run", ["old-video"], {
            "title": "Attempt", "description": "Description",
            "publish_at": "2026-11-29T12:15:00Z", "artifact_sha256": "a" * 64,
        })
        self.ledger.mark_uncertain(self.day, "uncertain-run", "lost response")
        code, production, output = self._run_mocked([])
        self.assertEqual(code, 3)
        self.assertIn("BLOCKED_UNCERTAIN", output)
        self.assertEqual(self.ledger.entry(self.day)["status"], "uncertain")
        production.assert_not_called()

    def test_healthy_ledger_still_reconciles_same_day_remote_upload_before_running(self):
        self.ledger.replace_from_recovery({
            "version": 1, "timezone": "Europe/London", "generation": 0, "days": {},
        })
        video = self._video("abcdefghijk", "Manual upload", "Description", None,
                            datetime.now(ZoneInfo("Europe/London")).replace(
                                hour=9, minute=0, second=0, microsecond=0
                            ).isoformat())
        code, production, output = self._run_mocked([video])
        self.assertEqual(code, 0)
        self.assertIn("RECONCILED_SUCCESS", output)
        self.assertEqual(self.ledger.entry(self.day)["video_id"], "abcdefghijk")
        production.assert_not_called()

    def test_evening_run_can_follow_a_successful_morning_upload(self):
        self.ledger.replace_from_recovery({
            "version": 1, "timezone": "Europe/London", "generation": 0, "days": {},
        })
        uploaded_morning = self._video(
            "abcdefghijk", "Morning upload", "Description", None,
            datetime.now(ZoneInfo("Europe/London")).replace(
                hour=9, minute=0, second=0, microsecond=0
            ).isoformat(),
        )
        self.ledger.reserve_run(self.day, "morning-run", ["old-video"], slot="morning")
        self.ledger.begin_upload(self.day, "morning-run", ["old-video"], {
            "title": "Morning upload", "description": "Description",
            "publish_at": "2026-11-29T09:00:00Z",
        }, slot="morning")
        self.ledger.mark_succeeded(self.day, "morning-run", "abcdefghijk",
                                   {"source": "test"}, slot="morning")

        code, production, output = self._run_mocked(
            [uploaded_morning], slot="evening"
        )

        self.assertEqual(code, 1)
        self.assertIn("DAILY_UPLOAD=PRODUCTION_STARTED", output)
        self.assertEqual(self.ledger.entry(self.day, "morning")["status"], "succeeded")
        self.assertEqual(self.ledger.entry(self.day, "evening")["status"], "failed")
        production.assert_called_once()


class CodespaceWorkflowTests(unittest.TestCase):
    def test_workflow_schedule_dispatch_and_lifecycle_guards(self):
        workflow = (Path(__file__).resolve().parents[1]
                    / ".github" / "workflows" / "daily-youtube.yml").read_text()
        self.assertIn('cron: "0 3 * * *"', workflow)
        self.assertIn('cron: "0 4 * * *"', workflow)
        self.assertIn('cron: "0 13 * * *"', workflow)
        self.assertIn('cron: "0 14 * * *"', workflow)
        self.assertIn("HERMES_DAILY_UPLOAD_SLOT", workflow)
        self.assertIn("Europe/London", workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("/start", workflow)
        self.assertIn("/stop", workflow)
        self.assertIn('if [[ "$started_by_workflow" == "true" ]]', workflow)
        self.assertNotIn("gh codespace create", workflow)
        self.assertIn("/workspace", workflow)
        self.assertIn("RUN_MODE", workflow)
        self.assertIn("start_status", workflow)
        self.assertIn("200|202) started_by_workflow=true", workflow)
        self.assertIn("304) started_by_workflow=false", workflow)
        self.assertIn("git status --porcelain -- ${files[*]}", workflow)
        self.assertIn("Refusing to overwrite locally changed daily uploader files", workflow)

    def test_safe_check_does_not_start_production(self):
        with patch.object(daily_youtube, "_ready", return_value=[]), \
             patch.object(daily_youtube.LEDGER, "validate_read_only", return_value={}), \
             patch.object(daily_youtube, "run_daily") as production:
            self.assertEqual(daily_youtube.main(["--check"]), 0)
            production.assert_not_called()


if __name__ == "__main__":
    unittest.main()
