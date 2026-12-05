#!/usr/bin/env python3
"""Create narration only with the configured Microsoft Edge TTS voice."""

import argparse
import asyncio
import aiohttp
import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path
import sys

import edge_tts
import edge_tts.communicate as communicate
from edge_tts.constants import TRUSTED_CLIENT_TOKEN
try:
    from .narration_timeline import edge_ticks_to_seconds, words
except ImportError:
    from narration_timeline import edge_ticks_to_seconds, words

communicate.WSS_URL = (
    "wss://api.msedgeservices.com/tts/cognitiveservices/websocket/v1"
    f"?Ocp-Apim-Subscription-Key={TRUSTED_CLIENT_TOKEN}"
)

VOICE = "en-US-AndrewNeural"
GENERATOR = "production/edge_tts_narration.py"
CONFIG = Path(__file__).resolve().parents[1] / "audio" / "music_config.json"
SYNTHESIS_ATTEMPTS = 3
RETRYABLE_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504}


def load_narration_settings():
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    settings = dict(config.get("narration", {}))
    settings["voice"] = VOICE
    return settings


async def synthesize(text, output, settings=None):
    settings = dict(settings or load_narration_settings())
    for attempt in range(1, SYNTHESIS_ATTEMPTS + 1):
        communicator = edge_tts.Communicate(
            text=text, voice=VOICE, rate=settings["rate"], pitch=settings["pitch"],
            volume=settings["volume"], boundary="WordBoundary",
        )
        boundaries = []
        try:
            with output.open("wb") as audio:
                async for event in communicator.stream():
                    if event["type"] == "audio":
                        audio.write(event["data"])
                    elif event["type"] == "WordBoundary":
                        start_s, end_s = edge_ticks_to_seconds(event.get("offset"), event.get("duration"))
                        boundaries.append({
                            "text": str(event.get("text", "")),
                            "start_s": start_s,
                            "end_s": end_s,
                        })
            if not boundaries:
                raise RuntimeError("Edge TTS returned no word-boundary alignment metadata")
            return boundaries
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            status = getattr(exc, "status", None)
            retryable = (
                isinstance(exc, (aiohttp.ClientConnectionError, asyncio.TimeoutError))
                or status in RETRYABLE_STATUS_CODES
            )
            if not retryable or attempt == SYNTHESIS_ATTEMPTS:
                raise
            delay = min(60, 30 * attempt) if status == 429 else min(8, 2 ** (attempt - 1))
            print(
                f"NARRATION_RETRY=provider attempt={attempt}/{SYNTHESIS_ATTEMPTS} "
                f"delay={delay}s status={status or 'connection'}",
                file=sys.stderr,
            )
            await asyncio.sleep(delay)


def _pause_points(text, boundaries, settings):
    """Return sentence/paragraph rests at exact aligned word-boundary times."""
    matches = list(re.finditer(r"[\w]+(?:['’][\w]+)*", text))
    timed_words = []
    for boundary_index, event in enumerate(boundaries):
        timed_words.extend((token, boundary_index) for token in words(event.get("text", "")))
    if not matches or [token for token, _ in timed_words] != words(text):
        return []

    sentence_pause = max(0.0, float(settings.get("sentence_pause_seconds", 0.0)))
    paragraph_pause = max(sentence_pause, float(settings.get("paragraph_pause_seconds", sentence_pause)))
    points = {}
    for index, match in enumerate(matches[:-1]):
        between = text[match.end():matches[index + 1].start()]
        if not re.search(r"[.!?]", between):
            continue
        boundary = boundaries[timed_words[index][1]]
        try:
            cut = float(boundary["end_s"])
        except (KeyError, TypeError, ValueError):
            continue
        pause = paragraph_pause if re.search(r"\n\s*\n", between) else sentence_pause
        if pause > 0:
            points[cut] = max(points.get(cut, 0.0), pause)
    return sorted(points.items())


def _insert_pauses(output, points, boundaries, duration):
    """Insert PCM silence after punctuation and shift word-boundary times with it."""
    if not points:
        return boundaries, duration
    segment_count = len(points) + 1
    labels = "".join(f"[src{index}]" for index in range(segment_count))
    filters = [f"[0:a]asplit={segment_count}{labels};"]
    timeline_labels = []
    previous = 0.0
    for index, (cut, pause) in enumerate(points):
        filters.append(
            f"[src{index}]atrim=start={previous:.6f}:end={cut:.6f},"
            f"asetpts=PTS-STARTPTS,aresample=48000,aformat=channel_layouts=stereo[seg{index}];"
        )
        filters.append(
            f"anullsrc=channel_layout=stereo:sample_rate=48000,"
            f"atrim=duration={pause:.6f}[sil{index}];"
        )
        timeline_labels.extend((f"[seg{index}]", f"[sil{index}]"))
        previous = cut
    filters.append(
        f"[src{segment_count - 1}]atrim=start={previous:.6f}:end={duration:.6f},"
        f"asetpts=PTS-STARTPTS,aresample=48000,aformat=channel_layouts=stereo[seg{segment_count - 1}];"
    )
    timeline_labels.append(f"[seg{segment_count - 1}]")
    filters.append("".join(timeline_labels) + f"concat=n={len(timeline_labels)}:v=0:a=1[out]")

    with tempfile.NamedTemporaryFile(prefix=".narration-paused-", suffix=".mp3",
                                     dir=output.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        result = subprocess.run([
            "ffmpeg", "-v", "error", "-y", "-i", str(output),
            "-filter_complex", "".join(filters), "-map", "[out]",
            "-c:a", "libmp3lame", "-q:a", "3", "-ar", "48000", "-ac", "2", str(temporary),
        ], capture_output=True, text=True, check=False, timeout=120)
        if result.returncode:
            raise RuntimeError(f"Could not add narration pauses: {(result.stderr or result.stdout)[-1500:]}")
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)

    shifted = []
    for event in boundaries:
        item = dict(event)
        offset = sum(pause for cut, pause in points if float(item["start_s"]) >= cut)
        item["start_s"] = round(float(item["start_s"]) + offset, 6)
        item["end_s"] = round(float(item["end_s"]) + offset, 6)
        shifted.append(item)
    return shifted, duration + sum(pause for _, pause in points)


try:
    from .artifact_reuse import narration_cache_valid
except ImportError:
    from artifact_reuse import narration_cache_valid

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("script", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()

    script = args.script.resolve(strict=True)
    text = script.read_text(encoding="utf-8").strip()
    if not text:
        parser.error("narration script is empty")

    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    settings = load_narration_settings()
    if narration_cache_valid(script, output, VOICE, settings):
        print("NARRATION_REUSED=true")
        print(f"NARRATION_PROVIDER=edge-tts")
        print(f"NARRATION_VOICE={VOICE}")
        print(f"NARRATION_SETTINGS={json.dumps(settings, sort_keys=True)}")
        print(f"NARRATION_PATH={output}")
        print(f"NARRATION_TIMINGS_PATH={output.with_suffix(output.suffix + '.timings.json')}")
        return
    boundaries = asyncio.run(synthesize(text, output, settings))
    if not output.is_file() or output.stat().st_size < 1024:
        raise RuntimeError("Edge TTS returned no usable narration audio")

    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:stream=codec_type", "-of", "json", str(output)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    streams = json.loads(probe.stdout).get("streams", [])
    if not streams or streams[0].get("codec_type") != "audio":
        raise RuntimeError("Edge TTS output contains no audio stream")

    duration_s = float(json.loads(probe.stdout).get("format", {}).get("duration", 0))
    original_duration = duration_s
    pause_points = _pause_points(text, boundaries, settings)
    try:
        boundaries, _ = _insert_pauses(output, pause_points, boundaries, duration_s)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"NARRATION_PAUSES_SKIPPED={type(exc).__name__}: {exc}")
        pause_points = []
    if pause_points:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
             "default=noprint_wrappers=1:nokey=1", str(output)],
            capture_output=True, text=True, timeout=30, check=True,
        )
        duration_s = float(probe.stdout.strip())
        print(f"NARRATION_PAUSES_INSERTED={len(pause_points)}")
        print(f"NARRATION_PAUSE_DURATION_SECONDS={duration_s - original_duration:.3f}")
    audio_hash = hashlib.sha256(output.read_bytes()).hexdigest()
    script_hash = hashlib.sha256(script.read_bytes()).hexdigest()
    timings_path = output.with_suffix(output.suffix + ".timings.json")
    timings = {
        "provider": "edge-tts", "voice": VOICE, "generator": GENERATOR,
        "synthesis_settings": settings,
        "synthesis_settings_sha256": hashlib.sha256(
            json.dumps(settings, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest(),
        "audio_path": str(output), "audio_sha256": audio_hash,
        "script_path": str(script), "script_sha256": script_hash,
        "audio_duration_s": duration_s, "word_boundaries": boundaries,
    }
    timings_path.write_text(json.dumps(timings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    manifest = {
        "generator": GENERATOR,
        "provider": "edge-tts",
        "voice": VOICE,
        "synthesis_settings": settings,
        "synthesis_settings_sha256": timings["synthesis_settings_sha256"],
        "output": str(output),
        "sha256": audio_hash,
        "script_sha256": script_hash,
        "script_path": str(script),
        "duration_s": duration_s,
        "timings_path": str(timings_path),
        "timings_sha256": hashlib.sha256(timings_path.read_bytes()).hexdigest(),
        "word_boundary_count": len(boundaries),
    }
    output.with_suffix(output.suffix + ".source.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    print(f"NARRATION_PROVIDER=edge-tts")
    print(f"NARRATION_VOICE={VOICE}")
    print(f"NARRATION_SETTINGS={json.dumps(settings, sort_keys=True)}")
    print(f"NARRATION_PATH={output}")
    print(f"NARRATION_DURATION_SECONDS={duration_s:.3f}")
    print(f"NARRATION_TIMINGS_PATH={timings_path}")


if __name__ == "__main__":
    main()
