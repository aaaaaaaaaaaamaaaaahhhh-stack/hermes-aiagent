#!/usr/bin/env python3

from pathlib import Path
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

BASE = Path(__file__).resolve().parent / ".private" / "youtube"
TOKEN = BASE / "token.json"
SCOPES = ["https://www.googleapis.com/auth/youtube"]


def get_youtube():
    credentials = Credentials.from_authorized_user_file(
        str(TOKEN), SCOPES
    )
    return build("youtube", "v3", credentials=credentials)


def get_buffer():
    youtube = get_youtube()
    channel_response = youtube.channels().list(
        part="contentDetails",
        mine=True,
        maxResults=1,
    ).execute()
    channels = channel_response.get("items", [])
    if not channels:
        return []

    uploads_id = channels[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    response = youtube.playlistItems().list(
        part="contentDetails",
        playlistId=uploads_id,
        maxResults=50,
    ).execute()

    video_ids = [
        item["contentDetails"]["videoId"]
        for item in response.get("items", [])
        if item.get("contentDetails", {}).get("videoId")
    ]

    if not video_ids:
        return []

    details = youtube.videos().list(
        part="snippet,status",
        id=",".join(video_ids),
    ).execute()

    queued = []

    for video in details.get("items", []):
        status = video.get("status", {})
        snippet = video.get("snippet", {})

        if status.get("privacyStatus") == "private" and status.get("publishAt"):
            queued.append({
                "id": video["id"],
                "title": snippet.get("title", ""),
                "publishAt": status.get("publishAt"),
            })

    return queued


if __name__ == "__main__":
    queued = get_buffer()

    print(f"SCHEDULED_BUFFER={len(queued)}")

    for video in sorted(
        queued,
        key=lambda x: x.get("publishAt") or ""
    ):
        print(
            f"{video['publishAt']} | "
            f"{video['id']} | "
            f"{video['title']}"
        )
