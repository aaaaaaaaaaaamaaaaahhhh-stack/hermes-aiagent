"""Backward-compatible entry point for the canonical production audio mixer."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from production.audio_mixer import mix_audio


def mix(narration, music, output, music_volume=None):
    return mix_audio(narration, music, output, music_volume=music_volume)


if __name__ == "__main__":
    if len(sys.argv) not in (4, 5):
        print("Usage: mixer.py narration music output [music_volume]")
        sys.exit(1)
    volume = float(sys.argv[4]) if len(sys.argv) == 5 else None
    result = mix(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), volume)
    print(f"MIXED_AUDIO={result}")
