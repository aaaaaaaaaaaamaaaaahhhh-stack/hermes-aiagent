"""Fail-closed validation for title selection and publishing metadata."""
from __future__ import annotations

import math
import re

MIN_DESCRIPTION_HASHTAGS = 20
MAX_DESCRIPTION_HASHTAGS = 60
MIN_TITLE_HASHTAGS = 2
MAX_TITLE_HASHTAGS = 5

CORE_DESCRIPTION_HASHTAGS = (
    "#shorts", "#psychology", "#psychologyfacts", "#socialpsychology",
    "#socialskills", "#humanbehavior", "#communication", "#relationships",
    "#selfimprovement", "#personalgrowth", "#mindset", "#emotionalintelligence",
    "#bodylanguage", "#confidence", "#socialbehavior", "#lifeadvice",
    "#motivation", "#rap", "#hiphop", "#music",
)


def _is_finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def _titles(values):
    if not isinstance(values, list):
        return []
    result = []
    for value in values:
        title = value.get("title") if isinstance(value, dict) else value
        if isinstance(title, str) and title.strip():
            result.append(title.strip())
    return result


def ensure_description_hashtags(description, tags=()):
    """Keep 20-60 unique, niche-relevant hashtags in the description."""
    description = str(description or "").strip()
    matches = re.findall(r"(?<!\w)#[\w]+", description)
    hashtags = []
    seen = set()
    for hashtag in matches:
        if hashtag.casefold() not in seen:
            hashtags.append(hashtag)
            seen.add(hashtag.casefold())

    for value in [*(tags if isinstance(tags, list) else []), *CORE_DESCRIPTION_HASHTAGS]:
        hashtag = "#" + re.sub(r"[^A-Za-z0-9_]", "", str(value).replace("#", "").replace(" ", ""))
        if hashtag != "#" and hashtag.casefold() not in seen:
            hashtags.append(hashtag)
            seen.add(hashtag.casefold())
        if len(hashtags) >= MIN_DESCRIPTION_HASHTAGS:
            break
    hashtags = hashtags[:MAX_DESCRIPTION_HASHTAGS]
    prose = re.sub(r"(?<!\w)#[\w]+", "", description)
    prose = re.sub(r"\s+", " ", prose).strip()
    return (prose + " " + " ".join(hashtags)).strip()


def ensure_title_hashtags(title):
    """Add niche defaults as needed while keeping a title within YouTube's limit."""
    title = str(title or "").strip()
    original_hashtags = re.findall(r"(?<!\w)#[\w]+", title)
    hashtags = []
    seen = set()
    for hashtag in original_hashtags:
        if hashtag.casefold() not in seen:
            hashtags.append(hashtag)
            seen.add(hashtag.casefold())
        if len(hashtags) == MAX_TITLE_HASHTAGS:
            break
    for hashtag in ("#shorts", "#psychology", "#socialskills"):
        if hashtag.casefold() not in seen:
            hashtags.append(hashtag)
            seen.add(hashtag.casefold())
        if len(hashtags) >= MIN_TITLE_HASHTAGS:
            break

    prose = re.sub(r"(?<!\w)#[\w]+", "", title)
    prose = re.sub(r"\s+", " ", prose).strip()
    while len(" ".join(hashtags)) + 1 > 100 and len(hashtags) > MIN_TITLE_HASHTAGS:
        hashtags.pop()
    max_prose_length = max(0, 100 - len(" ".join(hashtags)) - 1)
    prose = prose[:max_prose_length].rstrip()
    return (prose + " " + " ".join(hashtags)).strip()


def metadata_defects(metadata):
    """Return all defects in the required title-selection and SEO contract."""
    if not isinstance(metadata, dict):
        return ["publishing_metadata must be an object"]

    defects = []
    title = str(metadata.get("title") or "").strip()
    if not title:
        defects.append("title is required")
    elif len(title) > 100:
        defects.append("title must be at most 100 characters")
    title_hashtags = re.findall(r"(?<!\w)#[\w]+", title)
    if not MIN_TITLE_HASHTAGS <= len(title_hashtags) <= MAX_TITLE_HASHTAGS:
        defects.append("title must contain 2-5 relevant hashtags")
    elif len({item.casefold() for item in title_hashtags}) != len(title_hashtags):
        defects.append("title hashtags must be unique")

    candidates = _titles(metadata.get("title_candidates"))
    if len(candidates) != 10 or len({item.casefold() for item in candidates}) != 10:
        defects.append("exactly 10 unique title_candidates are required")
    elif title and title.casefold() not in {item.casefold() for item in candidates}:
        defects.append("selected title must match one of title_candidates")
    raw_candidates = metadata.get("title_candidates")
    if isinstance(raw_candidates, list) and len(raw_candidates) == 10:
        candidate_by_title = {}
        for candidate in raw_candidates:
            if not isinstance(candidate, dict):
                defects.append("each title_candidate must include title, numeric score, and trigger")
                break
            candidate_title = str(candidate.get("title") or "").strip()
            candidate_score = candidate.get("score")
            if (not candidate_title or not _is_finite_number(candidate_score)
                    or not str(candidate.get("trigger") or "").strip()):
                defects.append("each title_candidate must include title, numeric score, and trigger")
                break
            candidate_by_title[candidate_title.casefold()] = candidate_score
        if title and title.casefold() in candidate_by_title:
            selected_score = metadata.get("selected_title_score")
            if selected_score != candidate_by_title[title.casefold()]:
                defects.append("selected_title_score must match the selected candidate score")

    alternatives = _titles(metadata.get("alternative_titles"))
    if len(alternatives) != 3 or len({item.casefold() for item in alternatives}) != 3:
        defects.append("exactly 3 unique alternative_titles are required")
    elif title and title.casefold() in {item.casefold() for item in alternatives}:
        defects.append("alternative_titles must not repeat the selected title")

    score = metadata.get("selected_title_score")
    if not _is_finite_number(score):
        defects.append("selected_title_score must be a finite number")
    if not str(metadata.get("selected_title_trigger") or "").strip():
        defects.append("selected_title_trigger is required")

    description = str(metadata.get("description") or "").strip()
    hashtags = re.findall(r"(?<!\w)#[\w]+", description)
    if not MIN_DESCRIPTION_HASHTAGS <= len(hashtags) <= MAX_DESCRIPTION_HASHTAGS:
        defects.append("description must contain 20-60 relevant hashtags")
    elif len({item.casefold() for item in hashtags}) != len(hashtags):
        defects.append("description hashtags must be unique")
    prose = re.sub(r"(?<!\w)#[\w]+", "", description).strip()
    sentences = [part for part in re.split(r"(?<=[.!?])\s+", prose) if part.strip()]
    if not 2 <= len(sentences) <= 4:
        defects.append("description must contain 2-4 concise sentences, excluding hashtags")
    if len(description) > 5000:
        defects.append("description must be at most 5000 characters")

    tags = metadata.get("tags")
    if not isinstance(tags, list) or len(tags) != 5:
        defects.append("exactly 5 metadata tags are required")
    else:
        clean_tags = [str(tag).strip() for tag in tags]
        if any(not tag for tag in clean_tags):
            defects.append("metadata tags must be non-empty")
        if len({tag.casefold() for tag in clean_tags}) != 5:
            defects.append("metadata tags must be unique")
        if any(len(tag) > 30 for tag in clean_tags):
            defects.append("each metadata tag must be at most 30 characters")
        if any("," in tag for tag in clean_tags):
            defects.append("metadata tags must not contain commas")
        if sum(len(tag) for tag in clean_tags) > 500:
            defects.append("metadata tags must total at most 500 characters")

    return defects


def require_valid_metadata(metadata):
    defects = metadata_defects(metadata)
    if defects:
        raise ValueError("; ".join(defects))
    return metadata
