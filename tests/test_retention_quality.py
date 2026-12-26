import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import publish_youtube
import retention_quality_gate as qc
import topic_selector
from publishing_metadata import CORE_DESCRIPTION_HASHTAGS
from production.video_editor import build_caption_filter


class RetentionQualityGateTests(unittest.TestCase):
    def test_topic_score_uses_weighted_editorial_factors_without_demand_claims(self):
        result = topic_selector.score_topic("Why texting silence feels awkward", "relationship", "curated creator metadata")
        self.assertEqual(sum(result["weights"].values()), 100)
        self.assertEqual(sum(result["factors"].values()), result["score"])
        self.assertIn("editorial_heuristic_not_demand_or_performance", result["score_type"])
        self.assertGreaterEqual(result["low_friction"], 0.0)

    def make_cycle(self, root: Path):
        cycle_id = "simulated-retention-cycle"
        project_dir = root / cycle_id
        project_dir.mkdir()
        script = ("Small talk isn't a test. Try one small shift. At a cafe, angle your "
                  "shoulders slightly while keeping your attention on the person. "
                  "Stay facing enough to listen and respond naturally. If it feels "
                  "comfortable, notice whether the moment feels less intense. "
                  "Ease is the point, not a trick.")
        script_path = project_dir / "script.txt"
        script_path.write_text(script, encoding="utf-8")
        final = project_dir / "final.mp4"
        final.write_bytes(b"simulated final mp4 bytes")
        passages = [
            "Small talk isn't a test. Try one",
            "small shift. At a cafe, angle your",
            "shoulders slightly while keeping your attention",
            "on the person. Stay facing enough to listen",
            "and respond naturally. If it feels",
            "comfortable, notice whether the moment feels less intense.",
            "Ease is the point, not a trick.",
        ]
        clips = []
        for index, passage in enumerate(passages):
            source = project_dir / f"clip{index}.mp4"
            source.write_bytes(b"simulated video source")
            clips.append({
                "path": str(source), "duration": 4.0, "scene": f"relevant human interaction beat {index}",
                "narration_text": passage,
                "visual_role": ("hook" if index == 0 else "payoff" if index == 6 else "explanation"),
                "motion": "slow_push" if index % 2 == 0 else "pan_left",
                "transition": "cut", "caption": [
                    "Small talk isn't a test", "Try one small shift", "Angle your shoulders",
                    "Stay attentive", "Listen and respond", "Notice the feeling", "Ease, not a trick",
                ][index],
                "caption_y_fraction": 0.64,
            })
        manifest = {
            "cycle_id": cycle_id, "selected_topic": "small talk and social behavior",
            "viewer_relevance": "Viewers recognize awkward conversations and want practical social skills.",
            "topic_evaluation": {
                "score": 80,
                "factors": {"curiosity_potential": 16, "audience_familiarity": 12,
                            "emotional_relevance": 12, "visual_storytelling": 12,
                            "shareability_discussion": 12, "niche_relevance": 8,
                            "researchability_reliability": 8},
                "weights": {"curiosity_potential": 20, "audience_familiarity": 15,
                            "emotional_relevance": 15, "visual_storytelling": 15,
                            "shareability_discussion": 15, "niche_relevance": 10,
                            "researchability_reliability": 10},
                "rationale": "Familiar, visual conversation scenario with a clear question and payoff.",
            },
            "script_path": str(script_path), "hook": "Small talk isn't a test.",
            "retention": {
                "hook_format": "contrarian", "hook": "Small talk isn't a test.",
                "hook_candidates": [
                    {"format": "contrarian", "line": "Small talk isn't a test.", "checks": {key: "clear and defensible" for key in ("clarity", "curiosity", "emotional_relevance", "credibility", "immediate_comprehension")}},
                    {"format": "climax", "line": "The pause changed everything.", "checks": {key: "clear and defensible" for key in ("clarity", "curiosity", "emotional_relevance", "credibility", "immediate_comprehension")}},
                    {"format": "goal_led", "line": "Make small talk feel easier.", "checks": {key: "clear and defensible" for key in ("clarity", "curiosity", "emotional_relevance", "credibility", "immediate_comprehension")}},
                    {"format": "listicle", "line": "One shift changes the tone.", "checks": {key: "clear and defensible" for key in ("clarity", "curiosity", "emotional_relevance", "credibility", "immediate_comprehension")}},
                    {"format": "target_audience_callout", "line": "If small talk feels awkward, try this.", "checks": {key: "clear and defensible" for key in ("clarity", "curiosity", "emotional_relevance", "credibility", "immediate_comprehension")}},
                ],
                "selected_hook_reason": "The direct contrarian line is immediately clear and makes a defensible promise.",
                "curiosity_gap": "Try one small shift.",
                "payoff": "Ease is the point, not a trick.",
                "replay_potential": "The final idea reframes the opening line and invites a quick replay.",
            },
            "clips": clips, "output": str(final), "artifact_sha256": hashlib.sha256(final.read_bytes()).hexdigest(),
            "publishing_metadata": {
                "title": "Why Small Talk Can Feel Like a Test #shorts #psychology",
                "description": (
                    "Small talk can feel awkward, but one small shift may make it easier. "
                    "Try staying engaged while softening your stance. "
                    + " ".join(CORE_DESCRIPTION_HASHTAGS)
                ),
                "tags": ["psychology", "small talk", "social skills", "conversation", "human behavior"],
            },
        }
        manifest_path = project_dir / "project.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        return manifest_path, final

    def fake_media(self, path, **kwargs):
        return {"path": str(Path(path).resolve()), "duration_s": 28.0,
                "width": 1080, "height": 1920, "video_codec": "h264",
                "audio_codec": "aac", "full_decode": True, "valid": True}

    def test_simulated_cycle_scores_evidence_and_binds_hash(self):
        with tempfile.TemporaryDirectory(dir=qc.CYCLES) as temp:
            manifest_path, video = self.make_cycle(Path(temp))
            report = qc.evaluate_manifest(manifest_path, media_validator=self.fake_media)
            self.assertTrue(report["passed"], report["errors"])
            self.assertGreaterEqual(report["score"], 80)
            self.assertEqual(report["artifact_sha256"], hashlib.sha256(video.read_bytes()).hexdigest())
            self.assertEqual(sum(report["rubric"].values()), report["score"])

    def test_invalid_pacing_or_caption_zone_fails_the_gate(self):
        with tempfile.TemporaryDirectory(dir=qc.CYCLES) as temp:
            manifest_path, _ = self.make_cycle(Path(temp))
            data = json.loads(manifest_path.read_text())
            data["clips"][1]["duration"] = 8.0
            data["clips"][2]["caption_y_fraction"] = 0.9
            manifest_path.write_text(json.dumps(data))
            report = qc.evaluate_manifest(manifest_path, media_validator=self.fake_media)
            self.assertFalse(report["passed"])
            self.assertTrue(any("visual_pacing" in item for item in report["errors"]))
            self.assertTrue(any("caption_safe_zone" in item for item in report["errors"]))

    def test_publish_artifact_validation_is_independent_of_qc_score(self):
        with tempfile.TemporaryDirectory(dir=qc.CYCLES) as temp:
            manifest_path, video = self.make_cycle(Path(temp))
            report = qc.evaluate_manifest(manifest_path, media_validator=self.fake_media)
            report_path = Path(report["manifest_path"]).parent / "retention_qc.json"
            qc.write_report(report, report_path)
            with patch.object(publish_youtube, "validate_media", return_value={"valid": True}):
                accepted = publish_youtube.validate_artifact(video, manifest_path)
            metadata = json.loads(manifest_path.read_text())["publishing_metadata"]
            publish_youtube.validate_publish_metadata(
                accepted, metadata["title"], metadata["description"], ",".join(metadata["tags"]),
            )
            with self.assertRaisesRegex(ValueError, "differs"):
                publish_youtube.validate_publish_metadata(
                    accepted, "Different title", metadata["description"], ",".join(metadata["tags"]),
                )
            report["score"] = 79
            qc.write_report(report, report_path)
            with patch.object(publish_youtube, "validate_media", return_value={"valid": True}):
                self.assertEqual(publish_youtube.validate_artifact(video, manifest_path)["cycle_id"],
                                 accepted["cycle_id"])
            report["passed"] = False
            report["score"] = 10
            qc.write_report(report, report_path)
            with patch.object(publish_youtube, "validate_media", return_value={"valid": True}):
                self.assertEqual(publish_youtube.validate_artifact(video, manifest_path)["cycle_id"],
                                 accepted["cycle_id"])

    def test_publish_entrypoint_acknowledges_failed_qc_and_calls_scheduler(self):
        with tempfile.TemporaryDirectory(dir=qc.CYCLES) as temp:
            manifest_path, video = self.make_cycle(Path(temp))
            manifest = json.loads(manifest_path.read_text())
            metadata = manifest["publishing_metadata"]
            argv = ["publish_youtube.py", str(video), metadata["title"],
                    "2026-11-20T09:00:00+05:45", metadata["description"],
                    ",".join(metadata["tags"]), str(manifest_path)]
            failed_qc = {
                "passed": False, "score": 79, "manifest_path": str(manifest_path),
                "output": str(video), "artifact_sha256": manifest["artifact_sha256"],
                "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
                "cycle_id": manifest["cycle_id"], "script_path": manifest["script_path"],
                "script_sha256": hashlib.sha256(Path(manifest["script_path"]).read_bytes()).hexdigest(),
                "media_validation": {"valid": True},
            }
            completed = subprocess.CompletedProcess(args=[], returncode=0)
            with patch.object(publish_youtube.sys, "argv", argv), \
                 patch.object(publish_youtube, "evaluate_manifest", return_value=failed_qc) as evaluate, \
                 patch.object(publish_youtube, "validate_media", return_value={"valid": True}), \
                 patch.object(publish_youtube, "write_report",
                              side_effect=lambda report, path: path.write_text(json.dumps(report))), \
                 patch.object(publish_youtube.subprocess, "run", return_value=completed) as scheduler, \
                 patch("sys.stdout", new_callable=io.StringIO), \
                 patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(publish_youtube.main(), 0)
            evaluate.assert_called_once_with(manifest_path)
            scheduler.assert_called_once()

    def test_publish_entrypoint_blocks_independent_media_integrity_failure(self):
        with tempfile.TemporaryDirectory(dir=qc.CYCLES) as temp:
            manifest_path, video = self.make_cycle(Path(temp))
            manifest = json.loads(manifest_path.read_text())
            metadata = manifest["publishing_metadata"]
            argv = ["publish_youtube.py", str(video), metadata["title"],
                    "2026-11-20T09:00:00+05:45", metadata["description"],
                    ",".join(metadata["tags"]), str(manifest_path)]
            invalid_media_qc = {
                "passed": False, "score": 79, "manifest_path": str(manifest_path),
                "output": str(video), "artifact_sha256": manifest["artifact_sha256"],
                "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
                "cycle_id": manifest["cycle_id"], "script_path": manifest["script_path"],
                "script_sha256": hashlib.sha256(Path(manifest["script_path"]).read_bytes()).hexdigest(),
                "media_validation": {"valid": False},
            }
            with patch.object(publish_youtube.sys, "argv", argv), \
                 patch.object(publish_youtube, "evaluate_manifest", return_value=invalid_media_qc), \
                 patch.object(publish_youtube, "validate_media", return_value={"valid": False}), \
                 patch.object(publish_youtube, "write_report",
                              side_effect=lambda report, path: path.write_text(json.dumps(report))), \
                 patch.object(publish_youtube.subprocess, "run") as scheduler, \
                 patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(publish_youtube.main(), 2)
            scheduler.assert_not_called()

    def test_publish_entrypoint_blocks_canonical_manifest_hash_mismatch(self):
        with tempfile.TemporaryDirectory(dir=qc.CYCLES) as temp:
            manifest_path, video = self.make_cycle(Path(temp))
            manifest = json.loads(manifest_path.read_text())
            manifest["artifact_sha256"] = "0" * 64
            manifest_path.write_text(json.dumps(manifest))
            metadata = manifest["publishing_metadata"]
            argv = ["publish_youtube.py", str(video), metadata["title"],
                    "2026-11-20T09:00:00+05:45", metadata["description"],
                    ",".join(metadata["tags"]), str(manifest_path)]
            with patch.object(publish_youtube.sys, "argv", argv), \
                 patch.object(publish_youtube.subprocess, "run") as scheduler, \
                 patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(publish_youtube.main(), 2)
            scheduler.assert_not_called()

    def test_passed_gate_calls_only_the_shared_scheduler(self):
        with tempfile.TemporaryDirectory(dir=qc.CYCLES) as temp:
            manifest_path, video = self.make_cycle(Path(temp))
            manifest = json.loads(manifest_path.read_text())
            metadata = manifest["publishing_metadata"]
            argv = ["publish_youtube.py", str(video), metadata["title"],
                    "2026-11-20T09:00:00+05:45", metadata["description"],
                    ",".join(metadata["tags"]), str(manifest_path)]
            passing_qc = qc.evaluate_manifest(manifest_path, media_validator=self.fake_media)
            completed = subprocess.CompletedProcess(args=[], returncode=0)
            with patch.object(publish_youtube.sys, "argv", argv), \
                 patch.object(publish_youtube, "evaluate_manifest", return_value=passing_qc), \
                 patch.object(publish_youtube, "validate_media", return_value={"valid": True}), \
                 patch.object(publish_youtube, "write_report",
                              side_effect=lambda report, path: path.write_text(json.dumps(report))), \
                 patch.object(publish_youtube.subprocess, "run", return_value=completed) as scheduler, \
                 patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(publish_youtube.main(), 0)
            scheduler.assert_called_once()
            self.assertEqual(scheduler.call_args.args[0][1], str(publish_youtube.SCHEDULER_SCRIPT))

    def test_caption_filter_enforces_shorts_safe_band(self):
        self.assertIn("y=h*0.640", build_caption_filter("Safe caption", "normal", False))
        with self.assertRaisesRegex(ValueError, "safe zone"):
            build_caption_filter("Unsafe caption", "normal", False, 0.8)


if __name__ == "__main__":
    unittest.main()
