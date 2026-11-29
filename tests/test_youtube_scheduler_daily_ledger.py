import importlib
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

from daily_upload_ledger import DailyUploadBlocked, DailyUploadLedger


class FakeRequest:
    def __init__(self, result):
        self.result = result

    def execute(self):
        return self.result


class FakeUploadRequest:
    def __init__(self, api, body):
        self.api = api
        self.body = body

    def next_chunk(self):
        video_id = "abcdefghijk"
        self.api.video = {
            "id": video_id,
            "snippet": {**self.body["snippet"], "publishedAt": datetime.now(timezone.utc).isoformat()},
            "status": self.body["status"],
        }
        self.api.video_ids.append(video_id)
        return None, {"id": video_id}


class FakeYouTube:
    def __init__(self):
        self.video = None
        self.video_ids = []
        self.insert_calls = 0

    def channels(self):
        return self

    def playlistItems(self):
        return self

    def videos(self):
        return self

    def list(self, **kwargs):
        if kwargs.get("mine"):
            return FakeRequest({"items": [{"contentDetails": {
                "relatedPlaylists": {"uploads": "uploads-playlist"},
            }}]})
        if "playlistId" in kwargs:
            ids = self.video_ids
            return FakeRequest({"items": [{"contentDetails": {"videoId": video_id}}
                                           for video_id in ids]})
        requested = set(str(kwargs.get("id", "")).split(","))
        items = [self.video] if self.video and self.video.get("id") in requested else []
        return FakeRequest({"items": items})

    def insert(self, *, body, **kwargs):
        self.insert_calls += 1
        return FakeUploadRequest(self, body)


def load_scheduler_with_google_stubs():
    google = ModuleType("google")
    google.__path__ = []
    oauth2 = ModuleType("google.oauth2")
    oauth2.__path__ = []
    credentials = ModuleType("google.oauth2.credentials")
    credentials.Credentials = type("Credentials", (), {})
    googleapiclient = ModuleType("googleapiclient")
    googleapiclient.__path__ = []
    discovery = ModuleType("googleapiclient.discovery")
    discovery.build = lambda *args, **kwargs: None
    http = ModuleType("googleapiclient.http")
    http.MediaFileUpload = lambda *args, **kwargs: object()
    google.oauth2 = oauth2
    oauth2.credentials = credentials
    googleapiclient.discovery = discovery
    googleapiclient.http = http
    stub_modules = {
        "google": google,
        "google.oauth2": oauth2,
        "google.oauth2.credentials": credentials,
        "googleapiclient": googleapiclient,
        "googleapiclient.discovery": discovery,
        "googleapiclient.http": http,
    }
    with patch.dict(sys.modules, stub_modules):
        return importlib.import_module("youtube_scheduler")


class YouTubeSchedulerDailyLedgerTests(unittest.TestCase):
    def test_mocked_youtube_upload_records_confirmed_id_and_blocks_retry(self):
        scheduler = load_scheduler_with_google_stubs()
        api = FakeYouTube()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            video_path = base / "test-video.mp4"
            video_path.write_bytes(b"mock video bytes; never uploaded")
            (base / "upload_history.json").write_text('{"files": {}}', encoding="utf-8")
            ledger = DailyUploadLedger(base)
            ledger.replace_from_recovery({
                "version": 1, "timezone": "Asia/Kathmandu", "generation": 0, "days": {},
            })
            day = DailyUploadLedger.day_key()
            run_id = "mocked-production-run"
            ledger.reserve_run(day, run_id, [])
            publish_at = datetime.now(timezone.utc) + timedelta(days=1)
            env = {"HERMES_DAILY_RUN_ID": run_id, "HERMES_DAILY_UPLOAD_DATE": day}
            with patch.object(scheduler, "BASE", base), \
                 patch.object(scheduler, "UPLOAD_HISTORY", base / "upload_history.json"), \
                 patch.object(scheduler, "get_youtube", return_value=api), \
                 patch.dict(os.environ, env):
                video_id = scheduler.schedule_video(
                    video_path, "Mock title", "Mock description", publish_at, ["mock"],
                )
                self.assertEqual(video_id, "abcdefghijk")
                recorded = ledger.entry(day)
                self.assertEqual(recorded["status"], "succeeded")
                self.assertEqual(recorded["video_id"], video_id)
                with self.assertRaises(DailyUploadBlocked):
                    scheduler.schedule_video(
                        video_path, "Second mock", "Second description", publish_at, ["mock"],
                    )
            self.assertEqual(api.insert_calls, 1)

    def test_upload_history_reader_uses_mocked_playlist_and_video_metadata(self):
        scheduler = load_scheduler_with_google_stubs()
        api = FakeYouTube()
        api.video_ids.append("abcdefghijk")
        api.video = {
            "id": "abcdefghijk",
            "snippet": {"title": "Mock title", "description": "Mock description",
                        "publishedAt": "2026-11-28T18:15:00Z"},
            "status": {"privacyStatus": "private", "publishAt": "2026-11-29T12:15:00Z"},
        }
        videos = scheduler.recent_channel_videos(api)
        self.assertEqual([item["id"] for item in videos], ["abcdefghijk"])
        self.assertEqual(videos[0]["snippet"]["title"], "Mock title")


if __name__ == "__main__":
    unittest.main()
