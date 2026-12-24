import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import orchestrator


class AgentHandoffTests(unittest.TestCase):
    def research_payload(self):
        return {
            "selected_topic": "Awkward chat pause: smooth save or total flop?",
            "plain_language_explanation": "A brief pause can feel awkward in conversation.",
            "established_findings": "People interpret pauses differently across contexts.",
            "important_caveats": "A pause alone does not reveal what someone thinks.",
            "common_misconceptions": "Every pause means a conversation is failing.",
            "everyday_examples": "A group chat goes quiet after a joke.",
            "useful_takeaway": "Treat a pause as a moment, not a verdict.",
            "sources": [{
                "title": "Conversation and silence",
                "publisher": "Example Research",
                "url": "https://example.org/conversation",
                "claim": "Silence has different meanings in different conversations.",
            }],
        }

    def test_saves_valid_research_json_returned_with_handoff_marker(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "topic_research.json"
            response = (
                "```json\n" + json.dumps(self.research_payload()) + "\n```\n"
                f"RESEARCH_FILE={output}"
            )
            with patch.object(orchestrator, "run_hermes", return_value=response), \
                 patch.object(orchestrator, "log"):
                result = orchestrator._run_cycle_stage("topic_research", "research prompt", [output])

            self.assertEqual(result, response)
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), self.research_payload())

    def test_does_not_save_unstructured_research_response_as_json(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "topic_research.json"
            response = f"Research is complete.\nRESEARCH_FILE={output}"
            with patch.object(orchestrator, "run_hermes", return_value=response), \
                 patch.object(orchestrator, "log"):
                result = orchestrator._run_cycle_stage("topic_research", "research prompt", [output])

            self.assertIsNone(result)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
