import contextlib
import importlib.util
import io
import json
import os
import hashlib
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import activity_monitor as monitor


PLUGIN_PATH = Path(__file__).parents[1] / ".hermes/plugins/youtube-cycle-activity/__init__.py"
spec = importlib.util.spec_from_file_location("youtube_cycle_activity_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


class ActivityMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.cycles = Path(self.temp.name) / "cycles"

    def tearDown(self):
        self.temp.cleanup()

    def test_cycle_persists_valid_events_report_and_pointer(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            cycle = monitor.CycleActivity(self.cycles)
            cycle.emit("research", "creator_metadata_refresh", "SUCCESS", {"result_count": 3}, source="simulated-test")
            cycle.emit("render", "encoder", "FAILED", error="simulated failure")
            cycle.finalize("FAILED", error="simulated failure")
        events = monitor.load_events(cycle.event_path)
        self.assertTrue(all(e["cycle_id"] == cycle.cycle_id for e in events))
        self.assertTrue(all(e["timestamp"].endswith("Z") for e in events))
        self.assertEqual(events[-1]["status"], "FAILED")
        self.assertIn("research creator_metadata_refresh SUCCESS", output.getvalue())
        self.assertIn("Final status: FAILED", cycle.report_path.read_text())
        pointer = json.loads((self.cycles / "latest_cycle.json").read_text())
        self.assertEqual(pointer["cycle_id"], cycle.cycle_id)

    def test_secret_redaction_and_bounded_result_summary(self):
        event = monitor.new_event("id", "execution", "tool", "INFO", {
            "api_key": "never-show-this", "message": "Authorization: Bearer abcd1234",
            "long": "x" * 500,
        }, source="test")
        encoded = json.dumps(event)
        self.assertNotIn("never-show-this", encoded)
        self.assertNotIn("abcd1234", encoded)
        self.assertLess(len(event["details"]["long"]), 360)

    def test_redacts_environment_assignments_and_token_formats(self):
        text = monitor.safe_text("PEXELS_API_KEY=not-real-secret sk-proj-abcdefghijklmnop")
        self.assertNotIn("not-real-secret", text)
        self.assertNotIn("sk-proj-abcdefghijklmnop", text)

    def test_youtube_ids_require_context(self):
        summary = monitor.summarize_tool_result("terminal", "ordinary DESCRIPTION text").get("youtube_ids", [])
        self.assertEqual(summary, [])
        summary = monitor.summarize_tool_result("tool", "VIDEO_ID=abcdefghijk")
        self.assertEqual(summary["youtube_ids"], ["abcdefghijk"])

    def test_failed_hook_outcome_cannot_be_success(self):
        self.assertEqual(monitor.infer_tool_status("error"), "FAILED")
        self.assertEqual(monitor.infer_tool_status("blocked"), "SKIPPED")
        self.assertEqual(monitor.infer_tool_status("ok", "raised exception"), "FAILED")
        self.assertEqual(monitor.infer_tool_status("ok"), "SUCCESS")

    def test_plugin_records_actual_api_and_tool_hook_outcomes(self):
        event_path = self.cycles / "hook-events.jsonl"
        env = {
            monitor.EVENT_FILE_ENV: str(event_path),
            monitor.CYCLE_ID_ENV: "simulated-cycle",
        }
        with patch.dict(os.environ, env, clear=False):
            plugin.on_pre_api_request(session_id="s", provider="nvidia", model="test-model", api_call_count=1)
            plugin.on_api_request_error(provider="nvidia", model="test-model", status_code=429,
                                        reason="rate limit", error={"type": "HTTPError", "message": "rate limit"})
            plugin.on_pre_tool_call(tool_name="creator_metadata_refresh", args={"channel_id": "UC-approved"}, tool_call_id="call-1")
            plugin.on_post_tool_call(tool_name="creator_metadata_refresh", args={"channel_id": "UC-approved"}, result={"results_count": 2},
                                     status="ok", duration_ms=5, tool_call_id="call-1")
        events = monitor.load_events(event_path)
        self.assertEqual([e["status"] for e in events], ["INFO", "STARTED", "FAILED", "STARTED", "SUCCESS"])
        self.assertEqual(events[2]["details"]["status_code"], 429)
        self.assertEqual(events[-1]["details"]["results_count"], 2)
        self.assertTrue(all(e["cycle_id"] == "simulated-cycle" for e in events))

    def test_historical_files_are_not_overwritten(self):
        first = monitor.CycleActivity(self.cycles)
        first_path = first.event_path
        first.emit("test", "historical", "INFO", {"value": 1})
        first.finalize("SUCCESS")
        original = first_path.read_bytes()
        second = monitor.CycleActivity(self.cycles)
        second.finalize("SUCCESS")
        self.assertEqual(first_path.read_bytes(), original)
        self.assertNotEqual(first.event_path, second.event_path)

    def test_plugin_blocks_secret_dump_and_redacts_tool_result(self):
        blocked = plugin.on_pre_tool_call(tool_name="terminal", args={"command": "cat ~/.hermes/.env"})
        self.assertEqual(blocked["action"], "block")
        transformed = plugin.on_transform_tool_result(tool_name="terminal", result="PEXELS_API_KEY=not-real-secret")
        self.assertNotIn("not-real-secret", transformed)

    def test_metadata_research_is_observed_as_research(self):
        self.assertEqual(plugin._tool_stage("creator_metadata_refresh", {}), "research")

    def test_canonical_manifest_blocks_mismatched_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "final.mp4"
            output.write_bytes(b"fake media")
            manifest = root / "project.json"
            manifest.write_text(json.dumps({
                "cycle_id": "cycle-test", "output": str(output),
                "artifact_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
            }))
            command = shlex.join(["python3", str(Path(__file__).resolve().parents[1] / "youtube_schedule_video.py"),
                                  str(output), "title", "2026-11-20T09:00:00Z", "description", "tag1,tag2"])
            with patch.dict(os.environ, {"HERMES_YOUTUBE_CANONICAL_MANIFEST": str(manifest),
                                         "HERMES_YOUTUBE_CYCLE_ID": "cycle-test"}):
                self.assertIsNone(plugin._publishing_path_violation(command))
                mismatch = command.replace(str(output), str(root / "other.mp4"))
                self.assertIsNotNone(plugin._publishing_path_violation(mismatch))

    def test_render_commands_are_allowed_through_plugin(self):
        self.cycles.mkdir(parents=True)
        with patch.dict(os.environ, {monitor.EVENT_FILE_ENV: str(self.cycles / "render-events.jsonl"),
                                     monitor.CYCLE_ID_ENV: "render-guard-test"}):
            allowed_direct_render = plugin.on_pre_tool_call(
                tool_name="terminal", args={"command": "ffmpeg -i input.mp4 output.mp4"})
            self.assertIsNone(allowed_direct_render)
            allowed = plugin.on_pre_tool_call(
                tool_name="terminal", args={"command": (
                    str(Path(__file__).resolve().parents[1] / "production/video_editor.py") + " "
                    + str(Path(__file__).resolve().parents[1] / "growth_workspace/cycles/cycle/project.json"))})
            self.assertIsNone(allowed)
            events = monitor.load_events(self.cycles / "render-events.jsonl")
            self.assertFalse(any(e["action"] == "noncanonical_render_blocked" for e in events))


if __name__ == "__main__":
    unittest.main()
