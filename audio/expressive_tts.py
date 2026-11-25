#!/usr/bin/env python3

from pathlib import Path
import asyncio
import subprocess
import sys
import json
import edge_tts

DEFAULT_VOICE = "en-US-AndrewNeural"

STYLE_PRESETS = {
    "calm": {"rate": "-5%", "pitch": "-2Hz"},
    "mysterious": {"rate": "-10%", "pitch": "-5Hz"},
    "dramatic": {"rate": "-6%", "pitch": "-3Hz"},
    "energetic": {"rate": "+8%", "pitch": "+2Hz"},
    "urgent": {"rate": "+5%", "pitch": "+1Hz"},
    "neutral": {"rate": "+0%", "pitch": "+0Hz"},
}


async def generate_segment(
    text,
    output,
    voice,
    style,
    intensity=0.5,
):
    settings = STYLE_PRESETS.get(style, STYLE_PRESETS["neutral"])

    # Keep intensity safely between 0 and 1.
    intensity = max(0.0, min(1.0, float(intensity)))

    # Map intensity:
    # 0.0 -> -10% volume
    # 0.5 ->   0% volume
    # 1.0 -> +10% volume
    volume_change = int((intensity - 0.5) * 20)

    communicate = edge_tts.Communicate(
        text,
        voice,
        rate=settings["rate"],
        pitch=settings["pitch"],
        volume=f"{volume_change:+d}%",
    )

    await communicate.save(str(output))


def add_silence(input_file, output_file, duration):
    if duration <= 0:
        return

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(input_file),
            "-af",
            f"adelay={int(duration * 1000)}:all=1",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "192k",
            str(output_file),
        ],
        check=True,
    )


async def render(project_file):
    project = json.loads(Path(project_file).read_text())

    voice = project.get("voice", DEFAULT_VOICE)
    segments = project["segments"]

    workspace = Path(project_file).parent / "tts_segments"
    workspace.mkdir(parents=True, exist_ok=True)

    generated = []

    for index, segment in enumerate(segments):
        text = segment["text"].strip()

        if not text:
            continue

        style = segment.get("style", "neutral")
        intensity = float(segment.get("intensity", 0.5))
        pause_after = float(segment.get("pause_after", 0))

        raw = workspace / f"{index:03d}_raw.mp3"

        print(
            f"SEGMENT={index} "
            f"STYLE={style} "
            f"INTENSITY={intensity:.2f} "
            f"PAUSE={pause_after}"
        )

        await generate_segment(
            text,
            raw,
            voice,
            style,
            intensity,
        )

        generated.append((raw, pause_after))

    if not generated:
        raise RuntimeError("No narration segments generated.")

    concat_file = workspace / "concat.txt"

    silence_files = []

    for index, (audio, pause) in enumerate(generated):
        silence = workspace / f"{index:03d}_pause.mp3"

        if pause > 0:
            add_silence(audio, silence, pause)
            silence_files.append(silence)
        else:
            silence_files.append(audio)

    concat_file.write_text(
        "\n".join(
            f"file '{p}'"
            for p in silence_files
        )
    )

    output = Path(
        project.get(
            "output",
            Path(project_file).with_name("expressive_narration.mp3"),
        )
    )

    raw_output = output.with_name(
        output.stem + "_raw.mp3"
    )

    # Build the raw narration.
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_file),
            "-c:a",
            "libmp3lame",
            "-b:a",
            "192k",
            str(raw_output),
        ],
        check=True,
    )

    # Premium voice mastering:
    # high-pass cleanup
    # -> gentle low-mid reduction
    # -> presence boost
    # -> compression
    # -> loudness normalization
    # -> true-peak limiting.
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(raw_output),
            "-af",
            (
                "highpass=f=70,"
                "equalizer=f=250:t=q:w=1:g=-1.5,"
                "equalizer=f=3200:t=q:w=1:g=2,"
                "acompressor="
                "threshold=-18dB:"
                "ratio=2.5:"
                "attack=8:"
                "release=100:"
                "makeup=1,"
                "loudnorm="
                "I=-16:"
                "TP=-1.5:"
                "LRA=7:"
                "print_format=summary,"
                "alimiter=limit=-1.5dB:level=disabled"
            ),
            "-c:a",
            "libmp3lame",
            "-b:a",
            "192k",
            str(output),
        ],
        check=True,
    )

    raw_output.unlink(missing_ok=True)

    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=True,
    )

    duration = float(result.stdout.strip())

    print(f"NARRATION_SAVED={output}")
    print(f"NARRATION_DURATION={duration:.2f}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: expressive_tts.py <project.json>")
        sys.exit(1)

    asyncio.run(render(sys.argv[1]))
