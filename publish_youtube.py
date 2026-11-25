#!/usr/bin/env python3
"""Compatibility entry point that forwards a video scheduling request."""

import subprocess
import sys
import json
from pathlib import Path

from publishing_metadata import metadata_defects

HERMES_PYTHON = Path(sys.executable)
SCHEDULER_SCRIPT = Path(__file__).resolve().parent / "youtube_schedule_video.py"


def main() -> int:
    if len(sys.argv) != 7:
        print(
            "Usage: publish_youtube.py VIDEO TITLE PUBLISH_AT DESCRIPTION TAGS_COMMA_SEPARATED PROJECT_MANIFEST",
            file=sys.stderr,
        )
        return 2
    video, title, publish_at, description, tags, manifest_arg = sys.argv[1:]
    defects = []
    try:
        manifest_path = Path(manifest_arg).resolve(strict=True)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("canonical manifest must be a JSON object")
        metadata = manifest.get("publishing_metadata")
        defects.extend(metadata_defects(metadata))
        if Path(str(manifest.get("output") or "")).resolve(strict=True) != Path(video).resolve(strict=True):
            defects.append("video path does not match the canonical manifest")
        supplied_tags = [tag.strip() for tag in tags.split(",") if tag.strip()]
        if (not isinstance(metadata, dict)
                or title.strip() != str(metadata.get("title") or "")
                or description.strip() != str(metadata.get("description") or "")
                or supplied_tags != metadata.get("tags")):
            defects.append("scheduler arguments do not match manifest metadata")
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        defects.append(f"validation could not complete: {type(exc).__name__}: {exc}")

    if defects:
        print("METADATA_VALIDATION=FAILED; upload_not_blocked=true; "
              + "; ".join(defects), file=sys.stderr, flush=True)
    else:
        print("METADATA_VALIDATION=PASSED; upload_not_blocked=true", flush=True)

    result = subprocess.run(
        [str(HERMES_PYTHON), str(SCHEDULER_SCRIPT), video, title,
         publish_at, description, tags],
        check=False,
    )
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
