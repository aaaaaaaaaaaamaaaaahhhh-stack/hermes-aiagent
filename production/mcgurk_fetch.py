#!/usr/bin/env python3
"""Targeted vertical-footage fetcher: takes QUERY=TOP_N=... downloads only N best portrait clips."""
import os
import sys
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
from pexels_downloader import search_pexels, choose_file, download, MIN_W, MIN_H, MIN_DURATION, DOWNLOAD_DIR


def main():
    queries = []
    for arg in sys.argv[1:]:
        q, _, n = arg.partition(":")
        queries.append((q, int(n or 3)))

    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    for query, top_n in queries:
        print(f"\nSEARCH={query} top_n={top_n}")
        try:
            videos = search_pexels(query, per_page=20)
        except Exception as e:
            print(f"SEARCH_ERROR={query}: {e}")
            continue
        print(f"PEXELS_RESULTS={len(videos)}")
        accepted = 0
        for video in videos:
            if accepted >= top_n:
                break
            duration = float(video.get("duration") or 0)
            if duration < MIN_DURATION:
                continue
            selected = choose_file(video)
            if not selected:
                continue
            _, width, height, url = selected
            if width < MIN_W or height < MIN_H:
                continue
            vid = video.get("id")
            out = DOWNLOAD_DIR / f"pexels_{vid}.mp4"
            if out.exists():
                print(f"EXISTS={out}")
                accepted += 1
                continue
            print(f"ACCEPT={vid} {width}x{height} {duration:.1f}s")
            try:
                download(url, out)
                accepted += 1
                print(f"DOWNLOADED={out}")
            except Exception as e:
                print(f"DOWNLOAD_ERROR={vid}: {e}")
        print(f"ACCEPTED={accepted}")


if __name__ == "__main__":
    main()