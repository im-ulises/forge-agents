"""Bridge from authorized agent tasks to Forge Link jobs.

The job ID is derived from (message_id, agent), so resubmitting after a crash
or an expired lease can never create a second job for the same task.
"""
from __future__ import annotations

import hashlib
import sqlite3

from multi_agent_inbox import claim, complete

AUTO_TARGET = "auto"  # FORGE_AGENT_TARGET_<AGENT>=auto: use the whole worker pool instead of one pinned node


def job_id_for(message_id: str, agent: str) -> str:
    return hashlib.sha256(f"{message_id}:{agent}".encode()).hexdigest()[:32]


def create_schema(db: sqlite3.Connection) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_job_links (
            message_id TEXT NOT NULL,
            agent TEXT NOT NULL,
            job_id TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'submitted',
            PRIMARY KEY (message_id, agent)
        )
        """
    )


def dispatch_one(
    db: sqlite3.Connection,
    *,
    agent: str,
    store,
    profile: str,
    target: str,
    frame=None,
    context=None,
    meta: dict | None = None,
    timeout: int | None = None,
) -> str | None:
    """Submit the next claimed task as a job; safe to call again after failures.

    The controller must authenticate the caller and verify that profile and
    target are permitted. The configured profile receives instruction data;
    ``frame(task)`` may wrap the stored instruction for the executing role; ``meta``
    is recorded in the job payload (role and director at dispatch time).
    """
    if not profile or not target:
        raise ValueError("profile and target are required")
    create_schema(db)
    task = claim(db, agent)
    if task is None:
        return None
    job_id = job_id_for(task["message_id"], agent)
    store.enqueue(
        {
            "type": profile,
            # "auto": any online worker of the pool that offers this profile (see job_pool).
            "target": None if target == AUTO_TARGET else target,
            "title": f"Agent {agent}: {task['mission_id']}",
            **({"timeout": timeout} if timeout else {}),
            "payload": {
                "instruction": frame(task) if frame else task["instruction"],
                "mission_id": task["mission_id"],
                "message_id": task["message_id"],
                **(meta or {}),
                **(context(task) if context else {}),
                **({"pool_only": True} if target == AUTO_TARGET else {}),
            },
        },
        job_id=job_id,
        inbox_claim=(task["message_id"], agent, task["attempt"]),
    )
    with db:
        db.execute(
            """
            INSERT OR IGNORE INTO agent_job_links
                (message_id, agent, job_id)
            VALUES (?, ?, ?)
            """,
            (task["message_id"], agent, job_id),
        )
    complete(db, task["message_id"], agent, task["attempt"])
    return job_id


def submitted(db: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """Links whose job result has not been published yet, oldest first."""
    create_schema(db)
    return db.execute(
        "SELECT message_id, agent, job_id FROM agent_job_links "
        "WHERE state = 'submitted' ORDER BY rowid"
    ).fetchall()


def mark_published(
    db: sqlite3.Connection, message_id: str, agent: str, state: str = "published"
) -> None:
    """``publish_failed`` is the terminal state of a result that can never be published."""
    with db:
        db.execute(
            "UPDATE agent_job_links SET state = ? WHERE message_id = ? AND agent = ?",
            (state, message_id, agent),
        )


def linked_identity(db: sqlite3.Connection, job: dict, default: str) -> str:
    """Identity recorded when the job was submitted, for jobs queued without ``payload.agent``.

    Only an identity that runs on the same provider as the job is accepted; anything else keeps ``default``
    (the legacy identity of the job's profile), so a link can never move a job to another provider."""
    from multi_agent_agents import WORKERS, provider_of
    create_schema(db)
    row = db.execute("SELECT agent FROM agent_job_links WHERE job_id = ?", (job.get("id"),)).fetchone()
    agent = row[0] if row else None
    if agent in WORKERS and provider_of(agent) == provider_of(default):
        return agent
    return default
