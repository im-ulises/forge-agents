"""Persistent active director, changeable only through the owner API.

The HTTP layer must authenticate the owner before calling ``change``; the
revision check rejects stale or replayed changes.
"""
from __future__ import annotations

import sqlite3
import time

from multi_agent_conversations import ConversationError, director_change


def create_schema(db: sqlite3.Connection) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_director (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            director TEXT NOT NULL,
            revision INTEGER NOT NULL,
            changed_at REAL NOT NULL
        )
        """
    )


def current(db: sqlite3.Connection, default: str = "") -> dict:
    """The stored director, or the operator's initial default at revision 0."""
    create_schema(db)
    row = db.execute("SELECT director, revision FROM agent_director").fetchone()
    return {"director": row[0], "revision": row[1]} if row else {"director": default, "revision": 0}


def change(
    db: sqlite3.Connection,
    *,
    actor: str,
    new_director: str,
    expected_revision: int,
    default: str = "",
) -> dict:
    create_schema(db)
    db.execute("BEGIN IMMEDIATE")
    try:
        state = director_change(
            current(db, default),
            actor=actor,
            new_director=new_director,
            expected_revision=expected_revision,
        )
        db.execute(
            "INSERT INTO agent_director (id, director, revision, changed_at) VALUES (1, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET director = excluded.director, "
            "revision = excluded.revision, changed_at = excluded.changed_at",
            (state["director"], state["revision"], time.time()),
        )
        db.commit()
    except (ConversationError, sqlite3.Error):
        db.rollback()
        raise
    return state
