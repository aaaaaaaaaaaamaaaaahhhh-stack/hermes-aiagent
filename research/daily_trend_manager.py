#!/usr/bin/env python3

import json
import os
import time
import re
import sys
import urllib.request
import urllib.error
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
from activity_monitor import safe_text
APIFY_ENV = Path(__file__).resolve().parents[1] / ".env"
APIFY_ACTOR = "2iWLixGxQU1GSSzci"
TIMEZONE = ZoneInfo("Asia/Kathmandu")

APIFY_DIR = BASE / "research" / "apify"
SELECTION_FILE = APIFY_DIR / "daily_selection.json"


def local_date():
    return datetime.now(TIMEZONE).date().isoformat()


def log(message):
    print(message, flush=True)


def read_token():
    if not APIFY_ENV.exists():
        return None

    for line in APIFY_ENV.read_text().splitlines():
        if line.strip().startswith("APIFY_API_TOKEN="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")

    return None


def request_json(url, token, method="GET", payload=None):
    data = None
    headers = {"Authorization": f"Bearer {token}"}

    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(
        url, data=data, headers=headers, method=method
    )

    with urllib.request.urlopen(req, timeout=45) as response:
        return json.loads(response.read().decode())


def collect_apify():
    token = read_token()
    if not token:
        raise RuntimeError("APIFY_API_TOKEN is unavailable")

    payload = {
        "countries": ["global"],
        "period": "daily",
        "maxSoundsPerCountry": 10,
        "includeSoundStats": True,
        "topShortsPerSound": 3,
    }

    started = request_json(
        f"https://api.apify.com/v2/acts/{APIFY_ACTOR}/runs?build=latest",
        token,
        method="POST",
        payload=payload,
    )

    run = started.get("data", {})
    run_id = run.get("id")

    if not run_id:
        raise RuntimeError("Apify did not return a run ID")

    for _ in range(36):
        time.sleep(5)
        status = request_json(
            f"https://api.apify.com/v2/actor-runs/{run_id}", token
        ).get("data", {})

        state = status.get("status")

        if state == "SUCCEEDED":
            dataset_id = status.get("defaultDatasetId")
            break

        if state in {"FAILED", "ABORTED", "TIMED-OUT"}:
            raise RuntimeError(f"Apify run ended with status {state}")
    else:
        raise RuntimeError("Apify run timed out while waiting")

    if not dataset_id:
        raise RuntimeError("Apify returned no dataset ID")

    records = request_json(
        f"https://api.apify.com/v2/datasets/{dataset_id}/items"
        "?format=json&clean=true",
        token,
    )

    snapshot = {
        "collected_at": datetime.now(TIMEZONE).isoformat(),
        "source": "apify_youtube_shorts_trending_sounds",
        "run_id": run_id,
        "dataset_id": dataset_id,
        "country": "global",
        "period": "daily",
        "record_count": len(records),
        "records": records,
    }

    snapshot_path = APIFY_DIR / f"{local_date()}_global_daily.json"
    temporary = snapshot_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
    temporary.replace(snapshot_path)

    return snapshot, str(snapshot_path)



POLICY_VERSION = "english_only_v1"

LANGUAGE_FIELDS = (
    "language", "audioLanguage", "trackLanguage",
    "originalLanguage", "lyricsLanguage", "detectedLanguage",
)

NON_ENGLISH_MARKERS = {
    "diwali", "holi", "garba", "baila", "montagem",
    "funk", "sertanejo", "corridos", "reggaeton",
    "bachata", "merengue", "cumbia", "samba",
    "desi", "punjabi", "bhojpuri", "hindi", "nepali",
}

ENGLISH_INDICATORS = {
    "the", "you", "your", "me", "my", "we", "our",
    "i", "am", "is", "are", "was", "were", "do",
    "don't", "love", "baby", "heart", "feel", "know",
    "want", "need", "life", "night", "day", "never",
    "always", "when", "where", "what", "why", "how",
    "with", "for", "and", "but", "because", "like",
}

NON_LATIN_RANGES = (
    (0x0900, 0x097F),   # Devanagari
    (0x0980, 0x09FF),   # Bengali
    (0x0A00, 0x0A7F),   # Gurmukhi
    (0x0A80, 0x0AFF),   # Gujarati
    (0x0B00, 0x0B7F),   # Oriya
    (0x0B80, 0x0BFF),   # Tamil
    (0x0C00, 0x0C7F),   # Telugu
    (0x0C80, 0x0CFF),   # Kannada
    (0x0D00, 0x0D7F),   # Malayalam
    (0x0400, 0x052F),   # Cyrillic
    (0x0600, 0x06FF),   # Arabic
    (0x4E00, 0x9FFF),   # Chinese
    (0x3040, 0x30FF),   # Japanese
    (0xAC00, 0xD7AF),   # Korean
)

def english_language_check(record):
    import re

    # Trust explicit language metadata when the actor supplies it.
    for field in LANGUAGE_FIELDS:
        value = record.get(field)
        if isinstance(value, str) and value.strip():
            language = value.strip().lower()
            if language in {"en", "eng", "english", "en-us", "en-gb"}:
                return True, "explicit English language metadata"
            return False, f"language metadata says {value}"

    title = str(record.get("soundTitle") or record.get("title") or "")
    artists = str(record.get("artists") or record.get("soundArtist") or "")
    shorts = record.get("topShorts", [])
    examples = " ".join(
        str(item.get("title", ""))
        for item in shorts if isinstance(item, dict)
    )
    text = f"{title} {examples}".lower()

    if any(
        any(low <= ord(char) <= high for low, high in NON_LATIN_RANGES)
        for char in text
    ):
        return False, "non-English writing system detected"

    words = set(re.findall(r"[a-z']+", text))

    if words & NON_ENGLISH_MARKERS:
        return False, "non-English language or music marker detected"

    if not words & ENGLISH_INDICATORS:
        return False, "English language cannot be established confidently"

    return True, "English text indicators; audio language not independently verified"


def score_sound(record):
    title = str(record.get("title", "")).lower()
    shorts = record.get("topShorts", [])
    examples = " ".join(
        str(item.get("title", "")).lower()
        for item in shorts if isinstance(item, dict)
    )
    text = f"{title} {examples}"

    relevance_terms = (
        "psychology", "psychological", "brain", "mind", "people",
        "human", "relationship", "love", "reaction", "behavior",
        "behaviour", "social", "emotion", "personality", "challenge",
        "quiz", "facts", "body language", "couple", "dating",
    )

    relevance = sum(1 for term in relevance_terms if term in text)
    growth = record.get("usageChangePercent") or 0

    try:
        growth = max(-100, min(100, float(growth)))
    except (TypeError, ValueError):
        growth = 0

    return relevance * 10 + growth


def select_sound(records):
    valid = []

    for record in records:
        if not isinstance(record, dict):
            continue
        if not (record.get("soundUrl") or record.get("songUrl")):
            continue
        if not (record.get("title") or record.get("soundTitle")):
            continue

        accepted, reason = english_language_check(record)
        if accepted:
            candidate = dict(record)
            candidate["_english_check_reason"] = reason
            valid.append(candidate)

    if not valid:
        return None

    chosen = max(valid, key=score_sound)

    return {
        "title": chosen.get("soundTitle") or chosen.get("title"),
        "artist": chosen.get("artists") or chosen.get("soundArtist") or "",
        "sound_url": chosen.get("soundUrl") or chosen.get("songUrl"),
        "sound_id": chosen.get("soundId"),
        "rank": chosen.get("rank"),
        "usage_change_percent": chosen.get("usageChangePercent"),
        "shorts_count": chosen.get("shortsCount"),
        "shorts_count_text": chosen.get("shortsCountText"),
        "selection_score": score_sound(chosen),
        "language": "English (conservative text-based filter)",
        "language_check": chosen["_english_check_reason"],
        "selection_reason": (
            "Highest-scoring candidate among sounds passing the English-only "
            "language filter. Audio language is not independently verified."
        ),
    }


def save_selection(data):
    temporary = SELECTION_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
    temporary.replace(SELECTION_FILE)


def original_chart_date(records):
    values = []
    for record in records:
        if not isinstance(record, dict):
            continue
        value = record.get("chartDate") or record.get("chart_date")
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            values.append(value)
    return max(values) if values else None


def main():
    APIFY_DIR.mkdir(parents=True, exist_ok=True)
    today = local_date()

    if SELECTION_FILE.exists():
        try:
            saved = json.loads(SELECTION_FILE.read_text(encoding="utf-8"))
            if saved.get("local_date") == today:
                if saved.get("status") in {"collection_failed", "collection_attempted"}:
                    snapshot_path = APIFY_DIR / f"{today}_global_daily.json"
                    if not snapshot_path.exists():
                        log("DAILY_TREND_STATUS=UNAVAILABLE_ALREADY_ATTEMPTED")
                        return 0
                elif saved.get("selection_policy") == POLICY_VERSION:
                    log(f"DAILY_TREND_STATUS={str(saved.get('status', 'reused')).upper()}")
                    log(f"DAILY_TREND_FRESHNESS={saved.get('freshness', 'unknown')}")
                    if saved.get("selected_sound"):
                        log("DAILY_TREND_SONG=" + str(saved["selected_sound"].get("title", "unknown")))
                    return 0
            if (
                saved.get("local_date") == today
                and saved.get("selection_policy") == POLICY_VERSION
            ):
                return 0
            if saved.get("local_date") == today:
                log("DAILY_TREND_POLICY_UPDATED=RESELECTING_FROM_EXISTING_SNAPSHOT")
        except Exception:
            log("Daily trend cache is unreadable; checking today's attempt record.")

    # Persist the attempt before making any external request.
    # Even a failure will not trigger another Apify run on the same day.
    attempt = {
        "local_date": today,
        "timezone": "Asia/Kathmandu",
        "status": "collection_attempted",
        "selected_sound": None,
    }
    save_selection(attempt)

    snapshot_path = APIFY_DIR / f"{today}_global_daily.json"

    try:
        if snapshot_path.exists():
            snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
            log("DAILY_TREND_SOURCE=EXISTING_SNAPSHOT")
        else:
            snapshot, _ = collect_apify()
            log("DAILY_TREND_SOURCE=APIFY")

        selected = select_sound(snapshot.get("records", []))
        chart_date = original_chart_date(snapshot.get("records", []))
        freshness = "unknown"
        if chart_date:
            freshness = "current" if chart_date >= today else "stale"

        result = {
            "local_date": today,
            "timezone": "Asia/Kathmandu",
            "selection_policy": POLICY_VERSION,
            "status": "selected" if selected else "no_suitable_sound",
            "snapshot_path": str(snapshot_path),
            "collected_at": snapshot.get("collected_at"),
            "retrieved_at": snapshot.get("collected_at"),
            "original_chart_date": chart_date,
            "freshness": freshness,
            "usage_rights_verified": False,
            "source_status": "available" if selected else "no_suitable_sound",
            "selected_at": datetime.now(TIMEZONE).isoformat(),
            "selected_sound": selected,
        }

        save_selection(result)

        if selected:
            log("DAILY_TREND_STATUS=SELECTED")
            log(f"DAILY_TREND_SONG={selected['title']}")
            log(f"DAILY_TREND_ARTIST={selected['artist']}")
        else:
            log("DAILY_TREND_STATUS=NO_SUITABLE_SOUND")

        return 0

    except Exception as exc:
        attempt["status"] = "collection_failed"
        attempt["error"] = safe_text(exc, 500)
        attempt["failed_at"] = datetime.now(TIMEZONE).isoformat()
        save_selection(attempt)
        log(f"DAILY_TREND_STATUS=FAILED: {safe_text(exc, 500)}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
