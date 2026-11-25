"""Retired broad-search observer.

Historical data in learning/creator_candidates.json is intentionally preserved,
but this legacy command no longer searches YouTube or writes that file. Use
creator_intelligence.py, which reads only manually approved channel IDs.
"""

import sys


def main():
    print("CREATOR_RESEARCH_STATUS=RETIRED")
    print("Use research/creator_intelligence.py with the curated channel registry.")
    return False


if __name__ == "__main__":
    sys.exit(0 if main() else 0)
