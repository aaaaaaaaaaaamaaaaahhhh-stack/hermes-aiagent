import subprocess
import os

def validate_audio(file_path, min_db=-40):
    """Checks if an audio file has a reasonable volume level."""
    if not os.path.exists(file_path):
        return False, "File not found"
    
    cmd = [
        'ffmpeg', '-i', file_path, '-af', 'volumedetect', '-vn', '-sn', '-dn', '-f', 'null', '/dev/null'
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, stderr=True)
    
    # Extract max_volume
    for line in result.stderr.split('\n'):
        if 'max_volume:' in line:
            vol = float(line.split('max_volume:')[1].replace('dB', '').strip())
            if vol < min_db:
                return False, f"Audio is too quiet: {vol} dB"
            return True, f"Audio OK: {vol} dB"
    
    return False, "Could not detect volume"

def validate_video(file_path):
    """Checks if a video file is valid and readable."""
    if not os.path.exists(file_path):
        return False, "File not found"
    
    cmd = ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', file_path]
    result = subprocess.run(cmd, capture_output=True, text=True)
    
    if result.returncode != 0 or not result.stdout.strip():
        return False, "Video file corrupted or unreadable"
    return True, "Video OK"
