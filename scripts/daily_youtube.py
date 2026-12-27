#!/usr/bin/env python3
"""Run the existing Hermes production pipeline once per UK-local publishing slot."""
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

from daily_upload_ledger import (
    DailyLedgerError,
    DailyLedgerRecoveryRequired,
    DailyUploadBlocked,
    DailyUploadLedger,
    LOCAL_TIMEZONE,
    VALID_SLOTS,
)
from production.publish_slots import next_available_publish_slot

YOUTUBE_DIR = ROOT / ".private" / "youtube"
TOKEN = YOUTUBE_DIR / "token.json"
LEDGER = DailyUploadLedger(YOUTUBE_DIR)


def _load_environment() -> None:
    from agent_runtime import load_local_env
    load_local_env()


def _ready(*, require_agent_key: bool = True) -> list[str]:
    issues: list[str] = []
    _load_environment()
    if require_agent_key and not (os.environ.get("NVIDIA_API_KEY", "").strip()
                                  or os.environ.get("GROQ_API_KEY", "").strip()):
        issues.append("Neither NVIDIA_API_KEY nor GROQ_API_KEY is configured")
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
    for slot_key, entry in sorted(data["days"].items()):
        day, slot = ledger.split_slot_key(slot_key)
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
            if entry.get("status") == "uncertain":
                # An uncertain entry without an attempt record cannot be downgraded
                # to a retryable pre-upload failure based on absence alone.
                continue
            if new_videos:
                ledger.mark_uncertain(day, run_id,
                    "new channel uploads appeared after a run with no recorded upload attempt",
                    [str(video.get("id")) for video in new_videos], slot=slot)
            else:
                ledger.mark_failed_before_upload(day, run_id,
                        "reconciled with YouTube; no upload attempt or new channel video was found",
                        slot=slot)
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
                    and (confirmed.get("status") or {}).get("privacyStatus") == "private"
                    and _same_instant((confirmed.get("status") or {}).get("publishAt"), attempt.get("publish_at"))):
                ledger.mark_succeeded(day, run_id, video_id,
                    {"source": "YouTube uploads playlist and videos.list", "reconciled": True},
                    slot=slot)
                continue
        ids = [str(video.get("id")) for video in (related or new_videos)]
        ledger.mark_uncertain(day, run_id,
            "upload was attempted; YouTube reconciliation did not prove one matching scheduled video",
            ids, slot=slot)


def _state_from_upload_history(videos: list[dict[str, Any]], current_day: str) -> dict[str, Any]:
    """Rebuild a lost first-generation ledger from the owner's complete uploads list."""
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    all_ids: set[str] = set()
    for video in videos:
        video_id = video.get("id")
        published_at = (video.get("snippet") or {}).get("publishedAt")
        if not isinstance(video_id, str) or not video_id:
            raise DailyLedgerError("YouTube history contains an item without a video ID")
        if not isinstance(published_at, str) or not published_at:
            raise DailyLedgerError("YouTube history is incomplete; an upload timestamp is missing")
        try:
            timestamp = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise DailyLedgerError("YouTube history contains an invalid upload timestamp") from exc
        if timestamp.tzinfo is None:
            raise DailyLedgerError("YouTube history contains a timezone-free upload timestamp")
        day, slot = _local_day_slot(timestamp)
        grouped.setdefault((day, slot), []).append(video)
        all_ids.add(video_id)

    data: dict[str, Any] = {
        "version": 1, "timezone": "Europe/London", "generation": 0,
        "days": {},
    }
    for (day, slot), entries in grouped.items():
        ids = sorted({str(video["id"]) for video in entries})
        key = DailyUploadLedger.slot_key(day, slot)
        data["days"][key] = {
            "status": "succeeded" if len(ids) == 1 else "uncertain",
            "run_id": f"history-recovery:{ids[0]}",
            "video_id": ids[0] if len(ids) == 1 else None,
            "recovered_video_ids": ids,
            "baseline_video_ids": [],
            "upload_attempt": None,
            "confirmation": {
                "source": "complete YouTube uploads playlist",
                "recovered": True,
                "observed_video_count": len(ids),
            },
        }
        if len(ids) != 1:
            data["days"][key]["uncertainty"] = {
                "reason": "multiple uploads were found for this local publishing slot during ledger recovery",
                "candidate_video_ids": ids,
            }
    for entry in data["days"].values():
        entry["baseline_video_ids"] = sorted(all_ids)
    return data


def _local_day_slot(timestamp: datetime) -> tuple[str, str]:
    local_timestamp = timestamp.astimezone(LOCAL_TIMEZONE)
    day = local_timestamp.date().isoformat()
    slot = "morning" if (local_timestamp.hour, local_timestamp.minute) < (13, 30) else "evening"
    return day, slot


def _uploads_on_slot(videos: list[dict[str, Any]], day: str, slot: str) -> list[str]:
    """Validate full owner history and return uploads in the requested UK-local slot."""
    matches: list[str] = []
    for video in videos:
        video_id = video.get("id")
        published_at = (video.get("snippet") or {}).get("publishedAt")
        if not isinstance(video_id, str) or not video_id:
            raise DailyLedgerError("YouTube history contains an item without a video ID")
        if not isinstance(published_at, str) or not published_at:
            raise DailyLedgerError("YouTube history is incomplete; an upload timestamp is missing")
        try:
            timestamp = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise DailyLedgerError("YouTube history contains an invalid upload timestamp") from exc
        if timestamp.tzinfo is None:
            raise DailyLedgerError("YouTube history contains a timezone-free upload timestamp")
        local_day, local_slot = _local_day_slot(timestamp)
        if local_day == day and local_slot == slot:
            matches.append(video_id)
    return sorted(set(matches))


def _safe_line(line: str) -> str:
    for key in ("NVIDIA_API_KEY", "GROQ_API_KEY", "PEXELS_API_KEY", "APIFY_API_TOKEN"):
        value = os.environ.get(key, "")
        if value:
            line = line.replace(value, "[REDACTED]")
    return re.sub(r"(?i)Bearer\s+\S+", "Bearer [REDACTED]", line).rstrip("\n")


def _reserve_open_slot(run_id: str, requested_slot: str, remote: list[dict[str, Any]]):
    scheduler_config = json.loads(
        (ROOT / "growth_workspace" / "scheduler.json").read_text(encoding="utf-8")
    )
    try:
        upload_history = json.loads((YOUTUBE_DIR / "upload_history.json").read_text(
            encoding="utf-8"))
    except FileNotFoundError:
        upload_history = {"files": {}}
    if not isinstance(upload_history, dict) or not isinstance(upload_history.get("files", {}), dict):
        raise ValueError("YouTube upload history is malformed; future slot selection is blocked")
    local_records = list(upload_history["files"].values())
    history_records = [*local_records, *remote]
    after_publish_at = None
    for retry in range(20):
        state = LEDGER.snapshot()
        selected = next_available_publish_slot(
            scheduler_config, history_records, state.get("days", {}),
            now=datetime.now(LOCAL_TIMEZONE), after_publish_at=after_publish_at,
            requested_slot=requested_slot,
        )
        if selected is None:
            raise DailyUploadBlocked("no configured future publishing slot is available")
        day, slot = selected["day"], selected["slot"]
        baseline_ids = sorted({str(video["id"]) for video in remote if video.get("id")})
        try:
            entry = LEDGER.reserve_run(day, run_id, baseline_ids, slot=slot)
        except DailyUploadBlocked as exc:
            if not any(message in str(exc) for message in (
                    "reserved by another run", "not in a publishable state",
                    "has an unresolved upload")):
                raise
            print(f"DAILY_UPLOAD_SLOT_RETRY={day}#{slot}; reason={exc}", flush=True)
            after_publish_at = selected["publish_at"]
            continue
        if entry.get("status") == "succeeded":
            after_publish_at = selected["publish_at"]
            continue
        return selected, state
    raise DailyUploadBlocked("publishing slots kept closing during reservation; retry on next cycle")


def _recover_and_reconcile_ledger(youtube, remote: list[dict[str, Any]]) -> None:
    """Repair trusted local ledger state from YouTube history, then resolve pending runs."""
    health = LEDGER.recovery_status()
    if health["recovery_required"]:
        if health.get("fatal"):
            raise DailyLedgerRecoveryRequired(
                f"{health['reason']}; YouTube history was checked; manual ledger recovery is required"
            )
        candidate = health.get("state")
        if candidate is None:
            if not health.get("fresh"):
                raise DailyLedgerRecoveryRequired(
                    "daily ledger is corrupt and no trusted recovery copy exists"
                )
            candidate = _state_from_upload_history(remote, DailyUploadLedger.day_key())
        LEDGER.replace_from_recovery(candidate)
        print(f"DAILY_LEDGER_RECOVERY=COMPLETED source={health['reason']}", flush=True)
    _reconcile(LEDGER, youtube, remote)


def reconcile_only() -> int:
    """Read YouTube history and repair local ledger state without starting production."""
    issues = _ready(require_agent_key=False)
    if issues:
        for issue in issues:
            print(f"READINESS_ERROR={issue}", file=sys.stderr)
        return 2

    from youtube_scheduler import get_youtube, recent_channel_videos

    try:
        with LEDGER.run_lock():
            youtube = get_youtube()
            try:
                remote = recent_channel_videos(youtube)
            except Exception as exc:
                print(f"RECONCILIATION_ERROR={type(exc).__name__}; ledger unchanged", file=sys.stderr)
                return 2
            _recover_and_reconcile_ledger(youtube, remote)
            LEDGER.validate_read_only()
            print("DAILY_LEDGER_RECONCILIATION=COMPLETED; production_not_started", flush=True)
            return 0
    except (DailyLedgerError, DailyUploadBlocked, OSError) as exc:
        print(f"DAILY_LEDGER_RECONCILIATION=FAILED error={type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 3


def run_daily() -> int:
    issues = _ready()
    if issues:
        for issue in issues:
            print(f"READINESS_ERROR={issue}", file=sys.stderr)
        return 2

    from youtube_scheduler import get_youtube, recent_channel_videos

    run_id = str(uuid.uuid4())
    requested_slot = os.environ.get("HERMES_DAILY_UPLOAD_SLOT", "morning")
    if requested_slot not in VALID_SLOTS:
        print(f"DAILY_UPLOAD_ERROR=unsupported publishing slot: {requested_slot}", file=sys.stderr)
        return 2
    day = DailyUploadLedger.day_key()
    slot = requested_slot
    slot_key = DailyUploadLedger.slot_key(day, slot)
    try:
        with LEDGER.run_lock():
            youtube = get_youtube()
            try:
                remote = recent_channel_videos(youtube)
            except Exception as exc:
                print(f"RECONCILIATION_ERROR={type(exc).__name__}; no production started", file=sys.stderr)
                return 2
            try:
                _recover_and_reconcile_ledger(youtube, remote)
            except DailyLedgerError as exc:
                print(f"DAILY_UPLOAD=BLOCKED_LEDGER_RECOVERY reason={exc}", file=sys.stderr)
                return 3
            try:
                selected, state = _reserve_open_slot(run_id, requested_slot, remote)
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                print(f"DAILY_UPLOAD_ERROR=slot selection failed: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
                return 3
            day, slot = selected["day"], selected["slot"]
            slot_key = DailyUploadLedger.slot_key(day, slot)
            if day != DailyUploadLedger.day_key() or slot != requested_slot:
                print(f"DAILY_UPLOAD_SLOT_DEFERRED requested={requested_slot} "
                      f"selected={day}#{slot} publish_at={selected['publish_at']}", flush=True)
            old_unknown = [key for key, value in state["days"].items()
                           if key != slot_key and value.get("status") in {"uploading", "uncertain"}]
            if old_unknown:
                print("DAILY_UPLOAD=WARNING_UNRESOLVED_PRIOR_DAYS=" + ",".join(old_unknown)
                      + "; continuing with the current day", file=sys.stderr)

            env = os.environ.copy()
            env["HERMES_DAILY_RUN_ID"] = run_id
            env["HERMES_DAILY_UPLOAD_DATE"] = day
            env["HERMES_DAILY_UPLOAD_SLOT"] = slot
            env["HERMES_DAILY_PUBLISH_AT"] = selected["publish_at"]
            command = [sys.executable, str(ROOT / "orchestrator.py"), "--run"]
            print(f"DAILY_UPLOAD=PRODUCTION_STARTED day={day} slot={slot} entrypoint=orchestrator.py --run", flush=True)
            try:
                result = subprocess.run(command, cwd=ROOT, env=env, text=True,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        check=False, timeout=3 * 60 * 60)
                for line in (result.stdout or "").splitlines():
                    print(_safe_line(line), flush=True)
            except subprocess.TimeoutExpired:
                run_entries = [
                    (key, value) for key, value in LEDGER.snapshot().get("days", {}).items()
                    if value.get("run_id") == run_id
                ]
                attempted = next(((key, value) for key, value in run_entries
                                  if value.get("upload_attempt")), None)
                if attempted:
                    attempt_day, attempt_slot = DailyUploadLedger.split_slot_key(attempted[0])
                    LEDGER.mark_uncertain(
                        attempt_day, run_id, "production timed out after upload attempt began",
                        slot=attempt_slot,
                    )
                else:
                    LEDGER.mark_failed_before_upload(day, run_id, "production timed out before upload began",
                                                     slot=slot)
                print("DAILY_UPLOAD=FAILED; production timed out", file=sys.stderr)
                return 1

            run_entries = [
                (key, value) for key, value in LEDGER.snapshot().get("days", {}).items()
                if value.get("run_id") == run_id
            ]
            succeeded = next(((key, value) for key, value in reversed(run_entries)
                              if value.get("status") == "succeeded" and value.get("video_id")), None)
            if succeeded:
                succeeded_day, succeeded_slot = DailyUploadLedger.split_slot_key(succeeded[0])
                if (succeeded_day, succeeded_slot) != (day, slot):
                    original = LEDGER.entry(day, slot) or {}
                    if (original.get("run_id") == run_id
                            and original.get("status") == "in_progress"
                            and not original.get("upload_attempt")):
                        LEDGER.mark_failed_before_upload(
                            day, run_id,
                            f"slot reassigned to {succeeded_day}#{succeeded_slot}", slot=slot,
                        )
                entry = succeeded[1]
                print(f"DAILY_UPLOAD=SUCCEEDED day={succeeded_day} slot={succeeded_slot} "
                      f"video_id={entry['video_id']}", flush=True)
                return 0
            attempted = next(((key, value) for key, value in run_entries
                              if value.get("upload_attempt")), None)
            if attempted:
                attempt_day, attempt_slot = DailyUploadLedger.split_slot_key(attempted[0])
                LEDGER.mark_uncertain(
                    attempt_day, run_id,
                    "production ended without a locally confirmed successful scheduler result",
                    slot=attempt_slot,
                )
                print("DAILY_UPLOAD=UNCERTAIN; automatic retry blocked", file=sys.stderr)
                return 3
            LEDGER.mark_failed_before_upload(day, run_id,
                f"production exited {result.returncode} before upload began", slot=slot)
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
    mode.add_argument("--reconcile-only", action="store_true",
                      help="reconcile the local upload ledger from YouTube history without running production")
    mode.add_argument("--run", action="store_true", help="run the existing production pipeline once")
    args = parser.parse_args(argv)
    if args.check:
        issues = _ready()
        try:
            LEDGER.validate_read_only()
        except DailyLedgerRecoveryRequired as exc:
            issues.append(str(exc))
        except DailyLedgerError as exc:
            issues.append(str(exc))
        if issues:
            for issue in issues:
                print(f"READINESS_ERROR={issue}", file=sys.stderr)
            if any("YouTube history reconciliation is required" in issue for issue in issues):
                print("Run ./run.sh --reconcile-only to recover the ledger without starting production.",
                      file=sys.stderr)
            return 2
        print(f"READINESS=PASS project={ROOT} timezone=Europe/London")
        print("READINESS=PASS daily ledger readable; no YouTube API or production call made")
        return 0
    if args.reconcile_only:
        return reconcile_only()
    return run_daily()


if __name__ == "__main__":
    raise SystemExit(main())
