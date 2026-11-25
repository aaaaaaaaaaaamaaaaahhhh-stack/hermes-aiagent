#!/usr/bin/env python3

import subprocess
from pathlib import Path


def assemble(images, audio, output, duration_per_image=5):
    images = [Path(x) for x in images]
    audio = Path(audio)
    output = Path(output)

    output.parent.mkdir(parents=True, exist_ok=True)

    if not images:
        raise ValueError("No images supplied")

    list_file = output.parent / "images.txt"

    with open(list_file, "w") as f:
        for image in images:
            f.write(f"file '{image.resolve()}'\n")
            f.write(f"duration {duration_per_image}\n")

        f.write(f"file '{images[-1].resolve()}'\n")

    silent_video = output.parent / "silent.mp4"

    subprocess.run([
        "ffmpeg", "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(list_file),
        "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,"
               "pad=1280:720:(ow-iw)/2:(oh-ih)/2",
        "-r", "30",
        "-pix_fmt", "yuv420p",
        "-c:v", "libx264",
        str(silent_video)
    ], check=True)

    subprocess.run([
        "ffmpeg", "-y",
        "-i", str(silent_video),
        "-i", str(audio),
        "-c:v", "copy",
        "-c:a", "aac",
        "-shortest",
        str(output)
    ], check=True)

    list_file.unlink(missing_ok=True)
    silent_video.unlink(missing_ok=True)

    print(f"Video created: {output}")


if __name__ == "__main__":
    print("Video assembler ready.")
