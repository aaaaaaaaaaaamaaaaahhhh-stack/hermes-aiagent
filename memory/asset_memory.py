#!/usr/bin/env python3

import sqlite3
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "database" / "youtube_agent.db"


def setup():
    with sqlite3.connect(DB) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic TEXT UNIQUE NOT NULL,
                score REAL DEFAULT 0,
                views INTEGER DEFAULT 0,
                retention REAL DEFAULT 0,
                status TEXT DEFAULT 'new',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.commit()


if __name__ == "__main__":
    setup()
    print("Topic memory ready.")
