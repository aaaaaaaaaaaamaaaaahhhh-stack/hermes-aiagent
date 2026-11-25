#!/usr/bin/env python3

from pathlib import Path
import json
import sys
from datetime import datetime, timezone

AUDIO = Path(__file__).resolve().parents[1] / "audio"
CATALOG = AUDIO / "music_catalog.json"

if len(sys.argv) != 6:
    print(
        "Usage: add_verified_track.py "
        "<file> <source_url> <license_url> <license_type> <commercial_use>"
    )
    sys.exit(1)

file_path = Path(sys.argv[1]).expanduser().resolve()
source_url = sys.argv[2]
license_url = sys.argv[3]
license_type = sys.argv[4]
commercial_use = sys.argv[5].lower() == "true"

if not file_path.exists():
    print(f"FILE_NOT_FOUND={file_path}")
    sys.exit(1)

data = json.loads(CATALOG.read_text())

for track in data.get("tracks", []):
    if track.get("path") == str(file_path):
        print("TRACK_ALREADY_IN_CATALOG")
        sys.exit(1)

entry = {
    "path": str(file_path),
    "filename": file_path.name,
    "category": "music",
    "mood": None,
    "source": "verified_external",
    "source_url": source_url,
    "license_url": license_url,
    "license_type": license_type,
    "license_status": "verified",
    "commercial_use": commercial_use,
    "attribution_required": False,
    "content_id_risk": "unknown",
    "quality": "verified",
    "energy": None,
    "tension": None,
    "bpm": None,
    "instrumentation": [],
    "use_count": 0,
    "last_used": None,
    "verified_at": datetime.now(timezone.utc).isoformat(),
}

data.setdefault("tracks", []).append(entry)
CATALOG.write_text(json.dumps(data, indent=2))

print(f"VERIFIED_TRACK_ADDED={file_path.name}")
