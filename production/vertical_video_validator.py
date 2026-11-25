#!/usr/bin/env python3

import json
import subprocess
import sys


MIN_W = 720
MIN_H = 1280


def probe(url):
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--dump-single-json",
        "--no-download",
        "--no-warnings",
        url,
    ]

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=True,
    )

    return json.loads(result.stdout)


def main():
    if len(sys.argv) != 2:
        print("Usage: vertical_video_validator.py <URL>")
        raise SystemExit(2)

    url = sys.argv[1]

    try:
        data = probe(url)
    except subprocess.CalledProcessError as e:
        print("VALIDATION_ERROR")
        print(e.stderr.strip())
        raise SystemExit(1)

    formats = data.get("formats", [])

    valid = []

    for fmt in formats:
        w = fmt.get("width") or 0
        h = fmt.get("height") or 0

        if h > w and w >= MIN_W and h >= MIN_H:
            valid.append((w, h, fmt.get("format_id"), fmt.get("ext")))

    print(f"VERTICAL_CANDIDATES={len(valid)}")

    for w, h, fmt_id, ext in sorted(valid, reverse=True):
        print(f"{fmt_id}: {w}x{h} ({ext})")

    if not valid:
        print("RESULT=REJECT")
        raise SystemExit(1)

    print("RESULT=ACCEPT")


if __name__ == "__main__":
    main()
