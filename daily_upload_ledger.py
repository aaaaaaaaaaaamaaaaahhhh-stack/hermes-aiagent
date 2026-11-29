"""Durable per-Nepal-day upload state for the existing YouTube publisher.

The ledger provides at-most-one automatic upload attempt per Nepal calendar day.
It deliberately fails closed when an upload outcome cannot be reconciled; it does
not claim exactly-once delivery across a remote API and local filesystem.
"""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo


TIMEZONE_NAME = "Asia/Kathmandu"
NEPAL = ZoneInfo(TIMEZONE_NAME)
VALID_STATUSES = {"in_progress", "uploading", "succeeded", "failed", "uncertain"}


class DailyLedgerError(RuntimeError):
    pass


class DailyUploadBlocked(DailyLedgerError):
    pass


class DailyUploadLedger:
    def __init__(self, base: Path):
        self.base = Path(base)
        self.path = self.base / "daily_uploads.json"
        self.state_lock_path = self.base / "daily_uploads.lock"
        self.upload_lock_path = self.base / "daily_uploads.upload.lock"
        self.run_lock_path = self.base / "daily_youtube.run.lock"

    @staticmethod
    def day_key(now: datetime | None = None) -> str:
        now = now or datetime.now(NEPAL)
        if now.tzinfo is None:
            raise ValueError("daily ledger timestamps must be timezone-aware")
        return now.astimezone(NEPAL).date().isoformat()

    @contextmanager
    def _locked(self, path: Path, *, blocking: bool = True) -> Iterator[None]:
        self.base.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            try:
                fcntl.flock(fd, flags)
            except BlockingIOError as exc:
                raise DailyUploadBlocked("daily YouTube automation is already running") from exc
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    @contextmanager
    def run_lock(self) -> Iterator[None]:
        with self._locked(self.run_lock_path, blocking=False):
            yield

    @contextmanager
    def upload_lock(self) -> Iterator[None]:
        with self._locked(self.upload_lock_path):
            yield

    def _load_unlocked(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": 1, "timezone": TIMEZONE_NAME, "days": {}}
        except (OSError, json.JSONDecodeError) as exc:
            raise DailyLedgerError(f"daily upload ledger is unreadable: {type(exc).__name__}") from exc
        if (not isinstance(data, dict) or data.get("version") != 1
                or data.get("timezone") != TIMEZONE_NAME or not isinstance(data.get("days"), dict)):
            raise DailyLedgerError("daily upload ledger is malformed; publishing is blocked")
        for key, entry in data["days"].items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                raise DailyLedgerError("daily upload ledger contains a malformed day entry")
            try:
                if datetime.fromisoformat(key).date().isoformat() != key:
                    raise ValueError
            except ValueError as exc:
                raise DailyLedgerError("daily upload ledger contains an invalid Nepal date") from exc
            if entry.get("status") not in VALID_STATUSES:
                raise DailyLedgerError(f"daily upload ledger has invalid status for {key}")
            if entry.get("status") in {"in_progress", "uploading", "failed", "uncertain", "succeeded"}:
                if not isinstance(entry.get("run_id"), str) or not entry["run_id"]:
                    raise DailyLedgerError(f"daily upload ledger has no run ID for {key}")
            if entry["status"] == "succeeded" and not entry.get("video_id"):
                raise DailyLedgerError(f"successful ledger entry {key} has no confirmed video ID")
            baseline = entry.get("baseline_video_ids")
            if baseline is not None and (not isinstance(baseline, list)
                                         or any(not isinstance(item, str) for item in baseline)):
                raise DailyLedgerError(f"daily upload ledger baseline is malformed for {key}")
            attempt = entry.get("upload_attempt")
            if attempt is not None and not isinstance(attempt, dict):
                raise DailyLedgerError(f"daily upload ledger attempt is malformed for {key}")
            if entry["status"] == "uploading" and not attempt:
                raise DailyLedgerError(f"uploading ledger entry {key} has no recorded attempt")
        return data

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        self.base.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix="daily_uploads.", suffix=".tmp", dir=self.base)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            os.chmod(self.path, 0o600)
            dir_fd = os.open(self.base, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except Exception:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def snapshot(self) -> dict[str, Any]:
        with self._locked(self.state_lock_path):
            return self._load_unlocked()

    def validate_read_only(self) -> dict[str, Any]:
        """Validate state without creating the private directory or a lock file."""
        if not self.path.exists():
            return {"version": 1, "timezone": TIMEZONE_NAME, "days": {}}
        return self._load_unlocked()

    def entry(self, day: str) -> dict[str, Any] | None:
        return self.snapshot()["days"].get(day)

    def update_entry(self, day: str, entry: dict[str, Any]) -> None:
        with self._locked(self.state_lock_path):
            data = self._load_unlocked()
            data["days"][day] = entry
            self._write_unlocked(data)

    def reserve_run(self, day: str, run_id: str, baseline_video_ids: list[str]) -> dict[str, Any]:
        with self._locked(self.state_lock_path):
            data = self._load_unlocked()
            existing = data["days"].get(day)
            if existing and existing.get("status") == "succeeded":
                return existing
            if existing and existing.get("upload_attempt"):
                raise DailyUploadBlocked(f"{day} has an unresolved upload; reconcile before retrying")
            if existing and not (existing.get("status") == "failed"
                                 or (existing.get("status") == "in_progress"
                                     and existing.get("run_id") == run_id)):
                raise DailyUploadBlocked(f"{day} has not been reconciled for a new run")
            entry = {
                "status": "in_progress", "run_id": run_id,
                "started_at": datetime.now(NEPAL).isoformat(),
                "baseline_video_ids": sorted(set(baseline_video_ids)),
                "upload_attempt": None,
            }
            data["days"][day] = entry
            self._write_unlocked(data)
            return entry

    def begin_upload(self, day: str, run_id: str, baseline_video_ids: list[str],
                     attempt: dict[str, Any]) -> None:
        with self._locked(self.state_lock_path):
            data = self._load_unlocked()
            for other_day, other in data["days"].items():
                if other_day == day:
                    continue
                if other.get("status") in {"uploading", "uncertain"}:
                    raise DailyUploadBlocked(f"unresolved upload from {other_day} blocks publishing")
            entry = data["days"].get(day)
            if entry and entry.get("status") == "succeeded":
                raise DailyUploadBlocked(f"a confirmed upload already exists for Nepal day {day}")
            if entry and entry.get("run_id") not in (None, run_id):
                raise DailyUploadBlocked(f"Nepal day {day} is reserved by another run")
            if entry and entry.get("status") != "in_progress":
                raise DailyUploadBlocked(f"Nepal day {day} is not in a publishable in-progress state")
            if entry and entry.get("upload_attempt"):
                raise DailyUploadBlocked(f"Nepal day {day} already has an unresolved upload attempt")
            entry = entry or {
                "status": "in_progress", "run_id": run_id,
                "started_at": datetime.now(NEPAL).isoformat(),
                "baseline_video_ids": sorted(set(baseline_video_ids)),
            }
            entry["status"] = "uploading"
            entry["run_id"] = run_id
            entry["upload_attempt"] = {**attempt, "status": "uploading",
                                       "started_at": datetime.now(NEPAL).isoformat()}
            data["days"][day] = entry
            self._write_unlocked(data)

    def mark_succeeded(self, day: str, run_id: str, video_id: str,
                       confirmation: dict[str, Any]) -> None:
        if not isinstance(video_id, str) or not video_id.strip():
            raise DailyLedgerError("cannot record success without a confirmed YouTube video ID")
        with self._locked(self.state_lock_path):
            data = self._load_unlocked()
            entry = data["days"].get(day)
            if not entry or entry.get("run_id") != run_id or not entry.get("upload_attempt"):
                raise DailyLedgerError("daily upload reservation does not match the confirmed upload")
            entry.update({"status": "succeeded", "video_id": video_id,
                          "confirmed_at": datetime.now(NEPAL).isoformat(),
                          "confirmation": confirmation})
            entry["upload_attempt"]["status"] = "succeeded"
            data["days"][day] = entry
            self._write_unlocked(data)

    def mark_uncertain(self, day: str, run_id: str, reason: str,
                       candidate_video_ids: list[str] | None = None) -> None:
        with self._locked(self.state_lock_path):
            data = self._load_unlocked()
            entry = data["days"].get(day)
            if not entry or entry.get("run_id") != run_id:
                raise DailyLedgerError("cannot mark an unknown daily reservation uncertain")
            entry["status"] = "uncertain"
            entry["uncertainty"] = {"reason": str(reason)[:300],
                                    "candidate_video_ids": candidate_video_ids or [],
                                    "checked_at": datetime.now(NEPAL).isoformat()}
            data["days"][day] = entry
            self._write_unlocked(data)

    def mark_failed_before_upload(self, day: str, run_id: str, reason: str) -> None:
        with self._locked(self.state_lock_path):
            data = self._load_unlocked()
            entry = data["days"].get(day)
            if not entry or entry.get("run_id") != run_id or entry.get("upload_attempt"):
                raise DailyLedgerError("cannot mark failure before upload; upload may have been attempted")
            entry.update({"status": "failed", "failure": str(reason)[:300],
                          "finished_at": datetime.now(NEPAL).isoformat()})
            data["days"][day] = entry
            self._write_unlocked(data)
