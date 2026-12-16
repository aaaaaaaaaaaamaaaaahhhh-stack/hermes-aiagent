#!/usr/bin/env python3

import json
import re
import sys
from pathlib import Path

CATALOG = Path(__file__).resolve().parents[1] / "growth_workspace" / "footage_catalog.json"

VIDEO_EXTENSIONS = {
    ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"
}

MIN_WIDTH = 720
MIN_HEIGHT = 1280


def is_vertical_quality_clip(item):
    path = Path(str(item.get("path", "")))
    width = int(item.get("width", 0) or 0)
    height = int(item.get("height", 0) or 0)
    orientation = str(item.get("orientation", "")).lower()

    if not path.is_file():
        return False

    if path.suffix.lower() not in VIDEO_EXTENSIONS:
        return False

    if width <= 0 or height <= 0:
        return False

    if orientation not in {"portrait", "vertical"}:
        return False

    if height <= width:
        return False

    if width < MIN_WIDTH or height < MIN_HEIGHT:
        return False

    return True


def search(query):
    if not CATALOG.exists():
        print("FOOTAGE_SEARCH_ERROR=Catalog not found")
        return

    data = json.loads(CATALOG.read_text())

    aliases = {
        "forest": ["forest", "woods", "tree", "trees", "jungle", "nature", "green"],
        "nature": ["nature", "forest", "tree", "trees", "water", "landscape"],
        "water": ["water", "lake", "river", "sea", "ocean", "rain", "waves"],
        "lake": ["lake", "water", "pond", "wetland", "sea"],
        "ocean": ["ocean", "sea", "water", "waves", "beach", "surfer"],
        "beach": ["beach", "sea", "ocean", "waves", "shore", "surfer"],
        "rain": ["rain", "water", "weather", "storm"],
        "city": ["city", "urban", "street", "building", "traffic", "night"],
        "people": ["people", "person", "man", "woman", "human", "crowd",
                   "couple", "romance", "flirting", "attraction"],
        "human": ["people", "person", "man", "woman", "human",
                  "couple", "romance", "flirting", "attraction"],
        "romance": ["romance", "romantic", "couple", "kissing", "embracing",
                    "date", "intimacy", "affection"],
        "romantic": ["romantic", "romance", "couple", "kissing", "embracing",
                     "date", "intimacy", "affection"],
        "flirting": ["flirting", "flirt", "couple", "attraction", "eye contact"],
        "attraction": ["attraction", "flirting", "seduction", "eye contact",
                       "couple", "romantic"],
        "sensual": ["sensual", "glamour", "seductive", "romantic", "fashion"],
        "intimacy": ["intimacy", "intimate", "kissing", "embracing", "couple"],
        "kissing": ["kissing", "kiss", "couple", "romantic", "intimate"],
        "jealousy": ["jealousy", "jealous", "argument", "couple", "relationship"],
        "rejection": ["rejection", "breakup", "sad", "relationship", "couple"],
        "seduction": ["seduction", "seductive", "flirting", "attraction", "romantic"],
        "date": ["date", "dating", "couple", "romantic", "restaurant"],
        "glamour": ["glamour", "fashion", "model", "confident", "sensual"],
        "technology": ["technology", "tech", "computer", "digital", "screen"],
        "science": ["science", "technology", "laboratory", "research"],
        "space": ["space", "stars", "planet", "galaxy", "cosmos"],
        "animal": ["animal", "dog", "cat", "bird", "wildlife"],
        "bird": ["bird", "wildlife", "animal", "flying"],
        "weather": ["weather", "rain", "cloud", "storm", "sky"],
        "fire": ["fire", "flame", "smoke", "burning"],
        "road": ["road", "street", "car", "traffic", "driving"],
        "memory": ["memory", "brain", "thinking", "person", "human"],
        "brain": ["brain", "mind", "thinking", "science", "human"],
        "psychology": ["psychology", "brain", "mind", "thinking", "human"],
    }

    raw_terms = [x.lower() for x in query.split() if x.strip()]
    terms = []

    for term in raw_terms:
        terms.append(term)
        terms.extend(aliases.get(term, []))

    terms = list(dict.fromkeys(terms))

    results = []

    for item in data.values():

        # HARD QUALITY GATE:
        # Only high-quality native portrait footage enters normal search.
        if not is_vertical_quality_clip(item):
            continue
        filename = str(item.get("filename") or Path(str(item.get("path", ""))).name)
        if not re.match(r"^pexels[_-]\d+", filename, flags=re.IGNORECASE):
            continue

        text = " ".join([
            str(item.get("filename", "")),
            str(item.get("description", "")),
            " ".join(item.get("tags", [])),
            str(item.get("source", "")),
        ]).lower()

        matched = [term for term in terms if term in text]

        exact_score = sum(
            3 for term in raw_terms
            if term in text
        )

        alias_score = sum(
            1 for term in matched
            if term not in raw_terms
        )

        width = int(item.get("width", 0) or 0)
        height = int(item.get("height", 0) or 0)

        # Quality bonus.
        quality_score = 0

        if width >= 1080 and height >= 1920:
            quality_score += 5

        if width >= 1440 and height >= 2560:
            quality_score += 2

        # Prefer clips with enough duration for useful editing.
        duration = float(item.get("duration", 0) or 0)

        if duration >= 3:
            quality_score += 1

        if duration >= 6:
            quality_score += 1

        score = exact_score + alias_score + quality_score

        if exact_score > 0:
            results.append((score, item))

    results.sort(
        key=lambda x: (
            -x[0],
            -int(x[1].get("width", 0)),
            -int(x[1].get("height", 0)),
            -int(x[1].get("use_count", 0)),
            -float(x[1].get("duration", 0)),
        )
    )

    print(f"FOOTAGE_RESULTS={len(results)}")
    print("FOOTAGE_POLICY=VERTICAL_ONLY")
    print(f"MIN_RESOLUTION={MIN_WIDTH}x{MIN_HEIGHT}")

    for score, item in results[:12]:
        print(
            f"SCORE={score} | "
            f"{item.get('filename')} | "
            f"{item.get('duration', 0):.1f}s | "
            f"{item.get('width', 0)}x{item.get('height', 0)} | "
            f"{item.get('orientation')} | "
            f"uses={item.get('use_count', 0)} | "
            f"path={item.get('path')}"
        )


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: footage_search.py <keywords>")
        raise SystemExit(1)

    search(" ".join(sys.argv[1:]))
