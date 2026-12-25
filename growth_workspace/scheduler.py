#!/usr/bin/env python3

import json
import time
import subprocess
import traceback
import sys
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
WORKSPACE = BASE / "growth_workspace"
CONFIG = WORKSPACE / "scheduler.json"
LOG = WORKSPACE / "scheduler.log"
PROBLEMS = BASE / "problems.txt"
sys.path.insert(0, str(BASE))
from activity_monitor import safe_text

def log(message):
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {safe_text(message, 1200)}"
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")

def report_problem(cause):
    with open(PROBLEMS, "a") as f:
        f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] CAUSE: {safe_text(cause, 1200)}\n")

def run_cycle():
    log("Running automated growth cycle...")
    try:
        # Run the agent
        cmd = ["python3", str(BASE / "continuous_agent.py")]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=2400)
        
        if result.returncode != 0:
            detail = safe_text((result.stderr or result.stdout).strip(), 1200)
            report_problem(f"Agent failure (exit {result.returncode}): {detail}")
            log(f"Cycle stopped without retry (exit={result.returncode}); review the recorded outcome before another wake.")
        else:
            log("Cycle completed successfully.")
            
    except subprocess.TimeoutExpired as e:
        report_problem(f"Agent timed out after {e.timeout}s; outcome may be ambiguous. No retry performed.")
        log("Execution timed out; no retry performed because publishing outcome may be ambiguous.")
    except Exception as e:
        report_problem(f"Exception: {type(e).__name__}: {safe_text(e, 1000)}")
        log("Execution failed. Problem logged; no automatic retry performed.")

if __name__ == "__main__":
    run_cycle()
