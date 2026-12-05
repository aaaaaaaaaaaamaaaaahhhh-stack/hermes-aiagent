#!/usr/bin/env python3
"""Prune old local production artifacts and unused downloaded footage."""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


RETENTION_DAYS = 7
VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}
PEXELS_FILE = re.compile(r"^pexels_\d+\.[^.]+$", re.IGNORECASE)


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _cycle_state(path: Path, cycle_id: str) -> dict[str, Any] | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None

    events = []
    try:
        for line in lines:
            if line.strip():
                event = json.loads(line)
                if not isinstance(event, dict) or event.get("cycle_id") != cycle_id:
                    return None
                events.append(event)
    except json.JSONDecodeError:
        return None

    unresolved_schedule_attempt = False
    terminal_event = None
    for event in events:
        if event.get("stage") == "publishing" and event.get("action") == "schedule_attempt":
            status = str(event.get("status", "")).upper()
            if status == "STARTED":
                unresolved_schedule_attempt = True
            elif status == "SUCCESS":
                unresolved_schedule_attempt = False
        if event.get("stage") == "cycle" and event.get("action") == "finished":
            terminal_event = event

    if terminal_event is None:
        return None
    finished_at = _parse_timestamp(terminal_event.get("timestamp"))
    status = str(terminal_event.get("status", "")).upper()
    if finished_at is None or status not in {"SUCCESS", "FAILED"}:
        return None
    return {
        "finished_at": finished_at,
        "status": status,
        "unresolved_schedule_attempt": unresolved_schedule_attempt,
    }


def _manifest_clip_paths(manifest_path: Path, cycle_id: str) -> set[Path] | None:
    if manifest_path.is_symlink():
        return None
    if not manifest_path.is_file():
        return set()
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, dict) or manifest.get("cycle_id") != cycle_id:
        return None
    clips = manifest.get("clips", [])
    if not isinstance(clips, list):
        return None
    paths: set[Path] = set()
    for clip in clips:
        if not isinstance(clip, dict):
            return None
        raw_path = clip.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            return None
        paths.add(Path(raw_path).expanduser().resolve())
    return paths


def _remove_cycle_media(cycle_dir: Path, errors: list[str]) -> int:
    freed = 0
    for path in sorted(cycle_dir.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if path.is_symlink():
            continue
        if path.is_file() and path.name != "project.json":
            try:
                size = path.stat().st_size
                path.unlink()
                freed += size
            except OSError as exc:
                errors.append(f"could not remove cycle file {path}: {exc}")
        elif path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass
    return freed


def _catalog_timestamp(item: dict[str, Any]) -> float | None:
    value = item.get("last_used")
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        parsed = _parse_timestamp(value)
        return parsed.timestamp() if parsed else float("inf")


def _write_catalog(path: Path, catalog: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".footage_catalog_", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(catalog, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def cleanup_old_storage(
    *,
    cycles_dir: Path,
    logs_dir: Path,
    footage_dir: Path,
    downloaded_dir: Path,
    catalog_path: Path,
    now: datetime | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Delete media from finished cycles and unused downloads older than seven days."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    cutoff = now.astimezone(timezone.utc) - timedelta(days=RETENTION_DAYS)
    result: dict[str, Any] = {
        "retention_days": RETENTION_DAYS,
        "dry_run": dry_run,
        "cycles_pruned": 0,
        "cycle_bytes_freed": 0,
        "footage_files_pruned": 0,
        "footage_bytes_freed": 0,
        "errors": [],
    }
    errors: list[str] = result["errors"]

    states = {}
    for event_path in logs_dir.glob("cycle_*.jsonl"):
        cycle_id = event_path.name[len("cycle_"):-len(".jsonl")]
        state = _cycle_state(event_path, cycle_id)
        if state is not None:
            states[cycle_id] = state

    protected_clip_paths: set[Path] = set()
    prunable_cycles: list[Path] = []
    unknown_manifest = False
    if cycles_dir.exists():
        for cycle_dir in cycles_dir.iterdir():
            if not cycle_dir.is_dir() or cycle_dir.is_symlink():
                continue
            state = states.get(cycle_dir.name)
            expired = (
                state is not None
                and not state["unresolved_schedule_attempt"]
                and state["finished_at"] <= cutoff
            )
            clip_paths = _manifest_clip_paths(cycle_dir / "project.json", cycle_dir.name)
            if clip_paths is None:
                unknown_manifest = True
                errors.append(f"invalid or mismatched cycle manifest; preserved {cycle_dir}")
                continue
            if expired:
                prunable_cycles.append(cycle_dir)
            else:
                protected_clip_paths.update(clip_paths)

    for cycle_dir in prunable_cycles:
        manifest = cycle_dir / "project.json"
        if not dry_run:
            freed = _remove_cycle_media(cycle_dir, errors)
        else:
            freed = sum(
                path.stat().st_size
                for path in cycle_dir.rglob("*")
                if path.is_file() and not path.is_symlink() and path.name != "project.json"
            )
        result["cycle_bytes_freed"] += freed
        result["cycles_pruned"] += 1
        if manifest.is_symlink():
            errors.append(f"refused symlink cycle manifest {manifest}")

    try:
        catalog = json.loads(catalog_path.read_text(encoding="utf-8")) if catalog_path.exists() else {}
        if not isinstance(catalog, dict):
            raise ValueError("footage catalog must be a JSON object")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        catalog = {}
        unknown_manifest = True
        errors.append(f"footage catalog unreadable; preserved downloaded footage: {exc}")

    catalog_by_path: dict[Path, tuple[str, dict[str, Any]]] = {}
    for key, item in catalog.items():
        if not isinstance(item, dict):
            continue
        raw_path = item.get("path") or key
        if isinstance(raw_path, str) and raw_path:
            catalog_by_path[Path(raw_path).expanduser().resolve()] = (key, item)

    deleted_catalog_keys: set[str] = set()
    cutoff_epoch = cutoff.timestamp()
    for root in (footage_dir, downloaded_dir):
        if not root.exists():
            continue
        resolved_root = root.resolve()
        for path in root.rglob("*"):
            if not path.is_file() or path.is_symlink() or path.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            if root == footage_dir and not PEXELS_FILE.fullmatch(path.name):
                continue
            resolved_path = path.resolve()
            if resolved_path in protected_clip_paths:
                continue
            try:
                resolved_path.relative_to(resolved_root)
                stat = path.stat()
            except (OSError, ValueError):
                continue
            if stat.st_mtime > cutoff_epoch:
                continue

            catalog_entry = catalog_by_path.get(resolved_path)
            catalog_key, item = catalog_entry if catalog_entry else ("", {})
            last_used = _catalog_timestamp(item)
            if last_used is not None and last_used >= cutoff_epoch:
                continue
            try:
                use_count = int(item.get("use_count", 0) or 0)
            except (TypeError, ValueError):
                continue
            if use_count > 0 and last_used is None:
                continue
            if unknown_manifest:
                continue

            size = stat.st_size
            if not dry_run:
                try:
                    path.unlink()
                except OSError as exc:
                    errors.append(f"could not remove footage file {path}: {exc}")
                    continue
                if catalog_key:
                    deleted_catalog_keys.add(catalog_key)
            result["footage_files_pruned"] += 1
            result["footage_bytes_freed"] += size

    if deleted_catalog_keys and not dry_run:
        for key in deleted_catalog_keys:
            catalog.pop(key, None)
        try:
            _write_catalog(catalog_path, catalog)
        except OSError as exc:
            errors.append(f"could not update footage catalog: {exc}")

    return result


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="report old artifacts without deleting")
    mode.add_argument("--delete", action="store_true", help="permanently delete expired artifacts")
    args = parser.parse_args()

    base = Path(__file__).resolve().parents[1]
    workspace = base / "growth_workspace"
    result = cleanup_old_storage(
        cycles_dir=workspace / "cycles",
        logs_dir=base / "logs" / "cycles",
        footage_dir=workspace / "footage",
        downloaded_dir=workspace / "downloaded_clips",
        catalog_path=workspace / "footage_catalog.json",
        dry_run=args.dry_run,
    )
    print("STORAGE_CLEANUP=" + json.dumps(result, sort_keys=True))
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
