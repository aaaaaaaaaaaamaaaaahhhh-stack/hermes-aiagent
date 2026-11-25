import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from audio.audio_director import choose_music
from production import audio_mixer


class AudioPlanningTests(unittest.TestCase):
    def test_music_selector_is_deterministic_and_uses_existing_local_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            files = [root / "b.mp3", root / "a.mp3"]
            for path in files:
                path.write_bytes(b"fixture")
            catalog = root / "music_catalog.json"
            catalog.write_text(json.dumps({"tracks": [
                {"path": str(files[0]), "mood": "cinematic", "energy": 0.5, "license_status": "unverified"},
                {"path": str(files[1]), "mood": "cinematic", "energy": 0.5},
            ]}))
            selected = choose_music({"mood": "cinematic", "energy": 0.5},
                                    catalog_path=catalog, audio_root=root)
            self.assertEqual(selected["path"], str(files[1]))

    def test_event_anchor_uses_exact_word_boundary_time(self):
        timed = audio_mixer._timed_script_words("Wait, then notice this.", [
            {"text": "Wait", "start_s": 0.0, "end_s": 0.2},
            {"text": "then", "start_s": 0.3, "end_s": 0.45},
            {"text": "notice", "start_s": 0.5, "end_s": 0.8},
            {"text": "this", "start_s": 0.9, "end_s": 1.1},
        ])
        self.assertEqual(audio_mixer.resolve_anchor("notice this", timed), 0.5)

    def test_filter_graph_has_voice_sidechain_fades_and_timed_effects(self):
        inputs, filters = audio_mixer.build_filter_graph(12.0, 0.15, [{
            "asset_path": "/tmp/whoosh.wav", "start_s": 3.25, "duration_s": 0.8,
            "volume": 0.12, "fade_in_s": 0.03, "fade_out_s": 0.2,
        }])
        graph = "".join(filters)
        self.assertIn("sidechaincompress", graph)
        self.assertIn("afade=t=in", graph)
        self.assertIn("adelay=3250|3250", graph)
        self.assertIn("[mixout]", graph)
        self.assertNotIn("loudnorm", graph)
        self.assertIn("-stream_loop", inputs)

    def test_missing_sfx_asset_is_reported_without_claiming_it_was_mixed(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(audio_mixer, "SFX_ROOT", Path(temp)):
            timings = {"audio_duration_s": 2.0, "word_boundaries": [
                {"text": "Notice", "start_s": 0.4, "end_s": 0.8},
                {"text": "this", "start_s": 0.9, "end_s": 1.1},
            ]}
            project = {"audio_plan": {"video_mood": "cinematic",
                "music_intent": {"mood": "cinematic", "energy": 0.4},
                "sfx_events": [{"event_id": "reveal", "category": "reveal",
                                "anchor_text": "Notice this"}]}}
            resolved = audio_mixer.resolve_audio_plan(project, "Notice this.", timings)
            self.assertEqual(resolved["sfx_events"], [])
            self.assertEqual(resolved["sfx_missing"][0]["reason"], "no matching local SFX asset")

    def test_missing_music_fails_explicitly_instead_of_narration_only(self):
        with patch.object(audio_mixer, "choose_music", return_value=None):
            with self.assertRaisesRegex(FileNotFoundError, "MANDATORY_MUSIC_MISSING"):
                audio_mixer.resolve_audio_plan({"audio_plan": {"music_intent": {"mood": "cinematic"}}},
                    "Nothing else.", {"word_boundaries": [{"text": "Nothing", "start_s": 0, "end_s": .2},
                                                              {"text": "else", "start_s": .3, "end_s": .5}]})

    def test_prose_music_intent_is_normalized_instead_of_crashing_render(self):
        with patch.object(audio_mixer, "choose_music", return_value={"path": "/music.mp3", "mood": "cinematic"}):
            config = {"music": {"default_mood": "cinematic", "default_energy": 0.45,
                                 "default_intensity": 0.5, "default_tension": 0.4}}
            intent = audio_mixer._intent({
                "video_mood": "intimate documentary",
                "music_intent": "mellow piano with warm texture",
            }, config)
        self.assertEqual(intent["mood"], "cinematic")
        self.assertEqual(intent["atmosphere"], "mellow piano with warm texture")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools unavailable")
class FFmpegAudioMixerTests(unittest.TestCase):
    def test_ffmpeg_mixes_voice_music_and_anchored_effect(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            voice, music, sfx, video, output = (root / "voice.wav", root / "music.wav",
                                                root / "whoosh.wav", root / "picture.mp4", root / "mixed.mp4")
            for path, frequency in ((voice, 440), (music, 180), (sfx, 900)):
                subprocess.run([
                    "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"sine=frequency={frequency}:duration=2", "-c:a", "pcm_s16le", str(path),
                ], check=True, capture_output=True)
            subprocess.run([
                "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                "color=c=black:s=64x64:d=2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video),
            ], check=True, capture_output=True)
            audio_mixer.mix_video(video, voice, music, output, duration=2.0, sfx_events=[{
                "asset_path": str(sfx), "start_s": 0.5, "duration_s": 0.6,
                "volume": 0.12, "fade_in_s": 0.03, "fade_out_s": 0.2,
            }])
            self.assertTrue(output.is_file())
            self.assertGreater(output.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
