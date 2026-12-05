import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import orchestrator
from production.storage_cleanup import cleanup_old_storage


class StorageCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cycles = self.root / "growth_workspace" / "cycles"
        self.footage = self.root / "growth_workspace" / "footage"
        self.downloaded = self.root / "growth_workspace" / "downloaded_clips"
        self.logs = self.root / "logs" / "cycles"
        self.catalog = self.root / "growth_workspace" / "footage_catalog.json"
        for directory in (self.cycles, self.footage, self.downloaded, self.logs):
            directory.mkdir(parents=True)
        self.now = datetime(2026, 12, 5, tzinfo=timezone.utc)

    def tearDown(self):
        self.temp.cleanup()

    def make_cycle(
        self, cycle_id, *, finished_at=None, status="SUCCESS", clips=(),
        pending=False, schedule_failed=False,
    ):
        cycle_dir = self.cycles / cycle_id
        cycle_dir.mkdir()
        (cycle_dir / "project.json").write_text(json.dumps({
            "cycle_id": cycle_id,
            "clips": [{"path": str(path)} for path in clips],
        }))
        (cycle_dir / "final_video.mp4").write_bytes(b"finished video")

        events = []
        if pending:
            events.append({
                "stage": "publishing", "action": "schedule_attempt",
                "status": "STARTED", "timestamp": (self.now - timedelta(days=10)).isoformat(),
                "cycle_id": cycle_id,
            })
            if schedule_failed:
                events.append({
                    "stage": "publishing", "action": "schedule_attempt",
                    "status": "FAILED", "timestamp": (self.now - timedelta(days=10)).isoformat(),
                    "cycle_id": cycle_id,
                })
        if finished_at is not None:
            events.append({
                "stage": "cycle", "action": "finished", "status": status,
                "timestamp": finished_at.isoformat(),
                "cycle_id": cycle_id,
            })
        (self.logs / f"cycle_{cycle_id}.jsonl").write_text(
            "".join(json.dumps(event) + "\n" for event in events)
        )
        return cycle_dir

    def make_old_clip(self, name="pexels_12345.mp4", *, used=None):
        path = self.footage / name
        path.write_bytes(b"old stock footage")
        old_epoch = (self.now - timedelta(days=10)).timestamp()
        os.utime(path, (old_epoch, old_epoch))
        if used is not None:
            self.catalog.write_text(json.dumps({
                str(path.resolve()): {"use_count": 1, "last_used": used.timestamp()},
            }))
        return path

    def cleanup(self, *, dry_run=False):
        return cleanup_old_storage(
            cycles_dir=self.cycles,
            logs_dir=self.logs,
            footage_dir=self.footage,
            downloaded_dir=self.downloaded,
            catalog_path=self.catalog,
            now=self.now,
            dry_run=dry_run,
        )

    def test_prunes_expired_cycle_media_and_unreferenced_footage_but_keeps_manifest(self):
        old_time = self.now - timedelta(days=8)
        clip = self.make_old_clip()
        cycle = self.make_cycle("old-success", finished_at=old_time, clips=[clip])

        result = self.cleanup()

        self.assertTrue((cycle / "project.json").is_file())
        self.assertFalse((cycle / "final_video.mp4").exists())
        self.assertFalse(clip.exists())
        self.assertEqual(result["cycles_pruned"], 1)
        self.assertEqual(result["footage_files_pruned"], 1)
        self.assertFalse(result["errors"])

    def test_recent_cycle_reference_and_unresolved_upload_protect_old_footage(self):
        clip = self.make_old_clip()
        recent = self.make_cycle(
            "recent-cycle",
            finished_at=self.now - timedelta(days=1),
            clips=[clip],
        )
        unresolved = self.make_cycle(
            "uncertain-cycle",
            finished_at=self.now - timedelta(days=10),
            clips=[clip],
            pending=True,
        )

        self.cleanup()

        self.assertTrue(clip.exists())
        self.assertTrue((recent / "final_video.mp4").exists())
        self.assertTrue((unresolved / "final_video.mp4").exists())

    def test_dry_run_reports_candidates_without_deleting(self):
        clip = self.make_old_clip()
        cycle = self.make_cycle(
            "old-cycle", finished_at=self.now - timedelta(days=8), clips=[clip]
        )

        result = self.cleanup(dry_run=True)

        self.assertTrue((cycle / "final_video.mp4").exists())
        self.assertTrue(clip.exists())
        self.assertEqual(result["cycles_pruned"], 1)
        self.assertEqual(result["footage_files_pruned"], 1)

    def test_recently_used_footage_is_preserved(self):
        clip = self.make_old_clip(used=self.now - timedelta(days=2))

        self.cleanup()

        self.assertTrue(clip.exists())

    def test_failed_schedule_attempt_preserves_old_cycle_for_reconciliation(self):
        clip = self.make_old_clip()
        cycle = self.make_cycle(
            "failed-schedule",
            finished_at=self.now - timedelta(days=10),
            status="FAILED",
            clips=[clip],
            pending=True,
            schedule_failed=True,
        )

        self.cleanup()

        self.assertTrue(clip.exists())
        self.assertTrue((cycle / "final_video.mp4").exists())

    def test_usage_metadata_with_legacy_catalog_key_is_respected(self):
        clip = self.make_old_clip()
        self.catalog.write_text(json.dumps({
            "legacy-clip-id": {
                "path": str(clip.resolve()),
                "use_count": 1,
                "last_used": (self.now - timedelta(days=2)).timestamp(),
            },
        }))

        self.cleanup()

        self.assertTrue(clip.exists())


class StorageCleanupIntegrationTests(unittest.TestCase):
    def test_daily_cycle_invokes_cleanup_before_production(self):
        recorder = MagicMock()
        cleanup_result = {
            "cycles_pruned": 0,
            "cycle_bytes_freed": 0,
            "footage_files_pruned": 0,
            "footage_bytes_freed": 0,
            "errors": [],
        }
        with patch.object(orchestrator, "CycleActivity", return_value=recorder), \
             patch.object(orchestrator, "cleanup_old_storage", return_value=cleanup_result) as cleanup, \
             patch.object(orchestrator, "_autonomous_cycle_body", return_value=True) as body, \
             patch.object(orchestrator, "log"):
            self.assertTrue(orchestrator.autonomous_cycle())

        cleanup.assert_called_once()
        body.assert_called_once()
        self.assertEqual(recorder.emit.call_args.args[1], "storage_cleanup")


if __name__ == "__main__":
    unittest.main()
