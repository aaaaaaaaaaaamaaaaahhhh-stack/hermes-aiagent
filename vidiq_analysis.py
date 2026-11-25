"""Retired vidIQ research adapter.

Topic research now uses metadata from manually approved channels through
``research.creator_intelligence``. This compatibility module intentionally
performs no remote calls and returns no fabricated research results.
"""


def run_analysis(*args, **kwargs):
    return {
        "status": "retired",
        "source": "none",
        "message": "Use curated Creator Intelligence for topic research.",
        "results": [],
    }


def main():
    print("TOPIC_RESEARCH_ADAPTER=RETIRED")
    print("Use research/creator_intelligence.py with manually approved channels.")


if __name__ == "__main__":
    main()
