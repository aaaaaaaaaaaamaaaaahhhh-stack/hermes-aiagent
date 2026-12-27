#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$(realpath "$0")")"
if ! command -v python3 >/dev/null 2>&1; then echo "Python 3 is required." >&2; exit 2; fi
if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then echo "FFmpeg and ffprobe are required; install them before running." >&2; exit 2; fi
if [[ "${1:-}" == "--check" || "${1:-}" == "--dry-run" ]]; then
  if [[ -x .venv/bin/python ]]; then
    check_python=.venv/bin/python
  else
    check_python=python3
  fi
  PYTHONDONTWRITEBYTECODE=1 exec "$check_python" scripts/daily_youtube.py --check
fi
if [[ ! -f .env ]]; then cp .env.example .env; chmod 600 .env; echo "Created private .env. Add NVIDIA_API_KEY (or GROQ_API_KEY) and PEXELS_API_KEY, then rerun." >&2; exit 2; fi
if [[ ! -x .venv/bin/python ]]; then python3 -m venv .venv; fi
if [[ ! -f .venv/.requirements-installed ]]; then .venv/bin/python -m pip install -r requirements-cloudshell.txt; touch .venv/.requirements-installed; fi
mkdir -p growth_workspace/footage growth_workspace/downloaded_clips .private/youtube logs
if [[ "${1:-}" == "--reconcile-only" ]]; then
  exec .venv/bin/python scripts/daily_youtube.py --reconcile-only
fi
if [[ $# -eq 0 ]]; then set -- --run; fi
if [[ "$1" == "--run" || "$1" == "--fill-buffer" || "$1" == "--resume" ]]; then
  if ! .venv/bin/python -c 'import agent_runtime,os,sys; sys.exit(0 if (os.environ.get("NVIDIA_API_KEY") or os.environ.get("GROQ_API_KEY")) else 1)' >/dev/null 2>&1; then
    echo "Configure NVIDIA_API_KEY or GROQ_API_KEY in this project's private .env." >&2
    exit 2
  fi
  if [[ ! -f growth_workspace/footage_catalog.json ]]; then .venv/bin/python production/footage_manager.py >/dev/null; fi
fi
exec .venv/bin/python orchestrator.py "$@"
