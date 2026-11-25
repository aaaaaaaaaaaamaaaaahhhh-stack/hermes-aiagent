"""Deterministic selection from the user's local music library."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
AUDIO_DIR = ROOT / "audio"
CATALOG = AUDIO_DIR / "music_catalog.json"
CONFIG = AUDIO_DIR / "music_config.json"


def load_config(path: str | Path = CONFIG) -> dict[str, Any]:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def load_catalog(path: str | Path = CATALOG) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"tracks": []}
    return data if isinstance(data, dict) else {"tracks": []}


def _number(track: dict[str, Any], key: str, default: float = 0.5) -> float:
    try:
        return max(0.0, min(1.0, float(track.get(key, default))))
    except (TypeError, ValueError):
        return default


def score_track(track: dict[str, Any], intent: dict[str, Any], weights: dict[str, Any]) -> float:
    mood = str(intent.get("mood") or "").strip().casefold()
    track_mood = str(track.get("mood") or "").strip().casefold()
    score = float(weights.get("mood", 45)) * (1.0 if mood and mood == track_mood else 0.0)
    for field, weight_key in (("energy", "energy"), ("intensity", "intensity"), ("tension", "tension")):
        desired = intent.get(field)
        if desired is None:
            continue
        try:
            desired_value = max(0.0, min(1.0, float(desired)))
        except (TypeError, ValueError):
            continue
        score += float(weights.get(weight_key, 15)) * (1.0 - abs(_number(track, field) - desired_value))
    atmosphere = {token for token in re.findall(r"[a-z0-9]+", str(intent.get("atmosphere", "")).casefold()) if len(token) > 2}
    descriptor = " ".join(str(track.get(key) or "") for key in ("mood", "filename", "title", "artist", "instrumentation", "tags")).casefold()
    descriptor_words = set(re.findall(r"[a-z0-9]+", descriptor))
    if atmosphere:
        score += float(weights.get("atmosphere", 0)) * len(atmosphere & descriptor_words) / len(atmosphere)
    try:
        use_count = max(0.0, float(track.get("use_count", 0) or 0))
    except (TypeError, ValueError):
        use_count = 0.0
    score -= math.log1p(use_count) * float(weights.get("reuse_penalty", 2))
    return score


def choose_music(
    intent: dict[str, Any] | None = None,
    *,
    catalog_path: str | Path = CATALOG,
    audio_root: str | Path | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Choose the highest scoring existing local catalog item with stable tie-breaking."""
    config = config or load_config()
    settings = config.get("music", {})
    intent = dict(intent or {})
    for key in ("mood", "energy", "intensity", "tension"):
        if intent.get(key) is None and settings.get(f"default_{key}") is not None:
            intent[key] = settings[f"default_{key}"]
    root = Path(audio_root).resolve() if audio_root else Path(catalog_path).resolve().parent
    allowed = {"." + str(ext).lower().lstrip(".") for ext in settings.get("allowed_formats", [])}
    candidates = []
    catalog_tracks = load_catalog(catalog_path).get("tracks", [])
    known_paths = set()
    for raw in catalog_tracks:
        if not isinstance(raw, dict) or not raw.get("path"):
            continue
        candidate = Path(str(raw["path"]))
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            candidate = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not candidate.is_file() or (allowed and candidate.suffix.lower() not in allowed):
            continue
        known_paths.add(str(candidate))
        track = {**raw, "path": str(candidate)}
        candidates.append((score_track(track, intent, settings.get("selection_weights", {})), str(candidate), track))
    music_dir = root / "music"
    if music_dir.is_dir():
        for candidate in sorted(music_dir.rglob("*"), key=lambda path: str(path).casefold()):
            if not candidate.is_file() or candidate.suffix.lower() not in allowed:
                continue
            try:
                resolved = str(candidate.resolve(strict=True))
            except (OSError, RuntimeError):
                continue
            if resolved in known_paths:
                continue
            track = {"path": resolved, "filename": candidate.name,
                     "mood": candidate.parent.name.casefold(), "use_count": 0}
            candidates.append((score_track(track, intent, settings.get("selection_weights", {})), resolved, track))
    if not candidates:
        return None
    candidates.sort(key=lambda row: (-row[0], row[1].casefold()))
    return {**candidates[0][2], "selection_score": round(candidates[0][0], 4), "selection_intent": intent}


def build_audio_plan(mood: str | None = None, energy: float | None = None,
                     intensity: float | None = None, tension: float | None = None) -> dict[str, Any]:
    intent = {"mood": mood, "energy": energy, "intensity": intensity, "tension": tension}
    return {"music_intent": intent, "selected_music": choose_music(intent)}


if __name__ == "__main__":
    print(json.dumps(build_audio_plan(), indent=2))
