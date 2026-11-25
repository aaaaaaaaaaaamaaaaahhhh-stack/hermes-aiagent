import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import continuous_agent
import orchestrator


class SimplifiedWakeTests(unittest.TestCase):
    def setUp(self):
        self.config = {"enabled": True, "timezone": "Asia/Kathmandu",
                       "active_start": "00:00", "active_end": "23:59",
                       "minimum_buffer": 6, "buffer_target": 6,
                       "maximum_buffer": 9, "target_uploads_per_day": 1}

    def test_sufficient_buffer_exits_without_model_or_subprocess_calls(self):
        with patch.object(continuous_agent, "load_config", return_value=self.config), \
             patch.object(continuous_agent, "is_active_hours", return_value=True), \
             patch.object(continuous_agent, "get_buffer_count", return_value=6), \
             patch.object(continuous_agent.subprocess, "run") as run, \
             patch.object(continuous_agent, "log"), \
             contextlib.redirect_stdout(io.StringIO()):
            continuous_agent.main()
        run.assert_not_called()

    def test_low_buffer_hands_off_once_to_existing_orchestrator(self):
        result = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with patch.object(continuous_agent, "load_config", return_value=self.config), \
             patch.object(continuous_agent, "is_active_hours", return_value=True), \
             patch.object(continuous_agent, "get_buffer_count", return_value=4), \
             patch.object(continuous_agent.subprocess, "run", return_value=result) as run, \
             patch.object(continuous_agent, "log"), \
             contextlib.redirect_stdout(io.StringIO()):
            continuous_agent.main()
        run.assert_called_once()
        args = run.call_args.args[0]
        self.assertEqual(args[-1], "--fill-buffer")
        self.assertNotIn("creator_observer.py", args)
        self.assertNotIn("creator_script_learner.py", args)

    def test_orchestrator_uses_curated_research_without_script_learner(self):
        observed = {"status": "fresh", "channels": [], "videos": [], "topic_clusters": []}
        with patch.object(orchestrator, "log"), \
             patch.object(orchestrator, "_refresh_creator_intelligence", return_value=observed) as refresh, \
             patch.object(orchestrator, "activity"), \
             patch.object(orchestrator.subprocess, "run") as run:
            self.assertEqual(orchestrator.refresh_creator_intelligence(), observed)
            self.assertIsNone(orchestrator.refresh_self_learning())
        refresh.assert_called_once_with()
        run.assert_not_called()

    def test_stored_analytics_context_is_read_only_and_does_not_invent_swipe_data(self):
        with tempfile.TemporaryDirectory() as temp:
            learning = Path(temp) / "learning"
            learning.mkdir()
            (learning / "performance_memory.json").write_text(json.dumps({
                "updated_at": "2026-11-10T10:00:00",
                "videos": [{"title": "Texting and attention", "views": 800, "analytics": {
                    "views": 800, "averageViewPercentage": 87.5,
                    "averageViewDuration": 22, "engagedViews": 700,
                }}],
            }))
            with patch.object(orchestrator, "BASE_DIR", Path(temp)):
                context = orchestrator.load_self_learning_context()
        self.assertEqual(context["status"], "available")
        self.assertEqual(context["videos"][0]["average_percentage_viewed"], 87.5)
        self.assertEqual(context["viewed_vs_swiped_away"], "unavailable_in_stored_analytics")

    def test_strategy_context_uses_selected_topic_result_and_stored_analytics(self):
        topic = {"selected_topic": "everyday social behavior", "ranked_candidates": []}
        analytics = {"status": "unavailable"}
        creator = {"status": "fresh", "collected_at": "2026-11-14T00:00:00Z",
                   "videos": [{"title": "creator title must not reach model"}],
                   "topic_clusters": [{"cluster_id": "communication", "topic_pattern": "communication",
                       "original_angle_seed": "Original angle", "distinct_approved_channels": 2,
                       "video_ids": ["v1"]}]}
        context = orchestrator.build_strategy_context(topic, analytics, creator)
        self.assertEqual(context["current_cycle_topic_decision"], topic)
        self.assertEqual(context["stored_youtube_analytics"], analytics)
        self.assertEqual(context["curated_creator_intelligence"]["topic_patterns"][0]["cluster_id"], "communication")
        self.assertNotIn("creator title must not reach model", json.dumps(context))

    def test_creator_research_uses_metadata_observer_and_never_script_learner(self):
        observed = {"status": "fresh", "channels": [], "videos": [], "topic_clusters": []}
        with patch.object(orchestrator, "_refresh_creator_intelligence", return_value=observed) as refresh, \
             patch.object(orchestrator, "activity"):
            result = orchestrator.refresh_creator_intelligence()
        refresh.assert_called_once_with()
        self.assertEqual(result, observed)

    def test_active_orchestration_has_no_vidiq_or_topic_demand_contract(self):
        source = Path(orchestrator.__file__).read_text(encoding="utf-8").casefold()
        self.assertNotIn("vidiq", source)
        self.assertNotIn("topic_demand", source)
        self.assertIn("curated_creator_intelligence", source)
        self.assertIn("authoritative selector decision", source)


if __name__ == "__main__":
    unittest.main()
