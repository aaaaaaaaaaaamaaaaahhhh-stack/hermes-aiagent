#!/usr/bin/env python3

import json
import os
import subprocess
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
WORKSPACE = BASE / "growth_workspace"
CLIP_DIR = WORKSPACE / "downloaded_clips"
LIBRARY_DIR = WORKSPACE / "footage"
CATALOG = WORKSPACE / "footage_catalog.json"

MAX_BYTES = 5 * 1024**3

VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}

PROTECTED_DIRS = {
    BASE / "production",
    BASE / "youtube",
}

def ffprobe(path):
    try:
        cmd = [
            "ffprobe", "-v", "error",
            "-show_entries",
            "format=duration:stream=width,height,codec_type",
            "-of", "json", str(path)
        ]
        data = json.loads(subprocess.check_output(cmd, text=True))

        duration = float(data.get("format", {}).get("duration") or 0)

        width = height = 0
        for stream in data.get("streams", []):
            if stream.get("codec_type") == "video":
                width = int(stream.get("width") or 0)
                height = int(stream.get("height") or 0)
                break

        if width and height:
            orientation = "vertical" if height > width else "horizontal" if width > height else "square"
        else:
            orientation = "unknown"

        return duration, width, height, orientation

    except Exception:
        return 0, 0, 0, "unknown"


def load_catalog():
    if CATALOG.exists():
        try:
            return json.loads(CATALOG.read_text())
        except Exception:
            pass
    return {}


def save_catalog(catalog):
    CATALOG.write_text(json.dumps(catalog, indent=2))


def scan():
    catalog = load_catalog()
    now = time.time()

    for source_dir in (LIBRARY_DIR, CLIP_DIR):
        for path in source_dir.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in VIDEO_EXTS:
                continue

            key = str(path.resolve())
            stat = path.stat()
            old = catalog.get(key, {})
            duration, width, height, orientation = ffprobe(path)

            catalog[key] = {
                "path": key,
                "filename": path.name,
                "size_bytes": stat.st_size,
                "duration": duration,
                "width": width,
                "height": height,
                "orientation": orientation,
                "source": old.get("source", "pexels" if source_dir == LIBRARY_DIR else "downloaded"),
                "storage_class": "curated" if source_dir == LIBRARY_DIR else "cache",
                "tags": old.get("tags", []),
                "description": old.get("description", ""),
                "use_count": old.get("use_count", 0),
                "last_used": old.get("last_used"),
                "created": old.get("created", now),
                "updated": now,
                "protected": source_dir == LIBRARY_DIR,
            }

    # Remove catalog entries for files that no longer exist.
    catalog = {
        k: v for k, v in catalog.items()
        if Path(k).exists()
    }

    save_catalog(catalog)
    return catalog


def total_cache_bytes():
    total = 0

    # The configured limit is for downloaded footage cache only. Curated
    # footage, finished videos, project files, and model assets are not cache.
    if not CLIP_DIR.exists():
        return 0

    for path in CLIP_DIR.rglob("*"):
        if path.is_file():
            try:
                total += path.stat().st_size
            except OSError:
                pass

    return total


def library_bytes():
    total = 0
    if not LIBRARY_DIR.exists():
        return 0
    for path in LIBRARY_DIR.rglob("*"):
        if path.is_file():
            try:
                total += path.stat().st_size
            except OSError:
                pass
    return total


def is_protected(path):
    path = path.resolve()

    for protected in PROTECTED_DIRS:
        try:
            path.relative_to(protected.resolve())
            return True
        except ValueError:
            pass

    name = path.name.lower()

    protected_words = (
        "final",
        "scheduled",
        "published",
        "upload",
        "output",
    )

    return any(word in name for word in protected_words)


def cleanup():
    current = total_cache_bytes()

    if current <= MAX_BYTES:
        return 0

    need = current - MAX_BYTES
    freed = 0

    # 1. Delete obvious temporary/intermediate files first.
    temp_files = []

    for path in CLIP_DIR.rglob("*"):
        if not path.is_file() or is_protected(path):
            continue

        name = path.name.lower()

        if any(x in name for x in (
            ".tmp", ".part", ".cache",
            "_temp", "_tmp",
            "_intermediate", "_preview",
            "_working"
        )):
            try:
                temp_files.append((path.stat().st_mtime, path))
            except OSError:
                pass

    temp_files.sort()

    for _, path in temp_files:
        if freed >= need:
            break

        try:
            size = path.stat().st_size
            path.unlink()
            freed += size
        except OSError:
            pass

    if freed >= need:
        return freed

    # 2. Remove old/low-use downloaded footage.
    catalog = load_catalog()
    candidates = []

    for key, item in catalog.items():
        path = Path(key)

        if not path.exists() or is_protected(path):
            continue

        try:
            path.resolve().relative_to(CLIP_DIR.resolve())
        except ValueError:
            # Curated source footage is never eligible for cache cleanup.
            continue

        try:
            size = path.stat().st_size
            use_count = int(item.get("use_count", 0))
            last_used = item.get("last_used") or 0

            age = max(0, time.time() - last_used) if last_used else float("inf")

            # Lower score = safer cleanup target.
            # Protect frequently/recently used footage while preferring
            # large, old, unused files when the cache needs space.
            age_days = age / 86400 if age != float("inf") else 3650
            size_gb = size / (1024 ** 3)

            score = (
                use_count * 100
                + max(0, 365 - min(age_days, 365)) * 0.5
                - size_gb * 10
            )

            candidates.append((score, path, size))

        except OSError:
            pass

    candidates.sort(key=lambda x: x[0])

    for _, path, size in candidates:
        if freed >= need:
            break

        try:
            path.unlink()
            freed += size
            catalog.pop(str(path.resolve()), None)
        except OSError:
            pass

    save_catalog(catalog)

    return freed


def report(catalog):
    cache_total = total_cache_bytes()
    library_total = library_bytes()

    print(f"FOOTAGE_COUNT={len(catalog)}")
    print(f"CACHE_FOOTAGE_COUNT={sum(1 for x in catalog.values() if x.get('storage_class') == 'cache')}")
    print(f"CURATED_FOOTAGE_COUNT={sum(1 for x in catalog.values() if x.get('storage_class') == 'curated')}")
    print(f"CACHE_BYTES={cache_total}")
    print(f"CACHE_GB={cache_total / 1024**3:.2f}")
    print(f"LIBRARY_GB={library_total / 1024**3:.2f}")
    print(f"MAX_GB={MAX_BYTES / 1024**3:.2f}")
    print(f"OVER_LIMIT={'YES' if cache_total > MAX_BYTES else 'NO'}")


def main():
    CLIP_DIR.mkdir(parents=True, exist_ok=True)

    catalog = scan()

    freed = cleanup()

    if freed:
        catalog = scan()

    report(catalog)

    if freed:
        print(f"CLEANUP_FREED_BYTES={freed}")
    else:
        print("CLEANUP_FREED_BYTES=0")

    print(f"CATALOG={CATALOG}")


if __name__ == "__main__":
    main()
