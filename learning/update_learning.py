#!/usr/bin/env python3

import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
ANALYTICS = BASE / "learning" / "latest_analytics.txt"
MEMORY = BASE / "learning" / "performance_memory.json"
TOPIC_HISTORY = BASE / "learning" / "topics_used.json"
LEARNING_DIR = Path(__file__).resolve().parents[1] / "learning"

HERMES_PYTHON = Path(sys.executable)

YOUTUBE_TOKEN = Path(__file__).resolve().parents[1] / ".private" / "youtube" / "token.json"

ANALYTICS.parent.mkdir(parents=True, exist_ok=True)


def get_basic_analytics():
    script = Path(__file__).resolve().parents[1] / "youtube_analytics_check.py"

    result = subprocess.run(
        [str(HERMES_PYTHON), str(script)],
        capture_output=True,
        text=True,
        check=True,
    )

    return result.stdout


def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def _atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def persist_creator_topic_summary(*, creator_summary=None, topic_summary=None,
                                  topic_history_append=None):
    """Merge learning summaries without refreshing or rewriting channel analytics."""
    existing = load_json(MEMORY, {})
    memory = dict(existing) if isinstance(existing, dict) else {}
    if isinstance(creator_summary, dict) and creator_summary:
        memory["creator_intelligence_summary"] = creator_summary
    if isinstance(topic_summary, dict) and topic_summary:
        prior = memory.get("last_topic_selection", {})
        merged = dict(prior) if isinstance(prior, dict) else {}
        merged.update({key: topic_summary[key] for key in
                       ("selected_topic", "candidate_topics", "avoidance_note",
                        "creator_research_status", "creator_evidence_available") if key in topic_summary})
        if "candidate_topics" not in topic_summary and "ranked_candidates" in topic_summary:
            merged["candidate_topics"] = topic_summary["ranked_candidates"]
        memory["last_topic_selection"] = merged
    if topic_history_append:
        history = load_json(TOPIC_HISTORY, [])
        if not isinstance(history, list):
            history = []
        topic = str(topic_history_append).strip()
        if topic and topic.casefold() not in {
            str(item.get("topic", "") if isinstance(item, dict) else item).strip().casefold()
            for item in history
        }:
            history.append(topic)
        _atomic_json(TOPIC_HISTORY, history)
    if creator_summary or topic_summary:
        memory["updated_at"] = datetime.now().isoformat()
        _atomic_json(MEMORY, memory)
    return memory


def get_video_analytics(video_ids):
    if not video_ids:
        return {}

    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    credentials = Credentials.from_authorized_user_file(
        str(YOUTUBE_TOKEN),
        ["https://www.googleapis.com/auth/youtube"],
    )

    analytics = build(
        "youtubeAnalytics",
        "v2",
        credentials=credentials,
    )

    end_date = datetime.now().date()
    start_date = end_date - timedelta(days=30)

    result = analytics.reports().query(
        ids="channel==MINE",
        startDate=start_date.isoformat(),
        endDate=end_date.isoformat(),
        dimensions="video",
        metrics=(
            "engagedViews,views,likes,comments,shares,"
            "estimatedMinutesWatched,averageViewDuration,"
            "averageViewPercentage,subscribersGained,subscribersLost"
        ),
        filters="video==" + ",".join(video_ids),
        sort="-views",
    ).execute()

    headers = [
        item["name"]
        for item in result.get("columnHeaders", [])
    ]

    analytics_by_video = {}

    for row in result.get("rows", []):
        record = dict(zip(headers, row))
        video_id = record.pop("video")
        analytics_by_video[video_id] = record

    return analytics_by_video


def build_videos(output):
    videos = []

    for line in output.splitlines():
        if " | views=" not in line:
            continue

        parts = line.split(" | ")

        if len(parts) != 5:
            continue

        video_id, title, views_part, likes_part, comments_part = parts

        try:
            views = int(views_part.split("=")[1])
            likes = int(likes_part.split("=")[1])
            comments = int(comments_part.split("=")[1])
        except (ValueError, IndexError):
            continue

        videos.append(
            {
                "video_id": video_id,
                "title": title,
                "views": views,
                "likes": likes,
                "comments": comments,
            }
        )

    return videos


def score_video(video):
    analytics = video.get("analytics")

    if not analytics:
        return None

    engaged = float(analytics.get("engagedViews", 0))
    views = float(analytics.get("views", 0))
    retention = float(analytics.get("averageViewPercentage", 0))
    avg_duration = float(analytics.get("averageViewDuration", 0))
    likes = float(analytics.get("likes", 0))
    comments = float(analytics.get("comments", 0))
    shares = float(analytics.get("shares", 0))
    subs_gained = float(analytics.get("subscribersGained", 0))
    subs_lost = float(analytics.get("subscribersLost", 0))

    # Very small samples must have weak influence.
    sample_confidence = min(1.0, engaged / 25.0)

    if views > 0:
        engagement_rate = min(1.0, engaged / views)
        like_rate = min(1.0, likes / views)
        comment_rate = min(1.0, comments / views)
        share_rate = min(1.0, shares / views)
    else:
        engagement_rate = 0.0
        like_rate = 0.0
        comment_rate = 0.0
        share_rate = 0.0

    # Retention is the strongest signal.
    retention_score = min(100.0, retention)

    engagement_score = (
        engagement_rate * 25.0
        + like_rate * 20.0
        + comment_rate * 15.0
        + share_rate * 15.0
    )

    subscriber_score = min(
        25.0,
        max(-25.0, (subs_gained - subs_lost) * 10.0),
    )

    raw_score = (
        retention_score * 0.55
        + engagement_score * 0.25
        + subscriber_score * 0.20
    )

    score = raw_score * sample_confidence

    return {
        "score": round(score, 2),
        "sample_confidence": round(sample_confidence, 3),
        "retention": round(retention, 2),
        "engagement_rate": round(engagement_rate * 100.0, 2),
        "like_rate": round(like_rate * 100.0, 2),
        "comment_rate": round(comment_rate * 100.0, 2),        "share_rate": round(share_rate * 100.0, 2),
        "average_view_duration": round(avg_duration, 2),
        "engaged_views": int(engaged),
        "subscribers_net": int(subs_gained - subs_lost),
    }


def update_feedback(videos, previous_videos=None):
    sys_path = str(LEARNING_DIR)
    import sys

    if sys_path not in sys.path:
        sys.path.insert(0, sys_path)

    import store_manager

    data = store_manager.load()

    previous_videos = previous_videos or []
    previous_by_id = {
        video.get("video_id"): video
        for video in previous_videos
        if video.get("video_id")
    }

    scores = []
    new_evidence = []

    for video in videos:
        score = score_video(video)

        if score is None:
            continue

        video["learning_score"] = score
        scores.append(score["score"])

        video_id = video.get("video_id")
        previous = previous_by_id.get(video_id)

        # Only treat a video as new evidence when its analytics
        # actually changed since the previous learning snapshot.
        current_analytics = video.get("analytics")
        previous_analytics = (
            previous.get("analytics")
            if previous
            else None
        )

        if current_analytics != previous_analytics:
            new_evidence.append(video)

    if not scores:
        store_manager.save(data)
        return {
            "videos_scored": 0,
            "average_score": None,
            "reward": 0.0,
            "pain": 0.0,
            "new_evidence": 0,
        }

    average_score = sum(scores) / len(scores)

    reward = 0.0
    pain = 0.0

    # Feedback is applied only when genuinely new analytics evidence
    # appears. Rechecking unchanged videos must not create more pain
    # or reward.
    if new_evidence:
        new_scores = [
            video["learning_score"]["score"]
            for video in new_evidence
        ]

        evidence_score = sum(new_scores) / len(new_scores)

        if evidence_score >= 55:
            reward = min(
                6.0,
                (evidence_score - 55.0) / 5.0,
            )
        elif evidence_score <= 25:
            pain = min(
                5.0,
                (25.0 - evidence_score) / 5.0,
            )

        if reward > 0:
            store_manager.update_reward(
                data,
                reward,
                signal="video_performance",
            )

        if pain > 0:
            store_manager.update_pain(
                data,
                pain,
                signal="video_performance",
            )

        pressure = float(
            data.get("growth_pressure", 0.0)
        )
        anxiety = float(
            data.get("anxiety", 0.0)
        )

        if evidence_score < 35:
            pressure += min(
                4.0,
                (35.0 - evidence_score) / 5.0,
            )
            anxiety += min(
                2.5,
                (35.0 - evidence_score) / 10.0,
            )
        elif evidence_score >= 55:
            pressure -= min(
                3.0,
                (evidence_score - 55.0) / 10.0,
            )
            anxiety -= min(
                2.0,
                (evidence_score - 55.0) / 12.0,
            )

        data["growth_pressure"] = store_manager.clamp(
            pressure,
            0.0,
            100.0,
        )

        data["anxiety"] = store_manager.clamp(
            anxiety,
            0.0,
            100.0,
        )

    store_manager.save(data)

    return {
        "videos_scored": len(scores),
        "average_score": round(average_score, 2),
        "reward": round(reward, 2),
        "pain": round(pain, 2),
        "new_evidence": len(new_evidence),
        "growth_pressure": round(
            data.get("growth_pressure", 0.0),
            2,
        ),
        "anxiety": round(
            data.get("anxiety", 0.0),
            2,
        ),
    }
def update(vidiq_summary=None, topic_summary=None, seo_summary=None):
    output = get_basic_analytics()
    ANALYTICS.write_text(output)

    existing = load_json(MEMORY, {})
    if not isinstance(existing, dict):
        existing = {}
    memory = dict(existing)

    # === CONDITIONAL MERGE: THREE SUMMARIES ===
    # Only add fields when fresh non-None dict data is provided.
    # When None or empty, existing values in performance_memory.json remain untouched.

    # 1. last_vidiq_analysis — only add when fresh data provided
    if vidiq_summary is not None and isinstance(vidiq_summary, dict) and vidiq_summary:
        memory["last_vidiq_analysis"] = {
            "timestamp": vidiq_summary.get("timestamp"),
            "channel_stats_summary": vidiq_summary.get("channel_stats_summary", ""),
            "top_performers": vidiq_summary.get("top_performers", [])[:3],
            "low_performers": vidiq_summary.get("low_performers", [])[:3],
        }

    # 2. last_topic_selection — only add when fresh data provided
    if topic_summary is not None and isinstance(topic_summary, dict) and topic_summary:
        memory["last_topic_selection"] = {
            "selected_topic": topic_summary.get("selected_topic"),
            "candidate_topics": topic_summary.get("candidate_topics", topic_summary.get("ranked_candidates", [])),
            "avoidance_note": topic_summary.get("avoidance_note"),
        }

    # 3. last_seo_optimization — only add when fresh data provided
    if seo_summary is not None and isinstance(seo_summary, dict) and seo_summary:
        memory["last_seo_optimization"] = {
            "optimization_source": seo_summary.get("optimization_source"),
            "title_keywords": seo_summary.get("title_keywords", [])[:5],
            "description_summary": seo_summary.get("description_summary", ""),
        }
    # =============================================

    videos = build_videos(output)
    video_ids = [item["video_id"] for item in videos]
    try:
        rich_analytics = get_video_analytics(video_ids)
        analytics_status = "working"
    except Exception as exc:
        rich_analytics = {}
        analytics_status = (
            f"failed: {type(exc).__name__}: {exc}"
        )

    for video in videos:
        rich = rich_analytics.get(video["video_id"])

        if rich is not None:
            video["analytics"] = rich
        else:
            video["analytics"] = None

    videos.sort(
        key=lambda item: item.get("views", 0),
        reverse=True,
    )

    previous_videos = []
    history = existing.get("history", [])
    if not isinstance(history, list):
        history = []

    if history:
    	previous_videos = history[-1].get("videos", [])

    feedback = update_feedback(
    	videos,
    	previous_videos=previous_videos,
    )

    history.append(
        {
            "updated_at": datetime.now().isoformat(),
            "videos": videos,
            "feedback": feedback,
        }
    )

    history = history[-30:]

    memory.update({
        "updated_at": datetime.now().isoformat(),
        "analytics_window_days": 30,
        "analytics_status": analytics_status,
        "videos": videos,
        "history": history,
    })

    MEMORY.write_text(
        json.dumps(
            memory,
            indent=2,
            ensure_ascii=False,
        )
    )

    print(f"LEARNING_MEMORY_UPDATED={MEMORY}")
    print(f"VIDEOS_RECORDED={len(videos)}")
    print(f"VIDEO_ANALYTICS_ROWS={len(rich_analytics)}")
    print(f"ANALYTICS_STATUS={analytics_status}")
    print(f"VIDEOS_SCORED={feedback['videos_scored']}")
    print(f"AVERAGE_LEARNING_SCORE={feedback['average_score']}")
    print(f"REWARD_ADDED={feedback['reward']}")
    print(f"PAIN_ADDED={feedback['pain']}")
    print(f"GROWTH_PRESSURE={feedback.get('growth_pressure')}")
    print(f"ANXIETY={feedback.get('anxiety')}")


if __name__ == "__main__":
    # Parse three optional JSON summaries from command line
    import sys
    import logging

    logging.basicConfig(level=logging.INFO)
    log = logging.getLogger(__name__)

    if len(sys.argv) >= 2 and sys.argv[1] == "--merge-only":
        try:
            merge_payload = json.load(sys.stdin)
            if not isinstance(merge_payload, dict):
                raise ValueError("merge-only input must be a JSON object")
            persist_creator_topic_summary(**merge_payload)
            print("LEARNING_MERGE_ONLY=SUCCESS")
            raise SystemExit(0)
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            log.error("Creator/topic learning merge failed: %s", exc)
            raise SystemExit(2)

    # Parse three optional JSON summaries from command line
    vidiq_summary = None
    topic_summary = None
    seo_summary = None

    if len(sys.argv) >= 2 and sys.argv[1] != "None":
        try:
            vidiq_summary = json.loads(sys.argv[1])
        except (json.JSONDecodeError, ValueError):
            vidiq_summary = None
            log(f"WARNING: Malformed vidiq_summary JSON ignored")

    if len(sys.argv) >= 3 and sys.argv[2] != "None":
        try:
            topic_summary = json.loads(sys.argv[2])
        except (json.JSONDecodeError, ValueError):
            topic_summary = None
            log(f"WARNING: Malformed topic_summary JSON ignored")

    if len(sys.argv) >= 4 and sys.argv[3] != "None":
        try:
            seo_summary = json.loads(sys.argv[3])
        except (json.JSONDecodeError, ValueError):
            seo_summary = None
            log(f"WARNING: Malformed seo_summary JSON ignored")

    update(vidiq_summary, topic_summary, seo_summary)
