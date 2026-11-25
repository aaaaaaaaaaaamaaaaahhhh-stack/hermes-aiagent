"""Content-addressed reuse checks for expensive production inputs."""
import hashlib
import json
from pathlib import Path


def _settings_fingerprint(settings: dict) -> str:
    payload = json.dumps(settings, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def narration_cache_valid(script: Path, output: Path, voice: str, settings: dict | None = None) -> bool:
    """Return true only when audio, source manifest, and word timings match inputs."""
    try:
        source = json.loads(output.with_suffix(output.suffix + ".source.json").read_text(encoding="utf-8"))
        timings_path = output.with_suffix(output.suffix + ".timings.json")
        timings = json.loads(timings_path.read_text(encoding="utf-8"))
        audio_hash = hashlib.sha256(output.read_bytes()).hexdigest()
        script_hash = hashlib.sha256(script.read_bytes()).hexdigest()
        timing_hash = hashlib.sha256(timings_path.read_bytes()).hexdigest()
        if settings is None:
            config_path = Path(__file__).resolve().parents[1] / "audio" / "music_config.json"
            settings = json.loads(config_path.read_text(encoding="utf-8")).get("narration", {})
        settings = {**settings, "voice": voice}
        settings_hash = _settings_fingerprint(settings)
        return bool(
            output.stat().st_size >= 1024
            and source.get("generator") == "production/edge_tts_narration.py"
            and source.get("provider") == "edge-tts"
            and source.get("voice") == voice
            and source.get("synthesis_settings") == settings
            and source.get("synthesis_settings_sha256") == settings_hash
            and source.get("output") == str(output)
            and source.get("sha256") == audio_hash
            and source.get("script_sha256") == script_hash
            and source.get("script_path") == str(script.resolve())
            and source.get("timings_path") == str(timings_path)
            and source.get("timings_sha256") == timing_hash
            and timings.get("audio_sha256") == audio_hash
            and timings.get("script_sha256") == script_hash
            and timings.get("generator") == "production/edge_tts_narration.py"
            and timings.get("voice") == voice
            and timings.get("synthesis_settings") == settings
            and timings.get("synthesis_settings_sha256") == settings_hash
            and timings.get("audio_path") == str(output.resolve())
            and timings.get("script_path") == str(script.resolve())
            and isinstance(timings.get("audio_duration_s"), (int, float))
            and timings.get("audio_duration_s", 0) > 0
            and timings.get("word_boundaries")
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return False

