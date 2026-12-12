"""Durable per-UK-day, per-slot upload state for the existing YouTube publisher.

The ledger provides at-most-one automatic upload attempt per local publishing slot.
It deliberately fails closed when an upload outcome cannot be reconciled; it does
not claim exactly-once delivery across a remote API and local filesystem.
"""
from __future__ import annotations

import fcntl
import json
import hashlib
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo


TIMEZONE_NAME = "Europe/London"
LEGACY_TIMEZONE_NAME = "Asia/Kathmandu"
LOCAL_TIMEZONE = ZoneInfo(TIMEZONE_NAME)
VALID_SLOTS = {"morning", "evening"}
VALID_STATUSES = {"in_progress", "uploading", "succeeded", "failed", "uncertain"}


class DailyLedgerError(RuntimeError):
    pass


class DailyUploadBlocked(DailyLedgerError):
    pass


class DailyLedgerRecoveryRequired(DailyLedgerError):
    pass


class DailyUploadLedger:
    def __init__(self, base: Path):
        self.base = Path(base)
        self.path = self.base / "daily_uploads.json"
        self.backup_path = self.base / "daily_uploads.backup.json"
        self.marker_path = self.base / "daily_uploads.marker.json"
        self.state_lock_path = self.base / "daily_uploads.lock"
        self.upload_lock_path = self.base / "daily_uploads.upload.lock"
        self.run_lock_path = self.base / "daily_youtube.run.lock"

    @staticmethod
    def day_key(now: datetime | None = None) -> str:
        now = now or datetime.now(LOCAL_TIMEZONE)
        if now.tzinfo is None:
            raise ValueError("daily ledger timestamps must be timezone-aware")
        return now.astimezone(LOCAL_TIMEZONE).date().isoformat()

    @staticmethod
    def slot_key(day: str, slot: str = "morning") -> str:
        if "#" in day:
            parsed_day, parsed_slot = DailyUploadLedger.split_slot_key(day)
            if slot != "morning" and slot != parsed_slot:
                raise ValueError("slot conflicts with the supplied slot key")
            return f"{parsed_day}#{parsed_slot}"
        if slot not in VALID_SLOTS:
            raise ValueError(f"unsupported daily upload slot: {slot}")
        return day if slot == "morning" else f"{day}#evening"

    @staticmethod
    def split_slot_key(key: str) -> tuple[str, str]:
        if "#" in key:
            day, slot = key.rsplit("#", 1)
        else:
            day, slot = key, "morning"
        if slot not in VALID_SLOTS:
            raise ValueError(f"unsupported daily upload slot key: {key}")
        return day, slot

    @classmethod
    def _migrate_legacy_state(cls, data: dict[str, Any]) -> dict[str, Any]:
        migrated = {
            "version": data["version"], "timezone": TIMEZONE_NAME,
            "generation": data.get("generation", 0), "days": {},
        }
        for old_day, old_entry in data["days"].items():
            timestamp_value = (
                old_entry.get("confirmed_at")
                or (old_entry.get("upload_attempt") or {}).get("started_at")
                or old_entry.get("started_at")
                or (old_entry.get("upload_attempt") or {}).get("publish_at")
                or (old_entry.get("confirmation") or {}).get("publish_at")
            )
            timestamp = None
            if timestamp_value:
                try:
                    timestamp = datetime.fromisoformat(
                        str(timestamp_value).replace("Z", "+00:00")
                    )
                    if timestamp.tzinfo is None:
                        timestamp = None
                except ValueError:
                    timestamp = None
            if timestamp is None:
                day = old_day
                slot = "morning"
            else:
                local_time = timestamp.astimezone(LOCAL_TIMEZONE)
                day = local_time.date().isoformat()
                slot = "morning" if (local_time.hour, local_time.minute) < (13, 30) else "evening"
            key = cls.slot_key(day, slot)
            entry = dict(old_entry)
            entry["legacy_timezone_migration"] = True
            if key in migrated["days"]:
                prior = migrated["days"][key]
                ids = sorted({
                    str(value) for value in (
                        prior.get("video_id"), entry.get("video_id"),
                        *(prior.get("recovered_video_ids") or []),
                        *(entry.get("recovered_video_ids") or []),
                    ) if value
                })
                prior.update({
                    "status": "uncertain",
                    "video_id": None,
                    "recovered_video_ids": ids,
                    "uncertainty": {
                        "reason": "legacy ledger entries collided while migrating to UK publishing slots",
                        "candidate_video_ids": ids,
                    },
                })
            else:
                migrated["days"][key] = entry
        return migrated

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
        health = self._inspect_unlocked()
        if health["recovery_required"]:
            raise DailyLedgerRecoveryRequired(health["reason"])
        return health["state"]

    @staticmethod
    def _validate_data(data: Any) -> dict[str, Any]:
        if (not isinstance(data, dict) or data.get("version") != 1
                or data.get("timezone") not in {TIMEZONE_NAME, LEGACY_TIMEZONE_NAME}
                or not isinstance(data.get("days"), dict)
                or not isinstance(data.get("generation", 0), int)
                or isinstance(data.get("generation", 0), bool)
                or data.get("generation", 0) < 0):
            raise DailyLedgerError("daily upload ledger is malformed; publishing is blocked")
        for key, entry in data["days"].items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                raise DailyLedgerError("daily upload ledger contains a malformed day entry")
            try:
                day, _ = DailyUploadLedger.split_slot_key(key)
                if datetime.fromisoformat(day).date().isoformat() != day:
                    raise ValueError
            except ValueError as exc:
                raise DailyLedgerError("daily upload ledger contains an invalid local date or slot") from exc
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
        data.setdefault("generation", 0)
        return data

    @staticmethod
    def _digest(data: dict[str, Any]) -> str:
        serialized = json.dumps(data, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(serialized).hexdigest()

    @classmethod
    def _read_state_file(cls, path: Path) -> tuple[dict[str, Any] | None, bool]:
        if not path.exists():
            return None, False
        try:
            return cls._validate_data(json.loads(path.read_text(encoding="utf-8"))), True
        except (OSError, json.JSONDecodeError, DailyLedgerError):
            return None, True

    def _inspect_unlocked(self) -> dict[str, Any]:
        primary, primary_exists = self._read_state_file(self.path)
        backup = None
        backup_exists = self.backup_path.exists()
        if backup_exists:
            try:
                envelope = json.loads(self.backup_path.read_text(encoding="utf-8"))
                candidate = self._validate_data(envelope.get("state")) if isinstance(envelope, dict) else None
                if (isinstance(envelope, dict) and envelope.get("version") == 1
                        and envelope.get("sha256") == self._digest(candidate)):
                    backup = candidate
            except (OSError, json.JSONDecodeError, DailyLedgerError, AttributeError):
                backup = None

        marker_exists = self.marker_path.exists()
        marker = None
        if marker_exists:
            try:
                marker = json.loads(self.marker_path.read_text(encoding="utf-8"))
                if (not isinstance(marker, dict) or marker.get("version") != 1
                        or not isinstance(marker.get("generation"), int)
                        or isinstance(marker.get("generation"), bool)
                        or marker.get("generation", -1) < 0
                        or not isinstance(marker.get("sha256"), str)):
                    marker = None
            except (OSError, json.JSONDecodeError):
                marker = None

        if (primary is not None and backup is not None and primary == backup
                and marker is not None
                and marker["generation"] == primary["generation"]
                and marker["sha256"] == self._digest(primary)):
            if primary["timezone"] == LEGACY_TIMEZONE_NAME:
                return {
                    "state": self._migrate_legacy_state(primary),
                    "recovery_required": True,
                    "reason": "daily upload ledger timezone changed; YouTube history reconciliation is required",
                    "fatal": False,
                }
            return {"state": primary, "recovery_required": False,
                    "reason": "ledger and recovery copies agree", "fatal": False}

        candidates = [item for item in (primary, backup) if item is not None]
        candidate = max(candidates, key=lambda item: item["generation"]) if candidates else None
        if primary is None and backup is None and not marker_exists:
            reason = ("daily ledger is not initialized; YouTube history reconciliation is required"
                      if not primary_exists and not backup_exists
                      else "daily ledger files are malformed; YouTube history reconciliation is required")
            return {"state": None, "recovery_required": True, "reason": reason,
                    "fatal": primary_exists or backup_exists, "fresh": not primary_exists and not backup_exists}

        rollback = bool(marker and candidate and (
            marker["generation"] > candidate["generation"]
            or (marker["generation"] == candidate["generation"]
                and marker["sha256"] != self._digest(candidate))
        ))
        conflict = bool(primary and backup and primary["generation"] == backup["generation"]
                        and primary != backup)
        fatal = bool((candidate is None and marker_exists) or rollback or conflict
                     or (candidate is None and (primary_exists or backup_exists)))
        if not fatal and candidate and candidate["timezone"] == LEGACY_TIMEZONE_NAME:
            return {
                "state": self._migrate_legacy_state(candidate),
                "recovery_required": True,
                "reason": "daily upload ledger timezone changed; YouTube history reconciliation is required",
                "fatal": False,
            }
        reason = ("daily ledger appears reset or inconsistent; remote recovery is required"
                  if fatal else "daily ledger copies differ; remote reconciliation is required")
        return {"state": candidate, "recovery_required": True, "reason": reason,
                "fatal": fatal, "fresh": False}

    def recovery_status(self) -> dict[str, Any]:
        with self._locked(self.state_lock_path):
            return self._inspect_unlocked()

    def replace_from_recovery(self, data: dict[str, Any]) -> None:
        """Repair local copies only after the caller has reconciled remote history."""
        with self._locked(self.state_lock_path):
            validated = self._validate_data(data)
            self._write_unlocked(validated)

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        self.base.mkdir(parents=True, exist_ok=True)
        validated = self._validate_data(data)
        validated["generation"] += 1
        digest = self._digest(validated)
        self._atomic_json(self.path, validated)
        self._atomic_json(self.backup_path, {
            "version": 1, "generation": validated["generation"],
            "sha256": digest, "state": validated,
        })
        self._atomic_json(self.marker_path, {
            "version": 1, "generation": validated["generation"], "sha256": digest,
        })
        data["generation"] = validated["generation"]

    def _atomic_json(self, path: Path, value: dict[str, Any]) -> None:
        fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=self.base)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            os.chmod(path, 0o600)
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
        health = self._inspect_unlocked()
        if health["recovery_required"]:
            raise DailyLedgerRecoveryRequired(health["reason"])
        return health["state"]

    def entry(self, day: str, slot: str = "morning") -> dict[str, Any] | None:
        return self.snapshot()["days"].get(self.slot_key(day, slot))

    def update_entry(self, day: str, entry: dict[str, Any]) -> None:
        with self._locked(self.state_lock_path):
            data = self._load_unlocked()
            data["days"][day] = entry
            self._write_unlocked(data)

    def reserve_run(self, day: str, run_id: str, baseline_video_ids: list[str],
                    slot: str = "morning") -> dict[str, Any]:
        with self._locked(self.state_lock_path):
            data = self._load_unlocked()
            key = self.slot_key(day, slot)
            existing = data["days"].get(key)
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
                "started_at": datetime.now(LOCAL_TIMEZONE).isoformat(),
                "baseline_video_ids": sorted(set(baseline_video_ids)),
                "upload_attempt": None,
            }
            data["days"][key] = entry
            self._write_unlocked(data)
            return entry

    def begin_upload(self, day: str, run_id: str, baseline_video_ids: list[str],
                     attempt: dict[str, Any], slot: str = "morning") -> None:
        with self._locked(self.state_lock_path):
            data = self._load_unlocked()
            key = self.slot_key(day, slot)
            for other_day, other in data["days"].items():
                if other_day == key:
                    continue
                if other.get("status") in {"uploading", "uncertain"}:
                    raise DailyUploadBlocked(f"unresolved upload from {other_day} blocks publishing")
            entry = data["days"].get(key)
            if entry and entry.get("status") == "succeeded":
                raise DailyUploadBlocked(f"a confirmed upload already exists for {key}")
            if entry and entry.get("run_id") not in (None, run_id):
                raise DailyUploadBlocked(f"local publishing slot {key} is reserved by another run")
            if entry and entry.get("status") != "in_progress":
                raise DailyUploadBlocked(f"local publishing slot {key} is not in a publishable state")
            if entry and entry.get("upload_attempt"):
                raise DailyUploadBlocked(f"local publishing slot {key} has an unresolved upload attempt")
            entry = entry or {
                "status": "in_progress", "run_id": run_id,
                "started_at": datetime.now(LOCAL_TIMEZONE).isoformat(),
                "baseline_video_ids": sorted(set(baseline_video_ids)),
            }
            entry["status"] = "uploading"
            entry["run_id"] = run_id
            entry["upload_attempt"] = {**attempt, "status": "uploading",
                                       "started_at": datetime.now(LOCAL_TIMEZONE).isoformat()}
            data["days"][key] = entry
            self._write_unlocked(data)

    def mark_succeeded(self, day: str, run_id: str, video_id: str,
                       confirmation: dict[str, Any], slot: str = "morning") -> None:
        if not isinstance(video_id, str) or not video_id.strip():
            raise DailyLedgerError("cannot record success without a confirmed YouTube video ID")
        with self._locked(self.state_lock_path):
            data = self._load_unlocked()
            key = self.slot_key(day, slot)
            entry = data["days"].get(key)
            if not entry or entry.get("run_id") != run_id or not entry.get("upload_attempt"):
                raise DailyLedgerError("daily upload reservation does not match the confirmed upload")
            entry.update({"status": "succeeded", "video_id": video_id,
                          "confirmed_at": datetime.now(LOCAL_TIMEZONE).isoformat(),
                          "confirmation": confirmation})
            entry["upload_attempt"]["status"] = "succeeded"
            data["days"][key] = entry
            self._write_unlocked(data)

    def mark_uncertain(self, day: str, run_id: str, reason: str,
                       candidate_video_ids: list[str] | None = None,
                       slot: str = "morning") -> None:
        with self._locked(self.state_lock_path):
            data = self._load_unlocked()
            key = self.slot_key(day, slot)
            entry = data["days"].get(key)
            if not entry or entry.get("run_id") != run_id:
                raise DailyLedgerError("cannot mark an unknown daily reservation uncertain")
            entry["status"] = "uncertain"
            entry["uncertainty"] = {"reason": str(reason)[:300],
                                    "candidate_video_ids": candidate_video_ids or [],
                                    "checked_at": datetime.now(LOCAL_TIMEZONE).isoformat()}
            data["days"][key] = entry
            self._write_unlocked(data)

    def mark_failed_before_upload(self, day: str, run_id: str, reason: str,
                                  slot: str = "morning") -> None:
        with self._locked(self.state_lock_path):
            data = self._load_unlocked()
            key = self.slot_key(day, slot)
            entry = data["days"].get(key)
            if not entry or entry.get("run_id") != run_id or entry.get("upload_attempt"):
                raise DailyLedgerError("cannot mark failure before upload; upload may have been attempted")
            entry.update({"status": "failed", "failure": str(reason)[:300],
                          "finished_at": datetime.now(LOCAL_TIMEZONE).isoformat()})
            data["days"][key] = entry
            self._write_unlocked(data)

    def record_history_observation(self, day: str, video_ids: list[str],
                                   slot: str = "morning") -> dict[str, Any]:
        """Consume a local publishing slot when YouTube history proves an upload exists."""
        ids = sorted(set(video_ids))
        if not ids:
            raise DailyLedgerError("cannot record an empty YouTube history observation")
        with self._locked(self.state_lock_path):
            data = self._load_unlocked()
            key = self.slot_key(day, slot)
            existing = data["days"].get(key)
            if existing and existing.get("status") == "succeeded":
                return existing
            if existing:
                entry = existing
                run_id = entry.get("run_id")
            else:
                run_id = f"history-recovery:{ids[0]}"
                entry = {"run_id": run_id, "started_at": datetime.now(LOCAL_TIMEZONE).isoformat(),
                         "baseline_video_ids": [], "upload_attempt": None}
            if not run_id:
                raise DailyLedgerError(f"daily ledger entry for {day} has no run ID")
            entry["run_id"] = run_id
            entry["recovered_video_ids"] = ids
            entry["confirmation"] = {
                "source": "complete YouTube uploads playlist",
                "recovered": True,
                "observed_video_count": len(ids),
            }
            if len(ids) == 1 and not existing:
                entry.update({"status": "succeeded", "video_id": ids[0],
                              "confirmed_at": datetime.now(LOCAL_TIMEZONE).isoformat()})
            else:
                entry["status"] = "uncertain"
                entry["uncertainty"] = {
                    "reason": "YouTube history shows uploads for this day without a matching local success record",
                    "candidate_video_ids": ids,
                    "checked_at": datetime.now(LOCAL_TIMEZONE).isoformat(),
                }
            data["days"][key] = entry
            self._write_unlocked(data)
            return entry
