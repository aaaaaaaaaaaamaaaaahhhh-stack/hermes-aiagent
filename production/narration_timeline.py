"""Validate and map spoken script passages to Edge TTS word-boundary timing."""
from __future__ import annotations

import re
import json
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any


def words(text: str) -> list[str]:
    """Normalize punctuation while preserving spoken contractions and word order."""
    return [item.replace("’", "'").casefold()
            for item in re.findall(r"[\w]+(?:['’][\w]+)*", str(text))]


def exact_word_passage(script: str, start: int, stop: int) -> str:
    """Return a source slice for normalized word indices, preserving punctuation."""
    spans = list(re.finditer(r"[\w]+(?:['’][\w]+)*", script))
    if start < 0 or stop <= start or stop > len(spans):
        raise ValueError("script word passage indices are outside the source text")
    return script[spans[start].start():spans[stop - 1].end()]




def assign_exact_narration_passages(
    script: str,
    clips: list[dict],
) -> list[dict]:
    """Assign exact contiguous script passages to clips without rewriting words."""
    spans = list(re.finditer(r"[\w]+(?:['’][\w]+)*", script))
    total_words = len(spans)
    clip_count = len(clips)

    if total_words == 0:
        raise ValueError("script contains no words")
    if clip_count == 0:
        raise ValueError("cannot assign narration without clips")
    if clip_count > total_words:
        raise ValueError("there are more clips than script words")

    if all(clip.get("narration_passage_locked") is True for clip in clips):
        locked = [dict(clip) for clip in clips]
        assigned = [token for clip in locked if not clip.get("visual_only")
                    for token in words(str(clip.get("narration_text", "")))]
        if assigned != words(script):
            raise ValueError("locked clip narration passages do not cover the script in order")
        return locked

    weights = []
    for clip in clips:
        try:
            weight = float(clip.get("narration_weight_s", clip.get("duration", 1.0)))
        except (TypeError, ValueError):
            weight = 1.0
        weights.append(max(weight, 0.1))

    total_weight = sum(weights)
    result = []
    start = 0
    cumulative_weight = 0.0

    for index, clip in enumerate(clips):
        cumulative_weight += weights[index]

        if index == clip_count - 1:
            stop = total_words
        else:
            target = round(total_words * cumulative_weight / total_weight)
            minimum = start + 1
            maximum = total_words - (clip_count - index - 1)
            stop = max(minimum, min(target, maximum))

        updated = dict(clip)
        updated["narration_text"] = exact_word_passage(script, start, stop)
        result.append(updated)
        start = stop

    assigned = [
        token
        for clip in result
        for token in words(clip["narration_text"])
    ]

    if assigned != words(script):
        raise ValueError("assigned narration does not exactly match the script")

    return result

def build_timeline(script: str, clips: list[dict], boundaries: list[dict],
                   audio_duration_s: float) -> list[dict[str, float]]:
    """Build clip intervals from actual TTS word timestamps.

    Clip narration must partition the complete script exactly once. The TTS
    boundary tokens must in turn match that script exactly, so no estimated
    word-rate timing can silently masquerade as alignment.
    """
    script_words = words(script)
    if not script_words or not clips:
        raise ValueError("script and clip passages must be nonempty")
    try:
        duration = float(audio_duration_s)
    except (TypeError, ValueError):
        raise ValueError("narration duration is invalid") from None
    if duration <= 0:
        raise ValueError("narration duration must be positive")

    clip_ranges = []
    cursor = 0
    for index, clip in enumerate(clips):
        passage = words(str(clip.get("narration_text", "")))
        if not passage or script_words[cursor:cursor + len(passage)] != passage:
            raise ValueError(f"clip {index + 1} narration is not the next exact script passage")
        clip_ranges.append((cursor, cursor + len(passage)))
        cursor += len(passage)
    if cursor != len(script_words):
        raise ValueError("clip narration passages do not cover the complete script exactly once")

    timed_words = []
    for item in boundaries:
        if not isinstance(item, dict):
            raise ValueError("word timing entry must be an object")
        token_list = words(str(item.get("text", "")))
        if not token_list:
            raise ValueError("Edge TTS word boundary contains no spoken text")
        try:
            start, end = float(item["start_s"]), float(item["end_s"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("word timing is missing valid start_s/end_s") from None
        if start < 0 or end <= start or end > duration + 0.1:
            raise ValueError("word timing falls outside the narration duration")
        if timed_words and start < timed_words[-1]["start_s"]:
            raise ValueError("word timings are not in spoken order")
        # Edge TTS may emit one boundary for a hyphenated or compound spoken
        # unit. Map each normalized script token to that same real audio span.
        timed_words.extend({"text": token, "start_s": start, "end_s": end}
                           for token in token_list)

    if [item["text"] for item in timed_words] != script_words:
        raise ValueError("Edge TTS word boundaries do not match the narration script exactly")

    def cut_time(word_index: int) -> float:
        left = timed_words[word_index - 1]["end_s"]
        right = timed_words[word_index]["start_s"]
        return max(left, min(right, (left + right) / 2.0))

    result = []
    for index, (start_word, end_word) in enumerate(clip_ranges):
        start_s = 0.0 if index == 0 else cut_time(start_word)
        end_s = duration if index == len(clip_ranges) - 1 else cut_time(end_word)
        if clips[index].get("timeline_start_s") is not None:
            start_s = float(clips[index]["timeline_start_s"])
        if clips[index].get("timeline_end_s") is not None:
            end_s = float(clips[index]["timeline_end_s"])
        if end_s <= start_s:
            raise ValueError(f"clip {index + 1} has an empty or reversed audio interval")
        result.append({
            "start_s": round(start_s, 3),
            "end_s": round(end_s, 3),
            "duration_s": round(end_s - start_s, 3),
            "first_word_index": start_word,
            "end_word_index": end_word,
        })
    if any(clip.get("timeline_start_s") is not None or clip.get("timeline_end_s") is not None
           for clip in clips):
        expected_start = float(clips[0].get("timeline_start_s", 0.0))
        if (abs(result[0]["start_s"] - expected_start) > 0.05
                or abs(result[-1]["end_s"] - duration) > 0.05
                or any(abs(left["end_s"] - right["start_s"]) > 0.05
                       for left, right in zip(result, result[1:]))):
            raise ValueError("explicit clip handoff times must cover narration continuously")
    return result


def expand_clip_beats(script: str, clips: list[dict], boundaries: list[dict],
                     timeline: list[dict], *, max_seconds: float = 3.0,
                     min_seconds: float = 2.0, start_time_s: float = 0.0) -> list[dict]:
    """Create 2-3s beats across the complete narration using real word times."""
    script_words = words(script)
    timed = []
    for event in boundaries:
        event_words = words(str(event.get("text", "")))
        timed.extend({"start_s": float(event["start_s"]), "end_s": float(event["end_s"])}
                     for _ in event_words)
    if len(timed) != len(script_words) or len(clips) != len(timeline):
        raise ValueError("cannot split scenes without complete aligned word timing")
    total = float(timeline[-1]["end_s"])
    start_time = float(start_time_s)
    span = total - start_time
    if span <= 0:
        raise ValueError("narration beat timeline has no positive duration")
    min_count = max(1, int((span - 1e-9 + max_seconds - 1e-12) // max_seconds))
    max_count = min(len(timed), int((span + 1e-9) // min_seconds))
    if min_count > max_count:
        raise ValueError("narration duration cannot be divided into valid 2-3s beats")
    clip_ranges = [(item["first_word_index"], item["end_word_index"])
                   for item in timeline]

    # Greedily taking the nearest cut can strand the final beat even when a
    # valid word-boundary partition exists. Search the small set of possible
    # cuts with memoization, preferring beats near the ideal equal duration.
    cut_times = {}
    for word_idx in range(1, len(timed)):
        left, right = timed[word_idx - 1], timed[word_idx]
        if left != right:
            cut_times[word_idx] = (left["end_s"] + right["start_s"]) / 2

    tail_index = next((i for i, clip in enumerate(clips)
                       if clip.get("visual_role") == "pexels_narration_tail"), None)
    forced_cut_indices = set()
    if tail_index is not None:
        handoff_word = clip_ranges[tail_index][0]
        handoff_time = clips[tail_index].get("timeline_start_s")
        if handoff_time is not None:
            cut_times[handoff_word] = float(handoff_time)
            forced_cut_indices.add(handoff_word)

    cuts = None
    ideal_count = max(min_count, min(max_count, round(span / 2.5)))
    candidate_counts = sorted(range(min_count, max_count + 1),
                              key=lambda value: (abs(value - ideal_count), value))
    for count in candidate_counts:
        @lru_cache(maxsize=None)
        def best_partition(part, previous_idx):
            if part == count:
                return (0.0, ()) if previous_idx == len(timed) else None
            remaining_after = count - part - 1
            lower = previous_idx + 1
            upper = len(timed) - remaining_after
            previous_time = start_time if previous_idx == 0 else cut_times.get(previous_idx)
            if previous_time is None:
                return None
            best = None
            for word_idx in range(lower, upper + 1):
                if any(previous_idx < boundary < word_idx for boundary in forced_cut_indices):
                    break
                if word_idx == len(timed):
                    cut_time = total
                else:
                    cut_time = cut_times.get(word_idx)
                    if cut_time is None:
                        continue
                beat_duration = cut_time - previous_time
                is_short_tail = (
                    tail_index is not None and part == count - 1
                    and previous_idx == clip_ranges[tail_index][0]
                )
                minimum_duration = 0.05 if is_short_tail else min_seconds
                if not minimum_duration <= beat_duration <= max_seconds:
                    continue
                tail = best_partition(part + 1, word_idx)
                if tail is None:
                    continue
                candidate = (abs(beat_duration - span / count) + tail[0],
                             (word_idx,) + tail[1])
                if best is None or candidate[0] < best[0]:
                    best = candidate
            return best

        solution = best_partition(0, 0)
        if solution is not None:
            word_indices = (0,) + solution[1]
            cuts = [(word_idx, start_time if word_idx == 0 else
                     total if word_idx == len(timed) else cut_times[word_idx])
                    for word_idx in word_indices]
            break
    if cuts is None:
        raise ValueError("no word-boundary partition can split narration into valid 2-3s beats")

    result = []
    path_use_counts = {}
    for (word_start, time_start), (word_stop, time_stop) in zip(cuts, cuts[1:]):
        duration = time_stop - time_start
        is_short_tail = (
            tail_index is not None and word_start == clip_ranges[tail_index][0]
            and time_start >= float(clips[tail_index].get("timeline_start_s", 0)) - 0.01
        )
        minimum_duration = 0.05 if is_short_tail else min_seconds
        if not minimum_duration <= duration <= max_seconds:
            raise ValueError(f"aligned scene beat is {duration:.2f}s; cannot safely split narration")
        midpoint = (word_start + word_stop) // 2
        source_index = next((i for i, (lo, hi) in enumerate(clip_ranges)
                             if lo <= midpoint < hi), len(clips) - 1)
        beat = dict(clips[source_index])
        # A narration beat can be slightly longer than the short source clip
        # selected for its parent passage. Prefer another already-selected
        # source from the same project that can cover the full beat instead of
        # handing an impossible duration to the renderer. Nearest clip index
        # keeps the replacement close to the same scene context.
        source_duration = float(beat.get("duration", 0) or 0)
        if source_duration + 0.05 < duration:
            compatible = [
                i for i, candidate in enumerate(clips)
                if float(candidate.get("duration", 0) or 0) + 0.05 >= duration
            ]
            if not compatible:
                raise ValueError(
                    f"no selected footage source can cover the {duration:.2f}s narration beat"
                )
            source_index = min(compatible, key=lambda i: (abs(i - source_index), i))
            beat = dict(clips[source_index])
        # Prefer a source that has not appeared in this short. If every
        # selected source has already appeared, choose a different source
        # from the current beat where one is available; novelty never blocks rendering.
        chosen_path = str(beat.get("path", ""))
        if path_use_counts.get(chosen_path, 0):
            alternatives = [] if beat.get("visual_role") == "generated_short_story" else [
                (i, candidate) for i, candidate in enumerate(clips)
                if str(candidate.get("path", "")) != str(beat.get("path", ""))
                and float(candidate.get("duration", 0) or 0) + 0.05 >= duration
            ]
            if alternatives:
                unused = [pair for pair in alternatives
                          if not path_use_counts.get(str(pair[1].get("path", "")), 0)]
                choices = unused or alternatives
                source_index, alternate = min(
                    choices, key=lambda pair: (abs(pair[0] - source_index), pair[0])
                )
                beat = dict(alternate)
        beat["narration_text"] = exact_word_passage(script, word_start, word_stop)
        beat["caption"] = " ".join(beat["narration_text"].split()[:6])[:42]
        beat["duration"] = round(duration, 3)
        if is_short_tail:
            beat["allow_short_scene"] = True
        beat["narration_start_s"] = round(time_start, 3)
        beat["narration_end_s"] = round(time_stop, 3)
        beat["caption_start_s"] = round(time_start, 3)
        beat["caption_end_s"] = round(time_stop, 3)
        beat["source_offset_s"] = 0.0
        result.append(beat)
        used_path = str(beat.get("path", ""))
        path_use_counts[used_path] = path_use_counts.get(used_path, 0) + 1
    return result


def edge_ticks_to_seconds(offset: Any, duration: Any) -> tuple[float, float]:
    """Convert Edge TTS 100-nanosecond ticks into half-open seconds."""
    try:
        start = float(offset) / 10_000_000
        length = float(duration) / 10_000_000
    except (TypeError, ValueError):
        raise ValueError("Edge TTS boundary offset/duration must be numeric") from None
    return start, start + length


def probe_audio_duration(path: str | Path, runner=subprocess.run) -> float:
    result = runner([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=duration:format=duration", "-of", "json", str(path),
    ], capture_output=True, text=True, timeout=30, check=False)
    if result.returncode:
        raise ValueError("ffprobe could not read narration duration")
    data = json.loads(result.stdout)
    streams = data.get("streams", [])
    duration = (streams[0].get("duration") if streams else None) or data.get("format", {}).get("duration")
    try:
        duration = float(duration)
    except (TypeError, ValueError):
        raise ValueError("narration duration is missing from ffprobe output") from None
    if duration <= 0:
        raise ValueError("narration duration must be positive")
    return duration
