"""Canonical deterministic resolver and FFmpeg mixer for Shorts production audio."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from audio.audio_director import choose_music, load_config
from production.narration_timeline import words

AUDIO_ROOT = ROOT / "audio"
SFX_ROOT = AUDIO_ROOT / "sfx"
CONFIG_PATH = AUDIO_ROOT / "music_config.json"


def _config() -> dict[str, Any]:
    return load_config(CONFIG_PATH)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _duration(path: Path) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return float(result.stdout.strip())


def _intent(plan: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    raw_intent = plan.get("music_intent")
    if isinstance(raw_intent, dict):
        intent = dict(raw_intent)
    elif isinstance(raw_intent, str):
        # Models sometimes emit a useful prose description instead of the
        # documented object. Preserve it as atmosphere and continue with the
        # deterministic configured mood/energy defaults.
        intent = {"atmosphere": raw_intent.strip()} if raw_intent.strip() else {}
    else:
        intent = {}
    video_mood = plan.get("video_mood")
    if isinstance(video_mood, str) and video_mood.strip():
        intent.setdefault("video_mood", video_mood.strip())
    for source, target in (("music_mood", "mood"), ("energy_level", "energy"),
                          ("emotional_intensity", "intensity"), ("tension_level", "tension"),
                          ("desired_atmosphere", "atmosphere")):
        if intent.get(target) is None and intent.get(source) is not None:
            intent[target] = intent[source]
    defaults = config.get("music", {})
    for key in ("mood", "energy", "intensity", "tension", "atmosphere"):
        if intent.get(key) is None:
            intent[key] = defaults.get(f"default_{key}")
    return intent


def _timed_script_words(script: str, boundaries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    timed = []
    for event in boundaries:
        tokens = words(str(event.get("text", "")))
        if not tokens:
            continue
        start, end = float(event["start_s"]), float(event["end_s"])
        timed.extend({"word": token, "start_s": start, "end_s": end} for token in tokens)
    script_words = words(script)
    if [item["word"] for item in timed] != script_words:
        raise ValueError("SFX anchor resolution requires existing exact narration word-boundary alignment")
    return timed


def resolve_anchor(anchor_text: str, timed_words: list[dict[str, Any]]) -> float:
    anchor = words(anchor_text)
    if not anchor:
        raise ValueError("SFX event requires a nonempty anchor_text")
    all_words = [item["word"] for item in timed_words]
    size = len(anchor)
    for start in range(len(all_words) - size + 1):
        if all_words[start:start + size] == anchor:
            return float(timed_words[start]["start_s"])
    raise ValueError(f"SFX narration anchor was not found in the script: {anchor_text!r}")


_CATEGORY_TERMS = {
    "whoosh": ("whoosh", "swoosh", "swish"),
    "transition": ("transition", "sweep", "soft whoosh"),
    "impact": ("impact", "thud", "punch"),
    "hit": ("hit", "cinematic hit", "boom"),
    "riser": ("riser", "build", "uplifter"),
    "reveal": ("reveal", "sparkle", "shimmer"),
    "notification": ("notification", "message", "alert", "click"),
    "ambient": ("ambient", "room tone", "atmosphere", "wind"),
    "suspense": ("suspense", "tension", "drone", "heartbeat"),
    "emphasis": ("emphasis", "soft accent", "subtle hit"),
}


def _find_sfx(category: str, config: dict[str, Any]) -> Path | None:
    allowed = {"." + str(item).lower().lstrip(".") for item in config.get("music", {}).get("allowed_formats", [])}
    if not SFX_ROOT.is_dir():
        return None
    terms = _CATEGORY_TERMS.get(category.casefold(), (category.casefold(),))
    matches = []
    for path in SFX_ROOT.rglob("*"):
        if not path.is_file() or (allowed and path.suffix.casefold() not in allowed):
            continue
        name = re.sub(r"[^a-z0-9]+", " ", " ".join((path.stem, *path.relative_to(SFX_ROOT).parts[:-1])).casefold())
        if any(term in name for term in terms):
            matches.append(path.resolve())
    return sorted(matches, key=lambda path: str(path).casefold())[0] if matches else None


def resolve_audio_plan(project: dict[str, Any], script: str, timings: dict[str, Any],
                       *, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve local music, SFX filenames, and event times from narration anchors."""
    config = config or _config()
    raw_plan = project.get("audio_plan")
    source_plan = dict(raw_plan) if isinstance(raw_plan, dict) else {}
    intent = _intent(source_plan, config)
    selected = choose_music(intent, config=config)
    if selected is None:
        raise FileNotFoundError(
            f"MANDATORY_MUSIC_MISSING: no existing playable local track matches intent {intent!r} "
            f"in {AUDIO_ROOT / 'music'} and {AUDIO_ROOT / 'music_catalog.json'}"
        )
    music_path = Path(selected["path"]).resolve(strict=True)
    timed_words = _timed_script_words(script, timings.get("word_boundaries", []))
    sfx_settings = config.get("sfx", {})
    seen_ids = set()
    resolved, missing = [], []
    previous_end = -1.0
    planned_events = list(source_plan.get("sfx_events") or [])
    def event_order(item):
        index, event = item
        if not isinstance(event, dict):
            return (float("inf"), index)
        try:
            anchor = str(event.get("anchor_text") or event.get("anchor") or "")
            return (resolve_anchor(anchor, timed_words), index)
        except ValueError:
            return (float("inf"), index)
    for index, event in sorted(enumerate(planned_events), key=event_order):
        if not isinstance(event, dict):
            continue
        event_id = str(event.get("event_id") or f"sfx-{index + 1}")
        if event_id in seen_ids:
            continue
        seen_ids.add(event_id)
        category = str(event.get("category") or "").strip().casefold()
        if category not in _CATEGORY_TERMS:
            missing.append({"event_id": event_id, "reason": "unknown SFX category", "category": category})
            continue
        asset = _find_sfx(category, config)
        if asset is None:
            missing.append({"event_id": event_id, "reason": "no matching local SFX asset", "category": category})
            continue
        anchor = str(event.get("anchor_text") or event.get("anchor") or "")
        try:
            start = resolve_anchor(anchor, timed_words)
        except ValueError as exc:
            missing.append({"event_id": event_id, "reason": str(exc), "category": category})
            continue
        try:
            asset_duration = _duration(asset)
        except (OSError, ValueError, subprocess.SubprocessError):
            missing.append({"event_id": event_id, "reason": f"unreadable local SFX asset: {asset}", "category": category})
            continue
        try:
            duration = min(asset_duration, max(0.05, float(event.get("duration_s", asset_duration))))
        except (TypeError, ValueError):
            duration = asset_duration
        min_gap = float(sfx_settings.get("minimum_gap_seconds", 0.45))
        shifted = max(start, previous_end + min_gap if previous_end >= 0 else start)
        shift_limit = float(sfx_settings.get("maximum_collision_shift_seconds", 0.4))
        if shifted - start > shift_limit:
            missing.append({"event_id": event_id, "reason": "event overlaps another effect; skipped to keep the mix clear", "category": category})
            continue
        duration = min(duration, max(0.05, float(timings.get("audio_duration_s", 0)) - shifted))
        if duration <= 0:
            continue
        volume = event.get("volume")
        try:
            volume = float(volume) if volume is not None else float(sfx_settings.get("category_volumes", {}).get(category, sfx_settings.get("default_volume", 0.2)))
        except (TypeError, ValueError):
            volume = float(sfx_settings.get("default_volume", 0.2))
        resolved.append({
            "event_id": event_id, "category": category, "asset_path": str(asset),
            "asset_sha256": _sha256(asset), "anchor_text": anchor,
            "start_s": round(shifted, 3), "duration_s": round(duration, 3),
            "volume": max(0.0, min(1.0, volume)),
            "fade_in_s": max(0.0, float(event.get("fade_in_s", sfx_settings.get("default_fade_in", 0.03)))),
            "fade_out_s": max(0.0, float(event.get("fade_out_s", sfx_settings.get("default_fade_out", 0.15)))),
            "purpose": str(event.get("purpose") or "contextual emphasis"),
        })
        previous_end = shifted + duration
    result = {
        "video_mood": source_plan.get("video_mood", intent.get("mood")),
        "music_intent": intent,
        "music_path": str(music_path),
        "music_sha256": _sha256(music_path),
        "music_selection": {"filename": music_path.name, "score": selected.get("selection_score")},
        "music_volume": float(config.get("music", {}).get("mood_volumes", {}).get(
            str(intent.get("mood", "")).casefold(), config.get("music", {}).get("default_volume", 0.16))),
        "sfx_events": resolved,
        "sfx_missing": missing,
        "narration_settings": timings.get("synthesis_settings", {}),
    }
    return result


def _num(value: Any, default: float = 0.0) -> float:
    try:
        value = float(value)
        return value if value >= 0 else default
    except (TypeError, ValueError):
        return default


def _signed(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def build_filter_graph(duration: float, music_volume: float, sfx_events: list[dict[str, Any]],
                       config: dict[str, Any] | None = None,
                       narration_offset_s: float = 0.0,
                       agnes_audio_path: str | Path | None = None,
                       agnes_audio_duration_s: float | None = None) -> tuple[list[str], list[str]]:
    """Return FFmpeg input arguments and filter_complex graph for component tests."""
    config = config or _config()
    duck = config.get("ducking", {})
    narration = config.get("narration", {})
    compressor = narration.get("compressor", {})
    fades = config.get("fades", {})
    music_settings = config.get("music", {})
    master = config.get("master", {})
    voice_loudness = config.get("voice_loudness", {})
    loudness_filter = (
        f"loudnorm=I={_signed(voice_loudness.get('target_lufs'), -16):g}:"
        f"TP={_signed(voice_loudness.get('true_peak_db'), -1.5):g}:"
        f"LRA={max(1.0, _num(voice_loudness.get('loudness_range_lu'), 11)):g}"
    )
    narration_offset_s = max(0.0, float(narration_offset_s))
    inputs = ["-i", "{narration}", "-stream_loop", "-1", "-i", "{music}"]
    has_agnes_audio = agnes_audio_path is not None
    if has_agnes_audio:
        inputs += ["-i", "{agnes_audio}"]
    sfx_stream_start = 4 if has_agnes_audio else 3
    narration_splits = 2 + len(sfx_events)
    narration_labels = "".join(f"[narr_sfx{index}]" for index in range(len(sfx_events)))
    filters = [
        f"[1:a]highpass=f={_num(narration.get('highpass_hz'), 70):g},"
        f"acompressor=threshold={_signed(compressor.get('threshold_db'), -20)}dB:"
        f"ratio={max(1.0, _num(compressor.get('ratio'), 2))}:"
        f"attack={_num(compressor.get('attack_ms'), 8)}:release={_num(compressor.get('release_ms'), 120)}:"
        f"makeup={_num(compressor.get('makeup'), 1)},{loudness_filter},"
        f"aresample={int(master.get('sample_rate', 48000))},"
        f"asetpts=N/SR/TB,{f'adelay={int(round(narration_offset_s * 1000))}:all=1,' if narration_offset_s else ''}"
        f"volume=1,asplit={narration_splits}[narr_sc][narr_mix]{narration_labels};"
    ]
    sidechain_label = "narr_sc"
    mix_inputs = ["narr_mix"]
    if has_agnes_audio:
        agnes_duration = min(
            duration,
            _num(agnes_audio_duration_s, duration),
        )
        filters.append(
            f"[3:a]aresample={int(master.get('sample_rate', 48000))},"
            f"atrim=duration={agnes_duration:.6f},asetpts=PTS-STARTPTS,{loudness_filter},volume=1,"
            "asplit=2[agnes_mix][agnes_sc];"
            "[agnes_sc][narr_sc]amix=inputs=2:duration=longest:normalize=0[sidechain];"
        )
        sidechain_label = "sidechain"
        mix_inputs.append("agnes_mix")
    fade_in = min(_num(fades.get("music_in_seconds"), 0.8), duration / 2)
    fade_out = min(_num(fades.get("music_out_seconds"), 1.6), duration / 2)
    fade_start = max(0.0, duration - fade_out)
    duck_mix = max(0.0, min(1.0, _num(duck.get("mix"), 0.85)))
    volume = max(0.0, min(1.0, _num(music_volume, music_settings.get("default_volume", 0.16))))
    filters.append(
        f"[2:a]volume={volume},aresample={int(master.get('sample_rate', 48000))},"
        f"atrim=duration={duration:.6f},asetpts=N/SR/TB,"
        f"afade=t=in:st=0:d={fade_in:.3f},afade=t=out:st={fade_start:.6f}:d={fade_out:.3f}[music];"
        f"[music][{sidechain_label}]sidechaincompress=threshold={_num(duck.get('threshold'), 0.035)}:"
        f"ratio={max(1.0, _num(duck.get('ratio'), 8))}:attack={_num(duck.get('attack_ms'), 18)}:"
        f"release={_num(duck.get('release_ms'), 420)}:makeup={_num(duck.get('makeup'), 1)}:mix={duck_mix}[ducked];"
    )
    mix_inputs.append("ducked")
    for index, event in enumerate(sfx_events):
        stream = index + sfx_stream_start
        label = f"sfx{index}"
        start = min(duration, _num(event.get("start_s")) + narration_offset_s)
        event_duration = min(_num(event.get("duration_s"), 0.5), max(0.05, duration - start))
        fin = max(0.001, min(_num(event.get("fade_in_s"), 0.03), event_duration / 2))
        fout = max(0.001, min(_num(event.get("fade_out_s"), 0.15), event_duration / 2))
        delay_ms = int(round(start * 1000))
        inputs += ["-i", str(event["asset_path"])]
        filters.append(
            f"[{stream}:a]aresample={int(master.get('sample_rate', 48000))},"
            f"atrim=duration={event_duration:.6f},asetpts=PTS-STARTPTS,"
            f"volume={max(0.0, min(1.0, _num(event.get('volume'), 0.2)))},"
            f"afade=t=in:st=0:d={fin:.3f},"
            f"afade=t=out:st={max(0.0, event_duration - fout):.6f}:d={fout:.3f},"
            f"adelay={delay_ms}|{delay_ms}[{label}_raw];"
            f"[{label}_raw][narr_sfx{index}]sidechaincompress="
            f"threshold={_num(duck.get('threshold'), 0.035)}:ratio={max(1.0, _num(duck.get('ratio'), 8))}:"
            f"attack={_num(duck.get('attack_ms'), 18)}:release={_num(duck.get('release_ms'), 420)}:"
            f"makeup={_num(duck.get('makeup'), 1)}:mix={duck_mix}[{label}];"
        )
        mix_inputs.append(label)
    inputs_count = len(mix_inputs)
    labels = "".join(f"[{label}]" for label in mix_inputs)
    limiter = max(0.1, min(1.0, _num(master.get("limiter_ceiling"), 0.96)))
    out_label = "mixout"
    master_in = min(_num(fades.get("master_in_seconds"), 0.03), duration / 2)
    master_out = min(_num(fades.get("master_out_seconds"), 0.08), duration / 2)
    master_out_start = max(0.0, duration - master_out)
    filters.append(
        f"{labels}amix=inputs={inputs_count}:duration=first:dropout_transition=0:normalize=0,"
        f"alimiter=limit={limiter}:level=disabled,atrim=duration={duration:.6f},"
        f"aresample={int(master.get('sample_rate', 48000))},aformat=channel_layouts=stereo,"
        f"afade=t=in:st=0:d={master_in:.3f},"
        f"afade=t=out:st={master_out_start:.6f}:d={master_out:.3f}[{out_label}]"
    )
    return inputs, filters


def mix_video(video: str | Path, narration: str | Path, music: str | Path,
              output: str | Path, duration: float, sfx_events: list[dict[str, Any]] | None = None,
              *, music_volume: float | None = None, config: dict[str, Any] | None = None,
              narration_offset_s: float = 0.0,
              agnes_audio_path: str | Path | None = None,
              agnes_audio_duration_s: float | None = None) -> Path:
    config = config or _config()
    video, narration, music, output = map(Path, (video, narration, music, output))
    for path, label in ((video, "video"), (narration, "narration"), (music, "mandatory music")):
        if not path.is_file():
            raise FileNotFoundError(f"{label} file is missing: {path}")
    if agnes_audio_path is not None:
        agnes_audio_path = Path(agnes_audio_path)
        if not agnes_audio_path.is_file():
            raise FileNotFoundError(f"Agnes original audio file is missing: {agnes_audio_path}")
    if duration <= 0:
        raise ValueError("narration duration must be positive")
    output.parent.mkdir(parents=True, exist_ok=True)
    if music_volume is None:
        music_volume = config.get("music", {}).get("default_volume", 0.16)
    dynamic_inputs, filters = build_filter_graph(
        duration, music_volume, sfx_events or [], config,
        narration_offset_s=narration_offset_s,
        agnes_audio_path=agnes_audio_path,
        agnes_audio_duration_s=agnes_audio_duration_s,
    )
    inputs = ["-i", str(video)]
    for index in range(0, len(dynamic_inputs), 2):
        option, value = dynamic_inputs[index:index + 2]
        if value == "{narration}":
            value = str(narration)
        elif value == "{music}":
            value = str(music)
        elif value == "{agnes_audio}":
            value = str(agnes_audio_path)
        inputs += [option, value]
    graph = "".join(filters)
    master = config.get("master", {})
    command = ["ffmpeg", "-y", *inputs, "-filter_complex", graph,
               "-map", "0:v:0", "-map", "[mixout]", "-c:v", "copy",
               "-c:a", str(master.get("codec", "aac")), "-b:a", str(master.get("bitrate", "192k")),
               "-ar", str(int(master.get("sample_rate", 48000))), "-ac", str(int(master.get("channels", 2))),
               "-t", f"{duration:.6f}", "-movflags", "+faststart", str(output)]
    result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=900)
    if result.returncode:
        raise RuntimeError(f"FFmpeg audio mix failed ({result.returncode}): {(result.stderr or result.stdout)[-3000:]}")
    return output


def mix_audio(narration: str | Path, music: str | Path, output: str | Path,
              duration: float | None = None, sfx_events: list[dict[str, Any]] | None = None,
              *, music_volume: float | None = None, config: dict[str, Any] | None = None) -> Path:
    """Audio-only compatibility entry point using the same production graph."""
    config = config or _config()
    narration, music, output = map(Path, (narration, music, output))
    if duration is None:
        duration = _duration(narration)
    if music_volume is None:
        music_volume = config.get("music", {}).get("default_volume", 0.16)
    dynamic_inputs, filters = build_filter_graph(duration, music_volume, sfx_events or [], config)
    inputs = ["-f", "lavfi", "-i", f"anullsrc=r={int(config.get('master', {}).get('sample_rate', 48000))}:cl=stereo"]
    for index in range(0, len(dynamic_inputs), 2):
        option, value = dynamic_inputs[index:index + 2]
        inputs += [option, str(narration) if value == "{narration}" else str(music) if value == "{music}" else value]
    master = config.get("master", {})
    output.parent.mkdir(parents=True, exist_ok=True)
    command = ["ffmpeg", "-y", *inputs, "-filter_complex", "".join(filters),
               "-map", "[mixout]", "-vn", "-c:a", str(master.get("codec", "aac")),
               "-b:a", str(master.get("bitrate", "192k")),
               "-ar", str(int(master.get("sample_rate", 48000))),
               "-ac", str(int(master.get("channels", 2))), "-t", f"{duration:.6f}", str(output)]
    result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=900)
    if result.returncode:
        raise RuntimeError(f"FFmpeg audio mix failed ({result.returncode}): {(result.stderr or result.stdout)[-3000:]}")
    return output
