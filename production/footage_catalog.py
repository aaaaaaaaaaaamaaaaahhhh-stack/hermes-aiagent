#!/usr/bin/env python3
import json
import subprocess
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
CATALOG = BASE / "growth_workspace" / "footage_catalog.json"
CLIPS = BASE / "growth_workspace" / "downloaded_clips"

def probe(path):
    try:
        out = subprocess.check_output([
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-show_entries", "stream=width,height",
            "-of", "json", str(path)
        ], text=True)
        d = json.loads(out)
        duration = float(d.get("format", {}).get("duration") or 0)
        width = height = 0
        for s in d.get("streams", []):
            if s.get("width"):
                width = int(s["width"])
                height = int(s["height"])
                break
        return duration, width, height
    except Exception:
        return 0, 0, 0

def auto_tags(filename):
    name = Path(filename).stem.lower()
    words = name.replace("-", "_").replace(" ", "_").split("_")

    aliases = {
        "forest": ["forest", "woods", "woodland", "jungle", "trees", "tree"],
        "water": ["water", "river", "lake", "ocean", "sea", "rain", "rainy", "wave"],
        "city": ["city", "urban", "street", "traffic", "building", "buildings"],
        "nature": ["nature", "landscape", "mountain", "mountains", "valley", "field"],
        "animal": ["animal", "wildlife", "bird", "birds", "dog", "cat", "elephant", "tiger"],
        "technology": ["tech", "technology", "computer", "digital", "ai", "robot", "cyber"],
        "space": ["space", "galaxy", "planet", "stars", "star", "cosmos"],
        "people": ["person", "people", "human", "man", "woman", "crowd"],
        "weather": ["weather", "rain", "rainy", "storm", "cloud", "clouds", "snow", "fog"],
        "fire": ["fire", "flame", "flames", "burning"],
        "road": ["road", "highway", "car", "cars", "driving", "vehicle"],
    }

    tags = set(words)

    for tag, matches in aliases.items():
        if any(x in words or x in name for x in matches):
            tags.add(tag)

    return sorted(tags)


def main():
    old = {}
    if CATALOG.exists():
        try:
            old = json.loads(CATALOG.read_text())
        except Exception:
            pass

    result = {}

    for p in CLIPS.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in {
            ".mp4", ".mov", ".webm", ".mkv", ".m4v"
        }:
            continue

        key = str(p.resolve())
        st = p.stat()
        duration, width, height = probe(p)

        previous = old.get(key, {})

        result[key] = {
            "path": key,
            "filename": p.name,
            "size_bytes": st.st_size,
            "duration": duration,
            "width": width,
            "height": height,
            "orientation": (
                "vertical" if height > width else
                "horizontal" if width > height else
                "square"
            ),
            "source": previous.get("source", "downloaded"),
            "tags": sorted(set(previous.get("tags", [])) | set(auto_tags(p.name))),
            "description": previous.get("description", ""),
            "use_count": previous.get("use_count", 0),
            "last_used": previous.get("last_used"),
        }

    CATALOG.write_text(json.dumps(result, indent=2))
    print(f"CATALOG_REFRESHED={len(result)}")
    print(f"CATALOG_PATH={CATALOG}")

if __name__ == "__main__":
    main()
