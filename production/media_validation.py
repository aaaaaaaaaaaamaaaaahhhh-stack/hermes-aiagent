"""Lightweight, mockable validation of the exact final MP4 artifact."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Callable


def validate_media(path: str | Path, *, runner: Callable = subprocess.run,
                   min_duration_s: float = 3.0, max_duration_s: float = 180.0,
                   deep: bool = True) -> dict:
    path = Path(path)
    if not path.is_file() or path.stat().st_size < 1024:
        raise ValueError("media file is missing or smaller than 1024 bytes")
    probe = runner([
        "ffprobe", "-v", "error", "-show_entries",
        "format=duration:stream=codec_type,codec_name,width,height,start_time,duration",
        "-of", "json", str(path),
    ], capture_output=True, text=True, timeout=30, check=False)
    if probe.returncode:
        raise ValueError("ffprobe failed")
    media = json.loads(probe.stdout)
    streams = media.get("streams", [])
    video = next((item for item in streams if item.get("codec_type") == "video"), None)
    audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
    if not video or not audio:
        raise ValueError("video and audio streams are both required")
    width, height = int(video.get("width", 0)), int(video.get("height", 0))
    if (width, height) != (1080, 1920) or abs(width / height - 9 / 16) > 0.0001:
        raise ValueError(f"expected 1080x1920 portrait 9:16; got {width}x{height}")
    if video.get("codec_name") != "h264" or audio.get("codec_name") != "aac":
        raise ValueError("expected H.264 video and AAC audio")
    duration = float(media.get("format", {}).get("duration", 0))
    if not min_duration_s <= duration <= max_duration_s:
        raise ValueError(f"duration {duration} outside {min_duration_s}-{max_duration_s} seconds")

    def number(stream, key, default):
        try:
            return float(stream.get(key))
        except (TypeError, ValueError):
            return default

    start_delta = abs(number(video, "start_time", 0) - number(audio, "start_time", 0))
    duration_delta = abs(number(video, "duration", duration) - number(audio, "duration", duration))
    if start_delta > 0.1 or duration_delta > 0.5:
        raise ValueError(f"audio/video sync mismatch: start={start_delta:.3f}s duration={duration_delta:.3f}s")
    if deep:
        decode = runner(["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"],
                        capture_output=True, text=True, timeout=max(60, int(duration * 3)), check=False)
        if decode.returncode:
            raise ValueError("full-file decode failed")
        scan = runner([
            "ffmpeg", "-hide_banner", "-i", str(path), "-vf", "blackdetect=d=0.05:pix_th=0.10",
            "-af", "silencedetect=n=-50dB:d=2.0", "-f", "null", "-",
        ], capture_output=True, text=True, timeout=max(60, int(duration * 3)), check=False)
        if scan.returncode:
            raise ValueError("black-frame/silence scan failed")
        black = re.findall(r"black_start:([0-9.]+) black_end:([0-9.]+)", scan.stderr or "")
        silence = re.findall(r"silence_start:([0-9.]+).*?silence_duration:([0-9.]+)", scan.stderr or "")
        if black:
            raise ValueError(f"black-frame intervals detected: {len(black)}")
        if silence:
            raise ValueError(f"silent intervals of at least 2s detected: {len(silence)}")
    return {
        "valid": True,
        "path": str(path.resolve()), "duration_s": duration,
        "width": width, "height": height,
        "video_codec": video["codec_name"], "audio_codec": audio["codec_name"],
        "audio_video_start_delta_s": start_delta,
        "audio_video_duration_delta_s": duration_delta,
        "full_decode": deep, "black_intervals": 0 if deep else None,
        "long_silence_intervals": 0 if deep else None,
    }
