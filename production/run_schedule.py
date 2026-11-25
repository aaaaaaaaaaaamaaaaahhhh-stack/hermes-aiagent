#!/usr/bin/env python3
"""Compatibility wrapper; all publishing is delegated to the shared scheduler."""

import subprocess
import sys
from pathlib import Path

HERMES_PYTHON = Path(sys.executable)
SCHEDULER = Path(__file__).resolve().parents[1] / "youtube_schedule_video.py"


def main() -> int:
    if len(sys.argv) != 6:
        print("Usage: run_schedule.py VIDEO TITLE PUBLISH_AT DESCRIPTION TAGS_COMMA_SEPARATED", file=sys.stderr)
        return 2
    result = subprocess.run([str(HERMES_PYTHON), str(SCHEDULER), *sys.argv[1:]], check=False)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
