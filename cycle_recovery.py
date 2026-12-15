"""Hash-verified, cycle-local recovery planning for Hermes production."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from production.media_validation import validate_media

STAGES = ("script", "narration", "footage", "render")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class CycleRecovery:
    def __init__(self, cycles_root: str | Path, cycle_id: str,
                 media_validator: Callable = validate_media,
                 upload_history_path: str | Path | None = None):
        if not cycle_id or Path(cycle_id).name != cycle_id or cycle_id in {".", ".."}:
            raise ValueError("invalid cycle ID")
        self.cycles_root = Path(cycles_root).resolve()
        self.cycle_id = cycle_id
        self.cycle_dir = (self.cycles_root / cycle_id).resolve()
        if self.cycle_dir.parent != self.cycles_root:
            raise ValueError("cycle directory escaped cycles root")
        self.manifest_path = self.cycle_dir / "project.json"
        self.state_path = self.cycle_dir / "resume_state.json"
        self.publish_path = self.cycle_dir / "publish_attempt.json"
        self.media_validator = media_validator
        self.upload_history_path = Path(upload_history_path) if upload_history_path else (            Path(__file__).resolve().parent / ".private" / "youtube" / "upload_history.json")

    def _load_manifest(self) -> dict:
        data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("cycle_id") != self.cycle_id:
            raise ValueError("saved manifest cycle_id does not match requested cycle")
        return data

    def _inside_cycle(self, value: str | Path, *, strict: bool = True) -> Path:
        path = Path(value).resolve(strict=strict)
        if not path.is_relative_to(self.cycle_dir):
            raise ValueError(f"cycle artifact is outside the cycle directory: {path}")
        return path

    def audit(self) -> dict:
        """Recompute artifact validity; never trust status flags without hashes."""
        manifest = self._load_manifest()
        try:
            prior = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            prior = {}
        prior_stages = prior.get("stages", {}) if isinstance(prior.get("stages"), dict) else {}
        report: dict = {"cycle_id": self.cycle_id, "stages": {}, "pending": None}
        script_path = None
        script_hash = None
        try:
            script_path = self._inside_cycle(manifest.get("script_path", ""))
            script_hash = sha256_file(script_path)
            previous = prior_stages.get("script", {})
            valid = not (previous.get("valid") is True and previous.get("sha256") != script_hash)
            report["stages"]["script"] = {"valid": valid, "sha256": script_hash, "path": str(script_path)}
        except (OSError, ValueError, TypeError) as exc:
            report["stages"]["script"] = {"valid": False, "error": f"{type(exc).__name__}: {exc}"}

        narration_path = None
        narration_hash = None
        narration_valid = False
        try:
            narration_path = self._inside_cycle(manifest.get("narration", ""))
            narration_script_path = self._inside_cycle(
                manifest.get("narration_script_path") or manifest.get("script_path", "")
            )
            source_path = narration_path.with_suffix(narration_path.suffix + ".source.json")
            timing_path = narration_path.with_suffix(narration_path.suffix + ".timings.json")
            source = json.loads(source_path.read_text(encoding="utf-8"))
            timing = json.loads(timing_path.read_text(encoding="utf-8"))
            narration_hash = sha256_file(narration_path)
            narration_script_hash = sha256_file(narration_script_path)
            narration_valid = bool(
                script_hash
                and source.get("provider") == "edge-tts"
                and source.get("generator") == "production/edge_tts_narration.py"
                and source.get("voice") == "en-US-AndrewNeural"
                and source.get("output") == str(narration_path)
                and source.get("script_path") == str(narration_script_path)
                and source.get("sha256") == narration_hash
                and source.get("script_sha256") == narration_script_hash
                and source.get("timings_path") == str(timing_path)
                and source.get("timings_sha256") == sha256_file(timing_path)
                and timing.get("audio_sha256") == narration_hash
                and timing.get("script_sha256") == narration_script_hash
                and timing.get("generator") == "production/edge_tts_narration.py"
                and timing.get("voice") == "en-US-AndrewNeural"
                and timing.get("audio_path") == str(narration_path)
                and timing.get("script_path") == str(narration_script_path)
                and isinstance(timing.get("audio_duration_s"), (int, float))
                and timing.get("audio_duration_s", 0) > 0
                and bool(timing.get("word_boundaries"))
            )
            timing_hash = sha256_file(timing_path)
            previous = prior_stages.get("narration", {})
            if previous.get("valid") is True and (
                previous.get("sha256") != narration_hash or previous.get("timings_sha256") != timing_hash
            ):
                narration_valid = False
            report["stages"]["narration"] = {
                "valid": narration_valid, "path": str(narration_path),
                "sha256": narration_hash, "timings_sha256": timing_hash,
            }
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            report["stages"]["narration"] = {"valid": False, "error": f"{type(exc).__name__}: {exc}"}

        clips = manifest.get("clips") if isinstance(manifest.get("clips"), list) else []
        clip_facts = []
        footage_valid = bool(clips)
        for clip in clips:
            try:
                asset = Path(str(clip.get("path", ""))).resolve(strict=True)
                digest = sha256_file(asset)
                clip_facts.append({"path": str(asset), "sha256": digest})
            except (OSError, ValueError, TypeError) as exc:
                footage_valid = False
                clip_facts.append({"path": str(clip.get("path", "")), "error": f"{type(exc).__name__}: {exc}"})
        previous = prior_stages.get("footage", {})
        def unique_asset_facts(items):
            return sorted({
                (str(item.get("path")), str(item.get("sha256")))
                for item in items if isinstance(item, dict) and item.get("sha256")
            })

        if (previous.get("valid") is True
                and unique_asset_facts(previous.get("assets", [])) != unique_asset_facts(clip_facts)):
            footage_valid = False
        report["stages"]["footage"] = {
            "valid": footage_valid,
            "assets": [
                {"path": path, "sha256": digest}
                for path, digest in unique_asset_facts(clip_facts)
            ],
        }

        output = None
        output_hash = None
        render_valid = False
        try:
            output = self._inside_cycle(manifest.get("output", ""))
            output_hash = sha256_file(output)
            media = self.media_validator(output, min_duration_s=3.0, max_duration_s=180.0, deep=False)
            previous = prior_stages.get("render", {})
            render_valid = (
                not (previous.get("valid") is True and previous.get("sha256") != output_hash)
                and output.stat().st_size > 0
                and manifest.get("artifact_sha256") == output_hash
                and media.get("valid", True) is True
                and media.get("video_codec") == "h264"
                and media.get("audio_codec") == "aac"
                and media.get("width") == 1080 and media.get("height") == 1920
            )
            report["stages"]["render"] = {
                "valid": render_valid, "path": str(output), "sha256": output_hash,
                "media": media,
            }
        except (OSError, ValueError, TypeError) as exc:
            report["stages"]["render"] = {"valid": False, "error": f"{type(exc).__name__}: {exc}"}

        # Downstream artifacts are reusable only while all their inputs validate.
        if not report["stages"]["script"]["valid"]:
            report["stages"]["narration"]["valid"] = False
        if not (report["stages"]["script"]["valid"] and narration_valid and footage_valid):
            report["stages"]["render"]["valid"] = False
        report["pending"] = next((stage for stage in STAGES
                                  if not report["stages"][stage]["valid"]), None)
        report["all_valid"] = report["pending"] is None
        report["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        report["resume_count"] = int(prior.get("resume_count", 0)) + 1
        report["attempts_by_stage"] = prior.get("attempts_by_stage", {})
        atomic_json(self.state_path, report)
        return report

    def invalidate_from(self, stage: str) -> None:
        """Clear saved validity from an intentionally rebuilt stage downstream."""
        if stage not in STAGES:
            raise ValueError(f"unknown recovery stage: {stage}")
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        downstream_map = {
            "script": ("script", "narration", "render"),
            "narration": ("narration", "render"),
            "footage": ("footage", "render"),
            "render": ("render",),
        }
        for downstream in downstream_map[stage]:
            saved = state.get("stages", {}).get(downstream)
            if isinstance(saved, dict):
                saved["valid"] = False
        atomic_json(self.state_path, state)

    def remaining_attempts(self, stage: str, maximum: int) -> int:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            state = {}
        used = int((state.get("attempts_by_stage") or {}).get(stage, 0))
        return max(0, maximum - used)

    def consume_attempt(self, stage: str, maximum: int) -> int:
        remaining = self.remaining_attempts(stage, maximum)
        if remaining <= 0:
            raise RuntimeError(f"recovery attempt limit exhausted for {stage} ({maximum})")
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        attempts = state.setdefault("attempts_by_stage", {})
        attempts[stage] = int(attempts.get(stage, 0)) + 1
        atomic_json(self.state_path, state)
        return attempts[stage]

