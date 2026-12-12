import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from production import agnes_video


class FakeResponse:
    def __init__(self, *, payload=None, content=b"", status_code=200, headers=None):
        self.payload = payload
        self.content = content
        self.status_code = status_code
        self.headers = headers or {}
        self.closed = False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise agnes_video.requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self.payload

    def iter_content(self, chunk_size):
        yield self.content

    def close(self):
        self.closed = True


class AgnesVideoClientTests(unittest.TestCase):
    def test_submits_portrait_video_polls_and_downloads_completion(self):
        submission = FakeResponse(payload={"video_id": "video-123"})
        status = FakeResponse(payload={
            "status": "completed", "video_url": "https://cdn.example/video.mp4",
        })
        download = FakeResponse(content=b"generated video", headers={"Content-Length": "15"})
        with tempfile.TemporaryDirectory() as temp, \
             patch.dict(os.environ, {"AGNES_API_KEY": "test-key"}), \
             patch.object(agnes_video.requests, "post", return_value=submission) as post, \
             patch.object(agnes_video.requests, "get", side_effect=[status, download]) as get, \
             patch.object(agnes_video, "_validate_download_url"), \
             patch.object(agnes_video.time, "sleep"):
            output = agnes_video.generate_video(
                "A cinematic everyday social moment", Path(temp) / "agnes.mp4"
            )

            self.assertEqual(output.read_bytes(), b"generated video")
            request = post.call_args.kwargs
            self.assertEqual(request["headers"]["Authorization"], "Bearer test-key")
            self.assertEqual(request["json"]["seconds"], "12")
            self.assertEqual(request["json"]["aspect_ratio"], "9:16")
            self.assertEqual(request["json"]["size"], "720P")
            self.assertEqual(get.call_count, 2)
            self.assertEqual(get.call_args_list[0].kwargs["params"]["video_id"], "video-123")
            self.assertTrue(download.closed)

    def test_missing_key_fails_without_calling_agnes(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(agnes_video.requests, "post") as post:
            with self.assertRaisesRegex(agnes_video.AgnesGenerationError, "AGNES_API_KEY"):
                agnes_video.generate_video("Prompt", "/tmp/output.mp4")
        post.assert_not_called()

    def test_reads_agnes_key_from_project_env(self):
        import agent_runtime

        with tempfile.TemporaryDirectory() as temp:
            env_file = Path(temp) / ".env"
            env_file.write_text("AGNES_API_KEY=agnes-test-key\n", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True), \
                 patch.object(agent_runtime, "ENV_FILE", env_file):
                agent_runtime.load_local_env()
                self.assertEqual(agnes_video._configured_api_key(None), "agnes-test-key")

    def test_failed_generation_does_not_download(self):
        submission = FakeResponse(payload={"id": "video-123"})
        status = FakeResponse(payload={"status": "failed"})
        with patch.dict(os.environ, {"AGNES_API_KEY": "test-key"}), \
             patch.object(agnes_video.requests, "post", return_value=submission), \
             patch.object(agnes_video.requests, "get", return_value=status) as get:
            with self.assertRaisesRegex(agnes_video.AgnesGenerationError, "failed"):
                agnes_video.generate_video("Prompt", "/tmp/output.mp4")
        get.assert_called_once()


class AgnesProductionFallbackTests(unittest.TestCase):
    def test_successful_agnes_video_is_added_to_canonical_manifest(self):
        import orchestrator

        with tempfile.TemporaryDirectory() as temp:
            cycle = Path(temp) / "cycle-1"
            cycle.mkdir()
            research = cycle / "research.json"
            strategy = cycle / "strategy.json"
            script = cycle / "script.txt"
            manifest = cycle / "project.json"
            output = cycle / "final.mp4"
            for path in (research, strategy):
                path.write_text("{}", encoding="utf-8")
            script.write_text("A short narration.", encoding="utf-8")
            manifest.write_text(json.dumps({
                "cycle_id": "cycle-1", "selected_topic": "Social cues",
                "script_path": str(script), "output": str(output), "clips": [],
                "audio_plan": {}, "publishing_metadata": {},
            }), encoding="utf-8")

            def write_prompt(_stage, _prompt, expected_paths):
                expected_paths[0].write_text("A vivid portrait scene.", encoding="utf-8")
                return "prompt generated"

            def generate(_prompt, path):
                path.write_bytes(b"mp4 bytes")
                return path

            with patch.object(orchestrator, "ACTIVE_ACTIVITY",
                              SimpleNamespace(cycle_id="cycle-1")), \
                 patch.object(orchestrator, "activity"), \
                 patch.object(orchestrator, "_run_cycle_stage", side_effect=write_prompt) as stage, \
                 patch.object(orchestrator.agent_runtime, "load_local_env"), \
                 patch("production.agnes_video.generate_video", side_effect=generate), \
                 patch.object(orchestrator, "probe_footage",
                              return_value=(12.0, 720, 1280, "vertical")):
                used_agnes = orchestrator._try_agnes_visual(
                    "common context", selected_topic="Social cues",
                    research_path=research, strategy_path=strategy,
                    script_path=script, manifest_path=manifest, output_path=output,
                )

            project = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertTrue(used_agnes)
            self.assertEqual(project["visual_generation"]["provider"], "Agnes AI")
            self.assertEqual(Path(project["clips"][0]["path"]).name, "agnes_source.mp4")
            self.assertEqual(project["clips"][0]["narration_text"], "A short narration.")
            prompt_request = stage.call_args.args[1]
            self.assertIn("premium, original stylized 3D animated-film look", prompt_request)
            self.assertIn("exact spoken script", prompt_request)
            self.assertIn("0–3s, 3–8s, 8–12s", prompt_request)
            self.assertIn("garbled details", prompt_request)

    def test_agnes_failure_selects_storyboard_fallback(self):
        import orchestrator

        with tempfile.TemporaryDirectory() as temp:
            cycle = Path(temp) / "cycle-2"
            cycle.mkdir()
            research, strategy = cycle / "research.json", cycle / "strategy.json"
            script, manifest, output = cycle / "script.txt", cycle / "project.json", cycle / "final.mp4"
            for path in (research, strategy):
                path.write_text("{}", encoding="utf-8")
            script.write_text("Narration.", encoding="utf-8")
            manifest.write_text(json.dumps({
                "cycle_id": "cycle-2", "selected_topic": "Social cues",
                "script_path": str(script), "output": str(output), "clips": [],
            }), encoding="utf-8")

            def write_prompt(_stage, _prompt, expected_paths):
                expected_paths[0].write_text("A vivid prompt.", encoding="utf-8")
                return "prompt generated"

            with patch.object(orchestrator, "ACTIVE_ACTIVITY",
                              SimpleNamespace(cycle_id="cycle-2")), \
                 patch.object(orchestrator, "activity"), \
                 patch.object(orchestrator, "_run_cycle_stage", side_effect=write_prompt), \
                 patch.object(orchestrator.agent_runtime, "load_local_env"), \
                 patch("production.agnes_video.generate_video",
                      side_effect=agnes_video.AgnesGenerationError("service unavailable")), \
                 patch.object(orchestrator, "log") as log:
                used_agnes = orchestrator._try_agnes_visual(
                    "common context", selected_topic="Social cues",
                    research_path=research, strategy_path=strategy,
                    script_path=script, manifest_path=manifest, output_path=output,
                )

            self.assertFalse(used_agnes)
            self.assertFalse((cycle / "agnes_source.mp4").exists())
            self.assertIn("AGNES_VIDEO=UNAVAILABLE", log.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
