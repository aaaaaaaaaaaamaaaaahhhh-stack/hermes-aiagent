#!/usr/bin/env python3

import json
import hashlib
import os
import subprocess
try:
    from .narration_validation import validate_cycle_narration
    from .audio_mixer import mix_video, resolve_audio_plan
except ImportError:
    from narration_validation import validate_cycle_narration
    from audio_mixer import mix_video, resolve_audio_plan
import sys
import tempfile
import time
from pathlib import Path
try:
    from .narration_timeline import (
        assign_exact_narration_passages,
        build_timeline,
        expand_clip_beats,
    )
except ImportError:
    from narration_timeline import (
        assign_exact_narration_passages,
        build_timeline,
        expand_clip_beats,
    )


VIDEO_EXTENSIONS = {
    ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"
}

TARGET_W = 1080
TARGET_H = 1920
MIN_W = 720
MIN_H = 1280
MIN_SCENE_SECONDS = 2.0
HERMES_PYTHON = Path(sys.executable)


def safe_print(*args, **kwargs):
    """Keep rendering if a terminal client closes its output pipe early."""
    try:
        print(*args, **kwargs)
    except BrokenPipeError:
        try:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        except OSError:
            pass


def _persist_topic_history(topic):
    updater = Path(__file__).resolve().parents[1] / "learning" / "update_learning.py"
    result = subprocess.run(
        [str(HERMES_PYTHON), str(updater), "--merge-only"],
        input=json.dumps({"topic_history_append": topic}),
        capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        raise RuntimeError((result.stderr or "learning updater returned failure")[-500:])


def _append_diagnostic(manifest_path, record):
    path = Path(manifest_path).resolve().parent / "render_diagnostics.jsonl"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")


def run(cmd):
    command = [str(part) for part in cmd]
    safe_print("RUN:", " ".join(command), flush=True)
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    manifest = os.environ.get("HERMES_YOUTUBE_CANONICAL_MANIFEST")
    if manifest:
        _append_diagnostic(manifest, {
            "cycle_id": Path(manifest).resolve().parent.name,
            "operation": "subprocess", "command": command,
            "exit_code": result.returncode, "stdout": result.stdout,
            "stderr": result.stderr,
        })
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, command,
                                            output=result.stdout, stderr=result.stderr)
    return result


def probe(path):
    result = run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries",
            "stream=width,height,duration,codec_name",
            "-of", "json",
            str(path),
        ]
    )

    streams = json.loads(result.stdout).get("streams", [])
    if not streams:
        raise ValueError(f"No video stream found: {path}")

    s = streams[0]

    return {
        "width": int(s.get("width", 0)),
        "height": int(s.get("height", 0)),
        "duration": float(s.get("duration") or 0),
        "codec_name": str(s.get("codec_name", "")),
    }


def probe_duration(path):
    result = run([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
    ])

    return float(result.stdout.strip())


def extract_agnes_audio(video_path, output_path):
    """Extract Agnes's native dialogue/scene sound for the final mixed soundtrack."""
    probe_result = run([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=index", "-of", "json", str(video_path),
    ])
    if not json.loads(probe_result.stdout).get("streams"):
        raise ValueError("Agnes video has no original audio track to preserve")
    run([
        "ffmpeg", "-y", "-i", str(video_path), "-map", "0:a:0", "-vn",
        "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le", str(output_path),
    ])
    return Path(output_path)


def validate_clip(path):
    path = Path(path)

    if not path.exists():
        raise FileNotFoundError(path)

    if path.suffix.lower() not in VIDEO_EXTENSIONS:
        raise ValueError(
            f"Static/non-video asset rejected: {path}"
        )

    info = probe(path)
    source_duration = probe_duration(path)
    if source_duration < MIN_SCENE_SECONDS:
        raise ValueError(
            f"Source video must be at least {MIN_SCENE_SECONDS:.0f} seconds long: "
            f"{path} ({source_duration:.2f}s)"
        )
    info["duration"] = source_duration

    width = info["width"]
    height = info["height"]

    if width < MIN_W or height < MIN_H or height <= width:
        raise ValueError(
            f"Portrait footage of at least {MIN_W}x{MIN_H} required; "
            f"horizontal, square, or low-resolution footage rejected: "
            f"{path} ({width}x{height})"
        )

    return info


def escape_drawtext(text):
    """
    Escape text for FFmpeg drawtext.
    """
    text = str(text or "")
    text = text.replace("\\", r"\\")
    text = text.replace(":", r"\:")
    text = text.replace("'", r"\'")
    text = text.replace("[", r"\[")
    text = text.replace("]", r"\]")
    text = text.replace(",", r"\,")
    return text


def escape_filter_path(path):
    """Escape a generated text-file path as one FFmpeg filter option value."""
    value = str(path).replace("\\", r"\\")
    for char in (":", "'", ",", "[", "]"):
        value = value.replace(char, "\\" + char)
    return value


def normalize_scale_crop(reframe="center"):
    """
    Preserve portrait composition while filling 1080x1920.

    Reframe changes the crop anchor instead of blindly centering it.
    """

    positions = {
        "center": "(iw-ow)/2",
        "left": "0",
        "right": "iw-ow",
    }
    # Creative agents sometimes return a numeric crop rectangle instead of
    # the renderer's string anchor. Reframing is optional, so normalize any
    # unsupported value to center rather than failing the whole render.
    if not isinstance(reframe, str):
        reframe = "center"
    reframe = reframe.strip().lower()
    x = positions.get(reframe, positions["center"])

    return (
        f"scale={TARGET_W}:{TARGET_H}:"
        f"force_original_aspect_ratio=increase,"
        f"crop={TARGET_W}:{TARGET_H}:{x}:(ih-oh)/2,"
        "setsar=1"
    )


def build_motion_filter(motion, zoom):
    """
    Apply restrained motion.

    Native footage remains the primary visual.
    Effects are deliberately subtle.
    """

    motion = str(motion or "static").lower()

    try:
        zoom = float(zoom or 1.0)
    except ValueError:
        zoom = 1.0

    zoom = max(1.0, min(zoom, 1.12))

    if motion == "slow_push":
        return (
            f"zoompan="
            f"z='min(zoom+0.0008,{zoom:.4f})':"
            f"x='iw/2-(iw/zoom/2)':"
            f"y='ih/2-(ih/zoom/2)':"
            f"d=1:s={TARGET_W}x{TARGET_H}:fps=30"
        )

    if motion == "slow_pull":
        return (
            f"zoompan="
            f"z='if(eq(on,1),{zoom:.4f},max(1,zoom-0.0008))':"
            f"x='iw/2-(iw/zoom/2)':"
            f"y='ih/2-(ih/zoom/2)':"
            f"d=1:s={TARGET_W}x{TARGET_H}:fps=30"
        )

    if motion == "pan_left":
        return (
            "zoompan="
            f"z='1.04':"
            "x='max(0,min(iw-iw/zoom,"
            "iw/2-(iw/zoom/2)-on*0.25))':"
            "y='ih/2-(ih/zoom/2)':"
            f"d=1:s={TARGET_W}x{TARGET_H}:fps=30"
        )

    if motion == "pan_right":
        return (
            "zoompan="
            f"z='1.04':"
            "x='max(0,min(iw-iw/zoom,"
            "iw/2-(iw/zoom/2)+on*0.25))':"
            "y='ih/2-(ih/zoom/2)':"
            f"d=1:s={TARGET_W}x{TARGET_H}:fps=30"
        )

    if motion == "tilt":
        return (
            "zoompan="
            "z='1.04':"
            "x='iw/2-(iw/zoom/2)':"
            "y='max(0,min(ih-ih/zoom,"
            "ih/2-(ih/zoom/2)+on*0.18))':"
            f"d=1:s={TARGET_W}x{TARGET_H}:fps=30"
        )

    if motion == "handheld":
        return (
            "zoompan="
            "z='1.02':"
            "x='iw/2-(iw/zoom/2)+sin(on/18)*2':"
            "y='ih/2-(ih/zoom/2)+cos(on/21)*2':"
            f"d=1:s={TARGET_W}x{TARGET_H}:fps=30"
        )

    return None


def build_caption_filter(caption, style, emphasis, y_fraction=0.64, caption_file=None):
    caption = str(caption or "").strip()

    if not caption:
        return None

    style = str(style or "normal").lower()

    if style == "emphasis" or emphasis:
        fontsize = 78
    else:
        fontsize = 64

    # Wrap against a conservative 960px text box so the stroke also remains
    # comfortably inside the 1080px frame. Pillow is optional at runtime.
    max_width = TARGET_W - 120
    try:
        from PIL import ImageFont
        font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        measure_font = ImageFont.truetype(font_path, fontsize)
        measure = measure_font.getlength
    except (ImportError, OSError):
        measure = lambda value: len(value) * fontsize * 0.62

    lines = []
    current = ""
    for word in caption.split():
        # Split an unusually long token as a last resort instead of allowing
        # it to push the caption beyond the frame.
        pieces = [word]
        if measure(word) > max_width:
            pieces = []
            part = ""
            for char in word:
                if part and measure(part + char) > max_width:
                    pieces.append(part)
                    part = char
                else:
                    part += char
            if part:
                pieces.append(part)
        for piece in pieces:
            candidate = f"{current} {piece}".strip()
            if current and measure(candidate) > max_width:
                lines.append(current)
                current = piece
            else:
                current = candidate
    if current:
        lines.append(current)
    caption = "\n".join(lines)
    if caption_file is not None:
        Path(caption_file).write_text(caption, encoding="utf-8")

    y_fraction = float(y_fraction)
    if not 0.55 <= y_fraction <= 0.72:
        raise ValueError("caption position must remain inside the YouTube Shorts safe zone")
    text_option = (
        f"textfile={escape_filter_path(caption_file)}:expansion=none"
        if caption_file is not None
        else f"text={escape_drawtext(caption)}"
    )

    return (
        "drawtext="
        f"{text_option}:"
        f"fontcolor=white:"
        f"fontsize={fontsize}:"
        "font=DejaVuSans-Bold:"
        "borderw=4:"
        "bordercolor=black@0.75:"
        "line_spacing=6:"
        "x=(w-text_w)/2:"
        f"y=h*{y_fraction:.3f}"
    )


def build_scene_filter(clip, caption_file=None):
    reframe = clip.get("reframe", "center")
    motion = clip.get("motion", "static")
    zoom = clip.get("zoom", 1.0)

    filters = [
        normalize_scale_crop(reframe)
    ]

    motion_filter = build_motion_filter(motion, zoom)

    if motion_filter:
        filters.append(motion_filter)

    # Put fps/format BEFORE caption so drawtext is last in the chain
    # (avoids FFmpeg parser treating trailing comma as part of drawtext expr)
    filters.extend([
        "fps=30",
        "format=yuv420p",
    ])

    caption_filter = build_caption_filter(
        clip.get("caption"),
        clip.get("caption_style", "normal"),
        clip.get("emphasis", False),
        clip.get("caption_y_fraction", 0.64),
        caption_file=caption_file,
    )

    if caption_filter:
        filters.append(caption_filter)

    return ",".join(filters)


def render_scene(clip, output):
    src = Path(clip["path"])

    source_info = validate_clip(src)
    source_duration = source_info["duration"]

    duration = clip.get("duration")
    if duration is None:
        duration = source_duration
    duration = float(duration)

    minimum_duration = 0.05 if clip.get("allow_short_scene") else MIN_SCENE_SECONDS
    if duration < minimum_duration:
        raise ValueError(
            f"Scene {clip.get('scene', src.name)!r} is {duration:.2f}s; "
            f"minimum is {minimum_duration:.2f}s"
        )
    if duration > source_duration + 0.05:
        raise ValueError(
            f"Scene {clip.get('scene', src.name)!r} requests {duration:.2f}s "
            f"from a {source_duration:.2f}s source clip"
        )
    duration = min(duration, source_duration)

    source_offset = float(clip.get("source_offset_s", 0.0))
    if source_offset < 0:
        raise ValueError(f"Scene source offset cannot be negative: {source_offset}")
    if duration > source_duration + 0.05:
        raise ValueError(f"Scene duration {duration:.2f}s exceeds source footage {src} ({source_duration:.2f}s)")
    max_offset = max(0.0, source_duration - duration)
    if source_offset > max_offset:
        source_offset = source_offset % max(0.01, max_offset + 0.01)
    clip["source_offset_s"] = source_offset
    caption = str(clip.get("caption") or "").strip()
    caption_file = None
    if caption:
        caption_file = Path(output).with_suffix(".caption.txt")
        caption_file.write_text(caption, encoding="utf-8")
    filters = build_scene_filter(clip, caption_file=caption_file)

    run([
        "ffmpeg", "-y",
        *( ["-stream_loop", "-1"] if clip.get("loop_source") else [] ),
        "-ss", f"{source_offset:.3f}",
        "-i", str(src),
        "-vf", filters,
        "-an",
        "-t", str(duration),
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "20",
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        str(output),
    ])

    return duration


def concat_scenes(scene_files, transitions, output):
    if len(scene_files) == 1:
        run([
            "ffmpeg", "-y",
            "-i", str(scene_files[0]),
            "-c", "copy",
            str(output),
        ])
        return

    # Use simple concat for compatibility.
    # Hermes can request fades/transitions, but we keep scene boundaries
    # stable and reliable here; transition metadata is retained in the
    # project for future richer transition handling.
    concat_file = output.parent / "concat.txt"

    with concat_file.open("w") as f:
        for scene in scene_files:
            f.write(f"file '{scene.as_posix()}'\n")

    run([
        "ffmpeg", "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat_file),
        "-c", "copy",
        str(output),
    ])


def add_audio(video, narration=None, music=None, output=None):
    """Compatibility wrapper around the single canonical production mixer."""
    if not narration or not music:
        raise ValueError("canonical audio mixing requires narration and mandatory music")
    video = Path(video)
    output = Path(output) if output is not None else video.with_name(video.stem + "_audio.mp4")
    mix_video(video, narration, music, output, probe_duration(narration))
    return output


def _validate_output_path(project_file, output):
    project_file = Path(project_file).resolve()
    output = Path(output)
    if not output.is_absolute():
        output = (project_file.parent / output).resolve()
    if output.parent.resolve() != project_file.parent.resolve():
        # Older manifests pointed at production/<name>.mp4. Relocate that
        # request into this cycle without touching the legacy deliverable.
        output = project_file.parent / output.name
    if output.exists():
        raise FileExistsError(f"refusing to overwrite existing cycle deliverable: {output}")
    return output


def _cycle_local_file(value, cycle_dir, label):
    if not value:
        raise ValueError(f"{label} path is missing")
    path = Path(str(value)).resolve(strict=True)
    if path.parent != cycle_dir or not path.is_file():
        raise ValueError(f"{label} must be a cycle-local file")
    return path


def _render_agnes_music_video(project_file, data):
    cycle_dir = Path(project_file).resolve().parent
    visual = data.get("visual_generation")
    if not isinstance(visual, dict) or visual.get("provider") != "Agnes AI":
        raise ValueError("Agnes rap manifest must identify its video provider")
    script = _cycle_local_file(data.get("script_path"), cycle_dir, "rap lyrics")
    prompt = _cycle_local_file(visual.get("prompt_file"), cycle_dir, "Agnes prompt")
    source = _cycle_local_file(visual.get("source_video"), cycle_dir, "Agnes source video")
    if not prompt.read_text(encoding="utf-8").strip():
        raise ValueError("Agnes prompt file is empty")
    clips = data.get("clips")
    if (not isinstance(clips, list) or len(clips) != 1
            or Path(str(clips[0].get("path", ""))).resolve() != source):
        raise ValueError("Agnes rap manifest must contain exactly its generated source video")
    lyrics = [line.strip() for line in script.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(lyrics) != 4:
        raise ValueError("Agnes rap manifest must contain exactly four lyric lines")
    prompt.read_text(encoding="utf-8")

    source_info = probe(source)
    source_duration = probe_duration(source)
    if (source_duration < 11.5 or source_duration > 13
            or source_info["width"] < MIN_W or source_info["height"] < MIN_H
            or source_info["height"] <= source_info["width"]):
        raise ValueError("Agnes source must be a 12-second-or-shorter portrait video")
    source_audio = run([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=index", "-of", "json", str(source),
    ])
    if not json.loads(source_audio.stdout or "{}").get("streams"):
        raise ValueError("Agnes source is missing its native rap-and-beat audio")

    output = _validate_output_path(project_file, data.get("output", "final_video.mp4"))
    run([
        "ffmpeg", "-y", "-i", str(source),
        "-map", "0:v:0", "-map", "0:a:0",
        "-vf", (
            "scale=1080:1920:force_original_aspect_ratio=decrease,"
            "pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,"
            "tpad=stop_mode=clone:stop_duration=12"
        ),
        "-af", "apad",
        "-t", "12",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
        "-ar", "48000", "-ac", "2", "-movflags", "+faststart",
        str(output),
    ])
    if not output.is_file():
        raise FileNotFoundError("FFmpeg did not create the Agnes rap video")
    final_info = probe(output)
    final_duration = probe_duration(output)
    if (final_info["width"], final_info["height"], final_info["codec_name"]) != (
            TARGET_W, TARGET_H, "h264"):
        raise ValueError("rendered Agnes video must be 1080x1920 H.264")
    if final_duration <= 0 or final_duration > 12:
        raise ValueError(f"rendered Agnes rap video exceeds 12 seconds: {final_duration:.3f}s")
    final_audio = run([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=index", "-of", "json", str(output),
    ])
    if not json.loads(final_audio.stdout or "{}").get("streams"):
        raise ValueError("rendered Agnes video lost its native audio")

    data["output"] = str(output.resolve())
    data["output_duration_s"] = final_duration
    data["narration"] = None
    data["music"] = None
    data["audio_source"] = "Agnes native rap and original beat"
    data["artifact_sha256"] = hashlib.sha256(output.read_bytes()).hexdigest()
    data["rendered_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    manifest_temp = Path(project_file).with_suffix(Path(project_file).suffix + ".tmp")
    manifest_temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(manifest_temp, project_file)
    safe_print("AGNES_NATIVE_AUDIO_PRESERVED=true", flush=True)
    safe_print(f"OUTPUT={output}", flush=True)
    safe_print(f"DURATION={final_duration:.2f}", flush=True)
    safe_print("CLIPS=1", flush=True)
    topic = data.get("selected_topic") or data.get("topic")
    if topic:
        try:
            _persist_topic_history(topic)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            safe_print(f"TOPIC_HISTORY_PERSISTENCE_WARNING: {exc}")
    return output


def _edit_once(project_file):
    project_file = Path(project_file).resolve(strict=True)
    expected_manifest = os.environ.get("HERMES_YOUTUBE_CANONICAL_MANIFEST")
    if expected_manifest and project_file != Path(expected_manifest).resolve():
        raise ValueError("Editor refused a non-canonical per-cycle manifest")

    data = json.loads(project_file.read_text())

    clips = data.get("clips", [])

    if not clips:
        raise ValueError("Project contains no video clips.")
    if data.get("production_format") == "agnes_rap_music_video":
        return _render_agnes_music_video(project_file, data)

    narration_evidence = validate_cycle_narration(project_file, data)
    narration = narration_evidence["audio"]
    script_path = narration_evidence["script"]
    script = script_path.read_text(encoding="utf-8").strip()
    audio_hash = narration_evidence["audio_sha256"]
    script_hash = narration_evidence["script_sha256"]
    timings_path = narration_evidence["timings"]
    timings = narration_evidence["metadata"]
    audio_duration = probe_duration(narration)
    if abs(float(timings.get("audio_duration_s", -1)) - audio_duration) > 0.05:
        raise ValueError("word-timing duration differs from the actual narration audio")
    narration_offset = max(0.0, float(data.get("narration_start_offset_s", 0.0) or 0.0))
    output_duration = audio_duration + narration_offset
    # Deterministically replace model-written passages with exact source-script
    # slices before strict Edge TTS alignment validation.
    if narration_offset > 0:
        if (not clips[0].get("visual_only")
                or clips[0].get("visual_role") != "generated_short_story"):
            raise ValueError("delayed narration requires an uninterrupted Agnes visual-only opening")
        opening = dict(clips[0])
        narration_clips = assign_exact_narration_passages(script, clips[1:])
        shifted_boundaries = [
            {**event,
             "start_s": float(event["start_s"]) + narration_offset,
             "end_s": float(event["end_s"]) + narration_offset}
            for event in timings.get("word_boundaries", [])
        ]
        timeline = build_timeline(script, narration_clips, shifted_boundaries, output_duration)
        expanded_narration = expand_clip_beats(
            script, narration_clips, shifted_boundaries, timeline,
            start_time_s=narration_offset,
        )
        clips = [opening, *expanded_narration]
    else:
        clips = assign_exact_narration_passages(script, clips)
        timeline = build_timeline(script, clips, timings.get("word_boundaries", []), audio_duration)
        clips = expand_clip_beats(script, clips, timings.get("word_boundaries", []), timeline)
    # Split each existing shot sequentially. This reuses selected footage and
    # varies only the source range; it never redownloads or regenerates assets.
    used_source_time = {}
    for clip in clips:
        path_key = str(Path(clip["path"]).resolve())
        clip["source_offset_s"] = used_source_time.get(path_key, 0.0)
        used_source_time[path_key] = clip["source_offset_s"] + float(clip["duration"])
    data["clips"] = clips
    data["narration_duration_s"] = audio_duration
    data["output_duration_s"] = output_duration
    data["narration_timings_path"] = str(timings_path)
    data["narration_timings_sha256"] = hashlib.sha256(timings_path.read_bytes()).hexdigest()
    resolved_audio = resolve_audio_plan(data, script, timings)
    data["music"] = resolved_audio["music_path"]

    output = Path(
        data.get(
            "output",
            project_file.parent / "final_video.mp4",
        )
    )
    output = _validate_output_path(project_file, output)
    output.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=project_file.parent, prefix=".render_") as temp:
        temp = Path(temp)
        agnes_audio_path = None
        agnes_audio_duration_s = None
        if narration_offset > 0:
            agnes_audio_path = extract_agnes_audio(
                opening["path"], temp / "agnes_original_audio.wav",
            )
            agnes_audio_duration_s = float(opening["duration"])
            safe_print(
                f"AGNES_SOURCE_AUDIO_PRESERVED=true; duration_s={agnes_audio_duration_s:.3f}",
                flush=True,
            )

        scene_files = []
        transitions = []

        for i, clip in enumerate(clips):
            scene_file = temp / f"scene_{i:03d}.mp4"

            safe_print(
                f"SCENE {i + 1}/{len(clips)}: "
                f"{clip.get('scene', 'unnamed scene')}"
            )

            safe_print(
                "  shot_type=",
                clip.get("shot_type", "default"),
                "motion=",
                clip.get("motion", "static"),
                "zoom=",
                clip.get("zoom", 1.0),
                "transition=",
                clip.get("transition", "cut"),
            )

            render_scene(clip, scene_file)
            rendered_duration = probe_duration(scene_file)
            minimum_rendered_duration = 0.05 if clip.get("allow_short_scene") else MIN_SCENE_SECONDS
            if rendered_duration + 0.01 < minimum_rendered_duration:
                raise ValueError(
                    f"Rendered scene {i + 1} is only {rendered_duration:.2f}s; "
                    f"minimum is {minimum_rendered_duration:.2f}s"
                )

            scene_files.append(scene_file)
            transitions.append(clip.get("transition", "cut"))

        assembled = temp / "assembled.mp4"

        concat_scenes(
            scene_files,
            transitions,
            assembled,
        )

        mix_video(
            assembled, narration, resolved_audio["music_path"], output,
            output_duration, resolved_audio["sfx_events"],
            music_volume=resolved_audio["music_volume"],
            narration_offset_s=narration_offset,
            agnes_audio_path=agnes_audio_path,
            agnes_audio_duration_s=agnes_audio_duration_s,
        )
        data["audio_plan"] = {**(data.get("audio_plan") or {}), **resolved_audio}
        safe_print(f"MUSIC_SELECTED={resolved_audio['music_path']}", flush=True)
        safe_print(f"SFX_RESOLVED={len(resolved_audio['sfx_events'])}", flush=True)
        for item in resolved_audio["sfx_missing"]:
            safe_print(f"SFX_ASSET_MISSING={item}", flush=True)

        rendered_duration = probe_duration(output)
        rendered_info = probe(output)
        if (rendered_info["width"], rendered_info["height"]) != (TARGET_W, TARGET_H):
            raise ValueError(f"rendered output must be 1080x1920, got {rendered_info['width']}x{rendered_info['height']}")
        if rendered_info["codec_name"] != "h264":
            raise ValueError(f"rendered output must use H.264, got {rendered_info['codec_name'] or 'unknown'}")
        duration_delta = abs(rendered_duration - output_duration)
        if duration_delta > 0.12:
            safe_print(
                f"RENDER_DURATION_WARNING={rendered_duration:.3f}s video vs "
                f"{output_duration:.3f}s planned output (delta {duration_delta:.3f}s); "
                "continuing with the synchronized rendered artifact",
                flush=True,
            )

    duration = probe_duration(output)
    data["output"] = str(output.resolve())
    data["narration_duration_s"] = audio_duration
    data["output_duration_s"] = output_duration
    data["narration_timings_path"] = str(timings_path)
    data["narration_timings_sha256"] = hashlib.sha256(timings_path.read_bytes()).hexdigest()
    data["artifact_sha256"] = hashlib.sha256(output.read_bytes()).hexdigest()
    data["rendered_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    data["cycle_id"] = os.environ.get("HERMES_YOUTUBE_CYCLE_ID", data.get("cycle_id"))
    data["rendered_music_path"] = str(Path(resolved_audio["music_path"]).resolve())
    data["rendered_music_sha256"] = resolved_audio["music_sha256"]
    data["rendered_sfx"] = resolved_audio["sfx_events"]
    manifest_temp = project_file.with_suffix(project_file.suffix + ".tmp")
    manifest_temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(manifest_temp, project_file)
    safe_print(f"ARTIFACT_SHA256={data['artifact_sha256']}", flush=True)

    # Record successful use of local footage.
    try:
        catalog_path = (
            Path(__file__).resolve().parents[1]
            / "growth_workspace"
            / "footage_catalog.json"
        )

        if catalog_path.exists():
            catalog = json.loads(
                catalog_path.read_text()
            )

            now = time.time()
            usage_updated = 0

            for clip in clips:
                clip_path = str(
                    Path(clip["path"]).resolve()
                )

                if clip_path in catalog:
                    item = catalog[clip_path]

                    item["use_count"] = (
                        int(item.get("use_count", 0)) + 1
                    )

                    item["last_used"] = now
                    item["updated"] = now

                    usage_updated += 1

            catalog_path.write_text(
                json.dumps(catalog, indent=2)
            )

            safe_print(
                f"FOOTAGE_USAGE_UPDATED={usage_updated}"
            )

    except Exception as e:
        safe_print(
            "FOOTAGE_USAGE_TRACKING_WARNING="
            f"{e}"
        )

    safe_print()
    # Keep topic history writes behind the sole learning persistence mechanism.
    try:
        topic = data.get("selected_topic") or data.get("topic")
        if topic:
            _persist_topic_history(topic)
    except Exception as e:
        safe_print(f"TOPIC_HISTORY_PERSISTENCE_WARNING: {e}")

    safe_print("VIDEO EDIT COMPLETE")
    safe_print(f"OUTPUT={output}")
    safe_print(f"DURATION={duration:.2f}")
    safe_print(f"CLIPS={len(clips)}")


def edit(project_file):
    project_file = Path(project_file).resolve(strict=True)
    data = json.loads(project_file.read_text(encoding="utf-8"))
    cycle_id = str(data.get("cycle_id", ""))
    if not cycle_id or project_file.parent.name != cycle_id:
        raise ValueError("canonical manifest cycle_id must match its cycle directory")
    # Fail before incrementing the render ledger or entering the bounded render
    # retry path. Narration generation/validation failures are never render retries.
    if data.get("production_format") != "agnes_rap_music_video":
        validate_cycle_narration(project_file, data)
    ledger = project_file.parent / "render_attempts.json"
    try:
        state = json.loads(ledger.read_text(encoding="utf-8"))
    except FileNotFoundError:
        state = {"cycle_id": cycle_id, "attempts": 0, "failures": []}
    if state.get("cycle_id") != cycle_id:
        raise ValueError("render attempt ledger belongs to another cycle")
    try:
        max_attempts = max(2, int(os.environ.get("HERMES_YOUTUBE_RENDER_MAX_ATTEMPTS", "2")))
    except ValueError:
        max_attempts = 2
    if int(state.get("attempts", 0)) >= max_attempts:
        raise RuntimeError(f"render attempt limit ({max_attempts}) exhausted; see {project_file.parent / 'render_diagnostics.jsonl'}")
    state["attempts"] = int(state.get("attempts", 0)) + 1
    state["last_input_manifest_sha256"] = hashlib.sha256(project_file.read_bytes()).hexdigest()
    ledger.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.environ["HERMES_YOUTUBE_CANONICAL_MANIFEST"] = str(project_file)
    try:
        result = _edit_once(project_file)
        state["last_status"] = "success"
        ledger.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        return result
    except Exception as exc:
        import traceback
        detail = traceback.format_exc()
        failures = state.setdefault("failures", [])
        signature = f"{type(exc).__name__}:{exc}"
        repeated = bool(failures and failures[-1].get("signature") == signature)
        failures.append({
            "attempt": state["attempts"], "error_type": type(exc).__name__,
            "error": str(exc), "signature": signature,
            "repeated_identical_error": repeated, "traceback": detail,
        })
        state["last_status"] = "failed"
        ledger.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        _append_diagnostic(project_file, {
            "cycle_id": cycle_id, "operation": "render", "attempt": state["attempts"],
            "input_manifest": str(project_file), "artifact_paths": {
                "script": data.get("script_path"), "narration": data.get("narration"),
                "output": data.get("output"),
            }, "error_type": type(exc).__name__, "error": str(exc), "traceback": detail,
        })
        if isinstance(exc, (subprocess.CalledProcessError, BrokenPipeError)) and state["attempts"] < max_attempts:
            safe_print(
                "RENDER_RETRY=retrying once inside the canonical renderer after a transient FFmpeg/pipe failure",
                flush=True,
            )
            return edit(project_file)
        if state["attempts"] >= max_attempts:
            reason = "repeated identical render failure" if repeated else "render attempt limit reached"
            raise RuntimeError(f"{reason}; diagnostic report: {project_file.parent / 'render_diagnostics.jsonl'}") from exc
        raise


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(
            "Usage: video_editor.py PROJECT.json"
        )
        sys.exit(1)

    edit(sys.argv[1])
