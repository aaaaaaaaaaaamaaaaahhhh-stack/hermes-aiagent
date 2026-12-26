"""Legacy metadata contract validator; deliberately performs no SEO work.

The production writer creates metadata directly from the finished video's
content. This compatibility function only validates and returns those supplied
fields. It does not call vidIQ, score titles, create alternatives, predict
performance, or persist a separate SEO record.
"""
from __future__ import annotations

import re

from publishing_metadata import (
    MAX_DESCRIPTION_HASHTAGS,
    MAX_TITLE_HASHTAGS,
    MIN_DESCRIPTION_HASHTAGS,
    MIN_TITLE_HASHTAGS,
)


def generate_seo_metadata(
    video_path,
    original_title,
    original_description,
    original_tags=None,
    niche="psychology",
    video_script=None,
    hashtags=None,
    vidiq_client=None,
):
    """Validate caller-authored title, description, tags, and hashtags only.

    ``vidiq_client`` remains accepted for old callers but is never invoked.
    ``video_path``, ``niche`` and ``video_script`` are retained for signature
    compatibility; no separate engine analyzes them.
    """
    title = str(original_title or "").strip()
    description = str(original_description or "").strip()
    tags = original_tags if isinstance(original_tags, list) else []
    found = re.findall(r"(?<!\w)#\w+", description)
    hashtag_list = hashtags if isinstance(hashtags, list) else found
    body = re.sub(r"(?<!\w)#\w+", "", description).strip()
    sentences = [part for part in re.split(r"(?<=[.!?])\s+", body) if part.strip()]
    if not title or len(title) > 100:
        raise ValueError("Title must contain 1-100 characters.")
    title_hashtags = re.findall(r"(?<!\w)#[\w]+", title)
    if not MIN_TITLE_HASHTAGS <= len(title_hashtags) <= MAX_TITLE_HASHTAGS:
        raise ValueError("Title must contain 2-5 relevant hashtags.")
    if len({item.casefold() for item in title_hashtags}) != len(title_hashtags):
        raise ValueError("Title hashtags must be unique.")
    if not 2 <= len(sentences) <= 4:
        raise ValueError("Description must contain 2-4 concise sentences.")
    if (not MIN_DESCRIPTION_HASHTAGS <= len(found) <= MAX_DESCRIPTION_HASHTAGS
            or len(hashtag_list) != len(found)):
        raise ValueError("Description must contain 20-60 relevant hashtags.")
    if len({item.casefold() for item in found}) != len(found):
        raise ValueError("Description hashtags must be unique.")
    if len(tags) != 5 or len({str(tag).casefold() for tag in tags}) != len(tags):
        raise ValueError("Provide exactly 5 unique relevant metadata tags.")
    return {
        "title": title,
        "description": description,
        "keywords": list(tags),
        "tags": list(tags),
        "hashtags": list(hashtag_list),
        "optimization_source": "caller_authored_content_passthrough",
    }
