import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from research import creator_intelligence as ci
from learning import update_learning


class CreatorRegistryAndMetadataTests(unittest.TestCase):
    def test_legacy_research_entrypoints_are_retired(self):
        from research import creator_observer, creator_script_learner
        with patch("builtins.print") as printed:
            self.assertFalse(creator_observer.main())
            creator_script_learner.main()
        messages = " ".join(str(call.args[0]) for call in printed.call_args_list)
        self.assertIn("RETIRED", messages)
        self.assertIn("not part of Creator Intelligence", messages)

    def test_empty_registry_is_valid_and_never_imports_candidates(self):
        self.assertEqual(ci.validate_registry({"schema_version": 1, "channels": []}), [])

    def test_only_manually_approved_enabled_channels_are_returned(self):
        rows = [
            {"channel_id": "UC" + "a" * 22, "approved": True, "enabled": True},
            {"channel_id": "UC" + "b" * 22, "approved": False, "enabled": True},
            {"channel_id": "UC" + "c" * 22, "approved": True, "enabled": False},
        ]
        approved = ci.validate_registry({"schema_version": 1, "channels": rows})
        self.assertEqual([row["channel_id"] for row in approved], ["UC" + "a" * 22])

    def test_refresh_invokes_extractor_only_for_approved_registry_entries(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ids = ["UC" + "a" * 22, "UC" + "b" * 22]
            registry = root / "registry.json"
            registry.write_text(json.dumps({"schema_version": 1, "channels": [
                {"channel_id": ids[0], "approved": True},
                {"channel_id": ids[1], "approved": False},
            ]}))
            extractor = Mock(return_value={"channel_id": ids[0], "channel_name": "approved",
                                           "videos": [{"video_id": "v1", "title": "Awkward conversation",
                                                       "view_count": 10, "shorts_tab_member": True}]})
            result = ci.refresh_creator_intelligence(registry_path=registry, cache_path=root / "cache.json",
                extractor=extractor, now=datetime(2026, 11, 14, tzinfo=timezone.utc))
        extractor.assert_called_once()
        self.assertEqual(extractor.call_args.args[0]["channel_id"], ids[0])
        self.assertEqual(result["status"], "fresh")

    def test_invalid_approved_id_and_duplicate_approved_id_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid channel_id"):
            ci.validate_registry({"schema_version": 1, "channels": [
                {"channel_id": "not-a-channel", "approved": True},
            ]})
        channel_id = "UC" + "a" * 22
        with self.assertRaisesRegex(ValueError, "duplicate"):
            ci.validate_registry({"schema_version": 1, "channels": [
                {"channel_id": channel_id, "approved": True},
                {"channel_id": channel_id, "approved": True},
            ]})

    def test_metadata_normalization_keeps_missing_values_null_and_drops_extra_fields(self):
        channel = {"channel_id": "UC" + "a" * 22, "channel_name": "Creator"}
        normalized = ci.normalize_video({
            "id": "video123", "title": "Why silence feels awkward", "description": "must not persist",
            "view_count": None, "duration": None, "shorts_tab_member": True,
        }, channel, datetime(2026, 11, 14, tzinfo=timezone.utc))
        self.assertIsNone(normalized["view_count"])
        self.assertIsNone(normalized["duration_seconds"])
        self.assertIsNone(normalized["published_at"])
        self.assertEqual(normalized["shorts_classification"], "shorts_tab")
        self.assertNotIn("description", normalized)
        self.assertNotIn("subtitles", normalized)
        self.assertNotIn("transcript", normalized)

    def test_numeric_publication_timestamp_is_normalized(self):
        channel = {"channel_id": "UC" + "a" * 22}
        normalized = ci.normalize_video({"video_id": "video123", "title": "Social cue",
                                          "timestamp": 1794614400}, channel,
                                        datetime(2026, 11, 14, tzinfo=timezone.utc))
        self.assertTrue(normalized["published_at"].endswith("Z"))

    def test_unlisted_video_has_unknown_shorts_classification(self):
        channel = {"channel_id": "UC" + "a" * 22}
        normalized = ci.normalize_video({"video_id": "video123", "title": "Social cue"}, channel,
                                        datetime.now(timezone.utc))
        self.assertEqual(normalized["shorts_classification"], "unknown")
        self.assertEqual(normalized["shorts_evidence"], [])

    def test_duration_only_short_classification_is_marked_as_inferred(self):
        channel = {"channel_id": "UC" + "a" * 22}
        normalized = ci.normalize_video({"video_id": "video123", "title": "Social cue", "duration": 120},
                                        channel, datetime.now(timezone.utc))
        self.assertEqual(normalized["shorts_classification"], "likely_short")
        self.assertIn("inference", normalized["shorts_evidence"][0])

    def test_collector_uses_hermes_python_and_no_download_or_subtitle_options(self):
        channel = {"channel_id": "UC" + "a" * 22,
                   "channel_url": "https://www.youtube.com/channel/UC" + "a" * 22}
        completed = Mock(returncode=0, stdout=json.dumps({"channel_id": channel["channel_id"], "videos": []}), stderr="")
        runner = Mock(return_value=completed)
        ci.extract_channel_metadata(channel, runner=runner, hermes_python="/mock/hermes-python")
        argv = runner.call_args.args[0]
        self.assertEqual(argv[0], "/mock/hermes-python")
        bridge = argv[2]
        self.assertIn('"skip_download": True', bridge)
        self.assertIn('"writesubtitles": False', bridge)
        self.assertIn('"writeautomaticsub": False', bridge)
        self.assertNotIn("fetch_transcript", bridge)
        self.assertNotIn('"watch?v="', bridge)
        self.assertEqual(runner.call_args.kwargs["check"], False)


class CreatorIntelligenceAnalysisTests(unittest.TestCase):
    def video(self, channel, video_id, title, days_old, views, observed_days=7, current_views=None):
        published = datetime(2026, 11, 14, tzinfo=timezone.utc) - timedelta(days=days_old)
        snapshot_end = datetime(2026, 11, 14, tzinfo=timezone.utc)
        snapshots = []
        if current_views is not None:
            snapshots = [
                {"observed_at": (snapshot_end - timedelta(days=observed_days)).isoformat(), "view_count": views},
                {"observed_at": snapshot_end.isoformat(), "view_count": current_views},
            ]
        return {
            "channel_id": channel, "video_id": video_id, "title": title,
            "published_at": published.isoformat(), "view_count": current_views if current_views is not None else views,
            "duration_seconds": 30, "shorts_classification": "shorts_tab",
            "view_snapshots": snapshots,
        }

    def test_age_normalized_velocity_uses_snapshots_when_available(self):
        now = datetime(2026, 11, 14, tzinfo=timezone.utc)
        video = self.video("UC" + "a" * 22, "v1", "Awkward silence in conversation", 10,
                           1000, observed_days=5, current_views=2000)
        result = ci.build_intelligence([video], now=now)
        normalized = result["videos"][0]
        self.assertEqual(normalized["age_normalization_method"], "snapshot_delta")
        self.assertEqual(normalized["age_normalized_views_per_day"], 200.0)

    def test_creator_percentile_uses_only_same_channel_comparable_videos(self):
        now = datetime(2026, 11, 14, tzinfo=timezone.utc)
        creator_a = "UC" + "a" * 22
        creator_b = "UC" + "b" * 22
        videos = [
            self.video(creator_a, f"a{i}", "Awkward conversation silence", 10, views,
                       current_views=views + delta)
            for i, (views, delta) in enumerate([(100, 10), (200, 20), (300, 30), (400, 1000)])
        ]
        videos.append(self.video(creator_a, "a_old", "Awkward conversation silence", 45, 500,
                                 current_views=1_000_000))
        videos.append(self.video(creator_b, "b1", "Awkward conversation silence", 10, 10_000_000,
                                 current_views=20_000_000))
        result = ci.build_intelligence(videos, now=now)
        scored = {video["video_id"]: video for video in result["videos"]}
        self.assertEqual(scored["a3"]["comparable_video_count"], 3)
        self.assertEqual(scored["a_old"]["comparable_video_count"], 0)
        self.assertEqual(scored["b1"]["comparable_video_count"], 0)
        self.assertIsNone(scored["b1"]["creator_relative_percentile"])

    def test_topic_recurrence_counts_distinct_channels_and_emerging_window(self):
        now = datetime(2026, 11, 14, tzinfo=timezone.utc)
        videos = [
            self.video("UC" + "a" * 22, "a1", "Why awkward silence changes a conversation", 2, 500),
            self.video("UC" + "a" * 22, "a2", "Awkward silence in conversation", 3, 600),
            self.video("UC" + "b" * 22, "b1", "Why silence feels awkward in conversations", 5, 700),
        ]
        result = ci.build_intelligence(videos, now=now)
        cluster = next(item for item in result["topic_clusters"] if item["cluster_id"] == "communication")
        self.assertEqual(cluster["distinct_approved_channels"], 2)
        self.assertEqual(cluster["recent_distinct_channels_14d"], 2)
        self.assertTrue(cluster["emerging_topic_signal"])

    def test_rate_normalization_does_not_use_raw_cross_creator_views(self):
        now = datetime(2026, 11, 14, tzinfo=timezone.utc)
        videos = [
            self.video("UC" + "a" * 22, f"a{i}", "Awkward conversation silence", 10, i * 100,
                       current_views=i * 100 + i * 10)
            for i in range(1, 5)
        ] + [self.video("UC" + "b" * 22, "b1", "Awkward conversation silence", 10, 1_000_000,
                        current_views=2_000_000)]
        result = ci.build_intelligence(videos, now=now)
        cluster = next(item for item in result["topic_clusters"] if item["cluster_id"] == "communication")
        self.assertEqual(cluster["distinct_approved_channels"], 2)
        self.assertIsNotNone(cluster["median_creator_relative_percentile"])
        self.assertIn("not_search_volume", result["performance_semantics"])

    def test_refresh_without_registry_or_network_returns_fallback_status(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = root / "registry.json"
            registry.write_text(json.dumps({"schema_version": 1, "channels": []}))
            result = ci.refresh_creator_intelligence(registry_path=registry, cache_path=root / "cache.json")
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["reason"], "no_approved_channels")

    def test_removed_channels_are_not_served_from_a_fresh_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = root / "registry.json"
            registry.write_text(json.dumps({"schema_version": 1, "channels": []}))
            cache = root / "cache.json"
            cache.write_text(json.dumps({"collected_at": datetime.now(timezone.utc).isoformat(),
                "registry_channel_ids": ["UC" + "a" * 22],
                "channels": [{"channel_id": "UC" + "a" * 22}],
                "videos": [{"channel_id": "UC" + "a" * 22, "video_id": "former"}],
                "topic_clusters": [{"cluster_id": "communication"}]}))
            result = ci.refresh_creator_intelligence(registry_path=registry, cache_path=cache)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["videos"], [])

    def test_refresh_failure_returns_stale_cache_without_losing_it(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = root / "registry.json"
            channel_id = "UC" + "a" * 22
            registry.write_text(json.dumps({"schema_version": 1, "channels": [
                {"channel_id": channel_id, "approved": True},
            ]}))
            cache = root / "cache.json"
            cache.write_text(json.dumps({"collected_at": "2020-01-01T00:00:00Z",
                                         "registry_channel_ids": [channel_id],
                                         "videos": [{"channel_id": channel_id, "video_id": "old"}],
                                         "topic_clusters": []}))
            result = ci.refresh_creator_intelligence(registry_path=registry, cache_path=cache,
                force=True, extractor=Mock(side_effect=RuntimeError("rate limited")))
            self.assertEqual(result["status"], "stale")
            self.assertEqual(result["videos"][0]["video_id"], "old")
            self.assertEqual(json.loads(cache.read_text())["videos"][0]["video_id"], "old")

    def test_learning_merge_preserves_existing_files_and_does_not_refresh_analytics(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            memory = root / "performance_memory.json"
            history = root / "topics_used.json"
            memory.write_text(json.dumps({"videos": [{"video_id": "historic"}], "custom": "preserve"}))
            history.write_text(json.dumps(["Existing topic", "Another topic"]))
            with patch.object(update_learning, "MEMORY", memory), \
                 patch.object(update_learning, "TOPIC_HISTORY", history), \
                 patch.object(update_learning, "get_basic_analytics",
                              side_effect=AssertionError("merge-only path must not refresh analytics")):
                update_learning.persist_creator_topic_summary(
                    creator_summary={"status": "fresh", "topic_clusters": []},
                    topic_summary={"selected_topic": "New social topic", "ranked_candidates": []},
                    topic_history_append="New social topic",
                )
            saved_memory = json.loads(memory.read_text())
            saved_history = json.loads(history.read_text())
        self.assertEqual(saved_memory["custom"], "preserve")
        self.assertEqual(saved_memory["videos"][0]["video_id"], "historic")
        self.assertEqual(saved_memory["creator_intelligence_summary"]["status"], "fresh")
        self.assertEqual(saved_memory["last_topic_selection"]["selected_topic"], "New social topic")
        self.assertEqual(saved_history, ["Existing topic", "Another topic", "New social topic"])


if __name__ == "__main__":
    unittest.main()
