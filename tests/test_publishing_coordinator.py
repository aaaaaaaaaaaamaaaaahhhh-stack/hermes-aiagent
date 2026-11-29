import json
import tempfile
import unittest
import threading
import sys
from datetime import datetime, timezone
from pathlib import Path

from publishing_coordinator import PublishingCoordinator, AmbiguousUpload, PublishingError


PUBLISH_AT = "2026-11-20T09:00:00Z"


def remote_video(video_id="abcdefghijk", publish_at=PUBLISH_AT, title="Topic", description="Description"):
    return {
        "id": video_id,
        "snippet": {"title": title, "description": description},
        "status": {"privacyStatus": "private", "publishAt": publish_at},
    }


class PublishingCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.history = self.root / "upload_history.json"
        self.history.write_text(json.dumps({"files": {}}))
        (self.root / "fake.mp4").write_bytes(b"test fixture video")
        self.remote = []
        self.insert_calls = []
        self.get_calls = []
        self.resume_calls = []
        self.fail_after_accept = False
        self.hide_accepted_video = False
        self.coordinator = self.make_coordinator()

    def tearDown(self):
        self.temp.cleanup()

    def make_coordinator(self):
        def get_video(video_id):
            self.get_calls.append(video_id)
            return next((v for v in self.remote if v["id"] == video_id), None)

        def insert(body, path):
            self.insert_calls.append((body, path))
            video = remote_video(
                title=body["snippet"]["title"],
                description=body["snippet"]["description"],
                publish_at=body["status"]["publishAt"],
            )
            self.remote.append(video)
            if self.fail_after_accept:
                if self.hide_accepted_video:
                    self.remote.clear()
                raise TimeoutError("simulated response lost after acceptance")
            return video["id"]

        def resume(video_id, expected):
            self.resume_calls.append((video_id, expected))
            video = next(v for v in self.remote if v["id"] == video_id)
            video["status"]["publishAt"] = expected.isoformat().replace("+00:00", "Z")

        return PublishingCoordinator(
            base=self.root,
            history_path=self.history,
            recent_videos=lambda: list(self.remote),
            get_video=get_video,
            insert_video=insert,
            timezone_obj=timezone.utc,
            resume_schedule=resume,
        )

    def schedule(self, digest="a" * 64, at=PUBLISH_AT):
        return self.coordinator.schedule(
            digest=digest, video_path=self.root / "fake.mp4", title="Topic",
            description="Description", tags=["test"], publish_at=at,
        )

    def test_success_persists_id_and_verifies_exact_schedule(self):
        video_id = self.schedule()
        self.assertEqual(video_id, "abcdefghijk")
        state = json.loads((self.root / "publishing_state_v2.json").read_text())
        self.assertEqual(state["artifacts"]["a" * 64]["status"], "scheduled")
        self.assertEqual(len(self.insert_calls), 1)
        history = json.loads(self.history.read_text())
        self.assertEqual(history["files"]["a" * 64]["video_id"], video_id)
        self.assertEqual(self.schedule(), video_id)
        self.assertEqual(len(self.insert_calls), 1)

    def test_lost_response_candidate_requires_review_and_never_reinserts(self):
        self.fail_after_accept = True
        with self.assertRaisesRegex(AmbiguousUpload, "human identity review"):
            self.schedule()
        state = json.loads((self.root / "publishing_state_v2.json").read_text())
        self.assertEqual(state["artifacts"]["a" * 64]["candidate_video_id"], "abcdefghijk")
        self.assertTrue(state["circuit_breaker"]["open"])
        with self.assertRaises(AmbiguousUpload):
            self.schedule()
        self.assertEqual(len(self.insert_calls), 1)

    def test_lost_response_without_remote_match_opens_breaker(self):
        self.fail_after_accept = True
        self.hide_accepted_video = True
        with self.assertRaises(AmbiguousUpload):
            self.schedule()
        with self.assertRaises(AmbiguousUpload):
            self.schedule()
        self.assertEqual(len(self.insert_calls), 1)

    def test_wrong_timestamp_resumes_on_same_private_video_without_reinsert(self):
        def wrong_insert(body, path):
            self.insert_calls.append((body, path))
            self.remote.append(remote_video(publish_at="2026-11-20T10:00:00Z"))
            return "abcdefghijk"
        self.coordinator.insert_video = wrong_insert
        with self.assertRaises(AmbiguousUpload):
            self.schedule()
        state_path = self.root / "publishing_state_v2.json"
        state = json.loads(state_path.read_text())
        self.assertEqual(state["artifacts"]["a" * 64]["status"], "uploaded_unverified")
        state["circuit_breaker"] = None  # simulated explicit operator review
        state_path.write_text(json.dumps(state))
        self.assertEqual(self.schedule(), "abcdefghijk")
        self.assertEqual(len(self.insert_calls), 1)
        self.assertEqual(len(self.resume_calls), 1)

    def test_verified_remote_occupancy_rejects_date_before_insert(self):
        self.remote.append(remote_video(video_id="zyxwvutsrqp", title="Other topic", description="Other description"))
        with self.assertRaises(PublishingError):
            self.schedule(digest="b" * 64)
        self.assertEqual(self.insert_calls, [])

    def test_history_is_not_rewritten_for_preexisting_ambiguous_record(self):
        original = {"files": {"c" * 64: {
            "status": "pending", "video_id": None, "title": "Other",
            "description": "Other description", "publish_at": PUBLISH_AT,
        }}}
        self.history.write_text(json.dumps(original))
        before = self.history.read_bytes()
        with self.assertRaises(PublishingError):
            self.schedule(digest="b" * 64)
        self.assertEqual(self.history.read_bytes(), before)

    def test_requested_time_requires_timezone(self):
        with self.assertRaises(PublishingError):
            self.schedule(at="2026-11-20T09:00:00")

    def test_missing_legacy_id_is_unverified_and_does_not_trust_occupancy(self):
        original = {"files": {"c" * 64: {
            "status": "scheduled", "video_id": "lmnopqrstuv", "title": "Old",
            "description": "Old desc", "publish_at": PUBLISH_AT,
        }}}
        self.history.write_text(json.dumps(original))
        before = self.history.read_bytes()
        with self.assertRaisesRegex(PublishingError, "DATE_STATUS_UNRESOLVED"):
            self.schedule(digest="b" * 64)
        self.assertEqual(self.history.read_bytes(), before)
        report = json.loads((self.root / "publishing_reconciliation_latest.json").read_text())
        self.assertEqual(report["records"][0]["remote_classification"], "unverified_missing_from_uploads_list")
        self.assertFalse(report["history_modified"])

    def test_reconciliation_report_includes_v2_candidate_without_mutating_history(self):
        digest = "d" * 64
        self.remote.append(remote_video())
        state = {
            "version": 2,
            "artifacts": {digest: {
                "status": "ambiguous_candidate_requires_review",
                "candidate_video_id": "abcdefghijk",
                "title": "Topic", "description": "Description",
                "publish_at": PUBLISH_AT,
            }},
            "circuit_breaker": None,
        }
        before = self.history.read_bytes()
        self.coordinator._write_reconciliation_report(
            json.loads(self.history.read_text()), state, self.remote,
        )
        report = json.loads((self.root / "publishing_reconciliation_latest.json").read_text())
        row = next(record for record in report["records"] if record["artifact_sha256"] == digest)
        self.assertEqual(row["candidate_video_id"], "abcdefghijk")
        self.assertEqual(row["remote_classification"], "candidate_requires_human_identity_confirmation")
        self.assertEqual(self.history.read_bytes(), before)
        self.assertFalse(report["history_modified"])

    def test_concurrent_same_artifact_only_inserts_once(self):
        results = []
        errors = []
        def work():
            try:
                results.append(self.schedule())
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=work) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertFalse(errors)
        self.assertEqual(results, ["abcdefghijk", "abcdefghijk"])
        self.assertEqual(len(self.insert_calls), 1)


if __name__ == "__main__":
    unittest.main()
