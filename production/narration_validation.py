"""Deterministic validation for cycle-local Edge TTS narration artifacts."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

VOICE = "en-US-AndrewNeural"
GENERATOR = "production/edge_tts_narration.py"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_cycle_narration(project_file: str | Path, data: dict) -> dict:
    """Validate exact cycle paths and generator-authored hash-bound metadata."""
    cycle_dir = Path(project_file).resolve(strict=True).parent
    expected_audio = (cycle_dir / "narration.mp3").resolve()
    canonical_script_value = data.get("script_path")
    script_value = data.get("narration_script_path") or canonical_script_value
    audio_value = data.get("narration")
    if not canonical_script_value or not script_value or not audio_value:
        raise ValueError("narration gate: project.json must identify script_path and narration")
    canonical_script = Path(canonical_script_value).resolve()
    script = Path(script_value).resolve()
    audio = Path(audio_value).resolve()
    if (not canonical_script.is_relative_to(cycle_dir) or canonical_script.parent != cycle_dir
            or not script.is_relative_to(cycle_dir) or script.parent != cycle_dir):
        raise ValueError(f"narration gate: source scripts must be cycle-local files in {cycle_dir}")
    if audio != expected_audio:
        raise ValueError(f"narration gate: narration must be this cycle's {expected_audio}; shared or alternate paths are forbidden")
    for path, label in ((canonical_script, "canonical script"), (script, "narration source script"),
                        (audio, "narration audio")):
        if not path.is_file():
            raise ValueError(f"narration gate: required {label} is missing: {path}")
    timings_path = Path(str(audio) + ".timings.json")
    source_path = Path(str(audio) + ".source.json")
    for path, label in ((timings_path, "timing metadata"), (source_path, "source metadata")):
        if not path.is_file():
            raise ValueError(f"narration gate: required {label} is missing: {path}")
    try:
        timings = json.loads(timings_path.read_text(encoding="utf-8"))
        source = json.loads(source_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"narration gate: invalid narration metadata JSON: {exc}") from exc
    audio_hash = sha256_file(audio)
    script_hash = sha256_file(script)
    timings_hash = sha256_file(timings_path)
    if source.get("generator") != GENERATOR:
        raise ValueError(f"narration gate: source metadata does not identify canonical generator {GENERATOR}")
    if source.get("provider") != "edge-tts":
        raise ValueError("narration gate: source provider must be edge-tts")
    if source.get("voice") != VOICE or timings.get("voice") != VOICE:
        raise ValueError(f"narration gate: voice must be {VOICE}")
    if (source.get("output") != str(audio) or source.get("sha256") != audio_hash
            or source.get("script_path") != str(script)
            or source.get("script_sha256") != script_hash):
        raise ValueError("narration gate: source metadata path or audio/script hash mismatch")
    if (source.get("timings_path") != str(timings_path)
            or source.get("timings_sha256") != timings_hash):
        raise ValueError("narration gate: source metadata timing path or hash mismatch")
    if (timings.get("provider") != "edge-tts" or timings.get("audio_path") != str(audio)
            or timings.get("script_path") != str(script)
            or timings.get("audio_sha256") != audio_hash
            or timings.get("script_sha256") != script_hash
            or not isinstance(timings.get("audio_duration_s"), (int, float))
            or timings.get("audio_duration_s", 0) <= 0
            or not isinstance(timings.get("word_boundaries"), list)
            or not timings["word_boundaries"]):
        raise ValueError("narration gate: timing metadata does not match script/audio or lacks duration/word boundaries")
    return {"script": script, "canonical_script": canonical_script,
            "audio": audio, "timings": timings_path,
            "source": source_path, "audio_sha256": audio_hash,
            "script_sha256": script_hash, "timings_sha256": timings_hash,
            "metadata": timings}
