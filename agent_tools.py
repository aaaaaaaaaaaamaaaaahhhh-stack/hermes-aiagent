#!/usr/bin/env python3

from pathlib import Path
import subprocess


BASE = Path(__file__).resolve().parent


def list_assets():
    assets = []

    for path in (BASE / "assets").rglob("*"):
        if path.is_file():
            assets.append(str(path))

    return assets


def list_music():
    music = []

    for path in (BASE / "audio" / "music").rglob("*"):
        if path.is_file():
            music.append(str(path))

    return music


def render_video(images, audio, output):
    cmd = [
        "python3",
        str(BASE / "production" / "assembler.py"),
    ]

    return {
        "action": "render_video",
        "images": images,
        "audio": audio,
        "output": output,
        "status": "ready"
    }


def system_status():
    return {
        "assets": len(list_assets()),
        "music": len(list_music()),
        "workspace": str(BASE)
    }


if __name__ == "__main__":
    print(system_status())
