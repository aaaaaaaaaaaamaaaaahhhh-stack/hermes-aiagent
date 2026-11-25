"""Metadata-only intelligence from explicitly approved public YouTube channels.

This module never fetches media, captions, subtitles, descriptions, or transcripts.
The yt-dlp bridge runs with the Hermes agent virtual environment explicitly.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from statistics import median
from typing import Callable

BASE_DIR = Path(__file__).resolve().parents[1]
REGISTRY_PATH = BASE_DIR / "research" / "curated_channels.json"
CACHE_PATH = BASE_DIR / "research" / "creator_intelligence_cache.json"
HERMES_PYTHON = Path(sys.executable)
REGISTRY_SCHEMA_VERSION = 1
CACHE_TTL_HOURS = 24
MAX_VIDEOS_PER_CHANNEL = 12
REQUEST_DELAY_SECONDS = 5
MAX_SNAPSHOTS_PER_VIDEO = 40
CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")

STOP_WORDS = {
    "a", "about", "after", "again", "all", "an", "and", "are", "as", "at",
    "be", "because", "been", "being", "between", "but", "by", "can", "could",
    "do", "does", "doing", "down", "during", "each", "for", "from", "get",
    "gets", "got", "had", "has", "have", "he", "her", "here", "him", "his",
    "how", "i", "if", "in", "into", "is", "it", "its", "just", "like", "make",
    "makes", "me", "more", "most", "my", "never", "not", "of", "on", "one", "or",
    "our", "out", "people", "really", "she", "should", "so", "some", "than", "that",
    "the", "their", "them", "then", "there", "these", "they", "this", "those", "to",
    "too", "under", "up", "us", "very", "was", "way", "we", "were", "what", "when",
    "where", "which", "who", "why", "will", "with", "would", "you", "your", "youtube",
    "short", "shorts", "psychology", "psychological", "behavior", "behaviour", "fact",
    "facts", "explained", "explains", "signs", "things", "secret", "secrets",
}

# These are metadata-title themes, not claims inferred from scripts.
TOPIC_TAXONOMY = {
    "communication": {"conversation", "talk", "texting", "text", "message", "reply", "listen", "listening", "silence", "pause", "awkward", "communicate"},
    "relationships": {"relationship", "dating", "date", "romantic", "attraction", "partner", "couple", "crush", "flirt", "love"},
    "friendship": {"friend", "friends", "friendship", "social", "connection", "lonely", "belonging"},
    "social_anxiety": {"anxiety", "nervous", "awkward", "rejection", "ignored", "embarrassed", "embarrassment", "overthink", "overthinking"},
    "boundaries": {"boundary", "boundaries", "peoplepleasing", "people", "respect", "assertive", "saying", "no"},
    "first_impressions": {"impression", "first", "eye", "contact", "body", "language", "gesture", "perception"},
    "conflict": {"argument", "conflict", "fight", "disagree", "disagreement", "defensive", "defensiveness", "apologize", "apology"},
    "social_media": {"social", "media", "online", "instagram", "notification", "phone", "seen", "read"},
    "attention_and_validation": {"attention", "validation", "approval", "ignored", "jealousy", "jealous", "attention-seeking", "neediness"},
}

ANGLE_TEMPLATES = {
    "communication": "Why small pauses can change the feeling of a conversation",
    "relationships": "When steady attention matters more than intense attention",
    "friendship": "How everyday reciprocity shapes a close friendship",
    "social_anxiety": "Why an ordinary social moment can feel like rejection",
    "boundaries": "How to set a clear boundary without escalating tension",
    "first_impressions": "How small social cues shape a first impression",
    "conflict": "How defensiveness can turn a small disagreement into distance",
    "social_media": "Why an unread message can occupy so much attention",
    "attention_and_validation": "How the need for reassurance changes social signals",
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_datetime(value) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)) and value > 0:
        try:
            parsed = datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            try:
                parsed = datetime.strptime(raw[:10], "%Y-%m-%d")
            except ValueError:
                try:
                    parsed = datetime.strptime(raw[:8], "%Y%m%d")
                except ValueError:
                    return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def validate_registry(registry: dict) -> list[dict]:
    """Return only explicitly approved entries; invalid approved IDs are errors."""
    if not isinstance(registry, dict) or registry.get("schema_version") != REGISTRY_SCHEMA_VERSION:
        raise ValueError("curated channel registry has an unsupported schema_version")
    channels = registry.get("channels")
    if not isinstance(channels, list):
        raise ValueError("curated channel registry channels must be a list")
    approved = []
    seen = set()
    for index, channel in enumerate(channels):
        if not isinstance(channel, dict):
            raise ValueError(f"channel entry {index} must be an object")
        if channel.get("approved") is not True or channel.get("enabled", True) is not True:
            continue
        channel_id = channel.get("channel_id")
        if not isinstance(channel_id, str) or not CHANNEL_ID_RE.fullmatch(channel_id):
            raise ValueError(f"approved channel entry {index} has an invalid channel_id")
        if channel_id in seen:
            raise ValueError(f"duplicate approved channel_id: {channel_id}")
        seen.add(channel_id)
        approved.append({
            "channel_id": channel_id,
            "channel_name": str(channel.get("channel_name") or "").strip() or None,
            "channel_url": f"https://www.youtube.com/channel/{channel_id}",
        })
    return approved


def load_registry(path: str | Path = REGISTRY_PATH) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return validate_registry(data)


def _yt_dlp_bridge() -> str:
    """Executed only by the explicitly selected Hermes Python interpreter."""
    return r'''
import json, sys, time
from yt_dlp import YoutubeDL

request = json.load(sys.stdin)
url = request["url"]
limit = int(request["limit"])
delay = float(request["delay"])
opts = {
    "quiet": True,
    "no_warnings": True,
    "skip_download": True,
    "writesubtitles": False,
    "writeautomaticsub": False,
    "extract_flat": "in_playlist",
    "playlistend": limit,
    "sleep_interval_requests": delay,
    "ignoreerrors": True,
}
with YoutubeDL(opts) as ydl:
    listing = ydl.extract_info(url, download=False)
    entries = list((listing or {}).get("entries") or [])[:limit]
    videos = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        video_id = entry.get("id")
        if not video_id:
            continue
        # Stay on the channel Shorts tab and use flat entries. Do not visit
        # individual video pages or serialize description/subtitle fields.
        videos.append({
            "video_id": video_id,
            "url": "https://www.youtube.com/shorts/" + str(video_id),
            "title": entry.get("title"),
            "published_at": entry.get("release_timestamp") or entry.get("timestamp") or entry.get("upload_date"),
            "view_count": entry.get("view_count"),
            "duration_seconds": entry.get("duration"),
            "channel_id": entry.get("channel_id") or listing.get("channel_id"),
            "channel_name": entry.get("channel") or entry.get("uploader") or listing.get("channel") or listing.get("uploader"),
            "shorts_tab_member": True,
        })
    result = {
        "channel_id": (listing or {}).get("channel_id") or request.get("channel_id"),
        "channel_name": (listing or {}).get("channel") or (listing or {}).get("uploader"),
        "videos": videos,
    }
    print(json.dumps(result, ensure_ascii=False))
'''


def extract_channel_metadata(channel: dict, *, limit: int = MAX_VIDEOS_PER_CHANNEL,
                             delay_seconds: float = REQUEST_DELAY_SECONDS,
                             runner: Callable = subprocess.run,
                             hermes_python: str | Path = HERMES_PYTHON) -> dict:
    """Extract public metadata from the approved channel Shorts tab, no media."""
    if not HERMES_PYTHON.exists() and Path(hermes_python) == HERMES_PYTHON:
        raise RuntimeError(f"Hermes yt-dlp Python interpreter is unavailable: {hermes_python}")
    request = {
        "url": channel["channel_url"] + "/shorts",
        "channel_id": channel["channel_id"],
        "limit": int(limit),
        "delay": float(delay_seconds),
    }
    result = runner(
        [str(hermes_python), "-c", _yt_dlp_bridge()],
        input=json.dumps(request), capture_output=True, text=True, check=False,
        timeout=max(120, int(limit) * (int(delay_seconds) + 20)),
    )
    if result.returncode != 0:
        error = (result.stderr or "yt-dlp metadata extraction failed").strip()
        raise RuntimeError(error[:500])
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or not isinstance(data.get("videos"), list):
        raise ValueError("yt-dlp returned an invalid metadata payload")
    return data


def normalize_video(raw: dict, channel: dict, observed_at: datetime | str) -> dict:
    """Normalize only the allowlisted public metadata fields."""
    observed = _parse_datetime(observed_at)
    if observed is None:
        raise ValueError("observed_at must be a valid datetime")
    video_id = raw.get("video_id") or raw.get("id")
    title = raw.get("title")
    channel_id = raw.get("channel_id") or channel["channel_id"]
    if not isinstance(video_id, str) or not video_id.strip():
        raise ValueError("video metadata is missing video_id")
    if channel_id != channel["channel_id"]:
        raise ValueError("observed video channel does not match approved channel")
    if not isinstance(title, str) or not title.strip():
        title = None
    published = raw.get("published_at") or raw.get("timestamp") or raw.get("upload_date")
    parsed_published = _parse_datetime(published)
    published_value = parsed_published.isoformat().replace("+00:00", "Z") if parsed_published else None
    views = raw.get("view_count", raw.get("views"))
    try:
        views = max(0, int(views)) if views is not None else None
    except (TypeError, ValueError, OverflowError):
        views = None
    duration = raw.get("duration_seconds", raw.get("duration"))
    try:
        duration = max(0, int(float(duration))) if duration is not None else None
    except (TypeError, ValueError, OverflowError):
        duration = None
    if raw.get("shorts_tab_member") is True:
        shorts = "shorts_tab"
        evidence = ["listed_on_channel_shorts_tab"]
    elif duration is not None and 0 < duration <= 180:
        shorts = "likely_short"
        evidence = ["duration_at_most_180_seconds_inference"]
    else:
        shorts, evidence = "unknown", []
    return {
        "channel_id": channel_id,
        "channel_name": raw.get("channel_name") or channel.get("channel_name"),
        "video_id": video_id.strip(),
        "url": f"https://www.youtube.com/shorts/{video_id.strip()}" if shorts == "shorts_tab" else f"https://www.youtube.com/watch?v={video_id.strip()}",
        "title": title.strip() if title else None,
        "published_at": published_value,
        "view_count": views,
        "duration_seconds": duration,
        "observed_at": observed.isoformat().replace("+00:00", "Z"),
        "shorts_classification": shorts,
        "shorts_evidence": evidence,
        "view_snapshots": [],
    }


def merge_observations(previous: dict, fresh_videos: list[dict], observed_at: datetime | str) -> list[dict]:
    observed = _parse_datetime(observed_at)
    stamp = observed.isoformat().replace("+00:00", "Z") if observed else utc_now().isoformat().replace("+00:00", "Z")
    old_by_id = {
        item.get("video_id"): item for item in previous.get("videos", [])
        if isinstance(item, dict) and item.get("video_id")
    } if isinstance(previous, dict) else {}
    merged = []
    seen = set()
    for current in fresh_videos:
        video_id = current["video_id"]
        if video_id in seen:
            continue
        seen.add(video_id)
        old = old_by_id.get(video_id, {})
        snapshots = list(old.get("view_snapshots", [])) if isinstance(old.get("view_snapshots"), list) else []
        views = current.get("view_count")
        if views is not None and (not snapshots or snapshots[-1].get("observed_at") != stamp):
            snapshots.append({"observed_at": stamp, "view_count": views})
        merged.append({**current, "view_snapshots": snapshots[-MAX_SNAPSHOTS_PER_VIDEO:]})
    for old in old_by_id.values():
        if old.get("video_id") in seen:
            continue
        published = _parse_datetime(old.get("published_at"))
        if published and observed and (observed - published).total_seconds() > 90 * 86400:
            continue
        merged.append(old)
    return merged[-100:]


def _tokenize(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9]+", (text or "").lower())
            if len(word) > 2 and word not in STOP_WORDS}


def _topic_categories(title: str) -> list[str]:
    words = _tokenize(title)
    hits = []
    for category, terms in TOPIC_TAXONOMY.items():
        if words & terms:
            hits.append((category, len(words & terms)))
    hits.sort(key=lambda pair: (-pair[1], pair[0]))
    return [category for category, _ in hits[:2]]


def _views_per_day(video: dict, now: datetime) -> tuple[float | None, str | None]:
    snapshots = video.get("view_snapshots", [])
    valid = [row for row in snapshots if isinstance(row, dict) and row.get("view_count") is not None]
    if len(valid) >= 2:
        first, last = valid[-2], valid[-1]
        start, end = _parse_datetime(first.get("observed_at")), _parse_datetime(last.get("observed_at"))
        if start and end and end > start:
            elapsed_days = (end - start).total_seconds() / 86400
            return max(0, int(last["view_count"]) - int(first["view_count"])) / elapsed_days, "snapshot_delta"
    published = _parse_datetime(video.get("published_at"))
    views = video.get("view_count")
    if published and views is not None:
        age_days = max(1.0, (now - published).total_seconds() / 86400)
        return max(0, int(views)) / age_days, "lifetime_per_day_proxy"
    return None, None


def _age_bucket(video: dict, now: datetime) -> str | None:
    published = _parse_datetime(video.get("published_at"))
    if not published:
        return None
    age = max(0.0, (now - published).total_seconds() / 86400)
    if age <= 7:
        return "0_7d"
    if age <= 30:
        return "8_30d"
    if age <= 90:
        return "31_90d"
    return "90d_plus"


def _same_comparable_group(left: dict, right: dict, now: datetime) -> bool:
    if left.get("channel_id") != right.get("channel_id"):
        return False
    if left.get("shorts_classification") != right.get("shorts_classification"):
        return False
    if _age_bucket(left, now) != _age_bucket(right, now):
        return False
    left_duration, right_duration = left.get("duration_seconds"), right.get("duration_seconds")
    if left_duration and right_duration:
        return max(left_duration, right_duration) / max(1, min(left_duration, right_duration)) <= 2.0
    return left_duration is None and right_duration is None


def build_intelligence(videos: list[dict], *, now: datetime | None = None) -> dict:
    """Build title-only clusters and creator-relative, age-normalized evidence."""
    now = (now or utc_now()).astimezone(timezone.utc)
    enriched = []
    for video in videos:
        if not isinstance(video, dict) or not video.get("title"):
            continue
        rate, rate_source = _views_per_day(video, now)
        enriched.append({**video, "_views_per_day": rate, "_rate_source": rate_source,
                         "_categories": _topic_categories(video["title"])})
    for video in enriched:
        peers = [peer["_views_per_day"] for peer in enriched
                 if peer is not video and _same_comparable_group(video, peer, now)
                 and peer.get("_rate_source") == video.get("_rate_source")
                 and peer.get("_views_per_day") is not None]
        video["comparable_video_count"] = len(peers)
        if video.get("_views_per_day") is not None and len(peers) >= 3:
            population = peers + [video["_views_per_day"]]
            below = sum(value < video["_views_per_day"] for value in population)
            tied = sum(value == video["_views_per_day"] for value in population)
            rank = (below + 0.5 * tied) / len(population)
            video["creator_relative_percentile"] = round(rank * 100, 1)
            video["performance_confidence"] = "moderate" if len(peers) >= 5 else "low"
        else:
            video["creator_relative_percentile"] = None
            video["performance_confidence"] = "insufficient_comparables"
        video["age_normalized_views_per_day"] = round(video["_views_per_day"], 2) if video.get("_views_per_day") is not None else None
        video["age_normalization_method"] = video.get("_rate_source")

    clusters = []
    for category in TOPIC_TAXONOMY:
        members = []
        for video in enriched:
            observed = _parse_datetime(video.get("observed_at"))
            fresh_observation = observed is None or (now - observed).total_seconds() <= CACHE_TTL_HOURS * 3600
            if category in video["_categories"] and fresh_observation:
                members.append(video)
        if not members:
            continue
        channel_ids = sorted({video["channel_id"] for video in members if video.get("channel_id")})
        recent_channels, previous_channels = set(), set()
        for video in members:
            published = _parse_datetime(video.get("published_at"))
            if not published:
                continue
            age = (now - published).total_seconds() / 86400
            if 0 <= age <= 14:
                recent_channels.add(video.get("channel_id"))
            elif 14 < age <= 28:
                previous_channels.add(video.get("channel_id"))
        percentiles = {}
        for video in members:
            percentile = video.get("creator_relative_percentile")
            if percentile is not None:
                percentiles.setdefault(video["channel_id"], []).append(percentile)
        creator_percentiles = [median(values) for values in percentiles.values()]
        clusters.append({
            "cluster_id": category,
            "topic_pattern": category.replace("_", " "),
            "original_angle_seed": ANGLE_TEMPLATES[category],
            "video_count": len(members),
            "distinct_approved_channels": len(channel_ids),
            "channel_ids": channel_ids,
            "video_ids": [video["video_id"] for video in members],
            "median_creator_relative_percentile": round(median(creator_percentiles), 1) if creator_percentiles else None,
            "recent_distinct_channels_14d": len(recent_channels),
            "previous_distinct_channels_14d": len(previous_channels),
            "emerging_topic_signal": bool(len(recent_channels) >= 2 and len(recent_channels) > len(previous_channels)),
            "emerging_signal_kind": "recent_cross_creator_recurrence_heuristic",
            "confidence": "moderate" if len(channel_ids) >= 3 and creator_percentiles else "low" if members else "unavailable",
        })
    return {
        "videos": [{key: value for key, value in video.items() if not key.startswith("_")}
                   for video in enriched],
        "topic_clusters": clusters,
        "source": "approved_public_youtube_metadata",
        "performance_semantics": "creator_relative_public_view_velocity_not_search_volume_or_future_prediction",
    }


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def refresh_creator_intelligence(*, registry_path: str | Path = REGISTRY_PATH,
                                 cache_path: str | Path = CACHE_PATH,
                                 force: bool = False,
                                 extractor: Callable = extract_channel_metadata,
                                 now: datetime | None = None,
                                 max_videos: int = MAX_VIDEOS_PER_CHANNEL,
                                 delay_seconds: float = REQUEST_DELAY_SECONDS) -> dict:
    """Refresh approved-channel cache; return fresh, cached, stale, or unavailable data."""
    now = (now or utc_now()).astimezone(timezone.utc)
    stamp = now.isoformat().replace("+00:00", "Z")
    cache_file = Path(cache_path)
    try:
        previous = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        previous = {}
    channels = load_registry(registry_path)
    if not channels:
        return {"schema_version": 1, "status": "unavailable", "reason": "no_approved_channels",
                "collected_at": stamp, "channels": [], "videos": [], "topic_clusters": []}
    approved_ids = {channel["channel_id"] for channel in channels}
    if isinstance(previous, dict):
        previous = {**previous,
                    "videos": [video for video in previous.get("videos", [])
                               if isinstance(video, dict) and video.get("channel_id") in approved_ids],
                    "channels": [channel for channel in previous.get("channels", [])
                                 if isinstance(channel, dict) and channel.get("channel_id") in approved_ids]}
    prior_time = _parse_datetime(previous.get("collected_at")) if isinstance(previous, dict) else None
    cache_age = (now - prior_time).total_seconds() if prior_time else None
    current_registry_ids = sorted(channel["channel_id"] for channel in channels)
    cached_registry_ids = sorted(previous.get("registry_channel_ids", [])) if isinstance(previous, dict) else []
    if (not force and cache_age is not None and 0 <= cache_age < CACHE_TTL_HOURS * 3600
            and current_registry_ids == cached_registry_ids):
        return {**previous, "status": "cached"}
    fresh, errors, channel_records, failed_channel_ids = [], [], [], set()
    for channel in channels:
        try:
            result = extractor(channel, limit=max_videos, delay_seconds=delay_seconds)
            result_channel_id = result.get("channel_id") or channel["channel_id"]
            if result_channel_id != channel["channel_id"]:
                raise ValueError("collector returned a different channel identity")
            channel_name = result.get("channel_name") or channel.get("channel_name")
            actual_channel = {**channel, "channel_name": channel_name}
            normalized = []
            for raw in result.get("videos", []):
                if not isinstance(raw, dict):
                    continue
                raw = {**raw, "channel_id": raw.get("channel_id") or channel["channel_id"],
                       "channel_name": raw.get("channel_name") or channel_name,
                       "shorts_tab_member": raw.get("shorts_tab_member") is True}
                try:
                    normalized.append(normalize_video(raw, actual_channel, now))
                except ValueError:
                    continue
            old_channel_videos = [v for v in previous.get("videos", [])
                                  if v.get("channel_id") == channel["channel_id"]] if isinstance(previous, dict) else []
            old_block = {"videos": old_channel_videos}
            fresh.extend(merge_observations(old_block, normalized, now))
            channel_records.append({"channel_id": channel["channel_id"], "channel_name": channel_name,
                                    "video_count": len(normalized), "status": "success"})
        except Exception as exc:  # network/rate-limit/extractor failures preserve stale cache
            failed_channel_ids.add(channel["channel_id"])
            errors.append({"channel_id": channel["channel_id"], "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
            channel_records.append({"channel_id": channel["channel_id"], "channel_name": channel.get("channel_name"),
                                    "video_count": 0, "status": "unavailable"})
    if not fresh:
        if isinstance(previous, dict) and previous.get("videos"):
            return {**previous, "status": "stale", "errors": errors,
                    "freshness": "stale_cache_fallback"}
        return {"schema_version": 1, "status": "unavailable", "collected_at": stamp,
                "channels": channel_records, "videos": [], "topic_clusters": [], "errors": errors}
    if isinstance(previous, dict):
        retained = [video for video in previous.get("videos", [])
                    if isinstance(video, dict) and video.get("channel_id") in failed_channel_ids]
        fresh_ids = {video.get("video_id") for video in fresh}
        fresh.extend(video for video in retained if video.get("video_id") not in fresh_ids)
    intelligence = build_intelligence(fresh, now=now)
    payload = {"schema_version": 1, "collected_at": stamp,
               "cache_expires_at": (now.timestamp() + CACHE_TTL_HOURS * 3600),
               "registry_channel_ids": current_registry_ids,
               "status": "partial" if errors else "fresh", "channels": channel_records,
               **intelligence, "errors": errors,
               "freshness": "current_public_metadata"}
    _atomic_json(cache_file, payload)
    return payload


if __name__ == "__main__":
    result = refresh_creator_intelligence()
    print("CREATOR_INTELLIGENCE_STATUS=" + str(result.get("status", "unavailable")))
    print("CREATOR_INTELLIGENCE_CHANNELS=" + str(len(result.get("channels", []))))
    print("CREATOR_INTELLIGENCE_VIDEOS=" + str(len(result.get("videos", []))))
