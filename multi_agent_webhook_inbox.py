"""Quarantine GitHub events until message authors are authenticated.

A valid GitHub webhook proves delivery, NOT who authored Markdown.
This module never dispatches jobs.
"""
from __future__ import annotations

import json
import sqlite3

from multi_agent_webhook import verify_webhook


def create_schema(db: sqlite3.Connection) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_webhook_events (
            delivery_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            payload TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'quarantined'
        )
        """
    )


def receive(
    db: sqlite3.Connection,
    *,
    body: bytes,
    signature: str,
    secret: str,
    delivery_id: str,
    event_type: str,
    repository: str,
    branch: str,
) -> bool:
    """Store a signed, expected-branch push event exactly once."""
    if not verify_webhook(body, signature, secret, delivery_id):
        raise ValueError("invalid GitHub signature")
    if event_type != "push":
        return False
    try:
        payload = json.loads(body)
    except (UnicodeError, ValueError) as exc:
        raise ValueError("invalid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("invalid payload")
    repo = payload.get("repository")
    if not isinstance(repo, dict):
        raise ValueError("missing repository")
    if repo.get("full_name") != repository:
        raise ValueError("unexpected repository")
    if payload.get("ref") != f"refs/heads/{branch}":
        return False
    create_schema(db)
    with db:
        cursor = db.execute(
            """
            INSERT OR IGNORE INTO agent_webhook_events
                (delivery_id, event_type, payload)
            VALUES (?, ?, ?)
            """,
            (delivery_id, event_type, json.dumps(payload)),
        )
    return cursor.rowcount == 1
