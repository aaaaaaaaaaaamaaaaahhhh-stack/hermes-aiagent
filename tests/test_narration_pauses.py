import shutil
import subprocess
import tempfile
import unittest
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

from production import edge_tts_narration
from production.edge_tts_narration import _insert_pauses, _pause_points


class NarrationPauseTests(unittest.TestCase):
    def test_tts_retries_rate_limit_then_returns_word_boundaries(self):
        attempts = 0
        rate_limit = edge_tts_narration.aiohttp.ClientResponseError(
            None, (), status=429, message="rate limited"
        )

        class FakeCommunicator:
            async def stream(self):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise rate_limit
                yield {"type": "audio", "data": b"audio"}
                yield {"type": "WordBoundary", "text": "Hello", "offset": 0, "duration": 10_000_000}

        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "narration.mp3"
            with patch.object(edge_tts_narration.edge_tts, "Communicate",
                              side_effect=lambda **_: FakeCommunicator()), \
                 patch.object(edge_tts_narration.asyncio, "sleep", new_callable=AsyncMock) as sleep:
                boundaries = asyncio.run(edge_tts_narration.synthesize(
                    "Hello", output, {"rate": "+0%", "pitch": "+0Hz", "volume": "+0%"}
                ))

            self.assertTrue(output.is_file())
            self.assertEqual(len(boundaries), 1)
            sleep.assert_awaited_once_with(30)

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
