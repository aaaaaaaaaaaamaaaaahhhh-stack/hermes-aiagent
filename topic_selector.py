"""Topic selector for Hermes YouTube Shorts pipeline."""

import json
import re
from pathlib import Path
from datetime import datetime, timezone

from research.creator_intelligence import ANGLE_TEMPLATES, TOPIC_TAXONOMY

TOPIC_WEIGHTS = {
    "curiosity_potential": 20,
    "audience_familiarity": 15,
    "emotional_relevance": 15,
    "visual_storytelling": 15,
    "shareability_discussion": 15,
    "niche_relevance": 10,
    "researchability_reliability": 10,
}

_EVERYDAY = {"texting", "conversation", "dating", "relationship", "friendship", "work", "awkward", "ignored", "attention", "argument", "first", "impression", "silence", "rejection", "compliment", "eye", "contact", "small", "talk", "social", "people", "partner", "message", "boundary", "confidence", "listening", "misunderstood"}
_EMOTIONAL = {"rejection", "ignored", "anxiety", "awkward", "attraction", "jealousy", "conflict", "silence", "trust", "embarrassment", "uncertainty", "connection", "lonely", "misunderstood", "interest", "respect"}
_VISUAL = {"texting", "conversation", "eye", "contact", "body", "language", "date", "argument", "silence", "work", "phone", "message", "gesture", "reaction", "friendship", "meeting", "attention"}
_NICHE = {"psychology", "behavior", "behaviour", "relationship", "social", "attraction", "communication", "perception", "emotion", "friendship", "conversation", "dating", "people", "attention", "decision", "trust", "conflict"}
_HEAVY_TERMS = {"neuropsychological", "metacognitive", "epistemic", "psychopathology", "neurotransmitter", "theoretical", "operationalization", "methodology"}
_ENTERTAINING = {"surprising", "awkward", "mistake", "challenge", "experiment", "versus", "difference", "test", "reaction", "unexpected", "myth", "signal"}


def score_topic(topic, theme="", source="unknown"):
    """Return a transparent editorial score, not a demand forecast."""
    words = set(re.findall(r"[a-z0-9]+", f"{topic} {theme}".lower()))
    def fit(vocabulary):
        return min(1.0, len(words & vocabulary) / 2.0)
    phrase = 2 <= len(words) <= 9
    question_shape = bool(re.search(r"\b(why|when|what|how)\b", str(topic).lower()))
    low_friction = max(0.0, 1.0 - min(0.6, len(words & _HEAVY_TERMS) * 0.3) - (0.2 if len(words) > 9 else 0.0))
    entertainment = min(1.0, 0.55 * fit(_EVERYDAY) + 0.45 * (1.0 if words & _ENTERTAINING else 0.0))
    scores = {
        "curiosity_potential": round(20 * (0.55 * float(question_shape or len(words) >= 2) + 0.45 * fit(_EMOTIONAL)), 1),
        "audience_familiarity": round(15 * (0.45 * fit(_EVERYDAY) + 0.30 * float(phrase) + 0.25 * low_friction), 1),
        "emotional_relevance": round(15 * fit(_EMOTIONAL), 1),
        "visual_storytelling": round(15 * fit(_VISUAL), 1),
        "shareability_discussion": round(15 * (0.55 * fit(_EMOTIONAL) + 0.25 * float(phrase) + 0.20 * entertainment), 1),
        "niche_relevance": round(10 * (1.0 if words & _NICHE else 0.5 if words & _EVERYDAY else 0.0), 1),
        "researchability_reliability": round(10 * (1.0 if source not in {"unknown", "niche_fallback"} else 0.5) * float(phrase), 1),
    }
    return {"score": round(sum(scores.values()), 1), "factors": scores,
            "weights": TOPIC_WEIGHTS, "low_friction": low_friction,
            "entertainment_fit": round(entertainment, 2),
            "story_formats_to_consider": [name for name, terms in {
                "comparison": {"versus", "difference", "compare"},
                "challenge": {"challenge", "test"},
                "experiment": {"experiment", "reaction"},
            }.items() if words & terms],
            "score_type": "editorial_heuristic_not_demand_or_performance"}

BASE_DIR = Path(__file__).resolve().parent
PERFORMANCE_MEMORY = BASE_DIR / "learning" / "performance_memory.json"
TOPICS_HISTORY = BASE_DIR / "learning" / "topics_used.json"
REPORTS_DIR = BASE_DIR / "production_cycle_reports"

def load_learning_state():
    """Load the current learning state from performance_memory.json."""
    if PERFORMANCE_MEMORY.exists():
        try:
            with open(PERFORMANCE_MEMORY, "r") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, IOError):
            pass
    return {}

FALLBACK_CANDIDATES = [
    ("Why delayed replies can feel like rejection", "communication"),
    ("How people show interest without saying it directly", "relationships"),
    ("Why over-apologizing changes a conversation", "communication"),
    ("How boundaries can protect a friendship", "boundaries"),
    ("Why small disagreements can become personal", "conflict"),
    ("How listening changes a difficult conversation", "communication"),
    ("Why reassurance can feel temporary in relationships", "relationships"),
    ("How first impressions shift during a conversation", "first_impressions"),
    ("How first impressions shift when someone breaks a familiar pattern", "first_impressions"),
    ("Why notifications make it harder to focus on a conversation", "social_media"),
    ("How a brief pause changes what people notice in a disagreement", "conflict"),
    ("Why small gestures shape the way people read a first meeting", "first_impressions"),
    ("How online status changes the meaning of an unread message", "social_media"),
    ("Why attention can feel different from approval", "attention_and_validation"),
    ("How people decide whether to speak up in a group", "friendship"),
    ("Why a first impression can change after one unexpected reaction", "first_impressions"),
]
NOVELTY_FALLBACK_CANDIDATES = [
    ("Why silence feels awkward even when nothing is wrong", "communication"),
    ("How people read tone differently in short messages", "communication"),
    ("Why saying no can feel risky in a close friendship", "boundaries"),
    ("How eye contact changes the feeling of a first meeting", "first_impressions"),
    ("Why people replay one awkward moment after a conversation", "social_anxiety"),
    ("How defensiveness changes the direction of a disagreement", "conflict"),
    ("Why a sincere compliment can still feel uncomfortable", "relationships"),
    ("How group chats can make friends feel left out", "friendship"),
    ("Why people mirror gestures without noticing", "first_impressions"),
    ("How people pleasing changes the way boundaries are heard", "boundaries"),
    ("Why a delayed answer feels different in a new relationship", "relationships"),
    ("How notifications pull attention away from real conversations", "social_media"),
    ("Why people agree too quickly when a conversation feels tense", "conflict"),
    ("How a small apology can soften a difficult conversation", "conflict"),
    ("Why some people avoid asking for clarification", "communication"),
    ("How being ignored changes the way neutral cues are read", "attention_and_validation"),
    ("Why shared jokes can make a new friendship feel closer", "friendship"),
    ("How confidence changes the way people use eye contact", "first_impressions"),
    ("Why online status can make a message feel more important", "social_media"),
    ("How reassurance changes the way people interpret a pause", "attention_and_validation"),
]
_OFF_NICHE = {"animal", "animals", "dog", "dogs", "cat", "cats", "geography", "country", "countries",
              "capital", "capitals", "celebrity", "celebrity", "singer", "football", "basketball",
              "volcano", "planet", "space", "random", "trivia", "health", "medical", "medicine",
              "disease", "diseases", "symptom", "symptoms", "nutrition", "sleep", "anatomy"}
_EVIDENCE_WEIGHTS = {"creator_validation": 10, "relative_interest": 35, "topic_recurrence": 20,
                     "freshness": 15, "shorts_evidence": 10, "originality": 10}


def _words(value):
    ignored = {"the", "and", "for", "with", "why", "you", "your", "from", "that", "this",
               "what", "when", "how", "effect", "psychology", "shorts", "people"}
    return {word for word in re.findall(r"[a-z0-9]+", str(value).lower())
            if len(word) > 2 and word not in ignored}


def _similarity(left, right):
    a, b = _words(left), _words(right)
    return len(a & b) / len(a | b) if a and b else 0.0


def _history_similarity(topic, history):
    return max((_similarity(topic, prior) for prior in history), default=0.0)


def _fallback_row(topic, category, previous_norm, source_titles):
    similarity = _history_similarity(topic, previous_norm)
    editorial = score_topic(topic, category, "editorial_fallback")
    exact = topic.casefold() in previous_norm
    penalty = -100.0 if exact else -40.0 if similarity >= 0.55 else 0.0
    title_similarity = max((_similarity(topic, title) for title in source_titles), default=0.0)
    return {"topic": topic, "theme": category, "category": category,
            "source": "editorial_fallback",
            "score": round(max(0, editorial["score"] + penalty), 2),
            "combined_score_before_duplicate_penalty": editorial["score"],
            "duplicate_penalty": penalty,
            "topic_is_new": not exact and similarity < 0.55,
            "topic_history_similarity": round(similarity, 3),
            "score_formula": "editorial_score; nonblocking novelty fallback",
            "editorial_score": editorial,
            "creator_evidence": {"status": "unavailable"},
            "original_angle": topic,
            "originality_similarity_max": round(title_similarity, 3)}


def _history(path: str | Path = TOPICS_HISTORY) -> list[str]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return [str(item.get("topic", "") if isinstance(item, dict) else item).strip()
            for item in data if str(item.get("topic", "") if isinstance(item, dict) else item).strip()]


def is_minddecoded_topic(topic: str, category: str | None = None) -> bool:
    words = _words(topic)
    if words & _OFF_NICHE:
        return False
    if category not in TOPIC_TAXONOMY:
        return False
    # The controlled taxonomy supplies the niche boundary; require at least one
    # recognizable everyday/social cue in the angle itself as a second check.
    niche_words = set().union(*TOPIC_TAXONOMY.values()) | _EVERYDAY | _NICHE
    return bool(words & niche_words)


def _candidate_rows(intelligence: dict | None) -> tuple[list[dict], bool]:
    valid_status = isinstance(intelligence, dict) and intelligence.get("status") in {"fresh", "cached", "partial"}
    clusters = intelligence.get("topic_clusters", []) if valid_status else []
    if not isinstance(clusters, list):
        clusters = []
    videos = intelligence.get("videos", []) if valid_status else []
    title_by_id = {item.get("video_id"): item.get("title", "") for item in videos
                   if isinstance(item, dict) and item.get("video_id")}
    rows = []
    seen_topics = set()
    for cluster in clusters:
        if not isinstance(cluster, dict):
            continue
        category = str(cluster.get("cluster_id", ""))
        topic = str(cluster.get("original_angle_seed") or ANGLE_TEMPLATES.get(category, "")).strip()
        if not topic or category not in TOPIC_TAXONOMY or not is_minddecoded_topic(topic, category):
            continue
        titles = [title_by_id.get(video_id, "") for video_id in cluster.get("video_ids", [])]
        max_similarity = max((_similarity(topic, title) for title in titles if title), default=0.0)
        if max_similarity >= 0.55 or topic.lower() in seen_topics:
            continue
        seen_topics.add(topic.lower())
        rows.append({"topic": topic, "theme": category.replace("_", " "),
                     "category": category, "source": "curated_creator_intelligence",
                     "cluster": cluster, "max_creator_title_similarity": round(max_similarity, 3)})
    usable_clusters = [cluster for cluster in clusters if isinstance(cluster, dict)
                       and cluster.get("video_ids")]
    if rows:
        return rows, bool(usable_clusters)
    # Keep creator evidence attached when a fixed creator angle is too similar
    # to its source titles. Editorial angles remain original, while evidence
    # describes the matching creator cluster that informed their category.
    by_category = {str(cluster.get("cluster_id")): cluster for cluster in usable_clusters}
    fallback = []
    for topic, category in FALLBACK_CANDIDATES:
        cluster = by_category.get(category)
        titles = [title_by_id.get(video_id, "") for video_id in cluster.get("video_ids", [])] if cluster else []
        similarity = max((_similarity(topic, title) for title in titles if title), default=0.0)
        fallback.append({"topic": topic, "theme": category.replace("_", " "), "category": category,
                         "source": "creator_informed_editorial_fallback" if cluster else "editorial_fallback",
                         "cluster": cluster, "max_creator_title_similarity": round(similarity, 3)})
    return fallback, bool(usable_clusters)


def _creator_evidence(candidate: dict, intelligence: dict | None) -> tuple[float | None, dict]:
    cluster = candidate.get("cluster")
    if not isinstance(cluster, dict) or not isinstance(intelligence, dict):
        return None, {"status": "unavailable", "factors": {}, "weights": _EVIDENCE_WEIGHTS}
    channels = int(cluster.get("distinct_approved_channels") or 0)
    factors = {
        "creator_validation": 100.0 if channels > 0 else None,
        "relative_interest": float(cluster["median_creator_relative_percentile"])
            if isinstance(cluster.get("median_creator_relative_percentile"), (int, float)) else None,
        "topic_recurrence": min(100.0, channels * 25.0) if channels else None,
        "freshness": 100.0 if intelligence.get("status") == "fresh" else 80.0 if intelligence.get("status") == "cached" else 60.0,
        "shorts_evidence": 100.0 if cluster.get("video_ids") else None,
        "originality": max(0.0, 100.0 * (1.0 - float(candidate.get("max_creator_title_similarity") or 0.0) / 0.55)),
    }
    available = [(key, value, _EVIDENCE_WEIGHTS[key]) for key, value in factors.items() if value is not None]
    if not available:
        return None, {"status": "unavailable", "factors": factors, "weights": _EVIDENCE_WEIGHTS}
    denominator = sum(weight for _, _, weight in available)
    score = sum(value * weight for _, value, weight in available) / denominator
    return round(score, 2), {"status": "available", "score": round(score, 2),
                             "factors": factors, "weights": _EVIDENCE_WEIGHTS,
                             "distinct_approved_channels": channels,
                             "evidence_video_ids": cluster.get("video_ids", []),
                             "emerging_topic_signal": cluster.get("emerging_topic_signal", False),
                             "confidence": cluster.get("confidence", "low")}


def select_topic(creator_intelligence=None, learning_state=None, previously_used_topics=None,
                 topics_history_path: str | Path = TOPICS_HISTORY, recent_topics=None):
    """Rank original MindDecoded angles with editorial and curated creator evidence."""
    candidates, evidence_available = _candidate_rows(creator_intelligence)
    history = _history(topics_history_path)
    if isinstance(recent_topics, list):
        history.extend(str(item.get("topic", "") if isinstance(item, dict) else item)
                       for item in recent_topics)
    if isinstance(previously_used_topics, list):
        history.extend(str(item.get("topic", "") if isinstance(item, dict) else item)
                       for item in previously_used_topics)
    if isinstance(learning_state, dict) and isinstance(learning_state.get("previously_used_topics"), list):
        history.extend(str(item.get("topic", "") if isinstance(item, dict) else item)
                       for item in learning_state["previously_used_topics"])
    previous_norm = {item.strip().casefold() for item in history if item and item.strip()}
    source_titles = []
    if evidence_available and isinstance(creator_intelligence, dict):
        source_titles = [str(item.get("title") or "") for item in creator_intelligence.get("videos", [])
                         if isinstance(item, dict) and item.get("title")]

    ranked = []
    for candidate in candidates:
        topic, category = candidate["topic"], candidate["category"]
        if not is_minddecoded_topic(topic, category):
            continue
        max_similarity = max((_similarity(topic, title) for title in source_titles), default=0.0)
        editorial = score_topic(topic, candidate["theme"], candidate["source"])
        evidence_score, evidence = _creator_evidence(candidate, creator_intelligence) if evidence_available else (None, {"status": "unavailable", "factors": {}, "weights": _EVIDENCE_WEIGHTS})
        if evidence_score is None:
            combined = editorial["score"]
            score_formula = "editorial_score; creator evidence unavailable or stale"
        else:
            combined = 0.70 * editorial["score"] + 0.30 * evidence_score
            score_formula = "0.70 * editorial_score + 0.30 * creator_evidence_score"
        history_similarity = max((_similarity(topic, prior) for prior in previous_norm), default=0.0)
        exact_repeat = topic.casefold() in previous_norm
        penalty = 0.0
        if exact_repeat:
            penalty = -100.0
        else:
            if history_similarity >= 0.55:
                penalty = -40.0
        ranked.append({
            "topic": topic,
            "theme": candidate["theme"],
            "category": category,
            "source": candidate["source"],
            "score": round(max(0.0, combined + penalty), 2),
            "combined_score_before_duplicate_penalty": round(combined, 2),
            "duplicate_penalty": penalty,
            "topic_is_new": not exact_repeat and history_similarity < 0.55,
            "topic_history_similarity": round(history_similarity, 3),
            "score_formula": score_formula,
            "editorial_score": editorial,
            "creator_evidence": evidence,
            "original_angle": topic,
            "originality_similarity_max": round(max_similarity, 3),
        })
    # If creator candidates are exhausted by history, add fresh editorial
    # angles. Novelty is a ranking preference; repeats remain valid fallbacks.
    if not any(item.get("topic_is_new") for item in ranked):
        existing = {item["topic"].casefold() for item in ranked}
        for topic, category in FALLBACK_CANDIDATES + NOVELTY_FALLBACK_CANDIDATES:
            if topic.casefold() in existing or not is_minddecoded_topic(topic, category):
                continue
            history_similarity = max((_similarity(topic, prior) for prior in previous_norm), default=0.0)
            exact_repeat = topic.casefold() in previous_norm
            penalty = -100.0 if exact_repeat else -40.0 if history_similarity >= 0.55 else 0.0
            editorial = score_topic(topic, category, "editorial_fallback")
            ranked.append({
                "topic": topic, "theme": category.replace("_", " "), "category": category,
                "source": "editorial_fallback",
                "score": round(max(0.0, editorial["score"] + penalty), 2),
                "combined_score_before_duplicate_penalty": editorial["score"],
                "duplicate_penalty": penalty,
                "topic_is_new": not exact_repeat and history_similarity < 0.55,
                "topic_history_similarity": round(history_similarity, 3),
                "score_formula": "editorial_score; novelty fallback",
                "editorial_score": editorial,
                "creator_evidence": {"status": "unavailable"},
                "original_angle": topic,
                "originality_similarity_max": 0.0,
            })
    if not ranked:
        # Choose the least title-similar safe editorial angle, retaining history
        # penalties even when every evidence-backed angle was filtered.
        fallback_rows = []
        for topic, category in FALLBACK_CANDIDATES + NOVELTY_FALLBACK_CANDIDATES:
            similarity = max((_similarity(topic, title) for title in source_titles), default=0.0)
            editorial = score_topic(topic, category, "editorial_fallback")
            history_similarity = _history_similarity(topic, previous_norm)
            exact_repeat = topic.casefold() in previous_norm
            penalty = -100.0 if exact_repeat else -40.0 if history_similarity >= 0.55 else 0.0
            if not penalty:
                for prior in previous_norm:
                    union = _words(topic) | _words(prior)
                    if union and len(_words(topic) & _words(prior)) / len(union) >= 0.55:
                        penalty = -40.0
                        break
            fallback_rows.append({"topic": topic, "theme": category, "category": category,
                                  "source": "editorial_fallback",
                                  "score": round(max(0, editorial["score"] + penalty), 2),
                                  "combined_score_before_duplicate_penalty": editorial["score"],
                                  "duplicate_penalty": penalty,
                                  "topic_is_new": not exact_repeat and history_similarity < 0.55,
                                  "topic_history_similarity": round(history_similarity, 3),
                                  "score_formula": "editorial_score; safe fallback",
                                  "editorial_score": editorial,
                                  "creator_evidence": {"status": "unavailable"},
                                  "original_angle": topic,
                                  "originality_similarity_max": round(similarity, 3)})
        fallback_rows.sort(key=lambda item: (item["originality_similarity_max"], -item["score"]))
        ranked = fallback_rows
    ranked.sort(key=lambda item: (item.get("topic_is_new", False), item["score"]), reverse=True)
    selected = ranked[0]
    status = creator_intelligence.get("status", "unavailable") if isinstance(creator_intelligence, dict) else "unavailable"
    rationale = (f"Selected the original angle '{selected['topic']}' using its editorial score and "
                 f"{selected['creator_evidence'].get('status', 'unavailable')} curated creator evidence. "
                 "Public creator performance is relative historical evidence, not search volume or a forecast.")
    return {
        "selected_topic": selected["topic"],
        "topic_selection_rationale": rationale,
        "avoidance_note": "Previously used or similar topics are strongly deprioritized; choose an unused topic whenever one is available.",
        "ranked_candidates": ranked[:10],
        "creator_research_status": status,
        "creator_evidence_available": evidence_available,
        "topic_history_count": len(previous_norm),
        "score_formula": "0.70 * existing_editorial_score + 0.30 * creator_evidence_score; editorial-only fallback",
        "performance_semantics": "creator-relative public view evidence; not search volume or predicted future views",
    }

def _build_selection_rationale(selected, penalized_topics, top_performer_themes):
    """Build the overall selection rationale string."""
    parts = [f"selected: {selected.get('topic', 'unknown')} (score: {selected.get('score', 0)})"]
    
    if penalized_topics:
        parts.append(f"penalized topics (not excluded): {', '.join(penalized_topics[:3])}")
    
    if top_performer_themes:
        theme_list = ", ".join(list(top_performer_themes)[:3])
        parts.append(f"top-performer themes: {theme_list}")
    
    # Add key score contributors
    score_contributors = []
    if selected.get("penalty", 0) < -30:
        score_contributors.append(f"penalty applied: {selected.get('penalty', 0):.0f}")
    if selected.get("niche_score", 0) >= 25:
        score_contributors.append("strong niche fit")
    if selected.get("theme_score", 0) >= 30:
        score_contributors.append("top-performer theme match")
    if score_contributors:
        parts.append("; ".join(score_contributors))
    return " | ".join(parts)

def _build_avoidance_note(penalized_topics, recent_low):
    """Build note explaining penalties without hard-excluding topics."""
    if not penalized_topics:
        return "no topics with strong performance penalties identified"
    
    note_parts = ["topics with performance penalties ("]
    note_parts.append(", ".join(penalized_topics[:3]))
    note_parts.append("): penalized based on recent view performance, ")
    note_parts.append("but not automatically excluded — can still be selected if no better candidate exists")
    return "".join(note_parts)

def save_production_report(cycle_data):
    """Save a production cycle report to the reports directory."""
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_file = REPORTS_DIR / f"cycle_report_{timestamp}.json"
    with open(report_file, "w") as f:
        json.dump(cycle_data, f, indent=2)
    return report_file

def update_learning_state(new_state):
    """Update the learning state, delegating to update_learning.py's mechanism."""
    # Learning persistence is now handled exclusively by update_learning.py
    # This function is a no-op / pass-through for compatibility
    # The direct write to performance_memory.json has been removed
    # Per the teardown mechanism in update_learning.py
    pass


def validate_hook_topic_consistency(selected_topic, hook_text, topic_mechanism_map):
    """Validate that the opening hook communicates the same central psychological
    concept as the selected topic."""
    import re
    if not selected_topic or not hook_text:
        return False, "Cannot validate: missing topic or hook text"
    topic = selected_topic.strip().lower()
    hook = hook_text.strip().lower()
    hook_terms = set(w.lower() for w in re.findall(r"[a-z']+", hook) if len(w) > 3)
    expected = {
        "over-explain when interested": {"explanation", "interest", "communication", "social signaling"},
        "why we over-explain": {"explanation", "interest", "communication", "social signaling"},
        "texting psychology": {"communication", "attraction", "anxiety", "reward"},
        "phone response timing": {"communication", "attraction", "anxiety", "reward"},
        "over-explaining texts": {"explanation", "interest", "communication", "social signaling"},
        "interest someone": {"social signaling", "attraction", "behavior matching"},
        "matching behaviour": {"behavior matching", "social signaling", "attraction"},
        "social behavior": {"human behavior", "social dynamics", "communication"},
        "everyday social behavior": {"human behavior", "social dynamics", "communication"},
    }
    if topic in expected:
        if not (expected[topic] & hook_terms):
            return False, f"Hook '{hook[:60]}...' does not communicate the expected psychological mechanism for '{selected_topic}'."
    forbidden = [r"\bconfidence\b", r"\bbody language\b", r"\bmatching\b", r"\beye contact\b", r"\bbehaviour matching\b"]
    for pattern in forbidden:
        if re.search(pattern, hook):
            return False, f"Hook '{hook[:60]}...' uses a different psychological concept than the selected topic '{selected_topic}'."
    return True, "Hook-topic consistency could not be fully validated (no mechanism map); proceeding with disclaimer."

