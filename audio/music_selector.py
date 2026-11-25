"""Legacy import shim; audio_director is the only music selection implementation."""
from __future__ import annotations

try:
    from .audio_director import choose_music as _choose_music, score_track as _score_track
except ImportError:
    from audio_director import choose_music as _choose_music, score_track as _score_track


def score_track(track, mood=None, energy=None, tension=None, max_duration=None):
    """Compatibility score helper using the shared selector's intent model."""
    return _score_track(track, {"mood": mood, "energy": energy, "tension": tension}, {})


def choose_music(mood=None, energy=None, tension=None, max_duration=None):
    return _choose_music({"mood": mood, "energy": energy, "tension": tension})


if __name__ == "__main__":
    result = choose_music(mood="cinematic", energy=0.35, tension=0.65)
    print("NO_LOCAL_MUSIC_FOUND" if result is None else result["path"])
