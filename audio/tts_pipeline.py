#!/usr/bin/env python3
"""Narration pipeline: edge TTS → clean WAV → mixed MP3.
Uses the existing mixer.py and music library."""
from pathlib import Path
import subprocess
import sys
import json

WORKSPACE = Path(__file__).resolve().parents[1] / "growth_workspace"
AUDIO = Path(__file__).resolve().parents[1] / "audio"

# Hermes TTS is the text_to_speech tool — invoke it from the orchestrator.
# Here we define the scripts and expected outputs.

SCRIPTS = {
    "tickles": {
        "file": WORKSPACE / "tickles_script.txt",
        "narration_out": AUDIO / "tickles_narration.mp3",
        "clean_wav": AUDIO / "tickles_narration_clean.wav",
        "mixed": AUDIO / "tickles_mixed.m4a",
        "video_out": WORKSPACE / "tickles_final.mp4",
        "music": AUDIO / "music" / "cinematic" / "mixkit-epical-drums-05-680.mp3",
        "music_mood": "cinematic",
    },
    "time_lies": {
        "file": WORKSPACE / "time_lies_script.txt",
        "narration_out": AUDIO / "time_lies_narration.mp3",
        "clean_wav": AUDIO / "time_lies_narration_clean.wav",
        "mixed": AUDIO / "time_lies_mixed.m4a",
        "video_out": WORKSPACE / "time_lies_final.mp4",
        "music": AUDIO / "music" / "dark" / "mixkit-cyberpunk-city-140.mp3",
        "music_mood": "dark",
    },
}

# Read script text from file for TTS input
def read_script_text(path):
    return path.read_text()

if __name__ == "__main__":
    print("=== Narration Pipeline Plan ===")
    print("TTS provider: edge (Hermes text_to_speech tool)")
    print("Audio assembly: mixer.py (ffmpeg-based, existing)")
    print()
    for name, cfg in SCRIPTS.items():
        print(f"[{name}]")
        print(f"  script: {cfg['file']}")
        print(f"  TTS output: {cfg['narration_out']}")
        print(f"  clean WAV:  {cfg['clean_wav']}")
        print(f"  mixed audio: {cfg['mixed']}")
        print(f"  music:      {cfg['music']}")
        print(f"  final video: {cfg['video_out']}")
        print()
