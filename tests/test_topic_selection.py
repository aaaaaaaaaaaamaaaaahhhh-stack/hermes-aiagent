import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import topic_selector


class RandomTopicSelectionTests(unittest.TestCase):
    @staticmethod
    def candidate(topic, emerging=False):
        return {
            "topic": topic,
            "theme": "communication",
            "category": "communication",
            "source": "curated_creator_intelligence",
            "cluster": {
                "distinct_approved_channels": 2,
                "emerging_topic_signal": emerging,
                "confidence": "moderate",
            },
            "max_creator_title_similarity": 0.0,
        }

    def select_candidates(self, candidates, **kwargs):
        intelligence = {"status": "fresh"}
        with patch.object(topic_selector, "_candidate_rows", return_value=candidates):
            return topic_selector.select_topic(
                intelligence, topics_history_path=kwargs.pop("history_path"), **kwargs,
            )

    def test_randomly_selects_from_emerging_topics_without_scoring_candidates(self):
        candidates = [
            self.candidate("Awkward chat pause: smooth save or total flop?", emerging=True),
            self.candidate("Tiny argument: dramatic reaction or calm comeback?", emerging=True),
            self.candidate("Seen-message challenge: reply now or leave on read?"),
        ]
        with tempfile.TemporaryDirectory() as temp:
            history = Path(temp) / "topics_used.json"
            history.write_text("[]", encoding="utf-8")
            with patch.object(topic_selector.random, "choice", side_effect=lambda pool: pool[-1]) as choose:
                result = self.select_candidates(candidates, history_path=history)

        self.assertEqual(result["selected_topic"], candidates[1]["topic"])
        self.assertEqual(result["selection_pool_size"], 2)
        self.assertEqual(len(choose.call_args.args[0]), 2)
        self.assertEqual(result["selection_strategy"], "random_from_unique_creator_backed_topics")
        self.assertNotIn("score_formula", result)
        self.assertNotIn("score", result["candidate_topics"][0])
        self.assertIn("No topic scores or ranking are used", result["topic_selection_rationale"])

    def test_excludes_exact_and_near_duplicate_topics_from_history(self):
        repeated = "When texting delays make people overthink"
        near_duplicate = "How small pauses change the feeling of conversations"
        recent = "Why small pauses can change the feeling of a conversation"
        fresh = "Why compliments make a conversation feel awkward"
        candidates = [self.candidate(repeated), self.candidate(near_duplicate),
                      self.candidate(fresh)]
        with tempfile.TemporaryDirectory() as temp:
            history = Path(temp) / "topics_used.json"
            history.write_text(json.dumps([repeated]), encoding="utf-8")
            with patch.object(topic_selector.random, "choice", side_effect=lambda pool: pool[0]):
                result = self.select_candidates(
                    candidates, history_path=history, recent_topics=[recent],
                )

        self.assertEqual(result["selected_topic"], fresh)
        self.assertEqual(result["selection_pool"], [fresh])
        self.assertEqual([row["topic"] for row in result["candidate_topics"]], [fresh])

    def test_uses_editorial_fallback_when_every_creator_topic_was_used(self):
        topic = "Why texting delays make people overthink"
        with tempfile.TemporaryDirectory() as temp:
            history = Path(temp) / "topics_used.json"
            history.write_text(json.dumps([topic]), encoding="utf-8")
            with patch.object(topic_selector.random, "choice", side_effect=lambda pool: pool[0]) as choose:
                result = self.select_candidates(
                    [self.candidate(topic)], history_path=history,
                )

        self.assertTrue(result["selected_topic"])
        self.assertNotEqual(result["selected_topic"], topic)
        self.assertEqual(result["selection_strategy"], "random_from_editorial_fallback")
        self.assertFalse(result["creator_evidence_available"])
        self.assertGreater(result["selection_pool_size"], 0)
        choose.assert_called_once()

    def test_uses_editorial_fallback_when_creator_research_is_unavailable(self):
        with tempfile.TemporaryDirectory() as temp:
            history = Path(temp) / "topics_used.json"
            history.write_text("[]", encoding="utf-8")
            with patch.object(topic_selector.random, "choice", side_effect=lambda pool: pool[0]):
                result = topic_selector.select_topic(
                    {"status": "unavailable"}, topics_history_path=history,
                )

        self.assertTrue(result["selected_topic"])
        self.assertEqual(result["selection_strategy"], "random_from_editorial_fallback")
        self.assertIn("everyday_life", result["candidate_topics"][0]["category"])

    def test_outdated_cached_angles_use_the_current_entertainment_first_template(self):
        intelligence = {
            "status": "fresh",
            "videos": [{"video_id": "v1", "title": "Tips for better conversations"}],
            "topic_clusters": [{
                "cluster_id": "communication",
                "original_angle_seed": "Why small pauses can change the feeling of a conversation",
                "video_ids": ["v1"],
            }],
        }
        candidate = topic_selector._candidate_rows(intelligence)[0]
        self.assertEqual(candidate["topic"], topic_selector.ANGLE_TEMPLATES["communication"])
        self.assertIn("awkward", candidate["topic"].lower())

    def test_malformed_topic_history_is_an_explicit_error(self):
        with tempfile.TemporaryDirectory() as temp:
            history = Path(temp) / "topics_used.json"
            history.write_text("{invalid", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "could not read topic history"):
                topic_selector.select_topic(
                    {"status": "unavailable"}, topics_history_path=history,
                )


if __name__ == "__main__":
    unittest.main()
