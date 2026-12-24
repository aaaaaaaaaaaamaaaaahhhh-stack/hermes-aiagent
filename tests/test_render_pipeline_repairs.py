import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from production.narration_timeline import assign_exact_narration_passages, build_timeline, expand_clip_beats
from production.artifact_reuse import narration_cache_valid
from production.narration_validation import validate_cycle_narration
VOICE = "en-US-AndrewNeural"
import production.video_editor as editor


class RenderRepairTests(unittest.TestCase):
    def test_invalid_reframe_shapes_fall_back_to_center(self):
        centered = editor.normalize_scale_crop("center")
        self.assertEqual(editor.normalize_scale_crop([0.5, 0.5, 1.0, 1.0]), centered)
        self.assertEqual(editor.normalize_scale_crop(None), centered)
        self.assertIn("crop=1080:1920:0:(ih-oh)/2", editor.normalize_scale_crop("left"))
        self.assertIn("crop=1080:1920:iw-ow:(ih-oh)/2", editor.normalize_scale_crop("right"))

    def test_topic_history_uses_update_learning_merge_only(self):
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with patch.object(editor.subprocess, "run", return_value=completed) as run:
            editor._persist_topic_history("Why conversations feel awkward")
        self.assertEqual(run.call_args.args[0][0], str(editor.HERMES_PYTHON))
        self.assertTrue(run.call_args.args[0][1].endswith("learning/update_learning.py"))
        self.assertEqual(run.call_args.args[0][-1], "--merge-only")
        self.assertEqual(json.loads(run.call_args.kwargs["input"]),
                         {"topic_history_append": "Why conversations feel awkward"})

    def make_narration(self, cycle, *, voice=VOICE):
        script = cycle / "script.txt"
        script.write_text("spoken words")
        audio = cycle / "narration.mp3"
        audio.write_bytes(b"a" * 1200)
        timings_path = Path(str(audio) + ".timings.json")
        source_path = Path(str(audio) + ".source.json")
        audio_hash = hashlib.sha256(audio.read_bytes()).hexdigest()
        script_hash = hashlib.sha256(script.read_bytes()).hexdigest()
        timings = {"provider": "edge-tts", "voice": voice,
                   "generator": "production/edge_tts_narration.py",
                   "audio_path": str(audio), "script_path": str(script),
                   "audio_sha256": audio_hash, "script_sha256": script_hash,
                   "audio_duration_s": 1.0,
                   "word_boundaries": [{"text": "spoken", "start_s": 0, "end_s": .4}]}
        timings_path.write_text(json.dumps(timings))
        timing_hash = hashlib.sha256(timings_path.read_bytes()).hexdigest()
        source_path.write_text(json.dumps({"generator": "production/edge_tts_narration.py",
            "provider": "edge-tts", "voice": voice, "output": str(audio),
            "sha256": audio_hash, "script_path": str(script), "script_sha256": script_hash,
            "timings_path": str(timings_path), "timings_sha256": timing_hash}))
        manifest = cycle / "project.json"
        manifest.write_text(json.dumps({"cycle_id": cycle.name, "script_path": str(script),
                                        "narration": str(audio)}))
        return manifest

    def test_narration_gate_accepts_generator_authored_cycle_artifacts(self):
        with tempfile.TemporaryDirectory() as td:
            cycle = Path(td) / "cycle-A"
            cycle.mkdir()
            manifest = self.make_narration(cycle)
            self.assertEqual(validate_cycle_narration(manifest, json.loads(manifest.read_text()))["audio"],
                             cycle / "narration.mp3")

    def test_narration_gate_rejects_missing_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            cycle = Path(td) / "cycle-A"
            cycle.mkdir()
            manifest = self.make_narration(cycle)
            (cycle / "narration.mp3.timings.json").unlink()
            with self.assertRaisesRegex(ValueError, "timing metadata is missing"):
                validate_cycle_narration(manifest, json.loads(manifest.read_text()))

    def test_narration_gate_rejects_invalid_hashes(self):
        with tempfile.TemporaryDirectory() as td:
            cycle = Path(td) / "cycle-A"
            cycle.mkdir()
            manifest = self.make_narration(cycle)
            audio = cycle / "narration.mp3"
            audio.write_bytes(b"changed audio")
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                validate_cycle_narration(manifest, json.loads(manifest.read_text()))

    def test_narration_gate_rejects_wrong_voice(self):
        with tempfile.TemporaryDirectory() as td:
            cycle = Path(td) / "cycle-A"
            cycle.mkdir()
            manifest = self.make_narration(cycle, voice="en-US-AriaNeural")
            with self.assertRaisesRegex(ValueError, "voice must be en-US-AndrewNeural"):
                validate_cycle_narration(manifest, json.loads(manifest.read_text()))

    def test_narration_gate_rejects_shared_narration_path(self):
        with tempfile.TemporaryDirectory() as td:
            cycle = Path(td) / "cycle-A"
            cycle.mkdir()
            manifest = self.make_narration(cycle)
            data = json.loads(manifest.read_text())
            data["narration"] = str(cycle.parent / "shared.mp3")
            with self.assertRaisesRegex(ValueError, "shared or alternate paths"):
                validate_cycle_narration(manifest, data)

    def test_invalid_narration_stops_before_render_attempt_is_counted(self):
        with tempfile.TemporaryDirectory() as td:
            cycle = Path(td) / "cycle-A"
            cycle.mkdir()
            manifest = self.make_narration(cycle)
            (cycle / "narration.mp3.source.json").unlink()
            with self.assertRaisesRegex(ValueError, "source metadata is missing"):
                editor.edit(manifest)
            self.assertFalse((cycle / "render_attempts.json").exists())

    def test_multi_token_edge_boundary_maps_to_script(self):
        timeline = build_timeline(
            "A late night thought.",
            [{"narration_text": "A late night thought."}],
            [{"text": "A", "start_s": 0, "end_s": .2},
             {"text": "late-night", "start_s": .3, "end_s": .6},
             {"text": "thought", "start_s": .7, "end_s": 1.0}], 1.2)
        self.assertEqual(timeline[0]["start_s"], 0)
        self.assertEqual(timeline[0]["end_s"], 1.2)

    def test_long_passage_splits_at_real_word_timing_and_reuses_shot(self):
        script = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty"
        boundaries = [{"text": word, "start_s": i * .4, "end_s": i * .4 + .3}
                      for i, word in enumerate(script.split())]
        clips = [{"path": "selected.mp4", "duration": 8.0, "narration_text": script, "caption": "old caption"}]
        clips = assign_exact_narration_passages(script, clips)
        timeline = build_timeline(script, clips, boundaries, 8.0)
        beats = expand_clip_beats(script, clips, boundaries, timeline)
        self.assertEqual(len(beats), 3)
        self.assertEqual([beat["path"] for beat in beats], ["selected.mp4"] * 3)
        self.assertAlmostEqual(sum(beat["duration"] for beat in beats), 8.0)
        self.assertTrue(all(2 <= beat["duration"] <= 3 for beat in beats))
        self.assertTrue(all(len(beat["caption"].split()) <= 6 for beat in beats))

    def test_clip_beats_prefer_unused_sources_before_reusing(self):
        script = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty"
        boundaries = [{"text": word, "start_s": i * .4, "end_s": i * .4 + .3}
                      for i, word in enumerate(script.split())]
        clips = [{"path": f"clip-{i}.mp4", "duration": 8.0} for i in range(3)]
        clips = assign_exact_narration_passages(script, clips)
        timeline = build_timeline(script, clips, boundaries, 8.0)
        beats = expand_clip_beats(script, clips, boundaries, timeline)
        self.assertEqual(len({beat["path"] for beat in beats}), len(beats))

    def test_captions_wrap_and_use_larger_type(self):
        import tempfile
        from pathlib import Path
        long_caption = "A readable caption that should wrap before reaching the edge " * 4
        with tempfile.TemporaryDirectory() as temp:
            text_path = Path(temp) / "caption.txt"
            filter_text = editor.build_caption_filter(long_caption, "normal", False,
                                                     caption_file=text_path)
            wrapped = text_path.read_text()
        self.assertIn("fontsize=64", filter_text)
        self.assertGreater(len(wrapped.splitlines()), 1)
        self.assertNotIn("fontsize=58", filter_text)

    def test_passages_must_cover_script_in_order(self):
        with self.assertRaisesRegex(ValueError, "next exact script passage"):
            build_timeline("One two three.", [{"narration_text": "Two three."}], [], 1)

    def test_run_records_complete_failure_command_output(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = Path(td) / "cycle" / "project.json"
            manifest.parent.mkdir()
            manifest.write_text(json.dumps({"cycle_id": "cycle"}))
            result = subprocess.CompletedProcess(["fake"], 7, "full stdout", "full stderr")
            with patch.dict(os.environ, {"HERMES_YOUTUBE_CANONICAL_MANIFEST": str(manifest)}), \
                 patch.object(editor.subprocess, "run", return_value=result), \
                 self.assertRaises(subprocess.CalledProcessError):
                editor.run(["fake", "--arg"])
            entry = json.loads((manifest.parent / "render_diagnostics.jsonl").read_text())
            self.assertEqual(entry["command"], ["fake", "--arg"])
            self.assertEqual(entry["exit_code"], 7)
            self.assertEqual(entry["stdout"], "full stdout")
            self.assertEqual(entry["stderr"], "full stderr")

    def test_two_attempts_then_cycle_stops(self):
        with tempfile.TemporaryDirectory() as td:
            cycle = Path(td) / "cycle"
            cycle.mkdir()
            self.make_narration(cycle)
            manifest = cycle / "project.json"
            manifest_data = json.loads(manifest.read_text())
            manifest_data["cycle_id"] = "cycle"
            manifest.write_text(json.dumps(manifest_data))
            with patch.object(editor, "_edit_once", side_effect=ValueError("same render error")):
                with self.assertRaisesRegex(ValueError, "same render error"):
                    editor.edit(manifest)
                with self.assertRaisesRegex(RuntimeError, "repeated identical render failure"):
                    editor.edit(manifest)
                with self.assertRaisesRegex(RuntimeError, "attempt limit"):
                    editor.edit(manifest)
            ledger = json.loads((cycle / "render_attempts.json").read_text())
            self.assertEqual(ledger["attempts"], 2)
            self.assertEqual(len(ledger["failures"]), 2)
            self.assertFalse(ledger["failures"][0]["repeated_identical_error"])
            self.assertTrue(ledger["failures"][1]["repeated_identical_error"])
            self.assertIn("Traceback", ledger["failures"][0]["traceback"])

    def test_output_outside_cycle_rejected_and_existing_output_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            cycle = Path(td) / "cycle"
            cycle.mkdir()
            existing = Path(td) / "stale.mp4"
            existing.write_bytes(b"prior deliverable")
            data = {"cycle_id": "cycle", "output": str(existing)}
            manifest = cycle / "project.json"
            manifest.write_text(json.dumps(data))
            canonical = editor._validate_output_path(manifest, existing)
            self.assertEqual(canonical.parent, cycle)
            self.assertEqual(canonical.name, "stale.mp4")
            self.assertFalse(canonical.exists())
            self.assertEqual(existing.read_bytes(), b"prior deliverable")

    def test_missing_qc_output_is_rejected_before_media_validation(self):
        import retention_quality_gate as qc
        with tempfile.TemporaryDirectory(dir=qc.CYCLES) as td:
            cycle = Path(td)
            manifest = cycle / "project.json"
            script = cycle / "script.txt"
            script.write_text("test script")
            stale = cycle.parent / "production" / "breadcrumbing_final.mp4"
            manifest.write_text(json.dumps({"cycle_id": cycle.name, "script_path": str(script),
                                            "clips": [{"path": "unused.mp4"}], "output": str(stale)}))
            with self.assertRaisesRegex(ValueError, "inside the current cycle"):
                qc.evaluate_manifest(manifest, media_validator=lambda *a, **k: self.fail("QC must not probe stale output"))

    def test_narration_reused_only_when_script_voice_audio_and_timings_match(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "script.txt"
            output = root / "narration.mp3"
            timings_path = output.with_suffix(output.suffix + ".timings.json")
            source_path = output.with_suffix(output.suffix + ".source.json")
            script.write_text("spoken words")
            output.write_bytes(b"a" * 1200)
            audio_hash = hashlib.sha256(output.read_bytes()).hexdigest()
            script_hash = hashlib.sha256(script.read_bytes()).hexdigest()
            timings = {"provider": "edge-tts", "voice": VOICE,
                       "generator": "production/edge_tts_narration.py",
                       "audio_path": str(output), "script_path": str(script),
                       "audio_duration_s": 1.0,
                       "audio_sha256": audio_hash, "script_sha256": script_hash,
                       "word_boundaries": [{"text": "spoken"}]}
            synthesis_settings = json.loads((Path(__file__).resolve().parents[1] / "audio" / "music_config.json").read_text())["narration"]
            synthesis_settings["voice"] = VOICE
            settings_hash = hashlib.sha256(json.dumps(synthesis_settings, sort_keys=True,
                separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
            timings["synthesis_settings"] = synthesis_settings
            timings["synthesis_settings_sha256"] = settings_hash
            timings_path.write_text(json.dumps(timings))
            timing_hash = hashlib.sha256(timings_path.read_bytes()).hexdigest()
            source_path.write_text(json.dumps({"generator": "production/edge_tts_narration.py",
                "provider": "edge-tts", "voice": VOICE,
                "output": str(output), "sha256": audio_hash, "script_sha256": script_hash,
                "script_path": str(script),
                "timings_path": str(timings_path), "timings_sha256": timing_hash,
                "synthesis_settings": synthesis_settings,
                "synthesis_settings_sha256": settings_hash}))
            self.assertTrue(narration_cache_valid(script, output, VOICE))
            changed_settings = {**synthesis_settings, "rate": "+2%"}
            self.assertFalse(narration_cache_valid(script, output, VOICE, changed_settings))
            script.write_text("changed words")
            self.assertFalse(narration_cache_valid(script, output, VOICE))

    def test_agnes_rap_render_preserves_native_audio_without_tts_or_music_mix(self):
        with tempfile.TemporaryDirectory() as td:
            cycle = Path(td) / "cycle-rap"
            cycle.mkdir()
            script = cycle / "script.txt"
            prompt = cycle / "agnes_video_prompt.txt"
            source = cycle / "agnes_source.mp4"
            output = cycle / "final_video.mp4"
            manifest = cycle / "project.json"
            script.write_text(
                "Spotlight steals your scene\n"
                "Now the room knows your name\n"
                "Wait, that spotlight's just a flame\n"
                "Pass that mic, spark the game\n"
            )
            prompt.write_text("Agnes two-rapper stage prompt")
            source.write_bytes(b"source")
            manifest.write_text(json.dumps({
                "cycle_id": cycle.name,
                "production_format": "agnes_rap_music_video",
                "script_path": str(script),
                "narration": None,
                "music": None,
                "output": str(output),
                "selected_topic": "Social cues",
                "clips": [{"path": str(source)}],
                "visual_generation": {
                    "provider": "Agnes AI",
                    "source_video": str(source),
                    "prompt_file": str(prompt),
                },
            }))
            commands = []

            def fake_run(command):
                commands.append(command)
                if command[0] == "ffmpeg":
                    Path(command[-1]).write_bytes(b"rendered")
                return type("Result", (), {"stdout": '{"streams":[{"index":0}]}'})()

            with patch.object(editor, "validate_cycle_narration",
                              side_effect=AssertionError("rap videos must not use TTS")), \
                 patch.object(editor, "run", side_effect=fake_run), \
                 patch.object(editor, "probe", side_effect=[
                     {"width": 720, "height": 1280, "codec_name": "h264"},
                     {"width": 1080, "height": 1920, "codec_name": "h264"},
                 ]), \
                 patch.object(editor, "probe_duration", side_effect=[12.5, 12.0]), \
                 patch.object(editor, "_persist_topic_history"):
                result = editor.edit(manifest)

            self.assertEqual(result, output)
            ffmpeg = next(command for command in commands if command[0] == "ffmpeg")
            self.assertIn("-t", ffmpeg)
            self.assertEqual(ffmpeg[ffmpeg.index("-t") + 1], "12")
            self.assertIn("0:a:0", ffmpeg)
            self.assertEqual(ffmpeg.count("-i"), 1)
            saved = json.loads(manifest.read_text())
            self.assertIsNone(saved["narration"])
            self.assertEqual(saved["audio_source"], "Agnes native rap and original beat")
            self.assertEqual(saved["output_duration_s"], 12.0)

    def test_agnes_rap_render_rejects_output_over_twelve_seconds(self):
        with tempfile.TemporaryDirectory() as td:
            cycle = Path(td) / "cycle-rap"
            cycle.mkdir()
            script, prompt = cycle / "script.txt", cycle / "agnes_video_prompt.txt"
            source, output, manifest = cycle / "agnes_source.mp4", cycle / "final.mp4", cycle / "project.json"
            script.write_text("One two three four\nFive six seven eight\nNine ten eleven twelve\nThirteen fourteen fifteen sixteen\n")
            prompt.write_text("Agnes prompt")
            source.write_bytes(b"source")
            manifest.write_text(json.dumps({
                "cycle_id": cycle.name, "production_format": "agnes_rap_music_video",
                "script_path": str(script), "output": str(output), "clips": [{"path": str(source)}],
                "visual_generation": {"provider": "Agnes AI", "source_video": str(source),
                                      "prompt_file": str(prompt)},
            }))

            def fake_run(command):
                if command[0] == "ffmpeg":
                    Path(command[-1]).write_bytes(b"rendered")
                return type("Result", (), {"stdout": '{"streams":[{"index":0}]}'})()

            with patch.object(editor, "run", side_effect=fake_run), \
                 patch.object(editor, "probe", side_effect=[
                     {"width": 720, "height": 1280, "codec_name": "h264"},
                     {"width": 1080, "height": 1920, "codec_name": "h264"},
                 ]), \
                 patch.object(editor, "probe_duration", side_effect=[12.0, 12.01]), \
                 patch.object(editor, "_persist_topic_history"), \
                 self.assertRaisesRegex(ValueError, "exceeds 12 seconds"):
                editor.edit(manifest)


if __name__ == "__main__":
    unittest.main()
