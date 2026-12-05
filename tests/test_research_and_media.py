import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import seo_optimizer
import agent_runtime
import orchestrator
from topic_selector import select_topic
from research import daily_trend_manager as trends
from audio.audio_director import choose_music
from production.media_validation import validate_media
from production import footage_search


class RetiredResearchAdapterTests(unittest.TestCase):
    def test_vidiq_compatibility_adapter_performs_no_research(self):
        import vidiq_analysis
        result = vidiq_analysis.run_analysis("ignored")
        self.assertEqual(result["status"], "retired")
        self.assertEqual(result["results"], [])


class AgentRuntimeTests(unittest.TestCase):
    def test_agent_retries_transient_provider_error(self):
        response = type("Response", (), {
            "raise_for_status": lambda self: None,
            "json": lambda self: {"choices": [{"message": {"content": "response"}}]},
        })()
        with patch.dict("os.environ", {"NVIDIA_API_KEY": "test-key"}), \
             patch.object(agent_runtime.requests, "post",
                          side_effect=[agent_runtime.requests.Timeout("temporary"), response]) as post, \
             patch.object(agent_runtime.time, "sleep") as sleep:
            result = agent_runtime.run_agent("test prompt")

        self.assertEqual(result, "response")
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_agent_records_provider_failure_after_retry_limit(self):
        with patch.dict("os.environ", {"NVIDIA_API_KEY": "test-key"}), \
             patch.object(agent_runtime.requests, "post",
                          side_effect=agent_runtime.requests.ConnectionError("network unavailable")) as post, \
             patch.object(agent_runtime.time, "sleep"):
            result = agent_runtime.run_agent("test prompt")

        self.assertIsNone(result)
        self.assertEqual(post.call_count, agent_runtime.PROVIDER_ATTEMPTS)
        self.assertIn("network unavailable", agent_runtime.LAST_AGENT_ERROR)

    def test_orchestrator_records_agent_failure_reason(self):
        with patch.object(agent_runtime, "run_agent", return_value=None), \
             patch.object(agent_runtime, "LAST_AGENT_ERROR", "HTTPError: 429"), \
             patch.object(orchestrator, "activity") as activity, \
             patch.object(orchestrator, "log") as log:
            self.assertIsNone(orchestrator.run_hermes("test prompt"))

        self.assertEqual(activity.call_args_list[-1].kwargs["error"], "HTTPError: 429")
        log.assert_called_with("AI_AGENT_STATUS=FAILED; HTTPError: 429")

    def test_agent_can_run_pexels_downloader_with_scene_terms(self):
        with patch.object(agent_runtime.subprocess, "run") as run:
            run.return_value = type("Result", (), {
                "returncode": 0, "stdout": "PEXELS_DOWNLOADED_CLIP=/workspace/clip.mp4",
                "stderr": "",
            })()
            result = agent_runtime._run_command([
                "python3", "production/pexels_downloader.py", "adult", "couple", "conversation",
            ])

        self.assertEqual(result["exit_code"], 0)
        self.assertIn("PEXELS_DOWNLOADED_CLIP=", result["stdout"])
        self.assertEqual(run.call_args.kwargs["timeout"], 180)
        self.assertEqual(run.call_args.args[0][-3:], ["adult", "couple", "conversation"])


class FootageFallbackTests(unittest.TestCase):
    def test_search_ignores_catalog_entries_for_missing_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            catalog = root / "catalog.json"
            catalog.write_text(json.dumps({
                "missing": {
                    "path": str(root / "missing.mp4"), "filename": "argument",
                    "width": 1080, "height": 1920, "orientation": "portrait",
                    "duration": 8, "tags": ["argument"],
                },
            }))
            from contextlib import redirect_stdout
            from io import StringIO
            output = StringIO()
            with patch.object(footage_search, "CATALOG", catalog), redirect_stdout(output):
                footage_search.search("argument")

        self.assertIn("FOOTAGE_RESULTS=0", output.getvalue())

    def test_stale_storyboard_paths_use_verified_local_portrait_clips(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            footage = root / "footage"
            footage.mkdir()
            candidates = [footage / "one.mp4", footage / "two.mp4"]
            for path in candidates:
                path.write_bytes(b"test clip")
            project = {"clips": [
                {"path": str(root / "missing-one.mp4")},
                {"path": str(root / "missing-two.mp4")},
                {"path": str(root / "missing-three.mp4")},
            ]}
            with patch.object(orchestrator, "WORKSPACE", root), \
                 patch.object(orchestrator, "probe_footage",
                              return_value=(12.0, 1080, 1920, "vertical")):
                replacements = orchestrator._repair_unavailable_footage(
                    project, root / "project.json"
                )
                self.assertEqual(len(replacements), 3)
                self.assertTrue(all(Path(clip["path"]).is_file() for clip in project["clips"]))
                self.assertEqual(
                    [Path(clip["path"]).name for clip in project["clips"]],
                    ["one.mp4", "two.mp4", "one.mp4"],
                )


class VideoDurationLimitTests(unittest.TestCase):
    def test_rendered_video_must_not_exceed_fifteen_seconds(self):
        with patch.object(orchestrator, "probe_footage", return_value=(15.0, 1080, 1920, "vertical")):
            self.assertEqual(orchestrator._validate_rendered_duration("video.mp4"), 15.0)

        with patch.object(orchestrator, "probe_footage", return_value=(15.01, 1080, 1920, "vertical")):
            with self.assertRaisesRegex(ValueError, "maximum is 15.0s"):
                orchestrator._validate_rendered_duration("video.mp4")

    def test_unmeasurable_rendered_duration_is_rejected(self):
        with patch.object(orchestrator, "probe_footage", return_value=(0.0, 0, 0, "unknown")):
            with self.assertRaisesRegex(ValueError, "could not determine"):
                orchestrator._validate_rendered_duration("video.mp4")


class SEOAndTopicTests(unittest.TestCase):
    def test_metadata_compatibility_generates_no_candidates(self):
        def forbidden_client(*args, **kwargs):
            raise AssertionError("legacy clients must not be called for metadata")
        result = seo_optimizer.generate_seo_metadata(
            Path("unused.mp4"), "Why People Over-Explain",
            "People over-explain when they feel uncertain. This pattern changes conversations. #psychology #relationships #communication",
            ["over explaining", "psychology", "relationships", "communication", "dating"],
            vidiq_client=forbidden_client,
        )
        self.assertEqual(result["title"], "Why People Over-Explain")
        self.assertEqual(result["optimization_source"], "caller_authored_content_passthrough")
        self.assertNotIn("title_candidates", result)

    def test_topic_estimate_uses_editorial_fallback_without_performance_claims(self):
        result = select_topic({"status": "unavailable"}, learning_state={})
        self.assertFalse(result["creator_evidence_available"])
        self.assertIn("not search volume", result["performance_semantics"])
        self.assertTrue(result["selected_topic"])

    def test_topic_selector_uses_creator_evidence_and_exposes_weighted_score(self):
        intelligence = {
            "status": "fresh", "videos": [{"video_id": "v1", "title": "Awkward silence changes conversation"}],
            "topic_clusters": [{"cluster_id": "communication",
                "original_angle_seed": "Why small pauses can change the feeling of a conversation",
                "distinct_approved_channels": 3, "median_creator_relative_percentile": 80,
                "video_ids": ["v1"], "emerging_topic_signal": True, "confidence": "moderate"}],
        }
        result = select_topic(intelligence, topics_history_path=Path("/does/not/exist"))
        selected = result["ranked_candidates"][0]
        expected = 0.70 * selected["editorial_score"]["score"] + 0.30 * selected["creator_evidence"]["score"]
        self.assertAlmostEqual(selected["combined_score_before_duplicate_penalty"], expected, places=2)
        self.assertEqual(result["selected_topic"], selected["topic"])
        self.assertNotIn("vidiq_status", result)

    def test_topic_history_file_applies_existing_exact_and_similarity_penalties(self):
        topic = "Why delayed replies can feel like rejection"
        intelligence = {"status": "unavailable"}
        with tempfile.TemporaryDirectory() as temp:
            history = Path(temp) / "topics_used.json"
            history.write_text(json.dumps([topic]))
            from topic_selector import _fallback_row
            exact_candidate = _fallback_row(topic, "communication", {topic.casefold()}, [])
            self.assertEqual(exact_candidate["duplicate_penalty"], -100.0)
            history.write_text(json.dumps(["Why delayed replies can feel like rejection today"]))
            similar_candidate = _fallback_row(topic, "communication", {"why delayed replies can feel like rejection today"}, [])
            self.assertEqual(similar_candidate["duplicate_penalty"], -40.0)

    def test_topic_selector_prefers_unseen_topics_without_blocking_repeats(self):
        with tempfile.TemporaryDirectory() as temp:
            history = Path(temp) / "topics_used.json"
            history.write_text(json.dumps([topic for topic, _ in __import__(
                "topic_selector").FALLBACK_CANDIDATES]))
            result = select_topic({"status": "unavailable"}, topics_history_path=history)
            self.assertTrue(result["selected_topic"])
            self.assertTrue(next(row for row in result["ranked_candidates"]
                                 if row["topic"] == result["selected_topic"])["topic_is_new"])
            history.write_text(json.dumps([row["topic"] for row in result["ranked_candidates"]]))
            # Even a fully exhausted preference pool still yields a topic.
            exhausted = select_topic({"status": "unavailable"}, topics_history_path=history)
            self.assertTrue(exhausted["selected_topic"])

    def test_selector_rejects_off_niche_topics_and_creator_title_copy(self):
        from topic_selector import is_minddecoded_topic
        self.assertFalse(is_minddecoded_topic("Facts about capital cities", "communication"))
        self.assertFalse(is_minddecoded_topic("Random health facts", "communication"))
        self.assertFalse(is_minddecoded_topic("Celebrity trivia", "relationships"))
        exact_seed = "Why small pauses can change the feeling of a conversation"
        intelligence = {"status": "fresh", "videos": [{"video_id": "v1", "title": exact_seed}],
            "topic_clusters": [{"cluster_id": "communication", "original_angle_seed": exact_seed,
                "distinct_approved_channels": 1, "video_ids": ["v1"]}]}
        result = select_topic(intelligence, topics_history_path=Path("/does/not/exist"))
        self.assertNotIn(exact_seed, [row["topic"] for row in result["ranked_candidates"]])


class DailyTrendTests(unittest.TestCase):
    def test_failed_collection_is_not_retried_same_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attempts = []
            with patch.object(trends, "APIFY_DIR", root), \
                 patch.object(trends, "SELECTION_FILE", root / "daily_selection.json"), \
                 patch.object(trends, "local_date", return_value="2026-11-10"), \
                 patch.object(trends, "collect_apify", side_effect=lambda: (attempts.append(1), (_ for _ in ()).throw(RuntimeError("mock unavailable")))):
                self.assertEqual(trends.main(), 1)
                self.assertEqual(trends.main(), 0)
            self.assertEqual(len(attempts), 1)
            saved = json.loads((root / "daily_selection.json").read_text())
            self.assertEqual(saved["status"], "collection_failed")

    def test_snapshot_tracks_chart_date_freshness_and_rights(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = {
                "collected_at": "2026-11-10T10:00:00+05:45",
                "records": [{
                    "title": "Daily sound", "soundUrl": "https://example.invalid/sound",
                    "chartDate": "2026-11-08", "usageChangePercent": 0,
                    "topShorts": [{"title": "Why do you love people?"}],
                }],
            }
            (root / "2026-11-10_global_daily.json").write_text(json.dumps(snapshot))
            with patch.object(trends, "APIFY_DIR", root), \
                 patch.object(trends, "SELECTION_FILE", root / "daily_selection.json"), \
                 patch.object(trends, "local_date", return_value="2026-11-10"):
                self.assertEqual(trends.main(), 0)
            saved = json.loads((root / "daily_selection.json").read_text())
            self.assertEqual(saved["original_chart_date"], "2026-11-08")
            self.assertEqual(saved["freshness"], "stale")
            self.assertFalse(saved["usage_rights_verified"])


class MusicSelectionTests(unittest.TestCase):
    def test_local_track_selection_does_not_use_license_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "fake.mp3"
            audio.write_bytes(b"simulated audio bytes")
            catalog = Path(tmp) / "music_catalog.json"
            catalog.write_text(json.dumps({"tracks": [{"path": str(audio), "mood": "cinematic",
                                                       "energy": 0.4, "license_status": "unverified"}]}))
            selected = choose_music({"mood": "cinematic", "energy": 0.4},
                                    catalog_path=catalog, audio_root=tmp)
            self.assertEqual(selected["path"], str(audio))


class MediaValidationTests(unittest.TestCase):
    def fake_runner(self, width=1080, height=1920, decode_ok=True, silence=""):
        def runner(args, **kwargs):
            if args[0] == "ffprobe":
                payload = {"format": {"duration": "25.0"}, "streams": [
                    {"codec_type": "video", "codec_name": "h264", "width": width,
                     "height": height, "start_time": "0", "duration": "25"},
                    {"codec_type": "audio", "codec_name": "aac", "start_time": "0", "duration": "25"},
                ]}
                return type("Result", (), {"returncode": 0, "stdout": json.dumps(payload), "stderr": ""})()
            if any("blackdetect" in str(arg) for arg in args):
                return type("Result", (), {"returncode": 0, "stdout": "", "stderr": silence})()
            return type("Result", (), {"returncode": 0 if decode_ok else 1, "stdout": "", "stderr": "decode failed"})()
        return runner

    def test_valid_fake_media_passes_all_media_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "fake.mp4"
            media.write_bytes(b"x" * 2048)
            result = validate_media(media, runner=self.fake_runner())
        self.assertEqual(result["width"], 1080)
        self.assertTrue(result["full_decode"])

    def test_invalid_dimensions_corruption_and_silence_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "fake.mp4"
            media.write_bytes(b"x" * 2048)
            with self.assertRaises(ValueError):
                validate_media(media, runner=self.fake_runner(width=720, height=1280))
            with self.assertRaises(ValueError):
                validate_media(media, runner=self.fake_runner(decode_ok=False))
            with self.assertRaises(ValueError):
                validate_media(media, runner=self.fake_runner(silence="silence_start:1 silence_duration:2.2"))


if __name__ == "__main__":
    unittest.main()
