#!/usr/bin/env python3
"""Generate a 1080x1920 vertical frame from an existing asset, or
a solid color with text, for use as a single-image video base."""
from pathlib import Path
import subprocess
import sys

FRAME_SRC = Path(__file__).resolve().parents[1] / "assets" / "memory_glitch_frame.png"
OUT_1080 = Path(__file__).resolve().parents[1] / "audio" / "frame_1080x1920.png"
OUT_1080_ALT = Path(__file__).resolve().parents[1] / "audio" / "frame_1080x1920_v2.png"

def from_existing_asset():
    """Reuse the FLUX.1-generated memory_glitch_frame.png, cropped/scaled to 1080x1920."""
    if not FRAME_SRC.exists():
        raise FileNotFoundError(f"Asset not found: {FRAME_SRC}")
    subprocess.run([
        "ffmpeg", "-y",
        "-i", str(FRAME_SRC),
        "-vf", "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920",
        "-frames:v", "1",
        str(OUT_1080),
    ], check=True)
    print(f"Generated: {OUT_1080}  ({OUT_1080.stat().st_size} bytes)")
    return OUT_1080

def from_asset_v2():
    """Alternative: scale-to-fill with slight zoom for visual variety."""
    if not FRAME_SRC.exists():
        raise FileNotFoundError(f"Asset not found: {FRAME_SRC}")
    subprocess.run([
        "ffmpeg", "-y",
        "-i", str(FRAME_SRC),
        "-vf", "scale=1350:2400:force_original_aspect_ratio=increase,crop=1080:1920,zoompan=z='min(zoom+0.0005,1.1)':d=1:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1080x1920:fps=1",
        "-frames:v", "1",
        str(OUT_1080_ALT),
    ], check=True)
    print(f"Generated: {OUT_1080_ALT}  ({OUT_1080_ALT.stat().st_size} bytes)")
    return OUT_1080_ALT

if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "asset"
    if mode == "asset":
        p = from_existing_asset()
    elif mode == "asset_v2":
        p = from_asset_v2()
    else:
        print(f"Unknown mode: {mode}. Use 'asset' or 'asset_v2'.")
        sys.exit(1)
    print(f"Frame ready: {p}")
