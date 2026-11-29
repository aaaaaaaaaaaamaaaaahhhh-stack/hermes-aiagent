import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from daily_upload_ledger import DailyUploadBlocked, DailyUploadLedger
from scripts import daily_youtube
from scripts.daily_youtube import _reconcile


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


class CodespaceWorkflowTests(unittest.TestCase):
    def test_workflow_schedule_dispatch_and_lifecycle_guards(self):
        workflow = (Path(__file__).resolve().parents[1]
                    / ".github" / "workflows" / "daily-youtube.yml").read_text()
        self.assertIn('cron: "15 0 * * *"', workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("/start", workflow)
        self.assertIn("/stop", workflow)
        self.assertIn('if [[ "$started_by_workflow" == "true" ]]', workflow)
        self.assertNotIn("gh codespace create", workflow)
        self.assertIn("/workspace", workflow)
        self.assertIn("RUN_MODE", workflow)
        self.assertIn("start_status", workflow)
        self.assertIn("200) started_by_workflow=true", workflow)
        self.assertIn("304) started_by_workflow=false", workflow)

    def test_safe_check_does_not_start_production(self):
        with patch.object(daily_youtube, "_ready", return_value=[]), \
             patch.object(daily_youtube, "run_daily") as production:
            self.assertEqual(daily_youtube.main(["--check"]), 0)
            production.assert_not_called()


if __name__ == "__main__":
    unittest.main()
