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


def _candidate_rows(intelligence: dict | None) -> list[dict]:
    """Build candidates only from usable creator clusters; never add editorial rows."""
    valid_status = (isinstance(intelligence, dict)
                    and intelligence.get("status") in {"fresh", "cached", "partial"})
    clusters = intelligence.get("topic_clusters", []) if valid_status else []
    videos = intelligence.get("videos", []) if valid_status else []
    if not isinstance(clusters, list):
        clusters = []
    if not isinstance(videos, list):
        videos = []
    title_by_id = {item.get("video_id"): item.get("title", "") for item in videos
                   if isinstance(item, dict) and item.get("video_id")}
    rows = []
    for cluster in clusters:
        if not isinstance(cluster, dict):
            continue
        category = str(cluster.get("cluster_id", ""))
        topic = str(cluster.get("original_angle_seed") or ANGLE_TEMPLATES.get(category, "")).strip()
        video_ids = cluster.get("video_ids")
        if (not topic or category not in TOPIC_TAXONOMY or not is_minddecoded_topic(topic, category)
                or not isinstance(video_ids, list) or not video_ids):
            continue
        titles = [title_by_id.get(video_id, "") for video_id in video_ids]
        max_similarity = max((_similarity(topic, title) for title in titles if title), default=0.0)
        if max_similarity >= 0.80:
            continue
        rows.append({"topic": topic, "theme": category.replace("_", " "),
                     "category": category, "source": "curated_creator_intelligence",
                     "cluster": cluster, "max_creator_title_similarity": round(max_similarity, 3)})
    return rows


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
    """Select only from usable approved creator evidence."""
    candidates = _candidate_rows(creator_intelligence)
    previous = []
    if isinstance(recent_topics, list):
        previous = [str(item.get("topic", "") if isinstance(item, dict) else item).strip()
                    for item in recent_topics]
    previous_norm = {item.casefold() for item in previous if item}
    ranked = []
    for candidate in candidates:
        topic, category = candidate["topic"], candidate["category"]
        evidence_score, evidence = _creator_evidence(candidate, creator_intelligence)
        if evidence_score is None:
            continue
        history_similarity = max((_similarity(topic, prior) for prior in previous_norm), default=0.0)
        exact_repeat = topic.casefold() in previous_norm
        penalty = -40.0 if exact_repeat or history_similarity >= 0.55 else 0.0
        ranked.append({
            "topic": topic,
            "theme": candidate["theme"],
            "category": category,
            "source": "curated_creator_intelligence",
            "score": round(max(0.0, evidence_score + penalty), 2),
            "creator_evidence_score": evidence_score,
            "combined_score_before_duplicate_penalty": evidence_score,
            "duplicate_penalty": penalty,
            "topic_is_new": not exact_repeat and history_similarity < 0.55,
            "topic_history_similarity": round(history_similarity, 3),
            "score_formula": "creator_evidence_score with recent-topic penalty",
            "creator_evidence": evidence,
            "original_angle": topic,
            "originality_similarity_max": candidate["max_creator_title_similarity"],
        })
    ranked.sort(key=lambda item: (item["score"], item["creator_evidence_score"]), reverse=True)
    status = creator_intelligence.get("status", "unavailable") if isinstance(creator_intelligence, dict) else "unavailable"
    if not ranked:
        return {
            "selected_topic": "",
            "topic_selection_rationale": "No usable approved creator evidence was available; no editorial fallback was selected.",
            "ranked_candidates": [],
            "avoidance_note": "No candidate is selected without usable approved creator evidence.",
            "creator_research_status": status,
            "creator_evidence_available": False,
            "topic_history_count": sum(bool(item) for item in previous),
            "score_formula": "creator_evidence_score only",
            "performance_semantics": "creator-relative public view evidence; not search volume or predicted future views",
        }
    selected = ranked[0]
    rationale = (f"Selected '{selected['topic']}' using its curated creator evidence score. "
                 "Public creator performance is relative historical evidence, not search volume or a forecast.")
    return {
        "selected_topic": selected["topic"],
        "topic_selection_rationale": rationale,
        "ranked_candidates": ranked[:10],
        "avoidance_note": "Only creator-backed topics are considered; recent cycle topics receive a score penalty.",
        "creator_research_status": status,
        "creator_evidence_available": True,
        "topic_history_count": sum(bool(item) for item in previous),
        "score_formula": "creator_evidence_score only, with a recent-topic penalty",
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

