"""Promote authenticated agent messages into the durable inbox.

This is a service function, not a public HTTP endpoint. The caller must
authenticate the operator and provide a trusted envelope.
"""
from __future__ import annotations

import sqlite3

from multi_agent_dispatch import route
from multi_agent_identity import verify
from multi_agent_inbox import MAX_PER_MISSION, create_schema, enqueue, enqueue_owner


class UnauthorizedAgent(ValueError):
    pass


def promote(
    db: sqlite3.Connection,
    *,
    message: dict,
    signature: str,
    agent_secrets: dict,
    director: str,
    enabled: set[str],
    max_per_mission: int = MAX_PER_MISSION,
    phase: int | None = None,
) -> int:
    """Reject forged messages before touching the job queue."""
    if not verify(message, signature, agent_secrets):
        raise UnauthorizedAgent("agent signature rejected")
    tasks = route(message, director=director, enabled=enabled)
    create_schema(db)
    return enqueue(db, tasks, max_per_mission=max_per_mission, phase=phase)


def promote_owner(
    db: sqlite3.Connection,
    *,
    message: dict,
    director: str,
    enabled: set[str],
    max_per_mission: int = MAX_PER_MISSION,
) -> int:
    """Queue a command authored by the owner.

    There is no signature: the HTTP layer must call this only after the owner's
    admin session or bearer token was verified.
    """
    if not isinstance(message, dict) or message.get("author") != "owner":
        raise UnauthorizedAgent("not an owner message")
    tasks = route(message, director=director, enabled=enabled)
    create_schema(db)
    return enqueue_owner(db, tasks, owner_message_id=message["id"], max_per_mission=max_per_mission)
