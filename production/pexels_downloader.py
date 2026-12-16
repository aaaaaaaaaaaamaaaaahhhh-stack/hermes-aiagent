#!/usr/bin/env python3

import os
import sys
from pathlib import Path
import requests
import json
import subprocess
import tempfile

DOWNLOAD_DIR = Path(__file__).resolve().parents[1] / "growth_workspace" / "footage"
API_URL = "https://api.pexels.com/videos/search"
MIN_W = 720
MIN_H = 1280


def valid_portrait_video(path):
    path = Path(path)
    if not path.is_file() or path.stat().st_size < 1024:
        return False
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height:format=duration",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30, check=True,
        )
        media = json.loads(probe.stdout)
        stream = (media.get("streams") or [{}])[0]
        width = int(stream.get("width", 0))
        height = int(stream.get("height", 0))
        duration = float(media.get("format", {}).get("duration") or 0)
        return width >= MIN_W and height >= MIN_H and height > width and duration >= 3
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, json.JSONDecodeError):
        return False

def get_pexels_key():
    env_file = Path(__file__).resolve().parents[1] / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if "PEXELS_API_KEY=" in line:
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return os.environ.get("PEXELS_API_KEY")


def build_search_queries(query):
    """Generate multiple scene-relevant Pexels search queries."""
    q = query.strip()
    lower = q.lower()
    queries = []

    romance_terms = (
        "romance", "romantic", "relationship", "couple", "dating",
        "date", "flirting", "flirt", "attraction", "kissing",
        "intimacy", "intimate", "jealousy", "seduction", "love",
        "breakup", "rejection"
    )

    drama_terms = (
        "jealous", "argument", "rejection", "breakup", "conflict",
        "betrayal", "anger", "shock", "awkward", "tension",
        "psychology", "social"
    )

    if any(term in lower for term in romance_terms):
        queries.extend([
            f"adult couple romantic tension eye contact {q}",
            f"adult couple flirting date night {q}",
            f"adult couple intimate conversation cinematic {q}",
            f"adult couple embracing romantic moment {q}",
        ])

    if any(term in lower for term in drama_terms):
        queries.extend([
            f"dramatic adult human interaction emotional reaction {q}",
            f"adult couple relationship conflict cinematic {q}",
        ])

    queries.append(q)
    return list(dict.fromkeys(x for x in queries if x))[:5]


def download_video(query):
    if os.environ.get("HERMES_ALLOW_FOOTAGE_DOWNLOADS", "false").strip().lower() != "true":
        print("FOOTAGE_DOWNLOAD_DISABLED=true; production only uses existing local Pexels clips")
        return False
    key = get_pexels_key()
    if not key:
        print("Error: PEXELS_API_KEY not found.")
        return False

    headers = {"Authorization": key}
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

    for search_query in build_search_queries(query):
        print(f"PEXELS_SEARCH_QUERY={search_query}")
        params = {
            "query": search_query,
            "orientation": "portrait",
            "per_page": 15,
        }

        try:
            response = requests.get(
                API_URL, headers=headers, params=params, timeout=30
            )
            if response.status_code != 200:
                print(f"PEXELS_API_ERROR={response.status_code}")
                continue
            videos = response.json().get("videos", [])
        except (requests.RequestException, ValueError) as exc:
            print(f"PEXELS_SEARCH_ERROR={exc}")
            continue

        for video in videos:
            if float(video.get("duration") or 0) < 3:
                continue

            video_id = video.get("id")
            if not video_id:
                continue

            files = sorted(
                video.get("video_files", []),
                key=lambda f: (
                    int(f.get("width", 0) or 0),
                    int(f.get("height", 0) or 0),
                ),
                reverse=True,
            )

            for f in files:
                width = int(f.get("width", 0) or 0)
                height = int(f.get("height", 0) or 0)

                if not (width >= MIN_W and height >= MIN_H and height > width):
                    continue

                url = f.get("link")
                if not url:
                    continue

                output = DOWNLOAD_DIR / f"pexels_{video_id}.mp4"

                if valid_portrait_video(output):
                    print(f"PEXELS_DOWNLOADED_CLIP={output}")
                    print(f"PEXELS_MATCHED_QUERY={search_query}")
                    return True

                print(f"Downloading portrait video {video_id} ({width}x{height})...")
                temp_name = None

                try:
                    with tempfile.NamedTemporaryFile(
                        dir=DOWNLOAD_DIR,
                        prefix=f".pexels_{video_id}_",
                        suffix=".part.mp4",
                        delete=False,
                    ) as temp_file:
                        temp_name = temp_file.name

                    resp = requests.get(url, stream=True, timeout=60)
                    resp.raise_for_status()

                    with open(temp_name, "wb") as wf:
                        for chunk in resp.iter_content(chunk_size=1024 * 1024):
                            if chunk:
                                wf.write(chunk)

                    if not valid_portrait_video(temp_name):
                        raise ValueError("Downloaded clip failed portrait/duration validation.")

                    Path(temp_name).replace(output)
                    print(f"PEXELS_DOWNLOADED_CLIP={output}")
                    print(f"PEXELS_MATCHED_QUERY={search_query}")
                    return True

                except Exception as exc:
                    print(f"PEXELS_DOWNLOAD_ERROR={exc}")
                    if temp_name and Path(temp_name).exists():
                        Path(temp_name).unlink()
                    continue

    print("PEXELS_SEARCH_EXHAUSTED=No valid portrait clip found")
    return False

if __name__ == "__main__":
    if len(sys.argv) > 1:
        query = " ".join(sys.argv[1:])
        raise SystemExit(0 if download_video(query) else 1)
