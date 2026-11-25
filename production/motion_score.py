import subprocess, sys, statistics

def motion(path, seconds=6):
    cmd = ["ffmpeg", "-v", "error", "-i", path, "-t", str(seconds),
           "-vf", "select='not(mod(n\\,5))',scale=64:114,tblend=all_mode=difference,signalstats,metadata=print:key=lavfi.signalstats.YAVG",
           "-f", "null", "-"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    vals = []
    for line in r.stderr.splitlines():
        if "YAVG" in line and "=" in line:
            try:
                vals.append(float(line.split("=")[-1]))
            except ValueError:
                pass
    if not vals:
        return (0.0, 0.0, 0)
    return (round(statistics.mean(vals), 2), round(max(vals), 2), len(vals))


if __name__ == "__main__":
    for p in sys.argv[1:]:
        print(p.split("/")[-1], motion(p))