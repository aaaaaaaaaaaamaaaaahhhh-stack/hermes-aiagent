#!/usr/bin/env python3
"""Run the existing Hermes production pipeline at most once per Nepal day."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from daily_upload_ledger import DailyLedgerError, DailyUploadBlocked, DailyUploadLedger

YOUTUBE_DIR = ROOT / ".private" / "youtube"
TOKEN = YOUTUBE_DIR / "token.json"
LEDGER = DailyUploadLedger(YOUTUBE_DIR)


def _load_environment() -> None:
    from agent_runtime import load_local_env
    load_local_env()


def _ready() -> list[str]:
    issues: list[str] = []
    _load_environment()
    if not os.environ.get("NVIDIA_API_KEY", "").strip():
        issues.append("NVIDIA_API_KEY is not configured")
    if not TOKEN.is_file():
        issues.append("YouTube OAuth token file is missing")
    else:
        try:
            token_data = json.loads(TOKEN.read_text(encoding="utf-8"))
            if not isinstance(token_data, dict) or not all(
                token_data.get(key) for key in ("client_id", "client_secret", "refresh_token")
            ):
                issues.append("YouTube OAuth token file lacks required fields")
        except (OSError, json.JSONDecodeError):
            issues.append("YouTube OAuth token file is not valid JSON")
    try:
        LEDGER.validate_read_only()
    except DailyLedgerError as exc:
        issues.append(str(exc))
    try:
        import googleapiclient.discovery  # noqa: F401
        import google.oauth2.credentials  # noqa: F401
    except ImportError:
        issues.append("YouTube API dependencies are not installed in the current Python environment")
    return issues


def _same_text(left: Any, right: Any) -> bool:
    norm = lambda value: " ".join(str(value or "").casefold().split())
    return norm(left) == norm(right)


def _same_instant(left: Any, right: Any) -> bool:
    if not left or not right:
        return False
    try:
        a = datetime.fromisoformat(str(left).replace("Z", "+00:00"))
        b = datetime.fromisoformat(str(right).replace("Z", "+00:00"))
        return a.tzinfo is not None and b.tzinfo is not None and a == b
    except (ValueError, TypeError):
        return False


def _reconcile(ledger: DailyUploadLedger, youtube, videos: list[dict[str, Any]]) -> None:
    """Resolve prior runs from YouTube's uploads playlist; ambiguity blocks retries."""
    data = ledger.snapshot()
    remote_by_id = {video.get("id"): video for video in videos if video.get("id")}
    for day, entry in sorted(data["days"].items()):
        if entry.get("status") == "succeeded":
            continue
        attempt = entry.get("upload_attempt")
        baseline = entry.get("baseline_video_ids")
        run_id = entry.get("run_id")
        if not isinstance(run_id, str) or not isinstance(baseline, list):
            raise DailyLedgerError(f"cannot reconcile malformed pending entry for {day}")
        baseline_ids = set(baseline)
        new_videos = [video for video_id, video in remote_by_id.items() if video_id not in baseline_ids]
        if not attempt:
            if new_videos:
                ledger.mark_uncertain(day, run_id,
                    "new channel uploads appeared after a run with no recorded upload attempt",
                    [str(video.get("id")) for video in new_videos])
            else:
                ledger.mark_failed_before_upload(day, run_id,
                    "reconciled with YouTube; no upload attempt or new channel video was found")
            continue

        exact: list[dict[str, Any]] = []
        related: list[dict[str, Any]] = []
        for video in new_videos:
            snippet = video.get("snippet") or {}
            if (_same_text(snippet.get("title"), attempt.get("title"))
                    and _same_text(snippet.get("description"), attempt.get("description"))):
                related.append(video)
                if _same_instant((video.get("status") or {}).get("publishAt"), attempt.get("publish_at")):
                    exact.append(video)
        if len(exact) == 1:
            video_id = str(exact[0]["id"])
            rows = youtube.videos().list(part="id,snippet,status", id=video_id).execute().get("items", [])
            confirmed = next((row for row in rows if row.get("id") == video_id), None)
            if (confirmed and _same_text((confirmed.get("snippet") or {}).get("title"), attempt.get("title"))
                    and _same_text((confirmed.get("snippet") or {}).get("description"), attempt.get("description"))
                    and _same_instant((confirmed.get("status") or {}).get("publishAt"), attempt.get("publish_at"))):
                ledger.mark_succeeded(day, run_id, video_id,
                    {"source": "YouTube uploads playlist and videos.list", "reconciled": True})
                continue
        ids = [str(video.get("id")) for video in (related or new_videos)]
        ledger.mark_uncertain(day, run_id,
            "upload was attempted; YouTube reconciliation did not prove one matching scheduled video", ids)


def _safe_line(line: str) -> str:
    for key in ("NVIDIA_API_KEY", "PEXELS_API_KEY", "APIFY_API_TOKEN"):
        value = os.environ.get(key, "")
        if value:
            line = line.replace(value, "[REDACTED]")
    return re.sub(r"(?i)Bearer\s+\S+", "Bearer [REDACTED]", line).rstrip("\n")


def run_daily() -> int:
    issues = _ready()
    if issues:
        for issue in issues:
            print(f"READINESS_ERROR={issue}", file=sys.stderr)
        return 2

    from youtube_scheduler import get_youtube, recent_channel_videos

    run_id = str(uuid.uuid4())
    day = DailyUploadLedger.day_key()
    try:
        with LEDGER.run_lock():
            current = LEDGER.entry(day)
            if current and current.get("status") == "succeeded":
                print(f"DAILY_UPLOAD=ALREADY_SUCCEEDED day={day} video_id={current['video_id']}")
                return 0
            youtube = get_youtube()
            try:
                remote = recent_channel_videos(youtube)
            except Exception as exc:
                print(f"RECONCILIATION_ERROR={type(exc).__name__}; no production started", file=sys.stderr)
                return 2
            _reconcile(LEDGER, youtube, remote)
            current = LEDGER.entry(day)
            if current and current.get("status") == "succeeded":
                print(f"DAILY_UPLOAD=RECONCILED_SUCCESS day={day} video_id={current['video_id']}")
                return 0
            if current and current.get("status") == "uncertain":
                print(f"DAILY_UPLOAD=BLOCKED_UNCERTAIN day={day}; manual reconciliation required", file=sys.stderr)
                return 3
            state = LEDGER.snapshot()
            old_unknown = [key for key, value in state["days"].items()
                           if key != day and value.get("status") in {"uploading", "uncertain"}]
            if old_unknown:
                print("DAILY_UPLOAD=BLOCKED_UNCERTAIN prior_days=" + ",".join(old_unknown), file=sys.stderr)
                return 3

            baseline_ids = sorted({str(video["id"]) for video in remote if video.get("id")})
            current = LEDGER.reserve_run(day, run_id, baseline_ids)
            if current.get("status") == "succeeded":
                print(f"DAILY_UPLOAD=ALREADY_SUCCEEDED day={day} video_id={current['video_id']}")
                return 0
            env = os.environ.copy()
            env["HERMES_DAILY_RUN_ID"] = run_id
            env["HERMES_DAILY_UPLOAD_DATE"] = day
            command = [sys.executable, str(ROOT / "orchestrator.py"), "--run"]
            print(f"DAILY_UPLOAD=PRODUCTION_STARTED day={day} entrypoint=orchestrator.py --run", flush=True)
            try:
                result = subprocess.run(command, cwd=ROOT, env=env, text=True,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        check=False, timeout=3 * 60 * 60)
                for line in (result.stdout or "").splitlines():
                    print(_safe_line(line), flush=True)
            except subprocess.TimeoutExpired:
                entry = LEDGER.entry(day) or {}
                if entry.get("upload_attempt"):
                    LEDGER.mark_uncertain(day, run_id, "production timed out after upload attempt began")
                else:
                    LEDGER.mark_failed_before_upload(day, run_id, "production timed out before upload began")
                print("DAILY_UPLOAD=FAILED; production timed out", file=sys.stderr)
                return 1

            entry = LEDGER.entry(day) or {}
            if entry.get("status") == "succeeded" and entry.get("video_id"):
                print(f"DAILY_UPLOAD=SUCCEEDED day={day} video_id={entry['video_id']}", flush=True)
                return 0
            if entry.get("upload_attempt"):
                LEDGER.mark_uncertain(day, run_id,
                    "production ended without a locally confirmed successful scheduler result")
                print("DAILY_UPLOAD=UNCERTAIN; automatic retry blocked", file=sys.stderr)
                return 3
            LEDGER.mark_failed_before_upload(day, run_id,
                f"production exited {result.returncode} before upload began")
            print(f"DAILY_UPLOAD=FAILED_BEFORE_UPLOAD exit_code={result.returncode}", file=sys.stderr)
            return result.returncode or 1
    except (DailyLedgerError, DailyUploadBlocked, OSError) as exc:
        print(f"DAILY_UPLOAD_ERROR={type(exc).__name__}: {exc}", file=sys.stderr)
        return 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", "--dry-run", action="store_true",
                      help="validate local readiness without contacting YouTube or running production")
    mode.add_argument("--run", action="store_true", help="run the existing production pipeline once")
    args = parser.parse_args(argv)
    if args.check:
        issues = _ready()
        if issues:
            for issue in issues:
                print(f"READINESS_ERROR={issue}", file=sys.stderr)
            return 2
        print(f"READINESS=PASS project={ROOT} timezone=Asia/Kathmandu")
        print("READINESS=PASS daily ledger readable; no YouTube API or production call made")
        return 0
    return run_daily()


if __name__ == "__main__":
    raise SystemExit(main())
