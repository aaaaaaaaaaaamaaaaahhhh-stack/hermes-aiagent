#!/usr/bin/env python3
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from activity_monitor import safe_text
from youtube_scheduler import schedule_video

import re

if len(sys.argv) != 6:
    print(
        "Usage: schedule_video.py VIDEO TITLE PUBLISH_AT "
        "DESCRIPTION TAGS_COMMA_SEPARATED"
    )
    sys.exit(1)

video = sys.argv[1]
title = sys.argv[2].strip()
publish_at = sys.argv[3].strip()
description = sys.argv[4].strip()
tags = [tag.strip() for tag in sys.argv[5].split(",") if tag.strip()]

try:
    video_id = schedule_video(
        video_path=video,
        title=title,
        description=description,
        tags=tags,
        publish_at=publish_at,
    )
except Exception:
    print("SCHEDULING_FAILED_TRACEBACK=" + safe_text(traceback.format_exc(), 3000), file=sys.stderr)
    sys.exit(1)

print(f"VIDEO_ID={video_id}")
