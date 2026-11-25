#!/usr/bin/env python3
"""Build footage_catalog.json from existing Pexels clips."""
import json
import subprocess
from pathlib import Path

FOOTAGE_DIR = Path(__file__).resolve().parents[1] / "growth_workspace" / "footage"
CATALOG = Path(__file__).resolve().parents[1] / "growth_workspace" / "footage_catalog.json"

def probe(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error",
         "-select_streams", "v:0",
         "-show_entries", "stream=width,height,duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    streams = json.loads(result.stdout).get("streams", [])
    if not streams:
        return None
    s = streams[0]
    return {
        "width": int(s.get("width", 0)),
        "height": int(s.get("height", 0)),
        "duration": float(s.get("duration", 0)),
    }

try:
    previous_catalog = json.loads(CATALOG.read_text())
except Exception:
    previous_catalog = {}

catalog = {}
for mp4 in sorted(FOOTAGE_DIR.glob("*.mp4")):
    if ".part." in mp4.name:
        print(f"Skipping incomplete download: {mp4.name}")
        continue
    try:
        info = probe(mp4)
    except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError) as exc:
        print(f"Skipping unreadable footage file {mp4.name}: {exc}")
        continue
    if not info:
        continue
    w, h, dur = info["width"], info["height"], info["duration"]
    previous = previous_catalog.get(str(mp4.resolve()), {})
    catalog[str(mp4.resolve())] = {
        "filename": mp4.name,
        "path": str(mp4.resolve()),
        "width": w,
        "height": h,
        "duration": round(dur, 2),
        "orientation": "portrait" if h > w else "landscape",
        "source": "pexels",
        "use_count": previous.get("use_count", 0),
        "last_used": previous.get("last_used", 0),
        "tags": previous.get("tags", []),
        "description": previous.get("description", ""),
    }

CATALOG.write_text(json.dumps(catalog, indent=2))
print(f"Cataloged {len(catalog)} clips")
for path, info in sorted(catalog.items(), key=lambda x: -x[1]["width"]):
    orient = info["orientation"]
    print(f"  {info['filename']}: {info['width']}x{info['height']} {orient} {info['duration']}s")
