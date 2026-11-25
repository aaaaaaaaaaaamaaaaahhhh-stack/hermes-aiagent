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


def get_recent_videos():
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
        maxResults=10,
    ).execute()

    ids = [
        item["contentDetails"]["videoId"]
        for item in response.get("items", [])
        if item.get("contentDetails", {}).get("videoId")
    ]

    if not ids:
        return []

    details = youtube.videos().list(
        part="snippet,statistics,status",
        id=",".join(ids),
    ).execute()

    return details.get("items", [])


if __name__ == "__main__":
    videos = get_recent_videos()

    print(f"VIDEOS_ANALYZED={len(videos)}")

    for video in videos:
        stats = video.get("statistics", {})
        snippet = video.get("snippet", {})

        print(
            f"{video['id']} | "
            f"{snippet.get('title', '')} | "
            f"views={stats.get('viewCount', 0)} | "
            f"likes={stats.get('likeCount', 0)} | "
            f"comments={stats.get('commentCount', 0)}"
        )
