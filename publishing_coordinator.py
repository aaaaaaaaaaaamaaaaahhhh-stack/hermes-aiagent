"""YouTube scheduling coordinator with best-effort local bookkeeping."""
from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


class PublishingError(RuntimeError):
    pass


class AmbiguousUpload(PublishingError):
    pass


class PublishingCoordinator:
    def __init__(self, *, base: Path, history_path: Path,
                 recent_videos: Callable[[], list[dict[str, Any]]],
                 get_video: Callable[[str], dict[str, Any] | None],
                 insert_video: Callable[[dict[str, Any], Path], str],
                 timezone_obj: Any,
                 resume_schedule: Callable[[str, datetime], None] | None = None):
        self.base = Path(base)
        self.history_path = Path(history_path)
        self.state_path = self.base / "publishing_state_v2.json"
        self.lock_path = self.base / "publishing_coordinator.lock"
        self.recent_videos = recent_videos
        self.get_video = get_video
        self.insert_video = insert_video
        self.resume_schedule = resume_schedule
        self.tz = timezone_obj

    @staticmethod
    def _read(path: Path, default: Any) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default

    @staticmethod
    def _atomic_write(path: Path, value: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except Exception:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise

    @staticmethod
    def _date(value: str | datetime, tz: Any) -> datetime:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise PublishingError("publish_at must include a timezone")
        return stamp.astimezone(tz)

    @staticmethod
    def _same_instant(left: str | datetime, right: datetime) -> bool:
        try:
            stamp = left if isinstance(left, datetime) else datetime.fromisoformat(str(left).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                return False
            return stamp.astimezone(timezone.utc) == right.astimezone(timezone.utc)
        except (ValueError, TypeError):
            return False

    @staticmethod
    def _scheduled(video: dict[str, Any] | None, expected: datetime) -> bool:
        if not video:
            return False
        status = video.get("status", {})
        return (status.get("privacyStatus") == "private"
                and PublishingCoordinator._same_instant(status.get("publishAt", ""), expected))

    @staticmethod
    def _same_metadata(video: dict[str, Any], title: str, description: str) -> bool:
        snippet = video.get("snippet", {})
        norm = lambda value: " ".join(str(value or "").casefold().split())
        return norm(snippet.get("title")) == norm(title) and norm(snippet.get("description")) == norm(description)

    def _load_state(self) -> dict[str, Any]:
        data = self._read(self.state_path, {"version": 2, "artifacts": {}, "circuit_breaker": None})
        if (not isinstance(data, dict) or data.get("version") != 2
                or not isinstance(data.get("artifacts", {}), dict)):
            raise PublishingError("Publishing state is malformed; publishing is blocked for manual review")
        data.setdefault("artifacts", {})
        breaker = data.get("circuit_breaker")
        if breaker is not None and not isinstance(breaker, dict):
            raise PublishingError("Publishing circuit breaker is malformed; publishing is blocked")
        return data

    @staticmethod
    def _safe_error(value: Any) -> str:
        text = str(value)
        text = re.sub(r"(?i)(\b[A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)\b\s*=\s*)[^\s,;]+", r"\1[REDACTED]", text)
        text = re.sub(r"(?i)\bBearer\s+[^\s,;]+", "Bearer [REDACTED]", text)
        text = re.sub(r"\b(?:AIza[0-9A-Za-z_-]{20,}|sk-(?:proj-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{20,}|ya29\.[A-Za-z0-9._-]{16,})\b", "[REDACTED_TOKEN]", text)
        return text[:400]

    def _history(self) -> dict[str, Any]:
        value = self._read(self.history_path, {"files": {}})
        if not isinstance(value, dict) or not isinstance(value.get("files", {}), dict):
            raise PublishingError("Legacy upload history is malformed; publishing is blocked")
        value.setdefault("files", {})
        return value

    def _verify_id(self, video_id: str, expected: datetime) -> dict[str, Any] | None:
        video = self.get_video(video_id)
        if not video or video.get("id") != video_id:
            return None
        if not self._scheduled(video, expected):
            return None
        return video

    def _record(self, state: dict[str, Any], digest: str, record: dict[str, Any]) -> None:
        state["artifacts"][digest] = record
        self._atomic_write(self.state_path, state)

    def _add_new_history_record(self, history: dict[str, Any], digest: str,
                                video_id: str, title: str, publish_at: datetime) -> None:
        if digest in history.get("files", {}):
            return
        history.setdefault("files", {})[digest] = {
            "video_id": video_id, "title": title,
            "publish_at": publish_at.isoformat(),
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "status": "scheduled",
        }
        self._atomic_write(self.history_path, history)

    def _open_breaker(self, state: dict[str, Any], digest: str, reason: str) -> None:
        state["circuit_breaker"] = {
            "open": True, "artifact_sha256": digest,
            "reason": self._safe_error(reason), "opened_at": datetime.now(timezone.utc).isoformat(),
            "requires_human_review": True,
        }
        self._atomic_write(self.state_path, state)

    def _remote_reconcile(self, videos: list[dict[str, Any]], title: str,
                          description: str, expected: datetime) -> list[dict[str, Any]]:
        return [v for v in videos if self._same_metadata(v, title, description)
                and self._scheduled(v, expected) and v.get("id")]

    def _write_reconciliation_report(self, history: dict[str, Any],
                                     state: dict[str, Any],
                                     videos: list[dict[str, Any]]) -> None:
        """Record observed remote/local alignment without editing legacy history."""
        by_id = {v.get("id"): v for v in videos if v.get("id")}
        rows = []
        seen = set()
        for digest, record in history.get("files", {}).items():
            if not isinstance(record, dict):
                continue
            video_id = record.get("video_id")
            remote = by_id.get(video_id)
            if record.get("status") == "pending" and not video_id:
                candidates = [v for v in videos if self._same_metadata(
                    v, record.get("title", ""), record.get("description", ""))]
                classification = "pending_match" if candidates else "pending_unmatched"
                if len(candidates) > 1:
                    classification = "pending_ambiguous"
            elif not remote:
                classification = "unverified_missing_from_uploads_list"
            else:
                status = remote.get("status", {})
                if status.get("privacyStatus") == "private" and status.get("publishAt"):
                    classification = "verified_scheduled"
                elif status.get("privacyStatus") == "private":
                    classification = "verified_private_unscheduled"
                else:
                    classification = "verified_remote_other_visibility"
            rows.append({
                "artifact_sha256": digest,
                "video_id": video_id,
                "local_status": record.get("status"),
                "local_publish_at": record.get("publish_at"),
                "remote_classification": classification,
                "remote_privacy": (remote or {}).get("status", {}).get("privacyStatus"),
                "remote_publish_at": (remote or {}).get("status", {}).get("publishAt"),
            })
            seen.add(digest)
        # Pending uploads live in the new durable ledger, not legacy history.
        # Include them so operators can reconcile ambiguous outcomes without
        # touching historical upload-history entries.
        for digest, record in state.get("artifacts", {}).items():
            if digest in seen or not isinstance(record, dict):
                continue
            video_id = record.get("video_id")
            remote = by_id.get(video_id)
            candidate_id = record.get("candidate_video_id")
            candidate = by_id.get(candidate_id)
            observed = remote or candidate
            if video_id and remote:
                status = remote.get("status", {})
                if status.get("privacyStatus") == "private" and status.get("publishAt"):
                    classification = "verified_scheduled"
                elif status.get("privacyStatus") == "private":
                    classification = "verified_private_unscheduled"
                else:
                    classification = "verified_remote_other_visibility"
            elif candidate:
                classification = "candidate_requires_human_identity_confirmation"
            else:
                classification = "unverified_missing_from_uploads_list"
            rows.append({
                "artifact_sha256": digest,
                "video_id": video_id,
                "candidate_video_id": candidate_id,
                "local_status": record.get("status"),
                "local_publish_at": record.get("publish_at"),
                "remote_classification": classification,
                "remote_privacy": (observed or {}).get("status", {}).get("privacyStatus"),
                "remote_publish_at": (observed or {}).get("status", {}).get("publishAt"),
            })
        self._atomic_write(self.base / "publishing_reconciliation_latest.json", {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": "YouTube uploads playlist plus legacy history and v2 pending ledger",
            "history_modified": False,
            "records": rows,
        })

    def schedule(self, *, digest: str, video_path: Path, title: str,
                 description: str, tags: list[str], publish_at: str | datetime,
                 category_id: str = "22") -> str:
        expected = self._date(publish_at, timezone.utc).astimezone(timezone.utc)
        video_path = Path(video_path)
        if not video_path.is_file():
            raise FileNotFoundError(f"video file does not exist: {video_path}")
        self.base.mkdir(parents=True, exist_ok=True)
        title = str(title or "")[:100]
        description = str(description or "")[:5000]
        lock = None
        try:
            lock = self.lock_path.open("a+")
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        except OSError as exc:
            if lock:
                lock.close()
            raise PublishingError(f"cannot acquire upload lock; publishing blocked ({type(exc).__name__})") from exc

        try:
            state = self._load_state()
            history = self._history()
            breaker = state.get("circuit_breaker")
            if breaker and breaker.get("open"):
                try:
                    self._write_reconciliation_report(history, state, self.recent_videos())
                except Exception:
                    pass
                raise AmbiguousUpload("publishing circuit breaker is open; human reconciliation required")

            prior = state["artifacts"].get(digest)
            if isinstance(prior, dict):
                prior_id = prior.get("video_id")
                if prior.get("status") == "uploaded_unverified" and prior_id:
                    remote = self.get_video(str(prior_id))
                    if (remote and self._same_metadata(remote, title, description)
                            and remote.get("status", {}).get("privacyStatus") == "private"
                            and self.resume_schedule):
                        self.resume_schedule(str(prior_id), expected)
                        remote = self.get_video(str(prior_id))
                        if remote and self._same_metadata(remote, title, description) and self._scheduled(remote, expected):
                            prior.update({"status": "scheduled", "publish_at": expected.isoformat(),
                                          "finished_at": datetime.now(timezone.utc).isoformat()})
                            self._record(state, digest, prior)
                            return str(prior_id)
                if prior.get("status") == "scheduled" and prior_id:
                    remote = self.get_video(str(prior_id))
                    if (remote and self._same_metadata(remote, title, description)
                            and self._scheduled(remote, expected)):
                        return str(prior_id)
                    if (remote and self._same_metadata(remote, title, description)
                            and remote.get("status", {}).get("privacyStatus") == "private"
                            and self.resume_schedule):
                        self.resume_schedule(str(prior_id), expected)
                        remote = self.get_video(str(prior_id))
                        if remote and self._same_metadata(remote, title, description) and self._scheduled(remote, expected):
                            prior.update({"status": "scheduled", "publish_at": expected.isoformat(),
                                          "finished_at": datetime.now(timezone.utc).isoformat()})
                            self._record(state, digest, prior)
                            return str(prior_id)
                    self._open_breaker(state, digest, "previously scheduled artifact is missing or mismatched remotely")
                    raise AmbiguousUpload("prior artifact does not match YouTube; human reconciliation required")
                candidate_id = prior.get("candidate_video_id") or prior_id
                if candidate_id:
                    candidate = self.get_video(str(candidate_id))
                    if candidate and self._same_metadata(candidate, title, description) and self._scheduled(candidate, expected):
                        prior["candidate_video_id"] = str(candidate_id)
                        prior["status"] = "ambiguous_candidate_requires_review"
                        self._record(state, digest, prior)
                    self._open_breaker(state, digest, "a prior upload response is unresolved")
                    raise AmbiguousUpload("prior upload candidate requires human identity review")
                try:
                    observed = self.recent_videos()
                    candidates = self._remote_reconcile(observed, title, description, expected)
                    if len(candidates) == 1:
                        prior["candidate_video_id"] = str(candidates[0]["id"])
                        prior["status"] = "ambiguous_candidate_requires_review"
                        self._record(state, digest, prior)
                    self._write_reconciliation_report(history, state, observed)
                except Exception:
                    pass
                self._open_breaker(state, digest, "prior artifact has an unresolved upload attempt")
                raise AmbiguousUpload("prior upload outcome is unknown; refusing another insert")

            for item in history.get("files", {}).values():
                if isinstance(item, dict) and item.get("status") == "pending" and not item.get("video_id"):
                    self._write_reconciliation_report(history, state, self.recent_videos())
                    raise PublishingError("DATE_STATUS_UNRESOLVED: legacy pending upload requires reconciliation")
                if (isinstance(item, dict) and item.get("status") == "scheduled"
                        and item.get("video_id")):
                    existing_remote = self.get_video(str(item["video_id"]))
                    if not existing_remote:
                        self._write_reconciliation_report(history, state, self.recent_videos())
                        raise PublishingError("DATE_STATUS_UNRESOLVED: a legacy scheduled video is missing remotely")

            # The uploads playlist is the remote reconciliation source. Never reset
            # malformed local state into an empty ledger and proceed with an insert.
            videos = self.recent_videos()
            for video in videos:
                if self._same_metadata(video, title, description) and self._scheduled(video, expected):
                    video_id = str(video.get("id") or "")
                    if video_id:
                        return video_id
            same_publish_day = []
            for video in videos:
                status = video.get("status", {})
                if status.get("privacyStatus") != "private" or not status.get("publishAt"):
                    continue
                try:
                    scheduled_day = self._date(status["publishAt"], self.tz).date()
                except (TypeError, ValueError, PublishingError):
                    continue
                if scheduled_day == expected.astimezone(self.tz).date():
                    same_publish_day.append(video)
            if same_publish_day:
                raise PublishingError("DATE_STATUS_UNRESOLVED: a verified scheduled video already occupies this day")

            record = {
                "status": "upload_started", "video_id": None,
                "publish_at": expected.isoformat(), "title": title,
                "description": description, "artifact_sha256": digest,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            state["artifacts"][digest] = record
            # This write is mandatory: if durable pre-upload state cannot be saved,
            # the remote insert must not be attempted.
            self._record(state, digest, record)

            snippet = {"title": title, "categoryId": category_id}
            if description:
                snippet["description"] = description
            if tags:
                snippet["tags"] = tags
            try:
                video_id = self.insert_video({
                    "snippet": snippet,
                    "status": {"privacyStatus": "private",
                               "publishAt": expected.isoformat().replace("+00:00", "Z")},
                }, video_path)
            except Exception as exc:
                record.update({"status": "upload_unknown", "error": self._safe_error(exc),
                               "finished_at": datetime.now(timezone.utc).isoformat()})
                candidates = []
                try:
                    candidates = self._remote_reconcile(self.recent_videos(), title, description, expected)
                except Exception as reconcile_exc:
                    record["reconciliation_error"] = type(reconcile_exc).__name__
                if len(candidates) == 1:
                    record["candidate_video_id"] = str(candidates[0]["id"])
                    record["status"] = "ambiguous_candidate_requires_review"
                self._record(state, digest, record)
                self._open_breaker(state, digest, record.get("error", "upload response unknown"))
                if len(candidates) == 1:
                    raise AmbiguousUpload("upload candidate found; human identity review is required") from exc
                raise AmbiguousUpload("YouTube upload outcome is uncertain; automatic retry blocked") from exc

            if not isinstance(video_id, str) or not video_id.strip():
                record.update({"status": "upload_unknown", "finished_at": datetime.now(timezone.utc).isoformat()})
                self._record(state, digest, record)
                self._open_breaker(state, digest, "YouTube insert returned no video ID")
                raise AmbiguousUpload("YouTube returned no video ID; automatic retry blocked")

            remote = self.get_video(video_id)
            if not remote or remote.get("id") != video_id or not self._same_metadata(remote, title, description):
                record.update({"status": "uploaded_unverified", "video_id": video_id,
                               "finished_at": datetime.now(timezone.utc).isoformat()})
                self._record(state, digest, record)
                self._open_breaker(state, digest, "returned video ID could not be verified against YouTube")
                raise AmbiguousUpload("upload has a video ID but remote identity is unverified")
            if not self._scheduled(remote, expected):
                record.update({"status": "uploaded_unverified", "video_id": video_id,
                               "finished_at": datetime.now(timezone.utc).isoformat()})
                self._record(state, digest, record)
                self._open_breaker(state, digest, "YouTube video schedule could not be verified")
                raise AmbiguousUpload("uploaded video schedule is unverified; automatic retry blocked")

            record.update({"status": "scheduled", "video_id": video_id,
                           "finished_at": datetime.now(timezone.utc).isoformat()})
            try:
                self._record(state, digest, record)
            except Exception as exc:
                # The video exists remotely; do not retry even if local success state
                # could not be persisted.
                try:
                    self._open_breaker(state, digest, "remote video confirmed but local success ledger write failed")
                finally:
                    raise AmbiguousUpload("YouTube confirmed the video but local state could not be committed") from exc
            files = history.setdefault("files", {})
            key = digest if digest not in files else f"{digest}:{video_id}"
            files[key] = {"video_id": video_id, "title": title,
                          "publish_at": expected.isoformat(),
                          "recorded_at": datetime.now(timezone.utc).isoformat(),
                          "status": "scheduled"}
            try:
                self._atomic_write(self.history_path, history)
            except Exception as exc:
                print(f"LEGACY_HISTORY_WARNING={type(exc).__name__}; v2 state remains authoritative", flush=True)
            print(f"Schedule request accepted. Video ID: {video_id}", flush=True)
            return video_id
        finally:
            if lock:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                finally:
                    lock.close()
