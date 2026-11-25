#!/usr/bin/env python3

from pathlib import Path
import json
import time

AUDIO = Path(__file__).resolve().parents[1] / "audio"
CATALOG = AUDIO / "music_catalog.json"

MAX_BYTES = int(1.5 * 1024**3)

AUDIO_EXTENSIONS = {
    ".mp3", ".wav", ".ogg", ".m4a", ".aac", ".flac"
}

PROTECTED_DIRS = {
    AUDIO / "music",
}


def audio_files():
    files = []

    for path in AUDIO.rglob("*"):
        if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS:
            files.append(path)

    return files


def total_bytes():
    return sum(p.stat().st_size for p in audio_files())


def load_catalog():
    if not CATALOG.exists():
        return {"tracks": []}

    return json.loads(CATALOG.read_text())


def catalog_entry(path, catalog):
    resolved = str(path.resolve())

    for track in catalog.get("tracks", []):
        if track.get("path") == resolved:
            return track

    return None


def is_protected(path, track):
    if any(PROTECTED_DIR in path.parents for PROTECTED_DIR in PROTECTED_DIRS):
        if track:
            return track.get("use_count", 0) > 0

    return False


def report():
    used = total_bytes()
    catalog = load_catalog()

    print(f"AUDIO_BYTES={used}")
    print(f"AUDIO_GB={used / (1024**3):.2f}")
    print(f"MAX_GB={MAX_BYTES / (1024**3):.2f}")
    print(f"OVER_LIMIT={'YES' if used > MAX_BYTES else 'NO'}")
    print(f"AUDIO_FILES={len(audio_files())}")
    print(f"CATALOG_TRACKS={len(catalog.get('tracks', []))}")


if __name__ == "__main__":
    report()
