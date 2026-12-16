"""Durable inbox for authorized agent dispatches.

SQLite claims are atomic. This queue does not execute commands.
"""
from __future__ import annotations

from contextlib import nullcontext
import sqlite3
import time

import deployment_maintenance
from multi_agent_dispatch import Dispatch

MAX_ATTEMPTS = 5
MAX_PER_MISSION = 12  # per owner-authorized execution phase, not per conversation


class MissionLimit(ValueError):
    pass


def create_schema(db: sqlite3.Connection) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_inbox (
            message_id TEXT NOT NULL,
            agent TEXT NOT NULL,
            mission_id TEXT NOT NULL,
            instruction TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending',
            lease_until REAL,
            attempts INTEGER NOT NULL DEFAULT 0,
            worker_only INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (message_id, agent)
        )
        """
    )
    # Additive migration: existing missions and completed tasks remain in phase 0.
    columns = {row[1] for row in db.execute("PRAGMA table_info(agent_inbox)")}
    if "worker_only" not in columns:
        db.execute("ALTER TABLE agent_inbox ADD COLUMN worker_only INTEGER NOT NULL DEFAULT 0")
    if "phase" not in columns:
        db.execute("ALTER TABLE agent_inbox ADD COLUMN phase INTEGER NOT NULL DEFAULT 0")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_mission_phases (
            mission_id TEXT PRIMARY KEY,
            phase INTEGER NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_owner_phases (
            owner_message_id TEXT PRIMARY KEY,
            mission_id TEXT NOT NULL,
            phase INTEGER NOT NULL
        )
        """
    )


def current_phase(db: sqlite3.Connection, mission_id: str) -> int:
    row = db.execute(
        "SELECT phase FROM agent_mission_phases WHERE mission_id = ?", (mission_id,)
    ).fetchone()
    return int(row[0]) if row else 0


def _enqueue(
    db: sqlite3.Connection,
    tasks: list[Dispatch],
    *,
    max_per_mission: int,
    phase: int | None,
) -> int:
    inserted = 0
    for task in tasks:
        task_phase = current_phase(db, task.mission_id) if phase is None else phase
        known = db.execute(
            "SELECT mission_id FROM agent_inbox WHERE message_id = ? AND agent = ?",
            (task.message_id, task.agent),
        ).fetchone()
        if known is not None and known[0] != task.mission_id:
            raise MissionLimit("task id already belongs to another mission")
        if known is None and db.execute(
            "SELECT COUNT(*) FROM agent_inbox WHERE mission_id = ? AND phase = ?",
            (task.mission_id, task_phase),
        ).fetchone()[0] >= max_per_mission:
            raise MissionLimit("mission task limit reached")
        cursor = db.execute(
            """
            INSERT OR IGNORE INTO agent_inbox
                (message_id, agent, mission_id, instruction, phase, worker_only)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (task.message_id, task.agent, task.mission_id, task.instruction, task_phase, task.worker_only),
        )
        inserted += cursor.rowcount
    return inserted


def enqueue(
    db: sqlite3.Connection,
    tasks: list[Dispatch],
    *,
    max_per_mission: int = MAX_PER_MISSION,
    phase: int | None = None,
) -> int:
    """Deduplicated, bounded dispatch within one owner-authorized phase.

    Agent continuations must pass the phase of their originating job, not the
    latest phase; a late result cannot spend the budget of a newer owner turn.
    """
    create_schema(db)
    with (nullcontext() if db.in_transaction else db):
        return _enqueue(db, tasks, max_per_mission=max_per_mission, phase=phase)


def enqueue_owner(
    db: sqlite3.Connection,
    tasks: list[Dispatch],
    *,
    owner_message_id: str,
    max_per_mission: int = MAX_PER_MISSION,
) -> int:
    """One authenticated owner message opens a fresh bounded execution phase.

    The conversation/mission ID never changes. Existing message IDs reuse their
    original phase, so network retries do not renew a budget or duplicate jobs.
    """
    if not tasks:
        return 0
    mission_id = tasks[0].mission_id
    if any(task.mission_id != mission_id for task in tasks):
        raise ValueError("owner command spans multiple missions")
    create_schema(db)
    # Callers such as the owner-command route already hold BEGIN IMMEDIATE so the
    # recovery check, resume and this phase stay one transaction. Starting another
    # one aborts the request. Own the transaction only when nobody else does.
    owns_transaction = not db.in_transaction
    if owns_transaction:
        db.execute("BEGIN IMMEDIATE")
    try:
        prior = db.execute(
            "SELECT mission_id, phase FROM agent_owner_phases WHERE owner_message_id = ?",
            (owner_message_id,),
        ).fetchone()
        if prior:
            if prior[0] != mission_id:
                raise MissionLimit("owner command id belongs to another mission")
            phase = int(prior[1])
        else:
            # Upgrade path: a command queued before this migration must not buy
            # an extra phase when the same owner message is replayed.
            legacy = db.execute(
                "SELECT mission_id, phase FROM agent_inbox WHERE message_id = ? AND agent = ?",
                (owner_message_id, tasks[0].agent),
            ).fetchone()
            if legacy:
                if legacy[0] != mission_id:
                    raise MissionLimit("owner command id belongs to another mission")
                phase = int(legacy[1])
            else:
                phase = current_phase(db, mission_id) + 1
                db.execute(
                    "INSERT INTO agent_mission_phases (mission_id, phase) VALUES (?, ?) "
                    "ON CONFLICT(mission_id) DO UPDATE SET phase = excluded.phase",
                    (mission_id, phase),
                )
            db.execute(
                "INSERT INTO agent_owner_phases (owner_message_id, mission_id, phase) VALUES (?, ?, ?)",
                (owner_message_id, mission_id, phase),
            )
        inserted = _enqueue(db, tasks, max_per_mission=max_per_mission, phase=phase)
        if owns_transaction:
            db.commit()
        return inserted
    except Exception:
        if owns_transaction:
            db.rollback()
        raise



def claim(
    db: sqlite3.Connection,
    agent: str,
    *,
    now: float | None = None,
    lease_seconds: int = 90,
) -> dict | None:
    """Claim a pending or expired job with a write lock."""
    if lease_seconds < 1:
        raise ValueError("lease_seconds must be positive")
    now = time.time() if now is None else now
    db.execute("BEGIN IMMEDIATE")
    try:
        if deployment_maintenance.fenced(db):
            db.commit()
            return None
        row = db.execute(
            """
            SELECT message_id, mission_id, instruction, attempts, worker_only
            FROM agent_inbox
            WHERE agent = ?
              AND (
                state = 'pending'
                OR (state = 'leased' AND lease_until <= ?)
              )
              AND attempts < ?
            ORDER BY rowid
            LIMIT 1
            """,
            (agent, now, MAX_ATTEMPTS),
        ).fetchone()
        if row is None:
            db.commit()
            return None
        message_id, mission_id, instruction, attempts, worker_only = row
        db.execute(
            """
            UPDATE agent_inbox
            SET state = 'leased',
                lease_until = ?,
                attempts = attempts + 1
            WHERE message_id = ? AND agent = ?
            """,
            (now + lease_seconds, message_id, agent),
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {
        "message_id": message_id,
        "mission_id": mission_id,
        "instruction": instruction,
        "attempt": attempts + 1,
        "worker_only": bool(worker_only),
    }


def complete(
    db: sqlite3.Connection,
    message_id: str,
    agent: str,
    attempt: int,
) -> bool:
    """Reject late completions from an expired lease owner."""
    with db:
        cursor = db.execute(
            """
            UPDATE agent_inbox
            SET state = 'done', lease_until = NULL
            WHERE message_id = ?
              AND agent = ?
              AND state = 'leased'
              AND attempts = ?
            """,
            (message_id, agent, attempt),
        )
    return cursor.rowcount == 1


def exhausted(db: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """Tasks whose attempts are used up: (message_id, agent, mission_id)."""
    return db.execute(
        """
        SELECT message_id, agent, mission_id FROM agent_inbox
        WHERE state IN ('pending', 'leased')
          AND attempts >= ?
          AND (state = 'pending' OR lease_until <= ?)
        """,
        (MAX_ATTEMPTS, time.time()),
    ).fetchall()


def mark_failed(db: sqlite3.Connection, message_id: str, agent: str) -> None:
    """Call only after the owner/director were told, so the loss is never silent."""
    with db:
        db.execute(
            "UPDATE agent_inbox SET state = 'failed', lease_until = NULL "
            "WHERE message_id = ? AND agent = ?",
            (message_id, agent),
        )
