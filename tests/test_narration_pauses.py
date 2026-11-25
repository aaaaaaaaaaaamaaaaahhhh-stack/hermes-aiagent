import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from production.edge_tts_narration import _insert_pauses, _pause_points


class NarrationPauseTests(unittest.TestCase):
    def test_sentence_and_paragraph_boundaries_get_distinct_pauses(self):
        text = "First thought. Second thought.\n\nNew beat."
        tokens = ["First", "thought", "Second", "thought", "New", "beat"]
        boundaries = [
            {"text": token, "start_s": index * 0.4, "end_s": index * 0.4 + 0.25}
            for index, token in enumerate(tokens)
        ]
        points = _pause_points(text, boundaries, {
            "sentence_pause_seconds": 0.28, "paragraph_pause_seconds": 0.55,
        })
        self.assertEqual(points, [(0.65, 0.28), (1.4500000000000002, 0.55)])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools unavailable")
    def test_inserted_pause_shifts_word_times_and_audio_duration(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "narration.mp3"
            subprocess.run([
                "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                "sine=frequency=440:duration=2", "-c:a", "libmp3lame", "-q:a", "5", str(output),
            ], check=True, capture_output=True)
            boundaries = [
                {"text": "First", "start_s": 0.2, "end_s": 0.5},
                {"text": "thought.", "start_s": 0.6, "end_s": 1.0},
                {"text": "Second", "start_s": 1.1, "end_s": 1.4},
                {"text": "thought.", "start_s": 1.5, "end_s": 1.9},
            ]
            shifted, expected = _insert_pauses(output, [(1.0, 0.3)], boundaries, 2.0)
            self.assertAlmostEqual(expected, 2.3)
            self.assertAlmostEqual(shifted[1]["end_s"], 1.0)
            self.assertAlmostEqual(shifted[2]["start_s"], 1.4)
            actual = float(subprocess.run([
                "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                "default=noprint_wrappers=1:nokey=1", str(output),
            ], check=True, capture_output=True, text=True).stdout.strip())
            self.assertAlmostEqual(actual, 2.3, delta=0.1)


if __name__ == "__main__":
    unittest.main()
