import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import orchestrator
from cycle_recovery import CycleRecovery, sha256_file


class CycleRecoveryTests(unittest.TestCase):
    def test_creative_manifest_edits_cannot_remove_or_redirect_canonical_paths(self):
        project = {"cycle_id": "wrong", "selected_topic": "wrong", "output": "/tmp/wrong.mp4"}
        restored = orchestrator._restore_canonical_manifest_fields(
            project, cycle_id="cycle-1", selected_topic="Chosen topic",
            script_path=Path("/cycle/script.txt"), narration_path=Path("/cycle/narration.mp3"),
            output_path=Path("/cycle/final_video.mp4"),
        )
        self.assertEqual(restored["cycle_id"], "cycle-1")
        self.assertEqual(restored["selected_topic"], "Chosen topic")
        self.assertEqual(restored["script_path"], "/cycle/script.txt")
        self.assertEqual(restored["narration"], "/cycle/narration.mp3")
        self.assertEqual(restored["output"], "/cycle/final_video.mp4")

    def test_publish_environment_propagates_canonical_cycle_identity(self):
        env = orchestrator._canonical_publish_environment(
            Path("/cycle/project.json"), "cycle-2", {"KEEP": "value"}
        )
        self.assertEqual(env["HERMES_YOUTUBE_CANONICAL_MANIFEST"], "/cycle/project.json")
        self.assertEqual(env["HERMES_YOUTUBE_CYCLE_ID"], "cycle-2")
        self.assertEqual(env["KEEP"], "value")

    def test_publish_slot_picker_fills_two_daily_slots_over_six_hours_apart(self):
        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                value = datetime(2026, 11, 17, 0, 0, tzinfo=timezone.utc)
                return value.astimezone(tz) if tz else value.replace(tzinfo=None)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config = root / "scheduler.json"
            history = root / ".private" / "youtube" / "upload_history.json"
            history.parent.mkdir(parents=True)
            config.write_text(json.dumps({
                "timezone": "Europe/London", "target_uploads_per_day": 2,
                "publish_times_local": ["09:00", "18:00"],
                "minimum_publish_gap_hours": 6,
            }))
            history.write_text(json.dumps({"files": {}}))
            with patch.object(orchestrator, "SCHEDULER_CONFIG", config), \
                 patch.object(orchestrator, "UPLOAD_HISTORY", history), \
                 patch.object(orchestrator.Path, "home", return_value=root), \
                 patch.object(orchestrator, "datetime", FixedDateTime):
                first = orchestrator.next_available_publish_time()
                first_time = datetime.fromisoformat(first.replace("Z", "+00:00"))
                data = json.loads(history.read_text())
                data["files"]["first"] = {"status": "scheduled", "publish_at": first}
                history.write_text(json.dumps(data))
                second = orchestrator.next_available_publish_time()
                second_time = datetime.fromisoformat(second.replace("Z", "+00:00"))
                self.assertGreater(abs((second_time - first_time).total_seconds()), 6 * 3600)
                data["files"]["second"] = {"status": "scheduled", "publish_at": second}
                history.write_text(json.dumps(data))
                third = orchestrator.next_available_publish_time()
                third_time = datetime.fromisoformat(third.replace("Z", "+00:00"))
            self.assertEqual(first_time.date().isoformat(), "2026-11-17")
            self.assertEqual(second_time.date().isoformat(), "2026-11-17")
            self.assertEqual(third_time.date().isoformat(), "2026-11-18")

    def test_staged_metadata_reader_ignores_model_completion_footer_and_uses_latest_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "metadata_stage.json"
            first = {"cycle_id": "one", "publishing_metadata": {"title": "First"}}
            latest = {"cycle_id": "one", "publishing_metadata": {"title": "Latest"}}
            path.write_text(json.dumps(first) +
                            "\nMETADATA_UPDATED=true\nSELECTED_TITLE=First\n" +
                            json.dumps(latest) +
                            "\nMETADATA_UPDATED=true\nSELECTED_TITLE=Latest", encoding="utf-8")
            staged = orchestrator._load_staged_metadata(path)
            self.assertEqual(staged["publishing_metadata"]["title"], "Latest")

    def test_staged_metadata_reader_merges_metadata_only_json(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "metadata_stage.json"
            path.write_text(json.dumps({"title": "Title", "description": "A. B. #one #two #three",
                                        "tags": ["1", "2", "3", "4", "5"]}))
            base = {"cycle_id": "cycle", "clips": [{"path": "keep.mp4"}],
                    "publishing_metadata": {}}
            staged = orchestrator._load_staged_metadata(path, base)
            self.assertEqual(staged["cycle_id"], "cycle")
            self.assertEqual(staged["clips"], [{"path": "keep.mp4"}])
            self.assertEqual(staged["publishing_metadata"]["title"], "Title")

    def test_selected_title_gets_fallback_hashtags_within_the_character_limit(self):
        metadata = {
            "title": "Small Talk Changes Everything",
            "title_candidates": [
                {"title": "Small Talk Changes Everything", "score": 90, "trigger": "Curiosity"}
            ],
        }
        result = orchestrator._ensure_metadata_title_hashtags(metadata)
        self.assertLessEqual(len(result["title"]), 100)
        self.assertEqual(
            len(__import__("re").findall(r"(?<!\w)#[\w]+", result["title"])),
            2,
        )
        self.assertEqual(result["title_candidates"][0]["title"], result["title"])

    def test_legacy_publishing_metadata_is_mapped_to_canonical_fields(self):
        normalized = orchestrator._normalize_publishing_metadata({
            "selected_title": "A useful title",
            "description": "Two complete sentences. One more useful sentence.",
            "hashtags": "#One #Two #Three",
            "tags": ["one", "two", "three", "four", "five"],
            "title_score": 90,
            "title_trigger": "curiosity",
            "title_alternatives": ["Alt one", "Alt two", "Alt three"],
        })
        self.assertEqual(normalized["title"], "A useful title")
        self.assertIn("#One #Two #Three", normalized["description"])
        self.assertGreaterEqual(
            len(__import__("re").findall(r"(?<!\w)#[\w]+", normalized["description"])),
            20,
        )
        self.assertEqual(normalized["selected_title_score"], 90)
        self.assertEqual(normalized["alternative_titles"], ["Alt one", "Alt two", "Alt three"])

    def test_canonical_metadata_gets_relevant_hashtags_from_existing_tags(self):
        normalized = orchestrator._normalize_publishing_metadata({
            "title": "A useful title",
            "description": "Two sentences. Another sentence.",
            "tags": ["social psychology", "communication", "relationships", "mindset", "reframe"],
        })
        self.assertGreaterEqual(
            len(__import__("re").findall(r"(?<!\w)#[\w]+", normalized["description"])),
            20,
        )

    def fake_media(self, path, **kwargs):
        return {"path": str(path.resolve()), "valid": True, "width": 1080, "height": 1920,
                "video_codec": "h264", "audio_codec": "aac", "duration_s": 12.0}

    def make_valid_cycle(self, root):
        cycle_id = "resume-test-cycle"
        cycle = root / cycle_id
        cycle.mkdir()
        script = cycle / "script.txt"
        script.write_text("A simple test script.")
        script_hash = sha256_file(script)
        audio = cycle / "narration.mp3"
        audio.write_bytes(b"audio" * 300)
        audio_hash = sha256_file(audio)
        timing = audio.with_suffix(".mp3.timings.json")
        timing_data = {"provider": "edge-tts", "voice": "en-US-AndrewNeural",
                       "generator": "production/edge_tts_narration.py",
                       "audio_path": str(audio), "script_path": str(script),
                       "audio_duration_s": 1.0,
                       "audio_sha256": audio_hash, "script_sha256": script_hash,
                       "word_boundaries": [{"text": "A", "start_s": 0, "end_s": .2}]}
        timing.write_text(json.dumps(timing_data))
        source = audio.with_suffix(".mp3.source.json")
        source.write_text(json.dumps({"generator": "production/edge_tts_narration.py",
            "provider": "edge-tts", "voice": "en-US-AndrewNeural",
            "output": str(audio), "sha256": audio_hash, "script_sha256": script_hash,
            "script_path": str(script),
            "timings_path": str(timing), "timings_sha256": sha256_file(timing)}))
        footage = cycle / "clip.mp4"
        footage.write_bytes(b"footage")
        video = cycle / "final.mp4"
        video.write_bytes(b"final artifact")
        digest = sha256_file(video)
        manifest = cycle / "project.json"
        manifest.write_text(json.dumps({"cycle_id": cycle_id, "script_path": str(script),
            "narration": str(audio), "clips": [{"path": str(footage)}], "output": str(video),
            "artifact_sha256": digest}))
        qc = {"cycle_id": cycle_id, "passed": True, "score": 80,
              "manifest_path": str(manifest), "manifest_sha256": sha256_file(manifest),
              "output": str(video), "artifact_sha256": digest,
              "script_sha256": script_hash, "media_validation": {"valid": True}}
        (cycle / "retention_qc.json").write_text(json.dumps(qc))
        history = root / "upload_history.json"
        history.write_text(json.dumps({"files": {}}))
        manager = CycleRecovery(root, cycle_id, media_validator=self.fake_media,
                                upload_history_path=history)
        return manager, video, history

    def test_valid_artifacts_are_reused_and_stage_state_saved(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manager, _, _ = self.make_valid_cycle(root)
            report = manager.audit()
            self.assertTrue(report["all_valid"])
            self.assertIsNone(report["pending"])
            self.assertTrue(all(report["stages"][stage]["valid"]
                                for stage in ("script", "narration", "footage", "render", "qc")))
            self.assertTrue(manager.state_path.is_file())

    def test_failed_qc_is_acknowledged_without_invalidating_verified_artifacts(self):
        with tempfile.TemporaryDirectory() as td:
            manager, _, _ = self.make_valid_cycle(Path(td))
            qc_path = manager.cycle_dir / "retention_qc.json"
            qc = json.loads(qc_path.read_text())
            qc["passed"] = False
            qc["score"] = 47
            qc_path.write_text(json.dumps(qc))
            report = manager.audit()
            self.assertTrue(report["stages"]["qc"]["valid"])
            self.assertFalse(report["stages"]["qc"]["passed"])
            self.assertTrue(report["all_valid"])
            self.assertIsNone(report["pending"])

    def test_stale_or_missing_qc_never_invalidates_verified_render(self):
        with tempfile.TemporaryDirectory() as td:
            manager, _, _ = self.make_valid_cycle(Path(td))
            qc_path = manager.cycle_dir / "retention_qc.json"
            qc_path.unlink()
            report = manager.audit()
            self.assertTrue(report["stages"]["render"]["valid"])
            self.assertFalse(report["stages"]["qc"]["valid"])
            self.assertTrue(report["all_valid"])
            self.assertIsNone(report["pending"])

    def test_shared_narration_path_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manager, _, _ = self.make_valid_cycle(root)

            shared_audio = root / "shared_narration.mp3"
            shared_audio.write_bytes(b"shared audio")

            manifest = json.loads(manager.manifest_path.read_text())
            manifest["narration"] = str(shared_audio)
            manager.manifest_path.write_text(json.dumps(manifest))

            report = manager.audit()
            self.assertFalse(report["stages"]["narration"]["valid"])
            self.assertEqual(report["pending"], "narration")

    def test_video_hash_change_invalidates_render_and_qc_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manager, video, _ = self.make_valid_cycle(root)
            manager.audit()
            video.write_bytes(b"changed artifact")
            report = manager.audit()
            self.assertTrue(report["stages"]["script"]["valid"])
            self.assertTrue(report["stages"]["narration"]["valid"])
            self.assertTrue(report["stages"]["footage"]["valid"])
            self.assertEqual(report["pending"], "render")
            self.assertFalse(report["stages"]["qc"]["valid"])

    def test_rebuilding_narration_preserves_valid_footage(self):
        with tempfile.TemporaryDirectory() as td:
            manager, _, _ = self.make_valid_cycle(Path(td))
            manager.audit()
            manager.invalidate_from("narration")
            state = json.loads(manager.state_path.read_text())
            self.assertFalse(state["stages"]["narration"]["valid"])
            self.assertTrue(state["stages"]["footage"]["valid"])
            self.assertFalse(state["stages"]["render"]["valid"])
            self.assertFalse(state["stages"]["qc"]["valid"])

    def test_provider_attempt_budget_persists_across_audits(self):
        with tempfile.TemporaryDirectory() as td:
            manager, _, _ = self.make_valid_cycle(Path(td))
            manager.audit()
            self.assertEqual(manager.remaining_attempts("provider_script", 3), 3)
            self.assertEqual(manager.consume_attempt("provider_script", 3), 1)
            manager.audit()
            self.assertEqual(manager.remaining_attempts("provider_script", 3), 2)
            manager.consume_attempt("provider_script", 3)
            manager.consume_attempt("provider_script", 3)
            with self.assertRaisesRegex(RuntimeError, "attempt limit exhausted"):
                manager.consume_attempt("provider_script", 3)

    def test_manifest_change_reuses_render_but_invalidates_qc(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manager, _, _ = self.make_valid_cycle(root)
            manager.audit()
            data = json.loads(manager.manifest_path.read_text())
            data["editor_note"] = "manifest changed"
            manager.manifest_path.write_text(json.dumps(data))
            report = manager.audit()
            self.assertTrue(report["stages"]["render"]["valid"])
            self.assertIsNone(report["pending"])

    def test_started_publish_attempt_blocks_duplicate_resume(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manager, _, history = self.make_valid_cycle(root)
            manager.publish_path.write_text(json.dumps({"status": "started"}))
            self.assertIn("prior publishing attempt is started",
                          manager.publishing_block_reason("artifact-hash"))
            manager.publish_path.unlink()
            history.write_text(json.dumps({"files": {"artifact-hash": {"status": "pending"}}}))
            self.assertIn("already has this artifact",
                          manager.publishing_block_reason("artifact-hash"))

    def test_resume_cli_defaults_to_no_publish(self):
        args = orchestrator.parse_args(["--resume", "some-cycle"])
        self.assertEqual(args.resume, "some-cycle")
        self.assertFalse(args.authorize_publish)
        self.assertIsNone(args.publish_at)
        with self.assertRaises(SystemExit):
            orchestrator.parse_args(["--resume", "some-cycle", "--publish-at", "tomorrow"])

    def test_provider_retries_are_bounded_with_exponential_backoff(self):
        calls, delays = [], []
        def operation():
            calls.append(1)
            orchestrator.LAST_HERMES_FAILURE_KIND = "provider"
            return "done" if len(calls) == 3 else None
        result = orchestrator.bounded_provider_call(operation, max_attempts=3,
            base_delay_s=2, max_delay_s=8, sleeper=delays.append)
        self.assertEqual(result, "done")
        self.assertEqual(len(calls), 3)
        self.assertEqual(delays, [2, 4])

    def test_non_provider_failure_is_not_retried(self):
        calls = []
        def operation():
            calls.append(1)
            orchestrator.LAST_HERMES_FAILURE_KIND = "execution"
            return None
        self.assertIsNone(orchestrator.bounded_provider_call(operation, sleeper=lambda _: self.fail("no retry")))
        self.assertEqual(len(calls), 1)

    def test_cycle_narration_instructions_use_only_cycle_local_artifacts(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = Path(td) / "cycle-A" / "project.json"
            instructions = orchestrator.build_cycle_narration_instructions(manifest)
            cycle = manifest.parent.resolve()
            script = cycle / "script.txt"
            audio = cycle / "narration.mp3"

            self.assertIn(f"script_path must be exactly {script}", instructions)
            self.assertIn(f"narration must be exactly {audio}", instructions)
            self.assertIn(str(orchestrator.BASE_DIR / "production" / "edge_tts_narration.py"),
                          instructions)
            self.assertIn("en-US-AndrewNeural", instructions)
            self.assertIn(str(audio) + ".timings.json", instructions)
            self.assertIn(str(audio) + ".source.json", instructions)
            self.assertIn("Never use shared files", instructions)
            self.assertNotIn(str(orchestrator.WORKSPACE / "narration.mp3"), instructions)


if __name__ == "__main__":
    unittest.main()
