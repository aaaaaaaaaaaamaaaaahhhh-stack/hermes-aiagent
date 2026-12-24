"""Topic selector for Hermes YouTube Shorts pipeline."""

import json
import random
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
_EDITORIAL_FALLBACK_TOPICS = [
    ("Group chat silence: peaceful break or instant overthink?", "communication"),
    ("Alarm snooze battle: five more minutes or morning meltdown?", "daily life"),
    ("Plans get canceled: disappointment first, freedom second?", "relationships"),
    ("Voice note versus text: quick reply or surprise podcast?", "communication"),
    ("Trying to leave a party: quick goodbye or side quest?", "social dynamics"),
    ("Choosing a show: one episode or midnight debate?", "daily life"),
    ("Phone at one percent: calm confidence or panic speedrun?", "daily life"),
    ("Waiting for food delivery: patience mode or doorway patrol?", "daily life"),
    ("Small talk at checkout: friendly moment or social boss level?", "social skills"),
    ("When someone says we need to talk: calm chat or panic remix?", "relationships"),
    ("Who picks the playlist: DJ energy or group democracy?", "friendship"),
    ("Walking into the wrong room: smooth exit or new identity?", "awkward moments"),
    ("Reading a message twice: clarity check or overthink loop?", "communication"),
    ("Weekend plans: free time or decision paralysis?", "daily life"),
    ("Meeting the friend group: normal hello or audition energy?", "friendship"),
    ("Sharing fries: kind gesture or boundary negotiation?", "friendship"),
    ("Group photo: natural smile or forty takes?", "social dynamics"),
    ("Awkward silence: fill the gap or let it breathe?", "communication"),
    ("The friend who says on my way while still at home", "friendship"),
    ("A phone call arrives: pick up, decline, or mystery?", "daily life"),
]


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
TOPIC_HISTORY_SIMILARITY_THRESHOLD = 0.55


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
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not read topic history at {path}: {exc}") from exc
    if not isinstance(data, list):
        raise ValueError(f"topic history at {path} must contain a JSON list")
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
        topic = str(ANGLE_TEMPLATES.get(category) or cluster.get("original_angle_seed") or "").strip()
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


def select_topic(creator_intelligence=None, learning_state=None, previously_used_topics=None,
                 topics_history_path: str | Path = TOPICS_HISTORY, recent_topics=None):
    """Choose a creator-backed topic, then fall back to relatable editorial ideas."""
    candidates = _candidate_rows(creator_intelligence)
    previous = _history(topics_history_path)
    for source in (previously_used_topics, recent_topics):
        if isinstance(source, (list, tuple, set)):
            previous.extend(
                str(item.get("topic", "") if isinstance(item, dict) else item).strip()
                for item in source
            )
    previous_norm = {item.casefold() for item in previous if item}
    available = []
    for candidate in candidates:
        topic = candidate["topic"]
        history_similarity = max((_similarity(topic, prior) for prior in previous_norm), default=0.0)
        exact_repeat = topic.casefold() in previous_norm
        is_new = not exact_repeat and history_similarity < TOPIC_HISTORY_SIMILARITY_THRESHOLD
        if not is_new:
            continue
        cluster = candidate.get("cluster", {})
        available.append({
            "topic": topic,
            "theme": candidate["theme"],
            "category": candidate["category"],
            "source": "curated_creator_intelligence",
            "topic_history_similarity": round(history_similarity, 3),
            "distinct_approved_channels": cluster.get("distinct_approved_channels", 0),
            "emerging_topic_signal": bool(cluster.get("emerging_topic_signal", False)),
            "confidence": cluster.get("confidence", "low"),
        })
    status = creator_intelligence.get("status", "unavailable") if isinstance(creator_intelligence, dict) else "unavailable"
    editorial_fallback_used = not available
    if editorial_fallback_used:
        editorial_candidates = []
        for topic, theme in _EDITORIAL_FALLBACK_TOPICS:
            history_similarity = max(
                (_similarity(topic, prior) for prior in previous_norm), default=0.0,
            )
            if (topic.casefold() in previous_norm
                    or history_similarity >= TOPIC_HISTORY_SIMILARITY_THRESHOLD):
                continue
            editorial_candidates.append({
                "topic": topic,
                "theme": theme,
                "category": "everyday_life",
                "source": "editorial_fallback",
                "topic_history_similarity": round(history_similarity, 3),
                "distinct_approved_channels": 0,
                "emerging_topic_signal": False,
                "confidence": "editorial",
            })
        available = editorial_candidates or [
            {
                "topic": topic,
                "theme": theme,
                "category": "everyday_life",
                "source": "editorial_fallback",
                "topic_history_similarity": round(max(
                    (_similarity(topic, prior) for prior in previous_norm), default=0.0,
                ), 3),
                "distinct_approved_channels": 0,
                "emerging_topic_signal": False,
                "confidence": "editorial_repeat_allowed",
            }
            for topic, theme in _EDITORIAL_FALLBACK_TOPICS
        ]
    emerging = [candidate for candidate in available if candidate["emerging_topic_signal"]]
    selection_pool = emerging or available
    selected = random.choice(selection_pool)
    if editorial_fallback_used:
        rationale = (
            f"Randomly selected '{selected['topic']}' from {len(selection_pool)} relatable "
            "editorial topics because no unused creator-backed topic was available."
        )
        if selected["confidence"] == "editorial_repeat_allowed":
            rationale += " The fallback pool was exhausted, so a prior topic may repeat rather than stopping the cycle."
    else:
        rationale = (
            f"Randomly selected '{selected['topic']}' from {len(selection_pool)} unused, "
            "entertaining-first topics grounded in approved creators' Shorts metadata. "
            "No topic scores or ranking are used; creator patterns are an interest signal, not a forecast."
        )
    return {
        "selected_topic": selected["topic"],
        "topic_selection_rationale": rationale,
        "candidate_topics": available,
        "avoidance_note": (
            "Relatable editorial topics are used when creator-backed topics are unavailable; "
            "a prior editorial topic may repeat only after the fallback pool is exhausted."
            if editorial_fallback_used else
            "Topics use playful, entertainment-first angles from approved creator-backed categories; exact and near-duplicate used topics are excluded."
        ),
        "creator_research_status": status,
        "creator_evidence_available": not editorial_fallback_used,
        "topic_history_count": sum(bool(item) for item in previous),
        "performance_semantics": "creator-relative public view evidence; not search volume or predicted future views",
        "selection_strategy": (
            "random_from_editorial_fallback" if editorial_fallback_used
            else "random_from_unique_creator_backed_topics"
        ),
        "selection_pool_size": len(selection_pool),
        "selection_pool": [item["topic"] for item in selection_pool],
        "audience_interest_basis": (
            "relatable everyday editorial ideas; current topics require factual research"
            if editorial_fallback_used else
            "approved creator topic patterns; emerging cross-creator patterns are preferred when available"
        ),
    }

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

