#!/usr/bin/env python3
import re
import math
import argparse
from pathlib import Path
import json
import hashlib
import random
import subprocess
import tempfile
import shutil
import sys
import time
import threading
import os
import fcntl
import traceback
from queue import Queue, Empty
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from topic_selector import select_topic
from research.creator_intelligence import refresh_creator_intelligence as _refresh_creator_intelligence
from activity_monitor import (
    CycleActivity,
    CycleResumeActivity,
    build_report,
    safe_text,
)
from cycle_recovery import CycleRecovery, atomic_json, sha256_file
from daily_upload_ledger import DailyUploadLedger
from production.publish_slots import next_available_publish_slot, slot_for_publish_at
from publishing_metadata import (
    CORE_DESCRIPTION_HASHTAGS,
    ensure_description_hashtags,
    ensure_title_hashtags,
    metadata_defects,
)
from production.footage_manager import ffprobe as probe_footage
from production.storage_cleanup import cleanup_old_storage
import agent_runtime

BASE_DIR = Path(__file__).resolve().parent
HERMES_PYTHON = Path(sys.executable)
LOG_DIR = BASE_DIR / "logs"
MEMORY_DIR = BASE_DIR / "memory"
WORKSPACE = BASE_DIR / "growth_workspace"
SCHEDULER_CONFIG = WORKSPACE / "scheduler.json"
UPLOAD_HISTORY = BASE_DIR / ".private" / "youtube" / "upload_history.json"
LOG_DIR.mkdir(parents=True, exist_ok=True)
MEMORY_DIR.mkdir(parents=True, exist_ok=True)
ACTIVE_ACTIVITY = None
LAST_HERMES_FAILURE_KIND = None
MAX_VIDEO_DURATION_SECONDS = 12.0
MIN_NARRATION_WORDS = 30
MAX_NARRATION_WORDS = 40
MIN_NARRATION_DURATION_SECONDS = 12.0
MAX_NARRATION_DURATION_SECONDS = 15.0
MIN_MUSIC_VIDEO_DURATION_SECONDS = 11.5
MAX_MUSIC_VIDEO_DURATION_SECONDS = 12.0
RAP_LYRIC_LINE_COUNT = 4
MIN_RAP_WORDS_PER_LINE = 8
MAX_RAP_WORDS_PER_LINE = 10
MIN_RAP_WORDS = RAP_LYRIC_LINE_COUNT * MIN_RAP_WORDS_PER_LINE
MAX_RAP_WORDS = RAP_LYRIC_LINE_COUNT * MAX_RAP_WORDS_PER_LINE


def activity(stage, action, status, details=None, *, source="orchestrator", duration_s=None, error=None):
    """Record an actual orchestrator event when a production cycle is active."""
    recorder = ACTIVE_ACTIVITY
    if recorder is None:
        return None
    return recorder.emit(stage, action, status, details or {}, source=source,
                         duration_s=duration_s, error=error)


def _restore_canonical_manifest_fields(project, *, cycle_id, selected_topic,
                                       script_path, narration_path, output_path):
    """Restore orchestrator-owned identity and artifact paths after creative edits."""
    if not isinstance(project, dict):
        raise ValueError("canonical manifest must remain a JSON object")
    project.update({
        "cycle_id": str(cycle_id),
        "selected_topic": str(selected_topic),
        "script_path": str(script_path),
        "narration": str(narration_path),
        "output": str(output_path),
    })
    return project


def _canonical_publish_environment(manifest_path, cycle_id, base_environment=None):
    """Pass cycle identity to the shared scheduler's canonical artifact guard."""
    environment = dict(os.environ if base_environment is None else base_environment)
    environment["HERMES_YOUTUBE_CANONICAL_MANIFEST"] = str(Path(manifest_path).resolve())
    environment["HERMES_YOUTUBE_CYCLE_ID"] = str(cycle_id)
    return environment


def _recent_cycle_titles(limit=6):
    """Return titles from recent generated cycles, including unpublished ones."""
    rows = []
    for path in (WORKSPACE / "cycles").glob("*/project.json"):
        try:
            project = json.loads(path.read_text(encoding="utf-8"))
            metadata = project.get("publishing_metadata") or {}
            title = str(metadata.get("title") or "").strip()
            if title:
                rows.append((path.stat().st_mtime, title))
        except (OSError, ValueError, TypeError):
            continue
    rows.sort(reverse=True)
    return [title for _, title in rows[:limit]]


def _recent_cycle_topics(limit=6):
    """Return selected topics from recent cycles, including incomplete cycles."""
    rows = []
    for path in (WORKSPACE / "cycles").glob("*/project.json"):
        try:
            project = json.loads(path.read_text(encoding="utf-8"))
            topic = str(project.get("selected_topic") or "").strip()
            if topic:
                rows.append((path.stat().st_mtime, topic))
        except (OSError, ValueError, TypeError):
            continue
    rows.sort(reverse=True)
    return [topic for _, topic in rows[:limit]]


def _title_similarity(left, right):
    ignored = {"the", "and", "for", "with", "why", "how", "what", "when", "people"}
    words = lambda value: {word for word in re.findall(r"[a-z0-9]+", str(value).lower())
                           if len(word) > 2 and word not in ignored}
    a, b = words(left), words(right)
    return len(a & b) / len(a | b) if a and b else 0.0


def _avoid_recent_title_reuse(metadata, recent_titles):
    """Choose the highest-scored provided candidate that is distinct from recent titles."""
    if not isinstance(metadata, dict) or not recent_titles:
        return metadata
    candidates = metadata.get("title_candidates")
    if not isinstance(candidates, list):
        return metadata
    def is_recent(title):
        return any(str(title).strip().casefold() == old.casefold()
                   or _title_similarity(title, old) >= 0.72 for old in recent_titles)
    selected = str(metadata.get("title") or "").strip()
    if not is_recent(selected):
        return metadata
    choices = [item for item in candidates if isinstance(item, dict)
               and str(item.get("title") or "").strip()
               and not is_recent(item.get("title"))]
    if not choices:
        return metadata
    choice = max(choices, key=lambda item: float(item.get("score") or 0))
    metadata = dict(metadata)
    metadata["title"] = str(choice["title"]).strip()
    metadata["selected_title_score"] = choice.get("score")
    metadata["selected_title_trigger"] = choice.get("trigger") or "Distinct from titles used in recent cycles"
    return metadata


def _align_title_to_topic(metadata, selected_topic):
    """Keep the selected publishing title anchored to this cycle's chosen topic."""
    if not isinstance(metadata, dict) or not str(selected_topic or "").strip():
        return metadata
    topic = str(selected_topic).strip()[:100]
    candidates = metadata.get("title_candidates")
    candidates = list(candidates) if isinstance(candidates, list) else []
    valid = [item for item in candidates if isinstance(item, dict)
             and str(item.get("title") or "").strip()]
    def candidate_score(item):
        try:
            return float(item.get("score") or 0)
        except (TypeError, ValueError, OverflowError):
            return 0.0
    topic_words = {word for word in re.findall(r"[a-z0-9]+", topic.lower())
                   if len(word) > 2 and word not in {"the", "and", "for", "with", "why", "how", "what", "when"}}
    close = [item for item in valid
             if _title_similarity(item.get("title"), topic) >= 0.35
             or (re.search(r"\bvs\b.*\b(?:semi[- ]final|final)\b", str(item.get("title") or ""), re.I)
                 and len(topic_words & set(re.findall(r"[a-z0-9]+", str(item.get("title") or "").lower())))
                 >= max(1, math.ceil(len(topic_words) * 0.5)))]
    choice = max(close, key=candidate_score) if close else None
    title = str(choice.get("title") or "").strip() if choice else topic
    result = dict(metadata)
    if choice is None and len(candidates) == 10:
        # Preserve the ten-candidate metadata contract while replacing the
        # least-scored suggestion with the authoritative topic.
        replaceable = [index for index, item in enumerate(candidates)
                       if isinstance(item, dict) and str(item.get("title") or "").strip().casefold() != title.casefold()]
        if replaceable:
            index = min(replaceable, key=lambda i: candidate_score(candidates[i]))
            candidates[index] = {"title": title,
                                 "score": candidate_score(candidates[index]),
                                 "trigger": "Directly reflects the selected topic"}
            choice = candidates[index]
    if candidates:
        result["title_candidates"] = candidates
    result["title"] = title
    result["selected_title_score"] = choice.get("score") if choice else 0
    result["selected_title_trigger"] = (choice.get("trigger") or "Directly reflects the selected topic") if choice else "Directly reflects the selected topic"
    alternatives = result.get("alternative_titles")
    if isinstance(alternatives, list):
        alternatives = [item.get("title", "") if isinstance(item, dict) else item
                        for item in alternatives]
        alternatives = [str(item).strip() for item in alternatives
                        if str(item).strip().casefold() != title.casefold()]
        for item in [str(candidate.get("title") or "").strip() for candidate in valid]:
            if len(alternatives) >= 3:
                break
            if item and item.casefold() != title.casefold() and item.casefold() not in {str(old).strip().casefold() for old in alternatives}:
                alternatives.append(item)
        result["alternative_titles"] = alternatives[:3]
    return result

def log(message):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{timestamp}] {safe_text(message, 4000)}"
    print(line, flush=True)
    with open(LOG_DIR / "orchestrator.log", "a") as f:
        f.write(line + "\n")

def load_state():
    # growth_workspace/state.json is the canonical production state. Keep
    # memory/state.json synchronized for older tools that still read it.
    state_file = WORKSPACE / "state.json"
    if state_file.exists():
        try:
            return json.loads(state_file.read_text())
        except Exception:
            pass
    legacy_file = MEMORY_DIR / "state.json"
    if legacy_file.exists():
        try:
            return json.loads(legacy_file.read_text())
        except Exception:
            pass
    return {
        "videos_created": 0,
        "videos_uploaded": 0,
        "last_run": None,
        "last_cycle": None,
    }

def save_state(state):
    serialized = json.dumps(state, indent=2)
    (WORKSPACE / "state.json").write_text(serialized)
    (MEMORY_DIR / "state.json").write_text(serialized)

def check_system():
    required = [
        BASE_DIR / "audio",
        BASE_DIR / "generators",
        BASE_DIR / "production",
        BASE_DIR / "youtube",
        BASE_DIR / "learning",
        BASE_DIR / "assets",
        WORKSPACE,
    ]
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        log("Missing directories:")
        for path in missing:
            log(f"  {path}")
        return False
    return True

def run_hermes(prompt, *, required_tool=None):
    """Run a project-owned tool-calling session with configured provider failover."""
    global LAST_HERMES_FAILURE_KIND
    LAST_HERMES_FAILURE_KIND = None
    log("Calling the lightweight NVIDIA production agent.")
    activity("agent", "execution", "STARTED", {"component": "agent_runtime"})
    try:
        output = agent_runtime.run_agent(prompt, required_tool=required_tool)
    except Exception as exc:
        LAST_HERMES_FAILURE_KIND = "execution"
        activity("agent", "execution", "FAILED", error=f"{type(exc).__name__}: {exc}")
        log(f"AI_AGENT_STATUS=FAILED; {type(exc).__name__}.")
        return None
    if not output:
        LAST_HERMES_FAILURE_KIND = "provider"
        error = safe_text(
            agent_runtime.LAST_AGENT_ERROR or "lightweight agent returned no response", 500
        )
        activity("agent", "execution", "FAILED", error=error)
        log(f"AI_AGENT_STATUS=FAILED; {error}")
        return None
    activity("agent", "execution", "SUCCESS", {"response_chars": len(output)})
    return safe_text(output, 1_000_000)

def next_available_publish_time(after_publish_at=None):
    """Choose the next history- and ledger-available UK-local publishing slot."""
    config = json.loads(SCHEDULER_CONFIG.read_text(encoding="utf-8"))
    try:
        history = json.loads(UPLOAD_HISTORY.read_text(encoding="utf-8"))
    except FileNotFoundError:
        history = {"files": {}}
    if not isinstance(history, dict) or not isinstance(history.get("files", {}), dict):
        raise ValueError("YouTube upload history is malformed; publishing is blocked")

    ledger = DailyUploadLedger(BASE_DIR)
    has_ledger_files = any(path.exists() for path in (
        ledger.path, ledger.backup_path, ledger.marker_path,
    ))
    ledger_days = ledger.validate_read_only().get("days", {}) if has_ledger_files else {}
    selected = next_available_publish_slot(
        config, list(history["files"].values()), ledger_days,
        after_publish_at=after_publish_at,
        requested_slot=os.environ.get("HERMES_DAILY_UPLOAD_SLOT"),
        owner_run_id=os.environ.get("HERMES_DAILY_RUN_ID"),
    )
    if not selected:
        raise RuntimeError("no open publishing slot found in the next 366 days")
    return selected["publish_at"]


def get_scheduled_buffer_count():
    """Return the live scheduled-video count, or None when YouTube is unknown."""
    checker = BASE_DIR / "youtube_buffer_check.py"
    started = time.monotonic()
    log("BUFFER_CHECK_STARTED=checking live YouTube scheduled-buffer count.")
    activity("publishing", "buffer_count_check", "STARTED", {"component": str(checker)})
    try:
        result = subprocess.run(
            [str(HERMES_PYTHON), str(checker)],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"BUFFER_CHECK_FAILED={type(exc).__name__}: {exc}")
        activity("publishing", "buffer_count_check", "FAILED", error=exc,
                 duration_s=time.monotonic() - started)
        return None

    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        log(f"BUFFER_CHECK_FAILED={detail[-1200:] or 'YouTube check returned an error.'}")
        activity("publishing", "buffer_count_check", "FAILED", {"exit_code": result.returncode},
                 error=safe_text(detail[-400:] if detail else "buffer check failed"),
                 duration_s=time.monotonic() - started)
        return None

    match = re.search(r"(?m)^SCHEDULED_BUFFER=(\d+)\s*$", result.stdout)
    if not match:
        log("BUFFER_CHECK_FAILED=YouTube returned no parseable scheduled-buffer count.")
        activity("publishing", "buffer_count_check", "FAILED", error="no parseable scheduled-buffer count",
                 duration_s=time.monotonic() - started)
        return None
    count = int(match.group(1))
    log(f"SCHEDULED_BUFFER={count}")
    activity("publishing", "buffer_count_check", "SUCCESS", {"scheduled_buffer": count},
             duration_s=time.monotonic() - started)
    return count


def wait_for_buffer_count():
    """Wait safely until YouTube returns a known scheduled-buffer count."""
    delay = 60
    while True:
        count = get_scheduled_buffer_count()
        if count is not None:
            return count
        log(
            f"BUFFER_FILL_PAUSED=Live buffer status is unknown; "
            f"no production until verified; retry_in={delay}s"
        )
        time.sleep(delay)
        delay = min(300, delay * 2)


def fill_buffer():
    """Stay awake and retry production until the verified target buffer is met."""
    try:
        config = json.loads(SCHEDULER_CONFIG.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log(f"BUFFER_FILL_BLOCKED=Could not read scheduler configuration: {exc}")
        return 1

    minimum_buffer = config.get("minimum_buffer", 3)
    next_day_uploads = config.get("target_uploads_per_day", 1)
    target = config.get("buffer_target", minimum_buffer + next_day_uploads)
    if (
        not isinstance(minimum_buffer, int)
        or minimum_buffer < 1
        or not isinstance(next_day_uploads, int)
        or next_day_uploads < 1
        or not isinstance(target, int)
        or target < minimum_buffer
    ):
        log(
            "BUFFER_FILL_BLOCKED=Invalid buffer target configuration: "
            f"minimum={minimum_buffer!r}, next_day_uploads={next_day_uploads!r}, "
            f"target={target!r}"
        )
        return 1
    maximum = config.get("maximum_buffer")
    if isinstance(maximum, int) and target > maximum:
        log(
            f"BUFFER_FILL_BLOCKED=Target {target} exceeds maximum_buffer {maximum}."
        )
        return 1

    count = wait_for_buffer_count()
    if count >= target:
        log(f"BUFFER_FILL_COMPLETE={count}/{target}; configured minimum already met.")
        return 0

    failures = 0
    cycle_number = 0
    log(f"BUFFER_FILL_STARTED={count}/{target}")
    while count < target:
        cycle_number += 1
        log(f"BUFFER_FILL_CYCLE={cycle_number}; current={count}; target={target}")
        cycle_ok = autonomous_cycle()
        updated_count = wait_for_buffer_count()

        if updated_count > count:
            count = updated_count
            failures = 0
            log(f"BUFFER_FILL_PROGRESS={count}/{target}; cycle_verified={cycle_ok}")
            continue

        count = updated_count
        failures += 1
        delay = min(300, 30 * (2 ** min(failures - 1, 4)))
        log(
            f"BUFFER_FILL_RETRY={failures}; no verified buffer increase; "
            f"cycle_verified={cycle_ok}; retry_in={delay}s"
        )
        time.sleep(delay)

    log(f"BUFFER_FILL_COMPLETE={count}/{target}")
    return 0


def refresh_self_learning():
    """Disabled: analytics learning updates are not part of production wakes."""
    activity("analytics", "refresh", "SKIPPED", {"reason": "automatic self-learning disabled by configuration"})
    log("Self-learning refresh disabled; existing performance records preserved.")
    return None


def load_self_learning_context():
    """Read a compact snapshot of already stored channel analytics; never refresh here."""
    path = BASE_DIR / "learning" / "performance_memory.json"
    try:
        memory = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"status": "unavailable", "reason": "no readable stored analytics"}
    if not isinstance(memory, dict):
        return {"status": "unavailable", "reason": "stored analytics has an invalid shape"}
    videos = memory.get("videos", [])
    if not isinstance(videos, list):
        videos = []
    rows = []
    for video in videos:
        if not isinstance(video, dict) or not isinstance(video.get("analytics"), dict):
            continue
        metrics = video["analytics"]
        apv = metrics.get("averageViewPercentage")
        views = metrics.get("views", video.get("views"))
        if apv is None:
            continue
        try:
            apv = float(apv)
            views = int(views or 0)
        except (TypeError, ValueError):
            continue
        rows.append({
            "title": str(video.get("title", ""))[:140],
            "views": views,
            "average_percentage_viewed": apv,
            "average_view_duration_seconds": metrics.get("averageViewDuration"),
            "engaged_views": metrics.get("engagedViews"),
            "likes": metrics.get("likes"),
            "comments": metrics.get("comments"),
            "shares": metrics.get("shares"),
        })
    rows.sort(key=lambda item: item["views"], reverse=True)
    return {
        "status": "available" if rows else "unavailable",
        "source": str(path),
        "updated_at": memory.get("updated_at"),
        "videos_with_actual_apv": len(rows),
        "videos": rows[:10],
        "viewed_vs_swiped_away": "unavailable_in_stored_analytics",
        "guidance": "Treat small samples cautiously; compare similar topics and durations; this is correlation, not causation.",
    }


def build_strategy_context(topic_result, stored_analytics, creator_intelligence=None):
    """Assemble the selected topic and title-free curated evidence for the prompt."""
    topic_decision = dict(topic_result) if isinstance(topic_result, dict) else {}
    analytics = dict(stored_analytics) if isinstance(stored_analytics, dict) else {
        "status": "unavailable",
    }
    intelligence = creator_intelligence if isinstance(creator_intelligence, dict) else {}
    clusters = intelligence.get("topic_clusters", [])
    if not isinstance(clusters, list):
        clusters = []
    # Do not pass creator titles, descriptions, captions, or scripts to the
    # generation model. Broad patterns and aggregate evidence are sufficient.
    evidence = {
        "status": intelligence.get("status", "unavailable"),
        "collected_at": intelligence.get("collected_at"),
        "source": intelligence.get("source", "approved_public_youtube_metadata"),
        "performance_semantics": intelligence.get("performance_semantics",
            "creator-relative public view evidence; not demand or a forecast"),
        "topic_patterns": [{key: cluster.get(key) for key in (
            "cluster_id", "topic_pattern", "original_angle_seed", "video_count",
            "distinct_approved_channels", "channel_ids", "median_creator_relative_percentile",
            "recent_distinct_channels_14d", "previous_distinct_channels_14d",
            "emerging_topic_signal", "confidence")}
            for cluster in clusters if isinstance(cluster, dict)][:12],
    }
    return {
        "current_cycle_topic_decision": topic_decision,
        "curated_creator_intelligence": evidence,
        "stored_youtube_analytics": analytics,
    }


def refresh_creator_intelligence():
    """Refresh only the user-approved public metadata cache; never call the script learner."""
    try:
        result = _refresh_creator_intelligence()
    except Exception as exc:
        result = {"status": "unavailable", "videos": [], "topic_clusters": [],
                  "errors": [{"error": f"{type(exc).__name__}: {str(exc)[:250]}"}]}
    research_status = str(result.get("status", "unavailable")).casefold()
    event_status = "INFO" if research_status == "unavailable" else "SUCCESS"
    activity("research", "curated_creator_metadata", event_status, {
        "research_status": research_status,
        "approved_channels": len(result.get("channels", [])),
        "videos": len(result.get("videos", [])),
        "topic_patterns": len(result.get("topic_clusters", [])),
        "collected_at": result.get("collected_at"),
        "errors": result.get("errors", [])[:5],
    })
    return result


def persist_creator_topic_learning(topic_result, intelligence):
    """Persist compact intelligence through update_learning.py's merge-only API."""
    creator_summary = {
        "observed_at": intelligence.get("collected_at"),
        "status": intelligence.get("status", "unavailable"),
        "approved_channel_count": len(intelligence.get("channels", [])),
        "observed_video_count": len(intelligence.get("videos", [])),
        "topic_clusters": [{key: cluster.get(key) for key in (
            "cluster_id", "topic_pattern", "distinct_approved_channels",
            "median_creator_relative_percentile", "recent_distinct_channels_14d",
            "previous_distinct_channels_14d", "emerging_topic_signal", "confidence")}
            for cluster in intelligence.get("topic_clusters", []) if isinstance(cluster, dict)][:20],
    }
    payload = {"creator_summary": creator_summary, "topic_summary": topic_result}
    try:
        result = subprocess.run(
            [str(HERMES_PYTHON), str(BASE_DIR / "learning" / "update_learning.py"), "--merge-only"],
            input=json.dumps(payload, ensure_ascii=False), capture_output=True, text=True,
            timeout=30, check=False,
        )
        if result.returncode:
            activity("learning", "creator_topic_merge", "FAILED",
                     {"exit_code": result.returncode, "stderr": result.stderr[-400:]},
                     error="merge-only learning persistence failed")
            log("Creator/topic learning merge failed; production selection remains available.")
            return False
        activity("learning", "creator_topic_merge", "SUCCESS",
                 {"status": intelligence.get("status"),
                  "clusters": len(creator_summary["topic_clusters"]),
                  "selected_topic": topic_result.get("selected_topic")})
        return True
    except (OSError, subprocess.TimeoutExpired) as exc:
        activity("learning", "creator_topic_merge", "FAILED", error=exc)
        log(f"Creator/topic learning merge unavailable: {type(exc).__name__}.")
        return False


def _recover_topic_research_output(response, path):
    """Persist a valid JSON handoff when the agent returns it instead of writing it."""
    path = Path(path)
    marker = re.compile(rf"(?m)^\s*RESEARCH_FILE={re.escape(str(path))}\s*$")
    marker_match = marker.search(response)
    if marker_match is None:
        return False

    required_fields = {
        "selected_topic", "plain_language_explanation", "established_findings",
        "important_caveats", "common_misconceptions", "everyday_examples",
        "useful_takeaway", "sources",
    }
    decoder = json.JSONDecoder()
    content = response[:marker_match.start()]
    for index, character in enumerate(content):
        if character != "{":
            continue
        try:
            payload, _ = decoder.raw_decode(content[index:])
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict) or not required_fields.issubset(payload):
            continue
        if any(not isinstance(payload.get(key), str) or not payload[key].strip()
               for key in required_fields - {"sources"}):
            continue
        sources = payload.get("sources")
        if not isinstance(sources, list) or not sources:
            continue
        source_fields = {"title", "publisher", "url", "claim"}
        if any(not isinstance(source, dict)
               or any(not isinstance(source.get(key), str) or not source[key].strip()
                      for key in source_fields)
               for source in sources):
            continue
        atomic_json(path, payload)
        return True
    return False


def _run_cycle_stage(stage, prompt, expected_paths=()):
    """Run one explicit creative stage and require its declared artifact handoff."""
    started = time.monotonic()
    activity("production", f"{stage}_stage", "STARTED", {"expected_outputs": [str(p) for p in expected_paths]})
    response = run_hermes(prompt)
    if response is None:
        activity("production", f"{stage}_stage", "FAILED", error=f"{stage} model stage failed")
        return None
    missing = [str(path) for path in expected_paths if not Path(path).is_file()]
    recovered = False
    if missing and stage == "topic_research" and len(expected_paths) == 1:
        recovered = _recover_topic_research_output(response, expected_paths[0])
        if recovered:
            missing = []
    if missing:
        activity("production", f"{stage}_stage", "FAILED", {"missing_outputs": missing},
                 duration_s=time.monotonic() - started,
                 error=f"{stage} stage did not create all required handoff files")
        log(f"STAGE_FAILED={stage}; missing required output(s): {', '.join(missing)}")
        return None
    activity("production", f"{stage}_stage", "SUCCESS", {
        "outputs": [str(p) for p in expected_paths], "response_chars": len(response),
        "recovered_json_handoff": recovered,
    }, duration_s=time.monotonic() - started)
    return response


def _repair_unavailable_footage(project, manifest_path):
    """Replace stale storyboard paths with verified local portrait footage."""
    clips = project.get("clips")
    missing = [
        clip for clip in clips
        if isinstance(clip, dict) and clip.get("path")
        and not Path(str(clip["path"])).is_file()
    ]
    if not missing:
        return []

    candidates = []
    for directory in (WORKSPACE / "footage", WORKSPACE / "downloaded_clips"):
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*")):
            if (not path.is_file() or not path.name.casefold().startswith("pexels_")
                    or path.suffix.lower() not in {
                ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v",
            }):
                continue
            try:
                resolved = path.resolve(strict=True)
                resolved.relative_to(WORKSPACE.resolve())
            except (OSError, ValueError):
                continue
            duration, width, height, orientation = probe_footage(resolved)
            if (duration >= 3 and width >= 720 and height >= 1280
                    and height > width and orientation in {"vertical", "portrait"}):
                candidates.append(resolved)

    if not candidates:
        raise FileNotFoundError("storyboard footage is missing and no existing vertical Pexels clips are available")

    replacements = []
    candidate_uses = {path: 0 for path in candidates}
    for clip in missing:
        original = str(clip["path"])
        replacement = min(candidates, key=lambda path: (candidate_uses[path], str(path)))
        candidate_uses[replacement] += 1
        clip["path"] = str(replacement)
        replacements.append({"missing_path": original, "replacement_path": str(replacement)})

    atomic_json(manifest_path, project)
    return replacements


def _fallback_storyboard_from_existing_footage(project, script_path, manifest_path):
    """Build a minimal storyboard from local Pexels assets when the agent omits clips."""
    candidates = []
    catalog_path = WORKSPACE / "footage_catalog.json"
    catalog_by_path = {}
    try:
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        if isinstance(catalog, dict):
            for item in catalog.values():
                if not isinstance(item, dict) or not item.get("path"):
                    continue
                try:
                    catalog_by_path[str(Path(str(item["path"])).resolve())] = item
                except (OSError, ValueError):
                    continue
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        catalog_by_path = {}

    try:
        script_text = Path(script_path).read_text(encoding="utf-8")
    except OSError:
        script_text = ""
    relevance_terms = set(re.findall(
        r"[a-z0-9]{3,}",
        f"{project.get('selected_topic', '')} {script_text}".lower(),
    ))
    seen = set()
    for directory in (WORKSPACE / "footage", WORKSPACE / "downloaded_clips"):
        if not directory.is_dir():
            continue
        for path in directory.rglob("*"):
            if (not path.is_file() or not path.name.casefold().startswith("pexels_")
                    or path.suffix.lower() not in {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}):
                continue
            try:
                resolved = path.resolve(strict=True)
                resolved.relative_to(WORKSPACE.resolve())
                if str(resolved) in seen:
                    continue
                duration, width, height, orientation = probe_footage(resolved)
            except (OSError, ValueError, TypeError, subprocess.SubprocessError):
                continue
            if (duration < 3 or width < 720 or height < 1280 or height <= width
                    or orientation not in {"vertical", "portrait"}):
                continue
            seen.add(str(resolved))
            metadata = catalog_by_path.get(str(resolved), {})
            tags = metadata.get("tags", []) if isinstance(metadata, dict) else []
            searchable = " ".join([
                resolved.name,
                str(metadata.get("description", "")) if isinstance(metadata, dict) else "",
                " ".join(str(tag) for tag in tags) if isinstance(tags, list) else "",
            ]).lower()
            relevance = sum(term in searchable for term in relevance_terms)
            use_count = int(metadata.get("use_count", 0) or 0) if isinstance(metadata, dict) else 0
            candidates.append((relevance, use_count, str(resolved), resolved, float(duration), tags))

    if not candidates:
        raise FileNotFoundError("no usable existing local Pexels footage is available for storyboard fallback")
    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    selected = candidates[:min(5, len(candidates))]
    roles = ("hook", "explanation", "example", "payoff", "conclusion")
    clips = []
    topic = str(project.get("selected_topic") or "the selected topic").strip()
    for index, (_, _, _, path, duration, tags) in enumerate(selected):
        tag_text = ", ".join(str(tag).strip() for tag in tags[:4] if str(tag).strip()) if isinstance(tags, list) else ""
        scene = tag_text or f"Existing footage supporting {topic}"
        clips.append({
            "path": str(path),
            "duration": min(max(duration, 3.0), 8.0),
            "scene": scene,
            "visual_role": roles[min(index, len(roles) - 1)],
            "shot_type": "medium",
            "motion": "slow_push",
            "reframe": "center",
            "zoom": 1.0,
            "transition": "cut" if index == 0 else "crossfade",
            "caption": scene[:48],
            "caption_style": "normal",
            "emphasis": index == 0,
        })
    project["clips"] = clips
    atomic_json(manifest_path, project)
    return [clip["path"] for clip in clips]


def _validate_rendered_duration(path, *, max_duration_s=MAX_MUSIC_VIDEO_DURATION_SECONDS):
    duration_s, _, _, _ = probe_footage(path)
    if duration_s <= 0:
        raise ValueError("could not determine rendered video duration")
    if duration_s < MIN_MUSIC_VIDEO_DURATION_SECONDS:
        raise ValueError(
            f"rendered video is {duration_s:.3f}s; it must be at least "
            f"{MIN_MUSIC_VIDEO_DURATION_SECONDS:.1f}s"
        )
    if duration_s > max_duration_s:
        raise ValueError(
            f"rendered video is {duration_s:.3f}s; maximum is {max_duration_s:.1f}s"
        )
    return duration_s


def _spoken_word_count(text):
    return len(re.findall(r"[\w]+(?:['’][\w]+)*", str(text or ""), flags=re.UNICODE))


def _load_content_strategy(strategy_path):
    strategy = json.loads(Path(strategy_path).read_text(encoding="utf-8"))
    if not isinstance(strategy, dict):
        raise ValueError("content strategy must be a JSON object")
    selected_hook = str(strategy.get("selected_hook") or "").strip()
    if not selected_hook:
        raise ValueError("content strategy is missing selected_hook")
    return strategy, selected_hook


def _enforce_rap_script(script_path, strategy_path):
    """Require four short lyric bars that fit the 12-second Agnes performance."""
    script_path = Path(script_path)
    try:
        strategy = json.loads(Path(strategy_path).read_text(encoding="utf-8"))
        selected_hook = str(strategy.get("selected_hook") or "").strip()
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        selected_hook = ""
    for attempt in range(3):
        try:
            script = script_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            activity("production", "rap_lyrics_guard", "FAILED", error=exc)
            return False
        lines = [line.strip() for line in script.splitlines() if line.strip()]
        word_count = _spoken_word_count(script)
        line_word_counts = [_spoken_word_count(line) for line in lines]
        if (len(lines) == RAP_LYRIC_LINE_COUNT
                and lines[0] == selected_hook
                and all(MIN_RAP_WORDS_PER_LINE <= count <= MAX_RAP_WORDS_PER_LINE
                        for count in line_word_counts)
                and MIN_RAP_WORDS <= word_count <= MAX_RAP_WORDS):
            activity("production", "rap_lyrics_guard", "SUCCESS", {
                "lyric_lines": len(lines), "words": word_count,
                "words_per_line": line_word_counts,
                "maximum_words": MAX_RAP_WORDS,
            })
            return True
        if attempt == 2:
            activity("production", "rap_lyrics_guard", "FAILED", {
                "lyric_lines": len(lines), "words": word_count,
                "words_per_line": line_word_counts, "maximum_words": MAX_RAP_WORDS,
            }, error="lyrics did not meet the four-line performance limit after two rewrites")
            log("STAGE_FAILED=scriptwriting; lyrics must be four lines of 8–10 words each, "
                "starting with the selected hook")
            return False
        rewrite_prompt = f"""
RAP LYRIC LENGTH CORRECTION — attempt {attempt + 1} of 2
Rewrite the original rap lyrics at exactly {script_path}. Output exactly four lyric lines, with
8–10 spoken words on each line and no more than {MAX_RAP_WORDS} words total. Keep the selected hook
as the exact first line: {selected_hook} Make the lyrics playful, rhythmic, and entertaining rather
than explanatory. Give the four lines a shared-team journey arc: early grind, shared effort,
momentum, earned win. Write the lines so rapper one can open, rapper two can answer with a substantial
bar, rapper one can switch flow, and both can land the final payoff together. Plan clear contrasting
cadences (steady, half-time, quick syncopated, united finish). Do not add a title, stage directions,
extra lines, facts, or spoken intro/outro. Do not modify any other artifact. The current file has
{len(lines)} lines and {word_count} words.
"""
        if _run_cycle_stage(f"rap_lyrics_correction_{attempt + 1}", rewrite_prompt,
                            [script_path]) is None:
            activity("production", "rap_lyrics_guard", "FAILED", {
                "lyric_lines": len(lines), "words": word_count,
            }, error="rap lyric correction stage failed")
            return False
    return False


def _generate_cycle_narration(script_path, narration_path, strategy_path):
    """Generate canonical narration between 12 and 15 seconds, correcting measured timing."""
    timings_path = Path(str(narration_path) + ".timings.json")
    source_path = Path(str(narration_path) + ".source.json")
    try:
        strategy = json.loads(Path(strategy_path).read_text(encoding="utf-8"))
        selected_hook = str(strategy.get("selected_hook") or "").strip()
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        selected_hook = ""

    max_attempts = 4
    for attempt in range(max_attempts):
        activity("production", "narration_generation", "STARTED", {
            "script": str(script_path), "attempt": attempt + 1, "max_attempts": max_attempts,
        })
        command = [str(HERMES_PYTHON), str(BASE_DIR / "production" / "edge_tts_narration.py"),
                   str(script_path), str(narration_path)]
        try:
            result = subprocess.run(command, cwd=BASE_DIR, capture_output=True, text=True,
                                    check=False, timeout=300)
        except (OSError, subprocess.SubprocessError) as exc:
            if attempt + 1 < max_attempts:
                delay = min(120, 30 * (attempt + 1))
                activity("production", "narration_generation", "WARNING", {
                    "attempt": attempt + 1, "max_attempts": max_attempts,
                    "retry_delay_s": delay,
                }, error=f"transient Edge TTS process failure: {type(exc).__name__}: {exc}")
                log(f"NARRATION_RETRY=process attempt={attempt + 1}/{max_attempts}; delay={delay}s; "
                    f"error={type(exc).__name__}")
                time.sleep(delay)
                continue
            activity("production", "narration_generation", "FAILED", {
                "attempt": attempt + 1, "max_attempts": max_attempts,
            }, error=exc)
            return None
        if result.stdout:
            log(result.stdout.strip()[-1200:])
        if result.returncode != 0:
            if result.stderr:
                log(result.stderr.strip()[-1200:])
            detail = (result.stderr or "") + "\n" + (result.stdout or "")
            transient = any(token in detail.casefold() for token in (
                "429", "wsserverhandshakeerror", "clienterror", "server disconnected",
                "temporarily unavailable", "connection reset", "timed out",
            ))
            if transient and attempt + 1 < max_attempts:
                delay = min(120, 30 * (attempt + 1))
                activity("production", "narration_generation", "WARNING", {
                    "exit_code": result.returncode, "attempt": attempt + 1,
                    "max_attempts": max_attempts, "retry_delay_s": delay,
                    "retryable": True,
                }, error="transient canonical Edge TTS provider failure")
                log(f"NARRATION_RETRY=provider attempt={attempt + 1}/{max_attempts}; "
                    f"delay={delay}s; status={'429' if '429' in detail else 'transient'}")
                time.sleep(delay)
                continue
            activity("production", "narration_generation", "FAILED", {
                "exit_code": result.returncode, "attempt": attempt + 1,
                "max_attempts": max_attempts, "retryable": transient,
            }, error="canonical Edge TTS narration generation failed")
            return None
        if not narration_path.is_file() or not timings_path.is_file() or not source_path.is_file():
            activity("production", "narration_generation", "FAILED", {
                "attempt": attempt + 1,
            }, error="canonical narration metadata is incomplete")
            return None
        last_error = None
        try:
            timing = json.loads(timings_path.read_text(encoding="utf-8"))
            duration = float(timing.get("audio_duration_s") or 0)
            if duration <= 0:
                raise ValueError("narration duration must be positive")
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            duration = None
            last_error = exc
        if duration is not None and MIN_NARRATION_DURATION_SECONDS <= duration < MAX_NARRATION_DURATION_SECONDS:
            activity("production", "narration_duration_guard", "SUCCESS", {
                "duration_s": duration,
                "minimum_duration_s_inclusive": MIN_NARRATION_DURATION_SECONDS,
                "maximum_duration_s_exclusive": MAX_NARRATION_DURATION_SECONDS,
            })
            activity("production", "narration_generation", "SUCCESS", {
                "narration": str(narration_path), "timings": str(timings_path),
                "source": str(source_path), "attempt": attempt + 1,
            })
            return duration
        if duration is not None:
            last_error = ValueError(
                f"narration is {duration:.3f}s; required range is "
                f"{MIN_NARRATION_DURATION_SECONDS:.1f}s to under "
                f"{MAX_NARRATION_DURATION_SECONDS:.1f}s"
            )

        activity("production", "narration_duration_guard", "WARNING", {
            "minimum_duration_s_inclusive": MIN_NARRATION_DURATION_SECONDS,
            "maximum_duration_s_exclusive": MAX_NARRATION_DURATION_SECONDS,
            "attempt": attempt + 1,
        }, error=last_error)
        if duration is None:
            activity("production", "narration_generation", "FAILED", {
                "attempt": attempt + 1,
            }, error="narration timing evidence is invalid; cannot measure duration")
            return None
        if attempt + 1 == max_attempts:
            activity("production", "narration_generation", "FAILED", {
                "attempt": attempt + 1,
            }, error="narration remained outside the 12–15 second target after script corrections")
            log(
                "STAGE_FAILED=narration; duration must be at least "
                f"{MIN_NARRATION_DURATION_SECONDS:.1f}s and under "
                f"{MAX_NARRATION_DURATION_SECONDS:.1f}s"
            )
            return None

        current_words = _spoken_word_count(Path(script_path).read_text(encoding="utf-8").strip())
        if duration < MIN_NARRATION_DURATION_SECONDS:
            target_words = min(
                MAX_NARRATION_WORDS,
                max(MIN_NARRATION_WORDS + 1,
                    math.ceil(current_words * 12.5 / max(duration, 0.1))),
            )
            minimum_words = max(MIN_NARRATION_WORDS, target_words - 3)
            correction_instruction = (
                f"Expand the script to between {minimum_words} and {target_words} spoken words. "
                "Add one useful, factual example or clarify the payoff; do not add filler."
            )
        else:
            target_words = max(
                MIN_NARRATION_WORDS,
                min(MAX_NARRATION_WORDS - 1,
                    math.floor(current_words * 14.0 / duration)),
            )
            minimum_words = None
            correction_instruction = (
                f"Condense the script to no more than {target_words} spoken words while "
                "preserving the key fact, caveat, and payoff."
            )
        correction_prompt = f"""
NARRATION DURATION CORRECTION — attempt {attempt + 1} of {max_attempts - 1}
Read the research at {Path(strategy_path).parent / 'topic_research.json'} and strategy at
{strategy_path}. Rewrite the spoken narration at exactly {script_path}. {correction_instruction}
The prior canonical Edge TTS narration measured {duration:.3f} seconds; the new narration must be
at least {MIN_NARRATION_DURATION_SECONDS:.1f} seconds and under {MAX_NARRATION_DURATION_SECONDS:.1f}
seconds when synthesized. Keep this exact selected hook as the
opening words: {selected_hook}
Keep one key factual point, its essential caveat, and a clear payoff.
Output only spoken narration in the script file; do not modify any other cycle files.
"""
        if _run_cycle_stage(f"narration_duration_correction_{attempt + 1}", correction_prompt,
                            [script_path]) is None:
            activity("production", "narration_generation", "FAILED", {
                "attempt": attempt + 1,
            }, error="script correction for narration duration failed")
            return None
        corrected_script = script_path.read_text(encoding="utf-8").strip()
        corrected_words = _spoken_word_count(corrected_script)
        if (corrected_words > target_words
                or (minimum_words is not None and corrected_words < minimum_words)):
            activity("production", "narration_script_correction", "WARNING", {
                "spoken_words": corrected_words,
                "minimum_spoken_words": minimum_words,
                "maximum_spoken_words": target_words,
            }, error="corrected narration missed the requested word range; remeasuring next attempt")
    return None


def _fallback_agnes_prompt(selected_topic, selected_hook, script):
    """Create a compact fixed-stage Agnes rap prompt if prompt generation fails."""
    lyrics = "\n".join(line.strip() for line in str(script).splitlines() if line.strip())
    character_names = random.sample((
        "Meso", "Leo", "Zaylora", "Nyxen", "Kaelix", "Veyra", "Solstice",
        "Elowen", "Kairo", "Ariax", "Zephyr", "Luxor", "Azura", "Onyx",
    ), 2)
    stage_name = random.choice((
        "Neon Crown Arena", "Velvet Voltage Stage", "Starlight Dome",
        "Obsidian Hall", "Goldline Coliseum", "Skyfire Arena",
    ))
    return f"""FORMAT: Exactly 12 seconds, vertical 9:16, 720p, polished stylized 3D animation. One coordinated two-person rap performance; no scene intro, outro, montage, or scene change. The first 4 seconds are instrumental only.
STYLE: Premium expressive 3D animation, punchy music-video energy, readable faces and gestures, bold charcoal, indigo, magenta, and cyan lighting, with the scale and excitement of a packed live show.
RECURRING STAGE AND CHARACTERS: TITLE IDENTITIES: Character 1: {character_names[0]}; Character 2: {character_names[1]}; Venue: {stage_name}. Reuse the recognizable stage layout: dark charcoal floor, indigo backdrop, one warm overhead spotlight, magenta/cyan side lights, a huge packed audience, and two standing microphones. The left adult animated rapper is {character_names[0]}; the right adult animated rapper is {character_names[1]}. These are character identities for the title only; do not speak or display their names. They are longtime teammates who built their craft together, faced early setbacks, kept practicing, and earned this moment side by side. They face each other across the stage, trading confident, supportive energy. Keep stage layout and lighting consistent.
12-SECOND PERFORMANCE: Play the original beat alone for the first 4 seconds: no vocals, rapping, singing, ad-libs, or lip-syncing. Start with a high, wide aerial drone-style view from the back of the huge audience; fly smoothly forward above the crowd toward the distant stage, arriving at a clear view of both still characters by 4 seconds. At 4 seconds, both characters begin the supplied lyrics, performed exactly and in order with clear lip sync: line 1 by the left rapper; line 2 handed to the right rapper in a distinct voice; line 3 by the left rapper with a quick-flow burst; line 4 shared by both as a confident team finish, tightly together or in brief call-and-response using only the supplied words. Both rappers must audibly rap after the intro. Let the lyrics evoke their shared journey from early grind and setbacks to this earned stage moment. Give each line a distinct pocket: steady and punchy, laid-back half-time, quick syncopated double-time, then a strong united finish. Fit the four lines into the remaining 8 seconds with brief breath spaces; avoid a flat, same-speed delivery throughout. Do not add words, ad-libs, dialogue, or repeat a line:
{lyrics}
Both voices should sound like skilled, charismatic rappers with crisp diction, pocket control, internal rhyme, confident breath support, and complementary tone—not a monotone read or an imitation of a real artist. Finish the last lyric by 11.5 seconds and let the beat land before the 12-second end. Topic inspiration only: {selected_topic}. Do not turn the lyrics into an explanation or lesson.
AUDIO: Include a punchy, fully original 2000s boom-bap-inspired hip-hop beat in the generated video's native audio: dusty restrained drums, deep kick, crisp snare, lightly swung hi-hats, and warm rounded bass. Let the first 4 seconds establish the groove instrumentally, with no vocals. At 4 seconds bring in the rappers over the same beat; keep both voices clear and shape the remaining 8 seconds with brief fills and dynamic accents. Use broad genre traits only. Do not recreate or imitate “Corner Store Talk” or any existing recording, melody, sample, arrangement, or artist; use no copyrighted lyrics.
CAMERA AND LIGHT: Open with the smooth aerial push from the back of the huge audience toward the stage during the instrumental 4 seconds. At vocal entry, continue into dynamic readable medium and close shots of each rapper during handoffs, then finish with both together and audience energy visible. Keep stage geography coherent, movement smooth, and faces in the vertical safe area; do not stay on a static front-facing stage shot.
EXCLUSIONS: No captions, text, logos, watermarks, external narration, stock footage, Pexels, or added music track. The supplied four lines are the only words spoken or sung."""


def _try_agnes_music_video(common, *, selected_topic, research_path, strategy_path,
                           script_path, manifest_path, output_path):
    prompt_path = manifest_path.parent / "agnes_video_prompt.txt"
    try:
        strategy = json.loads(Path(strategy_path).read_text(encoding="utf-8"))
        selected_hook = str(strategy.get("selected_hook") or "").strip()
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        selected_hook = ""
    if not selected_hook:
        activity("production", "agnes_video_generation", "WARNING", {
            "fallback": "none",
        }, error="selected rap opener is unavailable")
        return False
    prompt_request = common + f"""
STAGE 4A — AGNES RAP MUSIC-VIDEO PROMPT
Read {research_path}, {strategy_path}, and the four lyric lines in {script_path}. Write a concrete,
production-ready Agnes prompt for the selected entertainment concept {selected_topic}. The lyrics
are the only spoken/sung words and must be performed exactly as written. Make the finished video
entertainment-first; do not add educational narration or teach a lesson, or add factual narration.

Write a structured prompt with exactly these sections: FORMAT, STYLE, RECURRING STAGE AND
CHARACTERS, 12-SECOND PERFORMANCE, CAMERA AND LIGHT, AUDIO, EXCLUSIONS. It must demand an exactly
12-second, 720p, vertical 9:16 animated music video. Use a consistent recognizable stage layout:
dark charcoal floor, indigo backdrop, warm overhead spotlight, magenta/cyan side lights, a huge
packed audience, and two standing microphones. Invent a fresh venue/stage name each cycle while keeping
the visual layout recognizable. The two adult performers are teammates with a shared
journey: early grind and setbacks, practice, then earning the stage together. Invent two stylish, memorable
character names and one original venue/stage name for this video, and state them in the RECURRING STAGE
AND CHARACTERS section in exactly this format: TITLE IDENTITIES: Character 1: [name]; Character 2:
[name]; Venue: [venue]. The metadata stage will reuse these exact identities. Names are title identities
only; do not speak or display names. Give them fixed, clearly
different vocal roles: the left character delivers a low, rich deep voice as the lead rapper; the right
character sings in a soft, warm, gentle melodic voice. Assign line 1 to the left character's deep rap,
line 2 to the right character's soft singing, line 3 back to the left character's deep rap, and line 4
to both, with the rapper leading and the singer adding a soft harmony or response. Use only the exact
supplied lyric words; neither character is silent. Keep
stage layout, lighting, and character positions consistent.

Play the original beat instrumentally for the first 4 seconds, with both characters visible but no
singing, rapping, ad-libs, or lip-sync. At exactly 4 seconds the rapper begins line 1. During the singer's
line, briefly soften and thin the beat with lighter percussion and reduced bass so her gentle melodic voice comes
forward; return to the main groove for the rapper's next line and shared finish. Fit the exact four
lyric lines (8–10 spoken words per line, 32–40 total) into the remaining 8 seconds with clear delivery and
matching lip sync. Shape the lines as a shared rise from the grind to an earned win. Give each bar
its own pocket: deep, steady rap; soft melodic singing over the lighter beat; quick syncopated deep-rap
burst; then a strong united finish. Add brief breath spaces and dynamic accents. Make the rapper's low
voice and the singer's soft tone clearly distinct; no monotone delivery or real-artist imitation. Complete the
lyrics by 11.5 seconds and leave only a brief beat finish. Do not add a spoken intro, outro, ad-libs,
repeated lyrics, or extra dialogue. Create an original beat only, with broad dusty 2000s boom-bap traits;
do not recreate, sample, or imitate the referenced “Corner Store Talk” recording or any known song, melody,
artist imitation, or copyrighted lyrics. Use a strong kick and snare/clap, syncopated hi-hats,
rounded bass, dynamic accents, and short fills. No post-clip voice-over, Pexels, stock footage, or
separate sound track.

Open on a high aerial drone-style view from the back of the huge packed audience and fly smoothly toward
the stage during the first 4 instrumental seconds. Arrive at the performers as vocals start, then use
moving medium and close shots that follow vocal handoffs; finish with both rappers and audience energy in
view. Use polished stylized 3D characters and expressive gestures. Do not use a static front-stage view.
No captions, text, logos, or watermarks.
Return only the finished prompt, under 350 words. Save it at exactly {prompt_path}; do not edit the
manifest or generate video in this prompt stage. End with AGNES_PROMPT_FILE={prompt_path}.
"""
    prompt_issue = None
    if _run_cycle_stage("agnes_video_prompt", prompt_request, [prompt_path]) is None:
        prompt_issue = "prompt stage failed"
    try:
        prompt = prompt_path.read_text(encoding="utf-8").strip() if prompt_issue is None else ""
    except OSError as exc:
        prompt = ""
        prompt_issue = f"could not read generated prompt: {type(exc).__name__}"
    if not prompt and prompt_issue is None:
        prompt_issue = "generated prompt file was empty"
    elif len(prompt) > 4000:
        prompt_issue = f"generated prompt was {len(prompt)} characters; Agnes limit is 4000"
    elif prompt and any(section not in prompt.casefold() for section in (
            "format", "style", "recurring stage and characters", "12-second performance",
            "camera and light", "audio", "exclusions")):
        prompt_issue = "generated prompt omitted one or more required sections"
    elif prompt and not re.search(
            r"TITLE IDENTITIES:\s*Character 1:\s*[^;\n]+;\s*Character 2:\s*[^;\n]+;\s*Venue:\s*[^\n]+",
            prompt, re.IGNORECASE):
        prompt_issue = "generated prompt omitted the explicit character and venue identities"
    if prompt_issue:
        original_prompt_chars = len(prompt)
        script = Path(script_path).read_text(encoding="utf-8").strip()
        prompt = _fallback_agnes_prompt(selected_topic, selected_hook, script)
        try:
            prompt_path.write_text(prompt + "\n", encoding="utf-8")
        except OSError as exc:
            activity("production", "agnes_video_generation", "WARNING", {
                "fallback": "none", "prompt_chars": len(prompt),
            }, error=f"could not save compact prompt: {type(exc).__name__}: {exc}")
            return False
        activity("production", "agnes_video_generation", "WARNING", {
            "fallback": "structured_prompt_template", "prompt_chars": len(prompt),
            "original_prompt_chars": original_prompt_chars,
        }, error=prompt_issue)
        log(f"AGNES_PROMPT_FALLBACK=structured_template; reason={prompt_issue}; "
            f"prompt_chars={len(prompt)}")

    generated_video_path = manifest_path.parent / "agnes_source.mp4"
    activity("production", "agnes_video_generation", "STARTED", {
        "provider": "Agnes AI", "model": "agnes-video-2.5-flash",
        "duration_s": 12, "aspect_ratio": "9:16",
        "visual_style": "recurring-stage stylized 3D rap music video",
    })
    try:
        generation_request = common + f"""
STAGE 4B — GENERATE THE COMPLETE AGNES RAP MUSIC VIDEO
Use the preceding structured prompt unchanged:
<agnes_visual_prompt>
{prompt}
</agnes_visual_prompt>

Invoke the agnes_video_generator tool exactly once with that complete prompt unchanged and
output_path exactly {generated_video_path}. The result is the entire finished video: exactly 12
seconds, vertical 9:16, with both teammate rappers performing the supplied lyrics as a coordinated
duet and an original beat in the native audio. Ensure rapper two has a memorable, substantial verse
moment, use varied cadence pockets and energy changes, and end with a united team payoff. Do not add
post-clip narration, stock footage, a separate soundtrack, captions, or on-screen text. Do not call
another video service, generate or edit a substitute clip, or modify any other cycle files. Wait
for the tool result and report its video_path. End with
AGNES_VIDEO_FILE={generated_video_path}.
"""
        result = run_hermes(generation_request, required_tool="agnes_video_generator")
        if not result or not generated_video_path.is_file():
            detail = agent_runtime.LAST_AGENT_ERROR or "Agnes tool returned no video"
            raise RuntimeError(f"Hermes Agnes video generator failed: {detail}")
        from production.agnes_video import AgnesGenerationError

        duration, width, height, orientation = probe_footage(generated_video_path)
        if (duration < 11.5 or duration > 13
                or width < 720 or height < 1280 or orientation != "vertical"):
            raise AgnesGenerationError(
                "Agnes video duration or portrait-resolution validation failed"
            )
        audio_probe = subprocess.run([
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=index", "-of", "json", str(generated_video_path),
        ], cwd=BASE_DIR, capture_output=True, text=True, check=False, timeout=30)
        if (audio_probe.returncode != 0
                or not json.loads(audio_probe.stdout or "{}").get("streams")):
            raise AgnesGenerationError("Agnes output has no native rap-and-beat audio track")
        agnes_segment_duration = duration
        clips = [{
            "path": str(generated_video_path.resolve()),
            "duration": agnes_segment_duration,
            "scene": "Agnes-generated rap music video",
            "narration_text": "",
            "visual_role": "agnes_rap_music_video",
            "shot_type": "cinematic",
            "motion": "static",
            "reframe": "center",
            "zoom": 1.0,
            "transition": "cut",
            "caption": "",
            "caption_y_fraction": 0.64,
            "caption_style": "normal",
            "emphasis": False,
        }]
        project = json.loads(manifest_path.read_text(encoding="utf-8"))
        project["production_format"] = "agnes_rap_music_video"
        project["script_path"] = str(Path(script_path).resolve())
        project["narration"] = None
        project["music"] = None
        project["audio_plan"] = {
            "audio_source": "agnes_native",
            "music_intent": {"mood": "energetic hip-hop", "energy": 0.9},
        }
        project["output"] = str(Path(output_path).resolve())
        project["clips"] = clips
        project["visual_generation"] = {
            "provider": "Agnes AI",
            "model": "agnes-video-2.5-flash",
            "prompt_file": str(prompt_path),
            "source_video": str(generated_video_path.resolve()),
            "source_duration_s": duration,
            "agnes_segment_duration_s": agnes_segment_duration,
            "native_audio_preserved": True,
            "stage": "recurring_two_rapper_stage",
        }
        atomic_json(manifest_path, project)
    except (OSError, ValueError, TypeError, json.JSONDecodeError, subprocess.SubprocessError) as exc:
        generated_video_path.unlink(missing_ok=True)
        activity("production", "agnes_video_generation", "FAILED", {
            "fallback": "none",
        }, error=f"{type(exc).__name__}: {exc}")
        log(f"AGNES_VIDEO=FAILED; no Pexels or storyboard fallback ({type(exc).__name__}: {exc})")
        return False
    except (RuntimeError, ImportError) as exc:
        generated_video_path.unlink(missing_ok=True)
        activity("production", "agnes_video_generation", "FAILED", {
            "fallback": "none",
        }, error=f"{type(exc).__name__}: {exc}")
        log(f"AGNES_VIDEO=FAILED; no Pexels or storyboard fallback ({type(exc).__name__}: {exc})")
        return False

    activity("production", "agnes_video_generation", "SUCCESS", {
        "provider": "Agnes AI",
        "source_video": str(generated_video_path),
        "duration_s": duration,
        "resolution": f"{width}x{height}",
        "native_audio_preserved": True,
    })
    log("AGNES_VIDEO=SUCCESS; using Agnes-generated 12-second rap video and native beat")
    return True


def _search_existing_vertical_pexels(query):
    """Select a downloaded Pexels portrait clip without contacting a downloader."""
    result = subprocess.run([
        str(HERMES_PYTHON), str(BASE_DIR / "production" / "footage_search.py"), *query.split(),
    ], cwd=BASE_DIR, capture_output=True, text=True, check=False, timeout=90)
    output = result.stdout or ""
    if output:
        log("LOCAL_PEXELS_SEARCH=" + output.strip()[-1400:])
    candidates = []
    for line in output.splitlines():
        match = re.search(r"(?:^|\|\s*)path=(.+?)\s*$", line)
        if match:
            candidates.append(Path(match.group(1).strip()))
    for path in candidates:
        try:
            resolved = path.resolve(strict=True)
            duration, width, height, orientation = probe_footage(resolved)
        except (OSError, ValueError, TypeError):
            continue
        if (resolved.is_file() and resolved.name.casefold().startswith("pexels_")
                and duration >= 2 and width >= 720 and height >= 1280
                and orientation in {"vertical", "portrait"}):
            return resolved
    return None


def _append_agnes_pexels_tail(*, selected_topic, script_path, narration_timings_path,
                              narration_duration_s, manifest_path):
    """Create the post-Agnes Pexels scene for the complete delayed voice-over."""
    try:
        project = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        clips = project.get("clips")
        visual = project.get("visual_generation") or {}
        if (visual.get("provider") != "Agnes AI" or not isinstance(clips, list)
                or not clips or clips[0].get("visual_role") != "generated_short_story"):
            return True
        agnes_duration = float(visual.get("agnes_segment_duration_s") or 12.0)
        script = Path(script_path).read_text(encoding="utf-8").strip()
        token_matches = list(re.finditer(r"[\w]+(?:['’][\w]+)*", script, flags=re.UNICODE))
        timing_data = json.loads(Path(narration_timings_path).read_text(encoding="utf-8"))
        timed_tokens = []
        for boundary in timing_data.get("word_boundaries", []):
            boundary_tokens = re.findall(
                r"[\w]+(?:['’][\w]+)*", str(boundary.get("text", "")), flags=re.UNICODE,
            )
            timed_tokens.extend((token, float(boundary.get("start_s", 0)),
                                 float(boundary.get("end_s", 0)))
                                for token in boundary_tokens)
        if (len(timed_tokens) != len(token_matches)
                or [token.casefold() for token, _, _ in timed_tokens]
                != [match.group(0).casefold() for match in token_matches]):
            raise ValueError("narration timings do not align with the full script")

        if not timed_tokens or not token_matches:
            raise ValueError("canonical narration has no timed spoken words")
        tail_phrase = script
        tail_duration = narration_duration_s
        activity("production", "agnes_pexels_tail", "STARTED", {
            "agnes_duration_s": round(agnes_duration, 3),
            "delayed_voiceover_s": round(tail_duration, 3),
            "voiceover_words": len(token_matches),
        })
        query = " ".join(f"{selected_topic} {tail_phrase}".split()[:14])
        pexels_path = _search_existing_vertical_pexels("drone aerial landscape nature")
        if pexels_path is None:
            log("LOCAL_PEXELS_DRONE_NOT_FOUND=true; trying existing topic-matched vertical clips")
            pexels_path = _search_existing_vertical_pexels(query)
        if pexels_path is None:
            raise FileNotFoundError("no existing vertical Pexels clip matched the drone or topic search")
        pexels_duration, width, height, orientation = probe_footage(pexels_path)
        if (not pexels_path.is_file() or pexels_duration < 2
                or width < 720 or height < 1280 or orientation != "vertical"):
            raise ValueError("Pexels continuation failed portrait-video validation")

        clips[0]["narration_text"] = ""
        clips[0]["narration_passage_locked"] = True
        clips[0]["visual_only"] = True
        clips[0]["narration_weight_s"] = agnes_duration
        clips[0]["timeline_start_s"] = 0.0
        clips[0]["timeline_end_s"] = agnes_duration
        clips.append({
            "path": str(pexels_path),
            "duration": pexels_duration,
            "narration_weight_s": tail_duration,
            "narration_passage_locked": True,
            "scene": "Cinematic Pexels narration after Agnes",
            "narration_text": tail_phrase,
            "visual_role": "pexels_narration_tail",
            "loop_source": True,
            "shot_type": "medium_shot",
            "motion": "slow_push",
            "reframe": "center",
            "zoom": 1.0,
            "transition": "cut",
            "caption": "",
            "timeline_start_s": agnes_duration,
            "timeline_end_s": round(agnes_duration + tail_duration, 3),
            "caption_y_fraction": 0.64,
            "caption_style": "normal",
            "emphasis": False,
        })
        visual.update({"tail_provider": "Pexels", "tail_video": str(pexels_path),
                       "tail_duration_s": round(tail_duration, 3),
                       "narration_start_s": agnes_duration})
        project["visual_generation"] = visual
        project["clips"] = clips
        project["narration_start_offset_s"] = agnes_duration
        atomic_json(manifest_path, project)
        activity("production", "agnes_pexels_tail", "SUCCESS", {
            "path": str(pexels_path),
            "after_s": round(agnes_duration, 3),
            "delayed_voiceover_s": round(tail_duration, 3),
            "voiceover_words": len(token_matches),
        })
        log(f"AGNES_PEXELS_TAIL=SUCCESS; narrator_starts_s={agnes_duration:.3f}; voiceover_s={tail_duration:.3f}")
        return True
    except (OSError, ValueError, TypeError, json.JSONDecodeError,
            subprocess.SubprocessError, RuntimeError) as exc:
        try:
            failed_project = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
            if (failed_project.get("visual_generation") or {}).get("provider") == "Agnes AI":
                failed_project["clips"] = []
                failed_project.pop("visual_generation", None)
                failed_project.pop("narration_start_offset_s", None)
                atomic_json(manifest_path, failed_project)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
        activity("production", "agnes_pexels_tail", "FAILED", {
            "fallback": "visual_storyboard",
        }, error=f"{type(exc).__name__}: {exc}")
        log(f"AGNES_PEXELS_TAIL=FAILED; using visual storyboard ({type(exc).__name__}: {exc})")
        return False


def _make_agnes_narration_continuation(*, script_path, strategy_path, narration_path,
                                       full_duration_s, manifest_path):
    """Replace full-script TTS with only the text after Agnes's exact spoken hook."""
    cycle_dir = Path(manifest_path).parent.resolve()
    script_path = Path(script_path).resolve(strict=True)
    narration_path = Path(narration_path).resolve(strict=True)
    timings_path = Path(str(narration_path) + ".timings.json")
    source_path = Path(str(narration_path) + ".source.json")
    strategy = json.loads(Path(strategy_path).read_text(encoding="utf-8"))
    hook = str(strategy.get("selected_hook") or "").strip()
    script = script_path.read_text(encoding="utf-8").strip()
    script_words = list(re.finditer(r"[\w]+(?:['’][\w]+)*", script, flags=re.UNICODE))
    hook_words = list(re.finditer(r"[\w]+(?:['’][\w]+)*", hook, flags=re.UNICODE))
    if not hook_words or len(script_words) <= len(hook_words):
        raise ValueError("selected hook cannot be split from a non-empty narration continuation")
    if ([item.group(0).casefold() for item in script_words[:len(hook_words)]]
            != [item.group(0).casefold() for item in hook_words]):
        raise ValueError("the canonical script does not begin with the exact selected hook")

    original_timings = json.loads(timings_path.read_text(encoding="utf-8"))
    timed_tokens = []
    for boundary in original_timings.get("word_boundaries", []):
        words = re.findall(r"[\w]+(?:['’][\w]+)*", str(boundary.get("text", "")), flags=re.UNICODE)
        timed_tokens.extend((word, float(boundary.get("end_s", 0))) for word in words)
    if ([word.casefold() for word, _ in timed_tokens]
            != [item.group(0).casefold() for item in script_words]):
        raise ValueError("full narration timings do not align to the canonical script")
    hook_end_s = max(end for _, end in timed_tokens[:len(hook_words)])
    continuation = script[script_words[len(hook_words) - 1].end():].lstrip(" \t,;:.?!—–-…\n")
    continuation_path = cycle_dir / "narration_continuation.txt"
    if continuation_path.parent != cycle_dir or _spoken_word_count(continuation) < 20:
        raise ValueError("remaining script is too short for a distinct Agnes narration continuation")
    continuation_path.write_text(continuation + "\n", encoding="utf-8")

    with tempfile.TemporaryDirectory(prefix="agnes-narration-", dir=cycle_dir) as backup_dir:
        backups = []
        for path in (narration_path, timings_path, source_path):
            backup = Path(backup_dir) / path.name
            shutil.copy2(path, backup)
            backups.append((path, backup))
        try:
            result = subprocess.run([
                str(HERMES_PYTHON), str(BASE_DIR / "production" / "edge_tts_narration.py"),
                str(continuation_path), str(narration_path),
            ], cwd=BASE_DIR, capture_output=True, text=True, check=False, timeout=300)
            if result.stdout:
                log(result.stdout.strip()[-1200:])
            if result.returncode != 0:
                if result.stderr:
                    log(result.stderr.strip()[-1200:])
                raise RuntimeError("canonical Edge TTS failed for the post-Agnes continuation")

            continuation_timings = json.loads(timings_path.read_text(encoding="utf-8"))
            continuation_duration = float(continuation_timings.get("audio_duration_s") or 0)
            expected_total = hook_end_s + continuation_duration
            if (not MIN_NARRATION_DURATION_SECONDS <= expected_total < MAX_NARRATION_DURATION_SECONDS
                    or abs(expected_total - full_duration_s) > 1.5):
                raise ValueError(
                    f"Agnes hook plus continuation is {expected_total:.3f}s versus the original "
                    f"{full_duration_s:.3f}s; combined speech must remain 12 to under 15 seconds"
                )
            for path, backup in backups:
                shutil.copy2(backup, cycle_dir / f"full_script_{path.name}")
        except Exception:
            for path, backup in backups:
                shutil.copy2(backup, path)
            continuation_path.unlink(missing_ok=True)
            raise
    project = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    project["narration_script_path"] = str(continuation_path)
    project["agnes_spoken_hook"] = hook
    project["agnes_hook_duration_s"] = round(hook_end_s, 3)
    project["narration_total_spoken_duration_s"] = round(expected_total, 3)
    atomic_json(manifest_path, project)
    activity("production", "agnes_narration_continuation", "SUCCESS", {
        "spoken_hook_words": len(hook_words),
        "continuation_words": _spoken_word_count(continuation),
        "hook_duration_s": round(hook_end_s, 3),
        "continuation_duration_s": round(continuation_duration, 3),
        "combined_spoken_duration_s": round(expected_total, 3),
    })
    log(f"AGNES_NARRATION_HANDOFF=hook_once; remaining_words={_spoken_word_count(continuation)}; "
        f"combined_spoken_s={expected_total:.3f}")
    return continuation_duration, continuation_path


def _restore_full_script_narration(narration_path, manifest_path):
    """Restore full TTS evidence if an Agnes-only continuation cannot be rendered."""
    narration_path = Path(narration_path)
    cycle_dir = Path(manifest_path).parent
    for path in (narration_path,
                 Path(str(narration_path) + ".timings.json"),
                 Path(str(narration_path) + ".source.json")):
        backup = cycle_dir / f"full_script_{path.name}"
        if not backup.is_file():
            raise FileNotFoundError(f"full-script narration backup is missing: {backup}")
        shutil.copy2(backup, path)
    project = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    project.pop("narration_script_path", None)
    project.pop("agnes_spoken_hook", None)
    project.pop("agnes_hook_duration_s", None)
    project.pop("narration_total_spoken_duration_s", None)
    atomic_json(manifest_path, project)


def _load_staged_metadata(path, base_manifest=None):
    """Read staged metadata or a manifest, tolerating chat footers and rewrites.

    Hermes may append its completion marker (and occasionally a subsequent
    complete rewrite) to the staged file, or write just the requested metadata
    object. Only publishing_metadata is merged into the caller's preserved base
    manifest; field requirements are checked separately.
    """
    raw = Path(path).read_text(encoding="utf-8")
    decoder = json.JSONDecoder()
    manifests = []
    metadata_objects = []
    position = 0
    while position < len(raw):
        start = raw.find("{", position)
        if start < 0:
            break
        try:
            value, end = decoder.raw_decode(raw, start)
        except json.JSONDecodeError:
            position = start + 1
            continue
        if isinstance(value, dict) and isinstance(value.get("publishing_metadata"), dict):
            manifests.append(value)
        elif (isinstance(value, dict) and "description" in value
              and ("title" in value or "selected_title" in value)):
            metadata_objects.append(value)
        position = end
    if manifests:
        # Some model handoffs put the selection audit fields on the full
        # manifest instead of inside publishing_metadata. Preserve those
        # fields at the metadata boundary so validation sees the same data
        # regardless of which of the two allowed JSON shapes was produced.
        manifest = dict(manifests[-1])
        metadata = dict(manifest["publishing_metadata"])
        for key in (
            "title_candidates",
            "alternative_titles",
            "selected_title_score",
            "selected_title_trigger",
        ):
            value = metadata.get(key)
            if (key not in metadata or value is None or value == "" or value == []) and key in manifest:
                metadata[key] = manifest[key]
        manifest["publishing_metadata"] = metadata
        return manifest
    if metadata_objects:
        manifest = dict(base_manifest or {})
        manifest["publishing_metadata"] = metadata_objects[-1]
        return manifest
    if not manifests and not metadata_objects:
        raise ValueError("staged metadata contains no complete JSON manifest")


def _normalize_publishing_metadata(metadata):
    """Map older metadata handoff keys into the canonical publishing fields."""
    if not isinstance(metadata, dict):
        raise ValueError("publishing metadata must be an object")
    normalized = dict(metadata)
    normalized["title"] = str(metadata.get("title") or metadata.get("selected_title") or "").strip()
    description = str(metadata.get("description") or "").strip()
    raw_hashtags = metadata.get("hashtags")
    if isinstance(raw_hashtags, list):
        hashtags = " ".join(str(tag).strip() for tag in raw_hashtags if str(tag).strip())
    else:
        hashtags = str(raw_hashtags or "").strip()
    if hashtags:
        existing = {
            tag.casefold() for tag in re.findall(r"(?<!\w)#[\w]+", description)
        }
        missing = [
            tag for tag in re.findall(r"(?<!\w)#[\w]+", hashtags)
            if tag.casefold() not in existing
        ]
        if missing:
            description = (description + " " + " ".join(missing)).strip()
    normalized["description"] = ensure_description_hashtags(description, metadata.get("tags"))
    if "selected_title_score" not in normalized and metadata.get("title_score") is not None:
        normalized["selected_title_score"] = metadata["title_score"]
    if "selected_title_trigger" not in normalized:
        normalized["selected_title_trigger"] = metadata.get("title_trigger") or ""
    if "alternative_titles" not in normalized:
        normalized["alternative_titles"] = metadata.get("title_alternatives", [])
    return normalized


def _repair_metadata_handoff(metadata):
    """Fill two mechanical omissions from the metadata already handed off."""
    if not isinstance(metadata, dict):
        return metadata
    repaired = dict(metadata)
    title = str(repaired.get("title") or repaired.get("selected_title") or "").strip()
    if not title:
        candidates = repaired.get("title_candidates")
        if isinstance(candidates, list):
            for candidate in candidates:
                candidate_title = (candidate.get("title") if isinstance(candidate, dict)
                                   else candidate)
                if str(candidate_title or "").strip():
                    title = str(candidate_title).strip()
                    if isinstance(candidate, dict):
                        if repaired.get("selected_title_score") is None and candidate.get("score") is not None:
                            repaired["selected_title_score"] = candidate["score"]
                        if not repaired.get("selected_title_trigger") and candidate.get("trigger"):
                            repaired["selected_title_trigger"] = candidate["trigger"]
                    break
    if title:
        repaired["title"] = title

    hashtags = repaired.get("hashtags")
    hashtag_values = hashtags if isinstance(hashtags, list) else (
        str(hashtags).split() if hashtags else []
    )
    repaired["description"] = ensure_description_hashtags(
        repaired.get("description"),
        [*(repaired.get("tags") if isinstance(repaired.get("tags"), list) else []),
         *hashtag_values],
    )
    return repaired


def _ensure_metadata_title_hashtags(metadata):
    """Make the selected title publishable and keep its selected candidate in sync."""
    if not isinstance(metadata, dict):
        return metadata
    result = dict(metadata)
    original = str(result.get("title") or "").strip()
    title = ensure_title_hashtags(original)
    result["title"] = title
    candidates = result.get("title_candidates")
    if isinstance(candidates, list):
        updated = []
        for candidate in candidates:
            if isinstance(candidate, dict) and str(candidate.get("title") or "").strip().casefold() == original.casefold():
                candidate = {**candidate, "title": title}
            updated.append(candidate)
        result["title_candidates"] = updated
    return result


def _autonomous_cycle_body():
    """Run the production pipeline in dependency order with explicit file handoffs."""
    cycle_started = datetime.now().astimezone()
    try:
        state = load_state()
    except Exception as exc:
        log(f"STATE_READ_WARNING={type(exc).__name__}; continuing with empty counters")
        state = {}
    cycle_dir = ACTIVE_ACTIVITY.manifest_path.parent.resolve()
    cycle_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = ACTIVE_ACTIVITY.manifest_path.resolve()
    research_path = cycle_dir / "topic_research.json"
    strategy_path = cycle_dir / "content_strategy.json"
    script_path = cycle_dir / "script.txt"
    narration_path = cycle_dir / "narration.mp3"
    output_path = cycle_dir / "final_video.mp4"

    # 1. Observe only the user's explicitly approved creator channels, then select.
    creator_intelligence = refresh_creator_intelligence()
    research_status = creator_intelligence.get("status", "unavailable")
    state["creator_research_status"] = research_status
    selected_topic_result = select_topic(
        creator_intelligence, learning_state=state,
        recent_topics=_recent_cycle_topics(),
    )
    selected_topic = str(selected_topic_result.get("selected_topic") or "").strip()
    if not selected_topic:
        activity("decision", "topic_selection", "FAILED", error="topic selector returned no selected topic")
        return False
    # Create the canonical manifest immediately so early research/strategy failures
    # still leave a recoverable cycle identity and selected-topic decision.
    atomic_json(manifest_path, {
        "cycle_id": ACTIVE_ACTIVITY.cycle_id,
        "selected_topic": selected_topic,
        "topic_evaluation": selected_topic_result.get("topic_evaluation", {}),
        "viewer_relevance": "",
        "script_path": str(script_path),
        "hook": "",
        "retention": {},
        "production_format": "agnes_rap_music_video",
        "clips": [],
        "narration": None,
        "music": None,
        "audio_plan": {
            "video_mood": "original energetic hip-hop",
            "audio_source": "agnes_native",
            "music_intent": {"mood": "energetic hip-hop", "energy": 0.9},
            "sfx_events": [],
        },
        "publishing_metadata": {},
        "output": str(output_path),
    })
    persist_creator_topic_learning(selected_topic_result, creator_intelligence)
    activity("decision", "curated_topic_selected", "REPORTED", {
        "topic": selected_topic,
        "rationale": selected_topic_result.get("topic_selection_rationale", ""),
        "candidate_topics": selected_topic_result.get("candidate_topics", [])[:10],
        "avoidance_note": selected_topic_result.get("avoidance_note", ""),
        "creator_research_status": research_status,
        "source": "curated_creator_intelligence" if selected_topic_result.get("creator_evidence_available") else "editorial_fallback",
    })

    stored_analytics = load_self_learning_context()
    strategy_context = build_strategy_context(selected_topic_result, stored_analytics, creator_intelligence)
    goal_path = WORKSPACE / "GOAL.md"
    common = f"""
PROJECT ROOT: {BASE_DIR}
CYCLE DIRECTORY: {cycle_dir}
CANONICAL MANIFEST: {manifest_path}
SELECTED TOPIC (authoritative; do not replace): {selected_topic}
CHANNEL GOAL FILE: {goal_path}
CURRENT-CYCLE CONTEXT:
{json.dumps(strategy_context, ensure_ascii=False, indent=2)}

GLOBAL EDITORIAL RULES:
- Channel niche: original music, performance, songwriting, genres, instruments, and music culture.
- Audience: English-speaking young people ages 12–30. Use recognizable everyday situations and plain, engaging English.
- Make every Short an entertainment-first original rap/music video inspired by the selected topic, not an information-focused explanation or lesson.
- Every video uses Agnes AI only: no Pexels, stock footage, external clips, TTS narration, post-clip narration, or separate music mix. The generated clip and its native rap/beat audio are the complete video.
- Keep the final video at exactly 12 seconds or shorter. Write exactly four lyric lines with 8–10 spoken words per line (32–40 words total); use varied fast bursts and half-time pockets; no spoken intro, outro, ad-libs, repeated lines, or extra dialogue.
- Use one recurring stage: dark charcoal floor, indigo backdrop, warm overhead spotlight, magenta/cyan side lights, a huge packed audience, and two standing microphones. Two adult rappers face each other as teammates; both contribute substantial vocals with distinct voices and contrasting flows.
- Start an original boom-bap-inspired beat immediately, then leave the first 4 seconds entirely instrumental with no character vocals or lip-sync. Show a high aerial drone-style push from the back of a huge audience toward the stage, arriving as the rap begins at 4 seconds. Then use moving medium and close shots of the rappers and a final team shot. Fit all four lyric lines into the remaining 8 seconds. Use a punchy kick/snare groove, lightly swung hi-hats, warm rounded bass, and changing cadence; lyrics should be playful, memorable, rhythmic, and entertaining, not explanatory. Use broad genre traits only; do not recreate or sample “Corner Store Talk” or any existing track.
- The Agnes prompt must be saved for every video and require an original instrumental beat, exact lyric delivery, clear lip sync, and no text/captions. Do not imitate artists or use existing songs, samples, melodies, or lyrics.
- Do not run AI QC, content audits, hook audits, post-render reviews, approval scores, or audio validation.
- Keep the same canonical manifest as the source of truth. Do not create a second project.json.
- File access: read_file accepts existing regular files only. If you need to inspect a directory
  or are unsure a path exists, list/check it with the terminal first, then read the exact file path.
- When a stage requests JSON, write strict JSON: double-quoted keys and strings, lowercase true,
  false, and null, and no comments, trailing commas, or Python-only values such as None.
"""

    # 2. Research the selected topic, not a new topic list.
    research_prompt = common + f"""
STAGE 1 — SELECTED-TOPIC FACTUAL RESEARCH
Research ONLY this selected topic: {selected_topic}
Use the write_file tool to create a UTF-8 JSON file at exactly: {research_path}; do not substitute
a final-answer summary for the file.
Use a compact structure with: selected_topic, plain_language_explanation, established_findings,
important_caveats, common_misconceptions, everyday_examples, useful_takeaway, and sources.
Each source must contain title, publisher, URL, and the exact claim it supports. Prefer primary
music sources, artist interviews, release information, or established music publications. Distinguish
well-supported findings from hypotheses, popular labels, and uncertain interpretations.
Do not write the script, storyboard, title, or publishing metadata in this stage.
End your response with RESEARCH_FILE={research_path}.
"""
    if _run_cycle_stage("topic_research", research_prompt, [research_path]) is None:
        return False

    # 3. Turn the selected topic into an entertainment-led rap concept and choose its opener.
    strategy_prompt = common + f"""
STAGE 2 — RAP CONCEPT AND OPENING-LINE SELECTION
Read {research_path}. Use the selected topic as inspiration for an entertaining, original rap
music video. Use research only to avoid misleading implications; do not make a lesson or explain
the topic.
Save JSON at exactly: {strategy_path}
Include: core_viewer_problem, one_sentence_promise, viewer_relevance, growth_hypothesis,
format_choice, story_beats, payoff, and exactly five short hook_candidates. Each candidate must
be an original rap opening line of 8–10 spoken words. Select the most memorable playful opener and
record its exact text as selected_hook, plus selected_hook_format and selection_reason.
Avoid factual claims, fake urgency, insulting real people, or copying recognizable songs/artists.
The selected_hook must be the exact first line of the four-line rap. Do not write full lyrics or
choose titles yet.
End your response with STRATEGY_FILE={strategy_path}.
"""
    if _run_cycle_stage("content_strategy", strategy_prompt, [strategy_path]) is None:
        return False
    try:
        strategy, selected_hook = _load_content_strategy(strategy_path)
    except (OSError, ValueError) as exc:
        activity("production", "strategy_handoff", "FAILED", error=exc)
        log(f"STAGE_FAILED=scriptwriting; content strategy handoff was invalid: {exc}")
        return False

    # 4. Write the script and initialize the one canonical manifest.
    try:
        script_manifest_base = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        activity("production", "script_manifest_handoff", "FAILED", error=exc)
        log(f"STAGE_FAILED=scriptwriting; canonical manifest was invalid before script stage: {exc}")
        return False
    script_prompt = common + f"""
STAGE 3 — FOUR-LINE TEAM RAP LYRIC WRITING
Read {research_path} and {strategy_path}. Write the complete original rap lyrics to exactly:
{script_path}
Output exactly four lyric lines, with 8–10 spoken words on each line and 32–40 words total. The
first line must be the exact selected_hook from {strategy_path}: {selected_hook}
Write a miniature story of two teammates' shared journey: humble beginnings or early setbacks,
putting in work together, and reaching a meaningful win or stage moment as a team. Keep it grounded
in the selected topic's playful world, not a generic success slogan. Plan the four lines for duet
delivery: line 1 is the selected hook for rapper one; line 2 gives rapper two a memorable answer or
perspective; line 3 moves the story forward with rapper one's quick-flow turn; line 4 lands as a
united team payoff with a natural rhyme or call-and-response possibility. Both rappers must have a
substantial vocal contribution in the finished short; never leave rapper two silent. Make every line
catchy, tightly rhymed, rhythmic, and performable in 12 seconds. Design contrasting cadence pockets
for steady punch, laid-back half-time, quick syncopated bursts, and a confident team finish.
The selected topic is creative inspiration only; do not explain it, give advice, list facts, or
sound like narration.
Write original lyrics only, without stage directions, titles, ad-libs, intro/outro, or a repeated
chorus. Do not imitate a known artist or reuse existing lyrics. Do not edit {manifest_path} or any
other cycle file. Do not generate audio, download footage, render, or create titles in this stage.
End with SCRIPT_FILE={script_path}.
"""
    if _run_cycle_stage("scriptwriting", script_prompt, [script_path]) is None:
        return False
    if not _enforce_rap_script(script_path, strategy_path):
        return False

    # Keep the manifest machine-authored; the script model only writes script.txt.
    try:
        project = dict(script_manifest_base)
        hook_candidates = strategy.get("hook_candidates")
        if not isinstance(hook_candidates, list):
            hook_candidates = []
        project = _restore_canonical_manifest_fields(
            project, cycle_id=ACTIVE_ACTIVITY.cycle_id, selected_topic=selected_topic,
            script_path=script_path, narration_path=narration_path, output_path=output_path,
        )
        project["topic_evaluation"] = selected_topic_result.get("topic_evaluation", {})
        project["viewer_relevance"] = str(
            strategy.get("viewer_relevance") or strategy.get("core_viewer_problem") or ""
        )
        project["hook"] = selected_hook
        project["retention"] = {
            "hook_format": str(strategy.get("selected_hook_format") or ""),
            "hook": selected_hook,
            "hook_candidates": hook_candidates,
            "selected_hook_reason": str(strategy.get("selection_reason") or ""),
            "curiosity_gap": str(
                strategy.get("curiosity_gap") or strategy.get("one_sentence_promise") or ""
            ),
            "payoff": str(strategy.get("payoff") or ""),
            "replay_potential": str(
                strategy.get("replay_potential") or strategy.get("growth_hypothesis") or ""
            ),
        }
        if not isinstance(project.get("clips"), list):
            project["clips"] = []
        if not isinstance(project.get("audio_plan"), dict):
            raise ValueError("canonical manifest audio_plan must remain an object")
        atomic_json(manifest_path, project)
        if project.get("cycle_id") != ACTIVE_ACTIVITY.cycle_id:
            raise ValueError("script stage wrote the wrong cycle_id")
        if str(project.get("selected_topic", "")).strip().casefold() != selected_topic.casefold():
            raise ValueError("script stage changed the selector's selected topic")
        if Path(str(project.get("script_path", ""))).resolve() != script_path.resolve():
            raise ValueError("manifest script_path does not match the canonical cycle script")
        if Path(str(project.get("output", ""))).resolve() != output_path.resolve():
            raise ValueError("manifest output does not match the canonical cycle output")
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        activity("production", "script_manifest_handoff", "FAILED", error=exc)
        log(f"STAGE_FAILED=scriptwriting; invalid canonical manifest: {exc}")
        return False

    # Agnes generates the complete rap video and native beat; there is no TTS or stock-footage path.
    agnes_video_ready = _try_agnes_music_video(
        common, selected_topic=selected_topic, research_path=research_path,
        strategy_path=strategy_path, script_path=script_path,
        manifest_path=manifest_path, output_path=output_path,
    )
    if not agnes_video_ready:
        activity("production", "music_video_generation", "FAILED", error="Agnes did not generate the required rap video")
        return False

    # 5. Render only the generated Agnes video and its native rap/beat audio.
    activity("production", "render", "STARTED", {"manifest": str(manifest_path)})
    render_env = os.environ.copy()
    render_env["HERMES_YOUTUBE_CANONICAL_MANIFEST"] = str(manifest_path)
    render_env["HERMES_YOUTUBE_CYCLE_ID"] = str(ACTIVE_ACTIVITY.cycle_id)
    render_command = [str(HERMES_PYTHON), str(BASE_DIR / "production" / "video_editor.py"), str(manifest_path)]
    render_result = subprocess.run(render_command, cwd=BASE_DIR, env=render_env,
                                   capture_output=True, text=True, check=False, timeout=1800)
    if render_result.stdout:
        log(render_result.stdout.strip()[-3000:])
    if render_result.returncode != 0 and render_result.stderr:
        log("RENDER_WARNING=" + render_result.stderr.strip()[-2000:])
    if not output_path.is_file():
        activity("production", "render", "FAILED", error="renderer did not create the canonical output")
        return False
    try:
        rendered_duration_s = _validate_rendered_duration(output_path)
    except (OSError, ValueError) as exc:
        activity("production", "render_duration_validation", "FAILED", {
            "minimum_duration_s": MIN_MUSIC_VIDEO_DURATION_SECONDS,
            "maximum_duration_s": MAX_VIDEO_DURATION_SECONDS,
        }, error=exc)
        log(
            f"STAGE_FAILED=render; rendered music video must be at least "
            f"{MIN_MUSIC_VIDEO_DURATION_SECONDS:.1f} seconds and no more than "
            f"{MAX_VIDEO_DURATION_SECONDS:.1f} seconds "
            f"or could not be measured: {exc}"
        )
        return False
    project = json.loads(manifest_path.read_text(encoding="utf-8"))
    render_hash = hashlib.sha256(output_path.read_bytes()).hexdigest()
    project["output"] = str(output_path)
    project["artifact_sha256"] = render_hash
    atomic_json(manifest_path, project)
    activity("production", "render", "SUCCESS", {
        "output": str(output_path), "artifact_sha256": render_hash,
        "duration_s": rendered_duration_s,
    })

    # 8. Generate SEO metadata after rendering, then fail closed on every required field.
    before_metadata = json.loads(manifest_path.read_text(encoding="utf-8"))
    metadata_stage_path = cycle_dir / "metadata_stage.json"
    recent_titles = _recent_cycle_titles()
    metadata_prompt = common + f"""
STAGE 5 — TITLE SELECTION AND SEO METADATA
Read the canonical script at {script_path}, the saved Agnes prompt at {manifest_path.parent / 'agnes_video_prompt.txt'}, the topic research at {research_path}, the
content strategy at {strategy_path}, and the rendered manifest at {manifest_path}. Reuse the exact Character 1, Character 2, and Venue values from the Agnes prompt's TITLE IDENTITIES line. Choose Semi-Final or Final at random for this video's round label, then use that same choice for all title candidates. Use the title format "[Character 1] vs [Character 2] | [Venue/Stage] [Semi-Final or Final]: [short selected-topic phrase]". Do not use real artist names. Choose a catchy,
accurate title for the finished original rap music video. The description should promote the
entertainment and performance, not explain the topic or invent factual claims. Write one strict
JSON object to exactly {metadata_stage_path} with these fields:
- title: a short, accurate title with 2-5 relevant, widely used niche hashtags, no more
  than 100 characters total including hashtags. Prefer 2-3 hashtags to preserve readable title text.
- Keep the title tightly aligned with this authoritative selected topic: {selected_topic}
  Preserve its core subject; a catchy rephrasing is fine, but do not switch to an adjacent idea.
- Every title candidate must follow the performer-versus-performer, venue, and round format above,
  then include a concise phrase tied to the selected topic. Use the same performer names, venue, and
  round across all 10 candidates for this video.
- title_candidates: exactly 10 distinct, publishable title objects, each with title, numeric
  score, and a short trigger. Every candidate title must include 2-5 relevant hashtags and
  stay within 100 characters. Include the selected title exactly once.
- alternative_titles: exactly 3 distinct alternatives, none equal to the selected title.
- selected_title_score: the numeric score of the selected candidate.
- selected_title_trigger: why this title best represents the video and creates clear curiosity.
- description: 2-4 concise entertainment-focused sentences followed by 20-30 distinct,
  relevant hashtags. Mix music-specific terms with globally recognizable music and Shorts tags.
  Avoid unrelated trend-bait, duplicate hashtags, and claims about search volume.
- Use web_search to research current, globally common hashtags for this exact topic and niche
  when the tool is available. Treat search results as evidence of relevance, not verified
  search-volume rankings. If live research is unavailable, choose from this evergreen fallback
  bank only where each tag fits the video: {" ".join(CORE_DESCRIPTION_HASHTAGS)}
- tags: exactly 5 distinct relevant tags, each no longer than 30 characters.
- Recent titles from generated cycles: {json.dumps(recent_titles, ensure_ascii=False)}
- Do not repeat or closely rephrase a recent title. If the topic overlaps, use a new, entertaining
  framing that matches the rap lyrics and include a distinct option among the candidates.
Do not invent performance, search-volume, or click-through claims. Do not use title fallbacks,
empty values, or write to the canonical manifest. Save valid strict JSON only. End with
METADATA_FILE={metadata_stage_path}.
"""
    stage_result = _run_cycle_stage("seo_metadata", metadata_prompt, [metadata_stage_path])
    metadata = {}
    if stage_result is not None:
        try:
            staged_manifest = _load_staged_metadata(metadata_stage_path, before_metadata)
            metadata = _normalize_publishing_metadata(staged_manifest.get("publishing_metadata"))
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            log(f"SEO_METADATA_WARNING={type(exc).__name__}: {exc}; continuing with available metadata.")
    if not metadata:
        metadata = before_metadata.get("publishing_metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        metadata = _repair_metadata_handoff(dict(metadata))
        if not str(metadata.get("title") or "").strip():
            metadata["title"] = selected_topic[:100] or "Short video"
        metadata["description"] = str(metadata.get("description") or "")
        if not isinstance(metadata.get("tags"), list):
            metadata["tags"] = []
    if not str(metadata.get("title") or "").strip():
        metadata["title"] = selected_topic[:100] or "Short video"
    metadata["description"] = str(metadata.get("description") or "")
    if not isinstance(metadata.get("tags"), list):
        metadata["tags"] = []
    metadata = _avoid_recent_title_reuse(metadata, recent_titles)
    metadata = _align_title_to_topic(metadata, selected_topic)
    metadata = _ensure_metadata_title_hashtags(metadata)
    defects = metadata_defects(metadata)
    validation_status = "PASS" if not defects else "FAIL"
    activity("publishing", "metadata_validation", "INFO", {
        "validation_status": validation_status, "defects": defects,
        "title": str(metadata.get("title") or "")[:100],
        "upload_blocked": False,
    })
    if defects:
        log(f"METADATA_VALIDATION=FAILED; upload_not_blocked=true; defects={'; '.join(defects)}")
    else:
        log("METADATA_VALIDATION=PASSED; upload_not_blocked=true")
    project = dict(before_metadata)
    project["publishing_metadata"] = metadata
    try:
        atomic_json(manifest_path, project)
    except OSError as exc:
        log(f"MANIFEST_WARNING={type(exc).__name__}; continuing with in-memory metadata")

    # 9. Deterministic artifact/identity safeguards, then repeat metadata validation.
    try:
        if not output_path.exists():
            raise FileNotFoundError(f"render output does not exist: {output_path}")
        media_details = {
            "path": str(output_path),
            "artifact_sha256": hashlib.sha256(output_path.read_bytes()).hexdigest(),
            "size_bytes": output_path.stat().st_size,
            "duration_s": rendered_duration_s,
        }
        defects = metadata_defects(metadata)
        log(f"METADATA_PRE_SCHEDULE_VALIDATION={'PASS' if not defects else 'FAIL'}; upload_not_blocked=true")
        activity("publishing", "pre_schedule_metadata_validation", "INFO", {
            "validation_status": "PASS" if not defects else "FAIL",
            "defects": defects, "upload_blocked": False,
        })
        project["publishing_metadata"] = metadata
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, json.JSONDecodeError) as exc:
        activity("publishing", "artifact_integrity", "FAILED", error=exc)
        log(f"CYCLE_STATUS=FAILED; deterministic artifact/manifest safeguard failed: {exc}")
        return False

    activity("report", "production_artifact_ready", "REPORTED", {
        "production_status": "RENDERED", "final_video_path": str(output_path),
        "selected_topic": selected_topic, "artifact_sha256": media_details["artifact_sha256"],
        "duration_s": media_details["duration_s"],
    }, source="cycle output path and upload request")

    # 10. Attempt scheduling after recording metadata validation; keep artifact safeguards intact.
    publish_at = os.environ.get("HERMES_DAILY_PUBLISH_AT") or next_available_publish_time()
    tags = ",".join(str(tag) for tag in metadata.get("tags", []))
    if not publish_at:
        publish_at = (datetime.now(timezone.utc) + timedelta(days=1)).replace(
            microsecond=0
        ).isoformat().replace("+00:00", "Z")
    publish_command = [sys.executable, str(BASE_DIR / "publish_youtube.py"), str(output_path),
                       str(metadata["title"]), publish_at, str(metadata["description"]),
                       tags, str(manifest_path)]
    publish_env = _canonical_publish_environment(manifest_path, ACTIVE_ACTIVITY.cycle_id)
    video_id_match = None
    publish_result = None
    for slot_retry in range(20):
        target_slot = slot_for_publish_at(
            publish_at, json.loads(SCHEDULER_CONFIG.read_text(encoding="utf-8")),
        )
        log(f"PUBLISH_SLOT_SELECTED={target_slot['day']}#{target_slot['slot']} "
            f"local_time={target_slot['local_time']} publish_at={publish_at}")
        publish_env["HERMES_DAILY_UPLOAD_DATE"] = target_slot["day"]
        publish_env["HERMES_DAILY_UPLOAD_SLOT"] = target_slot["slot"]
        publish_env["HERMES_DAILY_PUBLISH_AT"] = publish_at
        publish_command[4] = publish_at
        activity("publishing", "schedule_attempt", "STARTED", {
            "publish_at": publish_at, "slot": target_slot["slot"],
            "manifest": str(manifest_path),
            "artifact_sha256": media_details["artifact_sha256"],
            "slot_retry": slot_retry,
        })
        publish_result = subprocess.run(
            publish_command, cwd=BASE_DIR, env=publish_env,
            capture_output=True, text=True, check=False, timeout=900,
        )
        if publish_result.stdout:
            for line in publish_result.stdout.splitlines():
                log(line)
        if publish_result.stderr:
            log(publish_result.stderr.strip()[-1200:])
        video_id_match = re.search(
            r"(?im)^VIDEO_ID\s*[:=]\s*([A-Za-z0-9_-]{11})\s*$",
            publish_result.stdout or "",
        )
        if video_id_match:
            break
        detail = (publish_result.stdout or "") + "\n" + (publish_result.stderr or "")
        slot_closed = (
            "reserved by another run" in detail
            or "a confirmed upload already exists for" in detail
            or "is not in a publishable state" in detail
            # The coordinator checked YouTube and found another verified
            # scheduled video on this local publishing day. Retry the intact
            # render in the next available slot; unresolved legacy records
            # and ambiguous upload outcomes must still stop here.
            or "a verified scheduled video already occupies this day" in detail
        )
        if slot_closed and slot_retry < 19:
            next_time = next_available_publish_time(after_publish_at=publish_at)
            activity("publishing", "schedule_slot_deferred", "WARNING", {
                "previous_publish_at": publish_at,
                "next_publish_at": next_time,
                "retry": slot_retry + 1,
            }, error="selected publishing slot closed before reservation")
            log(f"PUBLISH_SLOT_DEFERRED={publish_at}->{next_time}; retrying preserved render")
            publish_at = next_time
            continue
        activity("publishing", "schedule_attempt", "FAILED", {
            "exit_code": publish_result.returncode,
            "slot_retry": slot_retry,
        }, error="shared scheduler did not return a YouTube video ID")
        log("CYCLE_STATUS=UPLOAD_FAILED; scheduler did not confirm a video ID.")
        return False
    video_id = video_id_match.group(1)
    state["videos_created"] = int(state.get("videos_created", 0)) + 1
    state["videos_uploaded"] = int(state.get("videos_uploaded", 0)) + 1
    state["last_uploaded_video_id"] = video_id
    state["last_uploaded_video_url"] = f"https://youtube.com/shorts/{video_id}"
    state["last_uploaded_at"] = datetime.now().astimezone().isoformat()
    state["last_cycle"] = datetime.now().isoformat()
    state["last_run"] = datetime.now().isoformat()
    try:
        save_state(state)
    except OSError as exc:
        log(f"STATE_WRITE_WARNING={type(exc).__name__}; scheduled video ID is {video_id}")
    activity("publishing", "schedule_attempt", "SUCCESS", {"video_id": video_id, "publish_at": publish_at})
    log(f"CYCLE_STATUS=SUCCESS; YouTube returned scheduled video ID {video_id}.")
    log(f"PRODUCTION_ARTIFACT_READY: {output_path} | {media_details['size_bytes']} bytes")
    log(f"SELECTED_TITLE={metadata['title']}")
    return True
def autonomous_cycle():
    """Wrap one existing cycle with durable, live activity capture."""
    global ACTIVE_ACTIVITY
    previous = ACTIVE_ACTIVITY
    try:
        recorder = CycleActivity(LOG_DIR / "cycles")
    except Exception as exc:
        recorder = None
        sys.stderr.write(f"ACTIVITY_MONITOR_START_FAILED: {type(exc).__name__}: {safe_text(exc)}\n")
        sys.stderr.flush()
    ACTIVE_ACTIVITY = recorder
    result = False
    try:
        if recorder is not None:
            try:
                cleanup = cleanup_old_storage(
                    cycles_dir=WORKSPACE / "cycles",
                    logs_dir=LOG_DIR / "cycles",
                    footage_dir=WORKSPACE / "footage",
                    downloaded_dir=WORKSPACE / "downloaded_clips",
                    catalog_path=WORKSPACE / "footage_catalog.json",
                )
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                recorder.emit(
                    "maintenance", "storage_cleanup", "FAILED",
                    error=f"{type(exc).__name__}: {safe_text(exc)}",
                )
                log(f"STORAGE_CLEANUP=FAILED; {type(exc).__name__}: {safe_text(exc)}")
            else:
                cleanup_status = "FAILED" if cleanup["errors"] else "SUCCESS"
                recorder.emit(
                    "maintenance", "storage_cleanup", cleanup_status, cleanup,
                    error="; ".join(cleanup["errors"]) if cleanup["errors"] else None,
                )
                log(
                    "STORAGE_CLEANUP="
                    f"{cleanup_status}; cycles_pruned={cleanup['cycles_pruned']}; "
                    f"footage_files_pruned={cleanup['footage_files_pruned']}; "
                    f"bytes_freed={cleanup['cycle_bytes_freed'] + cleanup['footage_bytes_freed']}"
                )
        result = bool(_autonomous_cycle_body())
        if recorder is not None:
            recorder.finalize("SUCCESS" if result else "FAILED", details={"cycle_result": result})
        return result
    except BaseException as exc:
        if recorder is not None:
            trace = "\n".join(traceback.format_exc().splitlines()[-12:])
            recorder.finalize("FAILED", details={"cycle_result": False,
                                                   "traceback_tail": safe_text(trace, 1600)},
                              error=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        ACTIVE_ACTIVITY = previous

def _resume_model_stage(stage, manifest_path, context, recovery):
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    candidate = None
    if stage == "script":
        candidate = _next_unique_artifact(manifest_path.parent, "script_resume", ".txt")
        task = (
            f"Resume cycle {manifest['cycle_id']} at the script stage only. Write the script to {candidate}. "
            f"Read {manifest_path.parent / 'topic_research.json'} and {manifest_path.parent / 'content_strategy.json'} "
            "when present. Keep the established topic, channel niche, truthful claims, concise retention structure, and spoken style. "
            "Do not synthesize narration, download footage, render, perform review/QC, or publish."
        )
    else:
        task = (
            f"Resume cycle {manifest['cycle_id']} at the footage stage only. Keep the saved script, narration, "
            "word timings, all valid selected footage, shot descriptions, and captions unchanged. Replace only missing "
            "or unreadable clip paths with relevant portrait footage and update those clip path fields in the existing "
            f"manifest {manifest_path}. Do not write or regenerate the script, narration, render, review report, or publish."
        )
    global ACTIVE_ACTIVITY
    previous = ACTIVE_ACTIVITY
    ACTIVE_ACTIVITY = context
    try:
        recovery_stage = f"provider_{stage}"
        if recovery.remaining_attempts(recovery_stage, 3) <= 0:
            response = None
        else:
            recovery.consume_attempt(recovery_stage, 3)
            response = run_hermes(task)
        return (response, candidate) if stage == "script" else (response, None)
    finally:
        ACTIVE_ACTIVITY = previous


def _next_unique_artifact(directory, stem, suffix):
    candidate = directory / f"{stem}{suffix}"
    index = 1
    while candidate.exists():
        candidate = directory / f"{stem}_resume_{index}{suffix}"
        index += 1
    return candidate


def _reconcile_resumed_publication(recovery, state):
    """Update legacy counters once from a confirmed, cycle-local schedule record."""
    try:
        attempt = json.loads(recovery.publish_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    if attempt.get("status") != "scheduled" or not attempt.get("video_id"):
        return None
    completed = state.setdefault("resumed_cycle_ids", [])
    if recovery.cycle_id not in completed:
        state["videos_created"] = int(state.get("videos_created", 0)) + 1
        state["videos_uploaded"] = int(state.get("videos_uploaded", 0)) + 1
        state["last_uploaded_video_id"] = attempt["video_id"]
        state["last_uploaded_video_url"] = f"https://youtube.com/shorts/{attempt['video_id']}"
        state["last_uploaded_at"] = attempt.get("finished_at") or datetime.now().astimezone().isoformat()
        state["last_resumed_cycle_id"] = recovery.cycle_id
        state["last_cycle"] = datetime.now().isoformat()
        state["last_run"] = datetime.now().isoformat()
        completed.append(recovery.cycle_id)
        save_state(state)
    if not attempt.get("state_counters_updated"):
        attempt["state_counters_updated"] = True
        atomic_json(recovery.publish_path, attempt)
    return attempt


def _resume_cycle(cycle_id, *, authorize_publish=False, publish_at=None):
    cycles_root = WORKSPACE / "cycles"
    recovery = CycleRecovery(cycles_root, cycle_id)
    context = CycleResumeActivity(LOG_DIR / "cycles", cycle_id)
    try:
        manifest_path = recovery.manifest_path
        if not manifest_path.is_file():
            raise FileNotFoundError(f"saved cycle manifest not found: {manifest_path}")
        saved_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest = saved_manifest
        output_path = Path(str(manifest.get("output") or "")).resolve(strict=True)
        digest = hashlib.sha256(output_path.read_bytes()).hexdigest()
        manifest["output"] = str(output_path)
        print(f"RESUME_STATUS=READY", flush=True)
        print(f"CYCLE_ID={cycle_id}", flush=True)
        print(f"PROJECT_MANIFEST={manifest_path}", flush=True)
        print(f"FINAL_VIDEO_PATH={manifest['output']}", flush=True)
        try:
            prior_publish = json.loads(recovery.publish_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            prior_publish = None
        if not isinstance(prior_publish, dict) or prior_publish.get("status") != "scheduled":
            prior_publish = None
        if prior_publish and not prior_publish.get("video_id"):
            prior_publish = None
        if prior_publish:
            print("UPLOAD_STATUS=SCHEDULED", flush=True)
            print(f"VIDEO_ID={prior_publish['video_id']}", flush=True)
            print(f"SCHEDULED_PUBLISH_TIME={prior_publish['publish_at']}", flush=True)
            context.finalize("SUCCESS", details={"published": True, "video_id": prior_publish["video_id"]})
            return 0
        if not publish_at:
            publish_at = os.environ.get("HERMES_DAILY_PUBLISH_AT") or next_available_publish_time()
        if not publish_at:
            publish_at = (datetime.now(timezone.utc) + timedelta(days=1)).replace(
                microsecond=0
            ).isoformat().replace("+00:00", "Z")
        metadata = manifest.get("publishing_metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        metadata = dict(metadata)
        if not str(metadata.get("title") or "").strip():
            metadata["title"] = str(manifest.get("selected_topic") or cycle_id)[:100]
        metadata["description"] = str(metadata.get("description") or "")
        if not isinstance(metadata.get("tags"), list):
            metadata["tags"] = []
        defects = metadata_defects(metadata)
        context.emit("publishing", "metadata_validation", "INFO", {
            "validation_status": "PASS" if not defects else "FAIL",
            "defects": defects, "upload_blocked": False,
        })
        if defects:
            log(f"METADATA_VALIDATION=FAILED; upload_not_blocked=true; defects={'; '.join(defects)}")
        else:
            log("METADATA_VALIDATION=PASSED; upload_not_blocked=true")
        manifest["publishing_metadata"] = metadata
        final_media = {
            "path": str(output_path), "artifact_sha256": digest,
            "size_bytes": output_path.stat().st_size,
        }
        context.emit("recovery", "artifact_integrity", "INFO", final_media)
        tags = ",".join(str(item) for item in metadata.get("tags", []))
        attempt = {"cycle_id": cycle_id, "status": "started", "artifact_sha256": digest,
                   "publish_at": publish_at, "started_at": datetime.now().astimezone().isoformat()}
        try:
            atomic_json(recovery.publish_path, attempt)
        except OSError as exc:
            log(f"PUBLISH_LEDGER_WARNING={type(exc).__name__}; continuing with schedule request")
        command = [sys.executable, str(BASE_DIR / "publish_youtube.py"), manifest["output"],
                   str(metadata.get("title", "")), publish_at, str(metadata.get("description", "")),
                   tags, str(manifest_path)]
        publish_env = _canonical_publish_environment(
            manifest_path, cycle_id, context.child_environment()
        )
        match = None
        result = None
        for slot_retry in range(20):
            target_slot = slot_for_publish_at(
                publish_at, json.loads(SCHEDULER_CONFIG.read_text(encoding="utf-8")),
            )
            command[4] = publish_at
            publish_env["HERMES_DAILY_UPLOAD_DATE"] = target_slot["day"]
            publish_env["HERMES_DAILY_UPLOAD_SLOT"] = target_slot["slot"]
            publish_env["HERMES_DAILY_PUBLISH_AT"] = publish_at
            attempt["publish_at"] = publish_at
            atomic_json(recovery.publish_path, attempt)
            result = subprocess.run(command, cwd=BASE_DIR, env=publish_env,
                                    capture_output=True, text=True, check=False)
            print(result.stdout, end="")
            if result.stderr:
                print(result.stderr, file=sys.stderr, end="")
            match = re.search(
                r"(?im)^VIDEO_ID\s*[:=]\s*([A-Za-z0-9_-]{11})\s*$", result.stdout or "",
            )
            if match:
                break
            detail = (result.stdout or "") + "\n" + (result.stderr or "")
            if (slot_retry < 19 and ("reserved by another run" in detail
                                     or "a confirmed upload already exists for" in detail
                                     or "is not in a publishable state" in detail)):
                next_time = next_available_publish_time(after_publish_at=publish_at)
                context.emit("publishing", "schedule_slot_deferred", "WARNING", {
                    "previous_publish_at": publish_at,
                    "next_publish_at": next_time,
                    "retry": slot_retry + 1,
                }, error="selected publishing slot closed before reservation")
                print(f"PUBLISH_SLOT_DEFERRED={publish_at}->{next_time}; retrying preserved render",
                      flush=True)
                publish_at = next_time
                continue
            break
        if match:
            attempt.update({"status": "scheduled", "video_id": match.group(1),
                            "finished_at": datetime.now().astimezone().isoformat()})
            try:
                atomic_json(recovery.publish_path, attempt)
            except OSError as exc:
                log(f"PUBLISH_LEDGER_WARNING={type(exc).__name__}; video ID is {match.group(1)}")
            try:
                _reconcile_resumed_publication(recovery, load_state())
            except Exception as exc:
                log(f"STATE_WRITE_WARNING={type(exc).__name__}; scheduled video ID is {match.group(1)}")
            print("UPLOAD_STATUS=SCHEDULED", flush=True)
            context.finalize("SUCCESS", details={"published": True, "video_id": match.group(1)})
            return 0
        attempt.update({"status": "unknown",
                        "return_code": result.returncode if result else None,
                        "finished_at": datetime.now().astimezone().isoformat()})
        try:
            atomic_json(recovery.publish_path, attempt)
        except OSError as exc:
            log(f"PUBLISH_LEDGER_WARNING={type(exc).__name__}; no video ID was returned")
        raise RuntimeError("YouTube returned no video ID; scheduling was not confirmed")
    except Exception as exc:
        context.emit("recovery", "failed", "FAILED", error=exc)
        context.finalize("FAILED", error=exc)
        print(f"RESUME_STATUS=FAILED\nRESUME_ERROR={type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 1


def _run_locked(args):
    log("========================================")
    log("Hermes YouTube Agent starting")
    log("========================================")

    if not check_system():
        log("SYSTEM_WARNING=some project folders are missing; continuing with scheduling attempt")

    try:
        state = load_state()
    except Exception as exc:
        log(f"STATE_READ_WARNING={type(exc).__name__}; continuing with empty counters")
        state = {}
    log("System check: OK")
    log(f"Videos created: {state.get('videos_created', 0)}")
    log(f"Videos uploaded: {state.get('videos_uploaded', 0)}")

    if args.fill_buffer:
        return fill_buffer()

    if args.resume:
        return _resume_cycle(args.resume, authorize_publish=args.authorize_publish,
                             publish_at=args.publish_at)

    if args.run:
        # Proceed with autonomous cycle even without explicit handoff
        return 0 if autonomous_cycle() else 1

    # Readiness checks must not mutate persistent production state.
    log("Orchestrator ready (read-only check; state unchanged).")
    log("Use --run to execute an autonomous Hermes cycle.")
    return 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Hermes YouTube production cycle controller")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--run", action="store_true", help="start a new production cycle")
    modes.add_argument("--fill-buffer", action="store_true", help="run the buffer-fill coordinator")
    modes.add_argument("--resume", metavar="CYCLE_ID", help="resume a saved cycle by ID")
    parser.add_argument("--authorize-publish", action="store_true",
                        help="deprecated; resume schedules automatically")
    parser.add_argument("--publish-at", help="optional ISO schedule timestamp")
    return parser.parse_args(argv)


def run(argv=None):
    """Serialize new, resumed, and buffer-fill operations."""
    args = parse_args(argv)
    lock_path = LOG_DIR / "production_cycle.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            message = "ORCHESTRATOR_STATUS=ALREADY_RUNNING; another production cycle is already running."
            print(message, flush=True)
            return 0
        try:
            return _run_locked(args)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

if __name__ == "__main__":
    raise SystemExit(run())
