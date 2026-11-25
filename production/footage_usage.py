#!/usr/bin/env python3

import json
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
CATALOG = BASE / "growth_workspace" / "footage_catalog.json"


def mark_used(paths):
    if not CATALOG.exists():
        print("FOOTAGE_USAGE_ERROR=Catalog not found")
        return 1

    try:
        catalog = json.loads(CATALOG.read_text())
    except Exception as e:
        print(f"FOOTAGE_USAGE_ERROR={e}")
        return 1

    updated = 0
    now = time.time()

    for raw in paths:
        path = Path(raw).expanduser().resolve()
        key = str(path)

        if key not in catalog:
            continue

        item = catalog[key]
        item["use_count"] = int(item.get("use_count", 0)) + 1
        item["last_used"] = now
        item["updated"] = now
        updated += 1

    CATALOG.write_text(json.dumps(catalog, indent=2))

    print(f"FOOTAGE_USAGE_UPDATED={updated}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: footage_usage.py <clip1> [clip2 ...]")
        raise SystemExit(1)

    raise SystemExit(mark_used(sys.argv[1:]))
