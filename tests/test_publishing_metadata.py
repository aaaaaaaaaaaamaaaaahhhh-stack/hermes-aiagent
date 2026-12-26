import re
import unittest

from publishing_metadata import (
    CORE_DESCRIPTION_HASHTAGS,
    ensure_description_hashtags,
    ensure_title_hashtags,
    metadata_defects,
)


class PublishingMetadataHashtagTests(unittest.TestCase):
    def valid_metadata(self):
        title = "Why Small Talk Feels Hard #shorts #psychology"
        candidates = [
            {"title": title, "score": 90, "trigger": "Curiosity"},
            *[
                {
                    "title": f"Small Talk Angle {index} #shorts #socialskills",
                    "score": 80 - index,
                    "trigger": "Clear topic framing",
                }
                for index in range(1, 10)
            ],
        ]
        return {
            "title": title,
            "title_candidates": candidates,
            "alternative_titles": ["A different angle", "Another framing", "One more idea"],
            "selected_title_score": 90,
            "selected_title_trigger": "Curiosity",
            "description": "Small talk can feel tense. Try this small shift. "
            + " ".join(CORE_DESCRIPTION_HASHTAGS),
            "tags": ["small talk", "psychology", "social skills", "communication", "behavior"],
        }

    def test_requires_title_and_description_hashtag_minimums(self):
        self.assertEqual(metadata_defects(self.valid_metadata()), [])

        invalid = self.valid_metadata()
        invalid["title"] = "Why Small Talk Feels Hard"
        invalid["title_candidates"][0]["title"] = invalid["title"]
        invalid["description"] = "Small talk can feel tense. Try this small shift. #shorts #psychology"
        defects = metadata_defects(invalid)
        self.assertTrue(any("title must contain 2-5" in defect for defect in defects))
        self.assertTrue(any("description must contain 20-60" in defect for defect in defects))

    def test_helpers_fill_relevant_hashtags_and_keep_title_length(self):
        description = ensure_description_hashtags(
            "Small talk can feel tense. Try this small shift. #socialskills",
            ["psychology", "communication"],
        )
        hashtags = re.findall(r"(?<!\w)#[\w]+", description)
        self.assertGreaterEqual(len(hashtags), 20)
        self.assertEqual(len(hashtags), len({tag.casefold() for tag in hashtags}))

        title = ensure_title_hashtags("A" * 100)
        title_hashtags = re.findall(r"(?<!\w)#[\w]+", title)
        self.assertLessEqual(len(title), 100)
        self.assertGreaterEqual(len(title_hashtags), 2)


if __name__ == "__main__":
    unittest.main()
