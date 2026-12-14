"""YouTube API scheduling adapter for this project’s private local coordinator."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from publishing_coordinator import PublishingCoordinator
from daily_upload_ledger import DailyLedgerError, DailyUploadLedger


BASE = Path(__file__).resolve().parent / ".private" / "youtube"
PROJECT_BASE = Path(__file__).resolve().parent
if str(PROJECT_BASE) not in sys.path:
    sys.path.insert(0, str(PROJECT_BASE))
from production.publish_slots import slot_for_publish_at

TOKEN = BASE / "token.json"
SCOPES = ["https://www.googleapis.com/auth/youtube"]
UPLOAD_HISTORY = BASE / "upload_history.json"
PUBLISH_TIMEZONE = ZoneInfo("Europe/London")


def normalized_text(value: object) -> str:
    return " ".join(str(value or "").casefold().split())


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_upload_history() -> dict:
    try:
        data = json.loads(UPLOAD_HISTORY.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"files": {}}
    except FileNotFoundError:
        return {"files": {}}
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read duplicate-upload history: {exc}") from exc


def save_upload_history(history: dict) -> None:
    UPLOAD_HISTORY.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix="upload_history_", suffix=".tmp", dir=str(UPLOAD_HISTORY.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(history, output, indent=2)
            output.write("\n")
        os.replace(temporary, UPLOAD_HISTORY)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def recent_channel_videos(youtube) -> list[dict]:
    """Fetch recent upload metadata using the low-quota uploads playlist."""
    channel_response = youtube.channels().list(
        part="contentDetails", mine=True, maxResults=1
    ).execute()
    channels = channel_response.get("items") if isinstance(channel_response, dict) else None
    if not channels:
        raise RuntimeError("YouTube did not confirm the authenticated channel; history is unavailable")
    try:
        uploads_playlist = channels[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("YouTube response omitted the authenticated uploads playlist") from exc
    video_ids: list[str] = []
    page_token = None
    while True:
        page = youtube.playlistItems().list(
            part="contentDetails", playlistId=uploads_playlist,
            maxResults=50, pageToken=page_token,
        ).execute()
        items = page.get("items") if isinstance(page, dict) else None
        if not isinstance(items, list):
            raise RuntimeError("YouTube uploads history response is incomplete")
        for item in items:
            video_id = ((item.get("contentDetails") or {}).get("videoId")
                        if isinstance(item, dict) else None)
            if not isinstance(video_id, str) or not video_id:
                raise RuntimeError("YouTube uploads history contains an item without a video ID")
            video_ids.append(video_id)
        page_token = page.get("nextPageToken")
        if not page_token:
            break
    videos: list[dict] = []
    for offset in range(0, len(video_ids), 50):
        response = youtube.videos().list(
            part="snippet,status", id=",".join(video_ids[offset:offset + 50])
        ).execute()
        items = response.get("items") if isinstance(response, dict) else None
        if not isinstance(items, list):
            raise RuntimeError("YouTube videos.list history response is incomplete")
        videos.extend(items)
    returned_ids = {video.get("id") for video in videos if isinstance(video, dict)}
    if set(video_ids) - returned_ids:
        raise RuntimeError("YouTube omitted one or more uploads from history; reconciliation is incomplete")
    return videos


def get_youtube():
    credentials = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)
    return build("youtube", "v3", credentials=credentials)


def schedule_video(
    video_path: str | Path,
    title: str,
    description: str,
    publish_at,
    tags: list[str] | None = None,
    category_id: str = "22",
) -> str:
    video_path = Path(video_path).resolve(strict=True)
    if not video_path.is_file():
        raise FileNotFoundError(f"video file does not exist: {video_path}")
    actual_hash = file_sha256(video_path)
    title = " ".join(str(title or "").split()) or video_path.stem or "Video"
    title = title[:100]
    description = str(description or "")[:5000]

    clean_tags: list[str] = []
    tag_chars = 0
    for raw_tag in tags or []:
        tag = str(raw_tag or "").strip()[:30]
        if not tag or tag_chars + len(tag) > 500:
            continue
        clean_tags.append(tag)
        tag_chars += len(tag)
    tags = clean_tags
    if publish_at is None:
        raise ValueError("publish_at is required")
    parsed_publish_at = (publish_at if isinstance(publish_at, datetime)
                         else datetime.fromisoformat(str(publish_at).replace("Z", "+00:00")))
    if parsed_publish_at.tzinfo is None:
        raise ValueError("publish_at must include a timezone")
    scheduler_config = json.loads(
        (PROJECT_BASE / "growth_workspace" / "scheduler.json").read_text(encoding="utf-8")
    )
    publish_slot = slot_for_publish_at(parsed_publish_at, scheduler_config)

    youtube = get_youtube()

    def get_video(video_id: str):
        items = youtube.videos().list(part="id,snippet,status", id=video_id).execute().get("items", [])
        return next((item for item in items if item.get("id") == video_id), None)

    def insert_video(body: dict, path: Path) -> str:
        request = youtube.videos().insert(
            part="snippet,status", body=body,
            media_body=MediaFileUpload(str(path), chunksize=8 * 1024 * 1024, resumable=True),
        )
        response = None
        while response is None:
            _, response = request.next_chunk()
        if not response.get("id"):
            raise RuntimeError("YouTube insert returned no video ID")
        return response["id"]

    def resume_schedule(video_id: str, expected) -> None:
        youtube.videos().update(
            part="status",
            body={"id": video_id, "status": {
                "privacyStatus": "private",
                "publishAt": expected.isoformat().replace("+00:00", "Z"),
            }},
        ).execute()

    coordinator = PublishingCoordinator(
        base=BASE,
        history_path=UPLOAD_HISTORY,
        recent_videos=lambda: recent_channel_videos(youtube),
        get_video=get_video,
        insert_video=insert_video,
        timezone_obj=PUBLISH_TIMEZONE,
        resume_schedule=resume_schedule,
    )
    digest = file_sha256(video_path)
    run_id = os.environ.get("HERMES_DAILY_RUN_ID") or f"direct-{uuid.uuid4()}"
    day = os.environ.get("HERMES_DAILY_UPLOAD_DATE") or publish_slot["day"]
    slot = os.environ.get("HERMES_DAILY_UPLOAD_SLOT") or publish_slot["slot"]
    if day != publish_slot["day"] or slot != publish_slot["slot"]:
        raise DailyLedgerError(
            "reserved upload date/slot does not match the requested YouTube publish time"
        )
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError as exc:
        raise DailyLedgerError("HERMES_DAILY_UPLOAD_DATE must be an ISO local date") from exc
    ledger = DailyUploadLedger(BASE)
    with ledger.upload_lock():
        recent = recent_channel_videos(youtube)
        current = ledger.entry(day, slot)
        baseline_ids = (current.get("baseline_video_ids", []) if current
                        and current.get("run_id") == run_id else
                        [str(video["id"]) for video in recent if video.get("id")])
        ledger.begin_upload(day, run_id, baseline_ids, {
            "artifact_sha256": digest,
            "video_path": str(video_path),
            "title": title,
            "description": description,
            "publish_at": (publish_at.isoformat() if hasattr(publish_at, "isoformat") else str(publish_at)),
        }, slot=slot)
        try:
            video_id = coordinator.schedule(
                digest=digest,
                video_path=video_path,
                title=title,
                description=description,
                tags=tags or [],
                publish_at=publish_at,
                category_id=category_id,
            )
            confirmed = get_video(video_id)
            expected = coordinator._date(publish_at, PUBLISH_TIMEZONE)
            if (not confirmed or confirmed.get("id") != video_id
                    or not coordinator._scheduled(confirmed, expected)
                    or not coordinator._same_metadata(confirmed, title, description)):
                ledger.mark_uncertain(day, run_id,
                    "scheduler returned an ID but YouTube did not confirm matching metadata and schedule",
                    [video_id], slot=slot)
                raise RuntimeError("YouTube did not confirm the scheduled video by ID")
            ledger.mark_succeeded(day, run_id, video_id, {
                "source": "YouTube videos.list by returned video ID",
                "privacy_status": (confirmed.get("status") or {}).get("privacyStatus"),
                "publish_at": (confirmed.get("status") or {}).get("publishAt"),
            }, slot=slot)
            return video_id
        except Exception as exc:
            current = ledger.entry(day, slot)
            if current and current.get("status") == "uploading":
                ledger.mark_uncertain(day, run_id,
                    f"scheduler raised {type(exc).__name__} after the daily upload was reserved",
                    slot=slot)
            raise


def _schedule_video_locked(video_path, title, description, publish_at, tags, category_id="22"):
    return schedule_video(video_path, title, description, publish_at, tags, category_id)


if __name__ == "__main__":
    print("YouTube scheduler capability loaded successfully.")
