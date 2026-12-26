#!/usr/bin/env python3
"""Lightweight evidence-based pre-publish gate for a finished Shorts artifact."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import fcntl
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from production.media_validation import validate_media
from publishing_metadata import (
    MAX_DESCRIPTION_HASHTAGS,
    MAX_TITLE_HASHTAGS,
    MIN_DESCRIPTION_HASHTAGS,
    MIN_TITLE_HASHTAGS,
)

BASE = Path(__file__).resolve().parent
CYCLES = (BASE / "growth_workspace" / "cycles").resolve()
FEEDBACK_LOG = BASE / "learning" / "retention_gate_feedback.jsonl"
HOOK_FORMATS = {
    "climax", "contrarian", "target_audience_callout", "fear_based",
    "authority", "time_sensitive", "abstract_concept", "did_you_know",
    "goal_led", "listicle",
}
NICHE_TERMS = {
    "psychology", "behavior", "behaviour", "relationship", "social",
    "attraction", "cognitive", "bias", "communication", "attention",
    "memory", "perception", "emotion", "habit", "friendship",
    "conversation", "dating", "decision", "people",
}


def tokens(value: str) -> list[str]:
    return re.findall(r"[\w’'-]+", str(value).casefold())


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+", text.strip()) if part.strip()]


def _metadata_check(metadata: dict) -> list[str]:
    errors = []
    title = str(metadata.get("title", "")).strip()
    description = str(metadata.get("description", "")).strip()
    tags = metadata.get("tags")
    if not title or len(title) > 100:
        errors.append("metadata title is empty or exceeds 100 characters")
    title_hashtags = re.findall(r"(?<!\w)#[\w]+", title)
    if not MIN_TITLE_HASHTAGS <= len(title_hashtags) <= MAX_TITLE_HASHTAGS:
        errors.append("metadata title must contain 2-5 relevant hashtags")
    elif len({item.casefold() for item in title_hashtags}) != len(title_hashtags):
        errors.append("metadata title hashtags contain duplicates")
    if not description:
        errors.append("metadata description is empty")
        return errors
    body = re.sub(r"(?<!\w)#\w+", "", description).strip()
    hashtags = re.findall(r"(?<!\w)#\w+", description)
    if not 2 <= len(_sentences(body)) <= 4:
        errors.append("description must contain 2-4 concise sentences")
    if not MIN_DESCRIPTION_HASHTAGS <= len(hashtags) <= MAX_DESCRIPTION_HASHTAGS:
        errors.append("description must contain 20-60 relevant hashtags")
    elif len({item.casefold() for item in hashtags}) != len(hashtags):
        errors.append("description hashtags contain duplicates")
    if not isinstance(tags, list) or len(tags) != 5:
        errors.append("metadata must contain exactly 5 relevant tags")
    elif len({str(tag).casefold() for tag in tags}) != len(tags):
        errors.append("metadata tags contain duplicates")
    return errors


def evaluate_manifest(manifest_path: str | Path, *, media_validator: Callable = validate_media,
                      deep_media_validation: bool = True) -> dict:
    path = Path(manifest_path).resolve(strict=True)
    if not path.is_relative_to(CYCLES):
        raise ValueError("manifest must be inside growth_workspace/cycles")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a JSON object")
    cycle_id = str(manifest.get("cycle_id", "")).strip()
    if not cycle_id or path.parent.name != cycle_id:
        raise ValueError("manifest cycle_id must match its cycle directory")

    script_path = Path(str(manifest.get("script_path", ""))).resolve(strict=True)
    if not script_path.is_relative_to(path.parent):
        raise ValueError("script must be inside the current cycle directory")
    script = script_path.read_text(encoding="utf-8").strip()
    script_hash = hashlib.sha256(script_path.read_bytes()).hexdigest()
    topic = str(manifest.get("selected_topic") or manifest.get("topic") or "").strip()
    viewer_relevance = str(manifest.get("viewer_relevance", "")).strip()
    topic_evaluation = manifest.get("topic_evaluation") if isinstance(manifest.get("topic_evaluation"), dict) else {}
    retention = manifest.get("retention") if isinstance(manifest.get("retention"), dict) else {}
    hook = str(retention.get("hook", manifest.get("hook", ""))).strip()
    hook_format = str(retention.get("hook_format", "")).strip().casefold()
    curiosity = str(retention.get("curiosity_gap", "")).strip()
    payoff = str(retention.get("payoff", "")).strip()
    replay_potential = str(retention.get("replay_potential", "")).strip()
    hook_candidates = retention.get("hook_candidates", [])
    if not isinstance(hook_candidates, list):
        hook_candidates = []
    clips = manifest.get("clips")
    if not isinstance(clips, list) or not clips:
        raise ValueError("manifest must contain rendered clips")
    output_value = str(manifest.get("output") or manifest.get("final_video_path") or "")
    output = Path(output_value).resolve()
    if output.parent != path.parent:
        raise ValueError("final video must be inside the current cycle directory")
    if not output.is_file() or output.stat().st_size == 0:
        raise FileNotFoundError(f"cycle final video is missing or empty: {output}")
    artifact_hash = hashlib.sha256(output.read_bytes()).hexdigest()
    if manifest.get("artifact_sha256") != artifact_hash:
        raise ValueError("manifest artifact_sha256 does not match final video")

    rubric = {}
    evidence = {}
    errors = []

    # Topic: concrete topic, niche fit, and a real viewer-relevance statement.
    niche_match = bool(NICHE_TERMS.intersection(tokens(topic)))
    relevance_ok = len(tokens(viewer_relevance)) >= 8
    expected_weights = {
        "curiosity_potential": 20, "audience_familiarity": 15,
        "emotional_relevance": 15, "visual_storytelling": 15,
        "shareability_discussion": 15, "niche_relevance": 10,
        "researchability_reliability": 10,
    }
    topic_factors = topic_evaluation.get("factors", {})
    topic_weights = topic_evaluation.get("weights", {})
    try:
        topic_factor_values = {key: float(topic_factors[key]) for key in expected_weights}
        topic_score_ok = (
            topic_weights == expected_weights
            and all(0 <= topic_factor_values[key] <= expected_weights[key] for key in expected_weights)
            and abs(sum(topic_factor_values.values()) - float(topic_evaluation.get("score"))) < 0.11
            and bool(str(topic_evaluation.get("rationale", "")).strip())
        )
    except (KeyError, TypeError, ValueError):
        topic_score_ok = False
    rubric["topic"] = ((5 if topic else 0) + (5 if niche_match else 0)
                       + (5 if relevance_ok and topic_score_ok else 0))
    evidence["topic"] = {"topic_present": bool(topic), "niche_match": niche_match,
                         "viewer_relevance_words": len(tokens(viewer_relevance)),
                         "weighted_topic_evaluation_valid": topic_score_ok}

    # Hook: one named format, first in narration, brief, and visually opened.
    script_tokens = tokens(script)
    hook_tokens = tokens(hook)
    first_role = str(clips[0].get("visual_role", "")).casefold()
    first_caption = str(clips[0].get("caption", "")).strip()
    hook_matches = bool(hook_tokens and script_tokens[:len(hook_tokens)] == hook_tokens)
    hook_short = 1 <= len(hook_tokens) <= 7
    candidate_lines = {
        " ".join(tokens(str(item.get("line", ""))))
        for item in hook_candidates if isinstance(item, dict)
    }
    candidate_checks_ok = (
        len(candidate_lines) >= 5
        and " ".join(hook_tokens) in candidate_lines
        and str(retention.get("selected_hook_reason", "")).strip() != ""
        and all(isinstance(item, dict) and all(
            str((item.get("checks") or {}).get(key, "")).strip()
            for key in ("clarity", "curiosity", "emotional_relevance", "credibility", "immediate_comprehension")
        ) and str(item.get("format", "")).strip().casefold() in HOOK_FORMATS
            for item in hook_candidates[:5])
    )
    rubric["hook"] = ((4 if hook_format in HOOK_FORMATS else 0)
                      + (8 if hook_matches and hook_short else 0)
                      + (5 if "hook" in first_role else 0)
                      + (3 if first_caption else 0))
    evidence["hook"] = {"format": hook_format, "valid_format": hook_format in HOOK_FORMATS,
                        "words": len(hook_tokens), "starts_script": hook_matches,
                        "candidate_count": len(candidate_lines), "candidate_checks_recorded": candidate_checks_ok,
                        "first_visual_role": first_role, "opening_caption_present": bool(first_caption)}

    # Script: concise length, explicit curiosity line, and complete ordered narration map.
    cursor = 0
    mapped = True
    passage_tokens = []
    for clip in clips:
        passage = tokens(str(clip.get("narration_text", "")))
        if not passage or script_tokens[cursor:cursor + len(passage)] != passage:
            mapped = False
            break
        cursor += len(passage)
        passage_tokens.extend(passage)
    mapped = mapped and cursor == len(script_tokens)
    curiosity_tokens = tokens(curiosity)
    curiosity_present = bool(curiosity_tokens and curiosity_tokens == script_tokens[:len(curiosity_tokens)]
                             or curiosity_tokens and any(
                                 script_tokens[i:i + len(curiosity_tokens)] == curiosity_tokens
                                 for i in range(max(1, len(script_tokens) // 2))))
    script_words = len(script_tokens)
    script_sentences = len(_sentences(script))
    short_sentences = all(len(tokens(line)) <= 22 for line in _sentences(script))
    rubric["retention"] = ((12 if curiosity_present else 0)
                           + (8 if mapped else 0))
    rubric["clarity"] = ((5 if 30 <= script_words <= 100 else 0)
                         + (5 if script_sentences >= 3 else 0)
                         + (5 if short_sentences else 0))
    evidence["script"] = {"word_count": script_words, "sentence_count": script_sentences,
                          "curiosity_gap_in_opening_half": curiosity_present,
                          "scene_narration_covers_script_in_order": mapped,
                          "all_sentences_at_most_22_words": short_sentences}

    # Visuals: short beats, several distinct relevant sources, subtle motion.
    durations = []
    paths = set()
    motions = []
    for clip in clips:
        try:
            durations.append(float(clip.get("duration", 0)))
        except (TypeError, ValueError):
            durations.append(0.0)
        paths.add(str(clip.get("path", "")))
        motions.append(str(clip.get("motion", "static")).casefold())
    source_files = [Path(str(clip.get("path", ""))).resolve() for clip in clips]
    source_files_ok = all(
        source.is_file() and source.suffix.casefold() in {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
        for source in source_files
    )
    pacing_ok = bool(durations) and all(3.0 <= item <= 4.5 for item in durations)
    distinct_sources = len(paths) >= min(4, len(clips)) and all(paths) and source_files_ok
    motion_ok = sum(motion not in {"", "static", "none"} for motion in motions) >= max(1, len(clips) // 2)
    # The installed renderer currently implements hard cuts only; do not let
    # manifest metadata claim an unimplemented fade or dissolve.
    transitions_ok = all(str(clip.get("transition", "")).casefold() in {"cut", "none"}
                         for clip in clips)
    rubric["visuals"] = ((5 if len(clips) >= 4 else 0)
                         + (5 if pacing_ok else 0)
                         + (3 if distinct_sources else 0)
                         + (1 if motion_ok else 0)
                         + (1 if transitions_ok else 0))
    evidence["visuals"] = {"clip_count": len(clips), "durations_seconds": durations,
                           "all_beats_3_to_4_5_seconds": pacing_ok,
                           "distinct_sources": len(paths), "source_files_valid": source_files_ok,
                           "motion_varies": motion_ok, "transitions_supported": transitions_ok}

    # Captions: brief, rendered in the Shorts safe band, aligned to speech.
    caption_ok = all(
        0 < len(str(clip.get("caption", "")).strip()) <= 42
        and len(str(clip.get("caption", "")).split()) <= 6 for clip in clips
    )
    safe_positions = []
    for clip in clips:
        try:
            safe_positions.append(0.55 <= float(clip.get("caption_y_fraction", 0.64)) <= 0.72)
        except (TypeError, ValueError):
            safe_positions.append(False)
    safe_zone_ok = all(safe_positions)
    caption_sync_ok = mapped and all(str(clip.get("caption", "")).strip() for clip in clips)
    rubric["captions"] = ((3 if caption_ok else 0)
                          + (3 if safe_zone_ok else 0)
                          + (4 if caption_sync_ok else 0))
    evidence["captions"] = {"all_short_readable_captions": caption_ok,
                            "all_in_safe_zone": safe_zone_ok,
                            "aligned_to_ordered_narration": caption_sync_ok}

    # Payoff: verified at the end of the script, represented by the final scene,
    # and a concrete replay cue that connects back to the opening.
    last_role = str(clips[-1].get("visual_role", "")).casefold()
    payoff_tokens = tokens(payoff)
    payoff_matches = bool(payoff_tokens and script_tokens[-len(payoff_tokens):] == payoff_tokens)
    replay_ok = len(tokens(replay_potential)) >= 8
    rubric["payoff"] = ((2 if payoff_matches else 0)
                        + (2 if "payoff" in last_role else 0)
                        + (1 if replay_ok else 0))

    music = manifest.get("rendered_music_path") or manifest.get("music")
    audio_rights_ok = not music
    if music:
        try:
            music_path = Path(str(music)).resolve(strict=True)
            music_hash = hashlib.sha256(music_path.read_bytes()).hexdigest()
            license_path = Path(str(music_path) + ".license.json")
            license_data = json.loads(license_path.read_text(encoding="utf-8"))
            audio_rights_ok = (
                license_data.get("usage_rights_verified") is True
                and license_data.get("sha256") == music_hash
                and manifest.get("rendered_music_sha256", music_hash) == music_hash
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            audio_rights_ok = False
    if not audio_rights_ok:
        errors.append("music requires verified usage rights and evidence, or must be omitted")
    evidence["audio_rights"] = {"music_present": bool(music), "rights_verified": audio_rights_ok}
    evidence["payoff"] = {"payoff_is_final_script_line": payoff_matches,
                          "final_visual_role": last_role,
                          "replay_potential_explained": replay_ok}

    critical_checks = {
        "hook": rubric["hook"] >= 16,
        "weighted_topic_evaluation": topic_score_ok,
        "five_hook_candidates": candidate_checks_ok,
        "retention": rubric["retention"] >= 16,
        "script_clarity": rubric["clarity"] >= 10,
        "visual_pacing": pacing_ok,
        "visual_sources": source_files_ok,
        "caption_readability": caption_ok,
        "caption_safe_zone": safe_zone_ok,
        "caption_sync": caption_sync_ok,
        "payoff": payoff_matches and "payoff" in last_role,
        "audio_rights": audio_rights_ok,
    }
    for check, passed in critical_checks.items():
        if not passed:
            errors.append(f"required retention check failed: {check}")

    metadata = manifest.get("publishing_metadata")
    if not isinstance(metadata, dict):
        errors.append("manifest is missing publishing_metadata based on the finished video")
        metadata_errors = ["publishing_metadata missing"]
    else:
        metadata_errors = _metadata_check(metadata)
        title_terms = set(tokens(str(metadata.get("title", ""))))
        content_terms = set(tokens(topic + " " + script))
        if len(title_terms & content_terms) < 2:
            metadata_errors.append("metadata title does not clearly match the finished video's topic/script")
        description_terms = set(tokens(str(metadata.get("description", "")))) - {
            "the", "and", "for", "this", "that", "with", "from", "your", "you", "can", "may",
        }
        if len(description_terms & content_terms) < 3:
            metadata_errors.append("metadata description does not reflect the finished video's topic/script")
        tags = metadata.get("tags")
        if isinstance(tags, list):
            tag_terms = set(tokens(" ".join(str(tag) for tag in tags)))
            if len(tag_terms & content_terms) < 3:
                metadata_errors.append("metadata tags do not meaningfully match the finished video's content")
        errors.extend(metadata_errors)
    try:
        media = media_validator(output, min_duration_s=3.0, max_duration_s=60.0,
                                deep=deep_media_validation)
    except Exception as exc:
        media = {"valid": False, "error": f"{type(exc).__name__}: {exc}"}
        errors.append("final media validation failed: " + media["error"])
    else:
        media["valid"] = True

    score = sum(rubric.values())
    if not mapped:
        errors.append("clip narration passages do not cover the script exactly in order")
    # The numeric rubric is coaching feedback. Scheduling is blocked by failed
    # hard checks or invalid media, not by the aggregate score alone.
    report = {
        "cycle_id": cycle_id,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "manifest_path": str(path),
        "manifest_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "script_path": str(script_path),
        "script_sha256": script_hash,
        "output": str(output),
        "artifact_sha256": artifact_hash,
        "score": score,
        "rubric_max": {"hook": 20, "retention": 20, "topic": 15,
                       "clarity": 15, "visuals": 15, "captions": 10, "payoff": 5},
        "rubric": rubric,
        "evidence": evidence,
        "critical_checks": critical_checks,
        "media_validation": media,
        "metadata_validation": {"passed": not bool(metadata_errors)},
        "passed": not errors and media.get("valid") is True,
        "score_is_advisory": True,
        "errors": errors,
    }
    return report


def write_report(report: dict, path: Path) -> None:
    # Keep durable, deduplicated feedback for later cycles. The publishing
    # wrapper may evaluate the same cycle more than once.
    FEEDBACK_LOG.parent.mkdir(parents=True, exist_ok=True)
    feedback_key = (report.get("cycle_id"), report.get("manifest_sha256"),
                    report.get("artifact_sha256"))
    feedback_fd = os.open(FEEDBACK_LOG, os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600)
    try:
        fcntl.flock(feedback_fd, fcntl.LOCK_EX)
        with os.fdopen(os.dup(feedback_fd), "r", encoding="utf-8") as existing:
            seen = False
            for line in existing:
                try:
                    item = json.loads(line)
                    if (item.get("cycle_id"), item.get("manifest_sha256"),
                            item.get("artifact_sha256")) == feedback_key:
                        seen = True
                        break
                except (json.JSONDecodeError, AttributeError):
                    continue
        if not seen:
            feedback = {
                "cycle_id": report.get("cycle_id"),
                "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "score": report.get("score"),
                "rubric": report.get("rubric", {}),
                "evidence": report.get("evidence", {}),
                "failed_checks": [key for key, passed in report.get("critical_checks", {}).items() if not passed],
                "errors": report.get("errors", []),
                "manifest_sha256": report.get("manifest_sha256"),
                "artifact_sha256": report.get("artifact_sha256"),
            }
            os.write(feedback_fd, (json.dumps(feedback, ensure_ascii=False) + "\n").encode("utf-8"))
            os.fsync(feedback_fd)
    finally:
        os.close(feedback_fd)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".retention_qc_", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("Usage: retention_quality_gate.py CYCLE_PROJECT_MANIFEST.json", file=sys.stderr)
        return 2
    try:
        report = evaluate_manifest(args[0])
        report_path = Path(report["manifest_path"]).parent / "retention_qc.json"
        write_report(report, report_path)
    except Exception as exc:
        print(f"RETENTION_QC_STATUS=FAILED\nRETENTION_QC_ERROR={type(exc).__name__}: {exc}", flush=True)
        return 1
    status = "PASS" if report["passed"] else "FAIL"
    print(f"RETENTION_QC_STATUS={status}", flush=True)
    print(f"RETENTION_QC_SCORE={report['score']}/100", flush=True)
    print(f"RETENTION_QC_REPORT={report_path}", flush=True)
    print(f"RETENTION_QC_ARTIFACT_SHA256={report['artifact_sha256']}", flush=True)
    if report["errors"]:
        print("RETENTION_QC_ERRORS=" + " | ".join(report["errors"]), flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
