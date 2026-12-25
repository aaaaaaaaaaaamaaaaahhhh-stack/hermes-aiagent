#!/usr/bin/env python3

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
from activity_monitor import safe_text
CONFIG = BASE / "growth_workspace" / "scheduler.json"
LOG = BASE / "logs" / "continuous_agent.log"

HERMES_PYTHON = Path(sys.executable)
BUFFER_CHECK = BASE / "youtube_buffer_check.py"


def log(message):
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {safe_text(message, 4000)}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(line + "\n")



def load_config():
    try:
        config = json.loads(CONFIG.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("scheduler configuration must be an object")
        return config
    except Exception as e:
        log(f"Scheduler configuration unavailable or invalid; failing closed: {type(e).__name__}")
        return {"enabled": False}


def get_buffer_count():
    result = subprocess.run(
        [str(HERMES_PYTHON), str(BUFFER_CHECK)],
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        log("Buffer check failed.")
        if result.stderr.strip():
            log(result.stderr.strip())
        return None

    for line in result.stdout.splitlines():
        if line.startswith("SCHEDULED_BUFFER="):
            try:
                return int(line.split("=", 1)[1])
            except ValueError:
                log("Buffer check returned an invalid count; treating it as unknown.")
                return None

    log("Buffer check returned no count; treating it as unknown.")
    return None


def is_active_hours(config):
    """Check the configured active window in its named local timezone."""
    start_str = config.get("active_start")
    end_str = config.get("active_end")
    if not start_str or not end_str:
        log("Active window missing; failing closed.")
        return False

    try:
        from zoneinfo import ZoneInfo

        tz_name = config.get("timezone", "Europe/London")
        local_now = datetime.now(timezone.utc).astimezone(ZoneInfo(tz_name))
        now_minutes = local_now.hour * 60 + local_now.minute
        start_h, start_m = map(int, start_str.split(":"))
        end_h, end_m = map(int, end_str.split(":"))
        if not (0 <= start_h < 24 and 0 <= end_h < 24 and 0 <= start_m < 60 and 0 <= end_m < 60):
            raise ValueError("active window values are out of range")
        start_minutes = start_h * 60 + start_m
        end_minutes = end_h * 60 + end_m
        if start_minutes == end_minutes:
            raise ValueError("active window start and end cannot be equal")

        if end_minutes < start_minutes:
            return now_minutes >= start_minutes or now_minutes < end_minutes
        return start_minutes <= now_minutes < end_minutes
    except Exception as e:
        log(f"Time window check failed; failing closed: {type(e).__name__}")
        return False


def main():
    log("========================================")
    log("Hermes YouTube Agent wake cycle started")
    log("Checking the configured buffer and handing off production only when needed.")
    log("========================================")

    config = load_config()

    if not config.get("enabled", True):
        log("Scheduler disabled. Exiting wake cycle.")
        return

    # Check if current time is within active hours
    if not is_active_hours(config):
        log("Outside active hours. Exiting wake cycle.")
        return

    target = int(config.get("buffer_target", config.get("minimum_buffer", 6)))
    count = get_buffer_count()
    if count is not None and count >= target:
        log(f"BUFFER_STATUS=SUFFICIENT ({count}/{target}); no production or model call needed.")
        return
    if count is None:
        log("BUFFER_STATUS=UNKNOWN; handing off to the orchestrator's fail-closed buffer check.")
    else:
        log(f"BUFFER_STATUS=LOW ({count}/{target}); starting one buffer-fill handoff.")

    prod_result = subprocess.run(
        [str(HERMES_PYTHON), str(BASE / "orchestrator.py"), "--fill-buffer"],
        cwd=str(BASE), capture_output=True, text=True,
        timeout=2400,
    )
    if prod_result.returncode == 0:
        log("BUFFER_FILL_COMPLETE=orchestrator reported successful completion.")
    else:
        detail = (prod_result.stderr or prod_result.stdout).strip()
        log(f"BUFFER_FILL_FAILED={detail[-1200:] or 'No diagnostic output.'}")
    log("Hermes YouTube wake cycle finished. Exiting.")



if __name__ == "__main__":
    main()
