#!/usr/bin/env python3

from pathlib import Path
import json
import subprocess
import time

AUDIO = Path(__file__).resolve().parents[1] / "audio"
CATALOG = AUDIO / "music_catalog.json"
MUSIC = AUDIO / "music"

def probe(path):
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries",
        "format=duration:format_tags=title,artist,album",
        "-of", "json",
        str(path)
    ]

    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(result.stdout)

    fmt = data.get("format", {})
    tags = fmt.get("tags", {})

    return {
        "duration": round(float(fmt.get("duration", 0)), 2),
        "title": tags.get("title"),
        "artist": tags.get("artist"),
        "album": tags.get("album")
    }

tracks = []

for path in sorted(MUSIC.rglob("*")):
    if not path.is_file():
        continue
    if path.suffix.lower() not in {".mp3", ".wav", ".ogg", ".m4a"}:
        continue

    info = probe(path)

    try:
        size_mb = round(path.stat().st_size / (1024 * 1024), 2)
    except OSError:
        size_mb = 0

    mood = path.parent.name

    tracks.append({
        "path": str(path.resolve()),
        "filename": path.name,
        "mood": mood,
        "source": "existing_library",
        "license_status": "unverified",
        "quality": "unverified",
        "duration": info["duration"],
        "size_mb": size_mb,
        "title": info["title"],
        "artist": info["artist"],
        "album": info["album"],
        "energy": None,
        "tension": None,
        "bpm": None,
        "instrumentation": [],
        "use_count": 0,
        "last_used": None,
        "created": time.time()
    })

catalog = {
    "version": 1,
    "storage_limit_gb": 1.5,
    "tracks": tracks
}

CATALOG.write_text(json.dumps(catalog, indent=2))

print(f"CATALOG_CREATED={CATALOG}")
print(f"TRACK_COUNT={len(tracks)}")
print(f"CATALOG_SIZE={CATALOG.stat().st_size} bytes")
