"""Durable director decisions and owner-authorized corrections to rejected tasks."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timezone

import deployment_maintenance
import job_pool
from multi_agent_dispatch import WORKERS, route
from multi_agent_inbox import MissionLimit, create_schema as create_inbox, current_phase, enqueue
from multi_agent_job_bridge import job_id_for
from multi_agent_prompts import LIMIT_NOTE, check_delegation, parse_director_reply
from multi_agent_result import redact, result_message_id

LEGACY_MALFORMED = "delegation dropped: malformed (needs a recipient name and a non-empty text of at most 3000 characters)"


def stable_id(prefix: str, *parts: str) -> str:
    return prefix + hashlib.sha256(":".join(parts).encode()).hexdigest()[:24]


def create_schema(db) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS agent_director_outcomes (
            job_id TEXT PRIMARY KEY, commands TEXT NOT NULL, notes TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS agent_delegation_repairs (
            job_id TEXT NOT NULL, slot INTEGER NOT NULL, message_id TEXT NOT NULL UNIQUE,
            agent TEXT NOT NULL, at TEXT NOT NULL, published INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (job_id, slot)
        )
    """)


def schema_ready(db) -> bool:
    return db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN "
                      "('agent_director_outcomes','agent_delegation_repairs')").fetchone()[0] == 2


def decision(db, job_id):
    return db.execute("SELECT * FROM agent_director_outcomes WHERE job_id=?", (job_id,)).fetchone()


def command_id(job_id: str, index: int) -> str:
    return stable_id("cmd-", job_id, str(index))


def _legacy_notes(db, job, mission_id, agent):
    """Diagnose old records only when the controller actually logged a rejection."""
    note = db.execute(
        "SELECT text FROM agent_messages WHERE id=? AND mission_id=? AND author='system' AND kind='decision'",
        (stable_id("system-", job["id"] + ":notes"), mission_id),
    ).fetchone()
    if not note or not note[0].startswith("Controller notes: "):
        return []
    notes = note[0].removeprefix("Controller notes: ").split("; ")
    if LEGACY_MALFORMED in notes:
        try:
            raw = json.loads(job["result"] or "{}")["data"]["text"]
            if isinstance(raw, str):
                _, _, reasons = parse_director_reply(raw, director=agent, enabled=set(WORKERS))
                if reasons:
                    notes = reasons
        except (ValueError, TypeError, KeyError):
            pass
    return notes


def report(db, job, *, phase, mission_id, agent, allow_retry, ledger_ready=True):
    """Use inbox and job records as evidence of acceptance and worker receipt."""
    saved = decision(db, job["id"]) if ledger_ready else None
    if saved:
        commands, notes = json.loads(saved["commands"]), json.loads(saved["notes"])
    else:
        # Old releases compacted accepted indexes. The inbox, not GitHub, proves acceptance.
        commands = db.execute(
            "SELECT message_id, agent FROM agent_inbox WHERE mission_id=? AND message_id IN (?,?)",
            (mission_id, command_id(job["id"], 0), command_id(job["id"], 1)),
        ).fetchall()
        notes = _legacy_notes(db, job, mission_id, agent)
        # A legacy partial record cannot identify the missing slot reliably.
        allow_retry = allow_retry and not commands and len(notes) == 1
    repairs = {}
    if ledger_ready:
        repairs = {r["slot"]: (r["message_id"], r["agent"]) for r in db.execute(
            "SELECT slot, message_id, agent FROM agent_delegation_repairs WHERE job_id=?", (job["id"],)
        )}
    rejected = [
        {"slot": i, "reason": reason, "retryable": allow_retry and not repairs.get(i)
         and reason != LIMIT_NOTE and not reason.startswith(("mission task limit reached", "delegation dropped: duplicate task"))}
        for i, reason in enumerate(notes) if i not in repairs
    ]
    accepted = []
    for mid, target in [*commands, *repairs.values()]:
        jid = job_id_for(mid, target)
        row = db.execute(
            "SELECT j.id, j.status, j.started, i.state FROM agent_inbox i LEFT JOIN jobs j ON j.id=? "
            "WHERE i.message_id=? AND i.agent=? AND i.mission_id=?",
            (jid, mid, target, mission_id),
        ).fetchone()
        if row:
            accepted.append({"agent": target, "job_id": row["id"], "status": row["status"] or row["state"],
                             "received": row["started"] is not None})
    return {"job_id": job["id"], "result_id": result_message_id(job["id"], json.loads(job["payload"])["message_id"]),
            "phase": phase, "accepted": accepted, "rejected": rejected}


def retry(store, settings, mission_id: str, body: dict, settings_director) -> dict:
    """Queue only an explicitly corrected, previously unaccepted slot in the same phase."""
    job_id, slot = body.get("job_id"), body.get("slot")
    if not isinstance(job_id, str) or type(slot) is not int or slot < 0:
        raise ValueError("Identificador de delegación inválido")
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        if deployment_maintenance.fenced(db):
            raise ValueError("El controlador está en mantenimiento")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_job_links'").fetchone():
            raise ValueError("Delegación rechazada no encontrada")
        create_schema(db)
        create_inbox(db)
        job = db.execute(
            "SELECT j.*, i.phase, l.agent, l.state AS link_state FROM jobs j "
            "JOIN agent_job_links l ON l.job_id=j.id "
            "JOIN agent_inbox i ON i.message_id=l.message_id AND i.agent=l.agent "
            "WHERE j.id=? AND i.mission_id=? AND json_extract(j.payload,'$.mission_id')=? "
            "AND json_extract(j.payload,'$.role')='director' AND j.status='succeeded'",
            (job_id, mission_id, mission_id),
        ).fetchone()
        if not job:
            raise ValueError("Delegación rechazada no encontrada")
        target = check_delegation(body, director=job["agent"], enabled=set(WORKERS))
        clean = redact(target.text, settings.redact_secrets)
        target = check_delegation({"to": target.to, "text": clean}, director=job["agent"], enabled=set(WORKERS))
        mid = stable_id("repair-", job_id, str(slot))
        existing = db.execute(
            "SELECT r.agent, i.instruction FROM agent_delegation_repairs r JOIN agent_inbox i "
            "ON i.message_id=r.message_id AND i.agent=r.agent WHERE r.job_id=? AND r.slot=?", (job_id, slot),
        ).fetchone()
        if existing:
            if tuple(existing) != (target.to, target.text):
                raise ValueError("Esta delegación ya tiene una corrección registrada")
            return {"accepted": True, "job_id": job_id_for(mid, target.to)}

        director = settings_director(db)
        if director != job["agent"] or job["link_state"] != "published" or job["phase"] != current_phase(db, mission_id):
            raise ValueError("La delegación ya no pertenece a la etapa activa del director")
        halted = db.execute("SELECT halted_at FROM agent_mission_state WHERE mission_id=?", (mission_id,)).fetchone()
        if (halted and halted[0] is not None or mission_id in job_pool.recovery_holds(db)
                or job_pool.recovery_epoch(db, mission_id) > job["created"]):
            raise ValueError("La misión está detenida o requiere conciliación")
        if db.execute(
            "SELECT 1 FROM agent_inbox WHERE mission_id=? AND state IN ('pending','leased') "
            "UNION ALL SELECT 1 FROM jobs j LEFT JOIN agent_job_links l ON l.job_id=j.id "
            "WHERE json_extract(j.payload,'$.mission_id')=? AND (j.status IN ('queued','running') OR l.state='submitted') LIMIT 1",
            (mission_id, mission_id),
        ).fetchone():
            raise ValueError("Espera a que termine el trabajo en curso")
        outcome = report(db, job, phase=job["phase"], mission_id=mission_id, agent=director, allow_retry=True)
        if not any(r["slot"] == slot and r["retryable"] for r in outcome["rejected"]):
            raise ValueError("La delegación no admite reintento")
        if db.execute("SELECT 1 FROM agent_inbox WHERE mission_id=? AND agent=? AND instruction=?",
                      (mission_id, target.to, target.text)).fetchone():
            raise ValueError("La misma tarea ya fue registrada para ese ejecutor")

        at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        command = {"id": mid, "at": at, "author": "owner", "to": [target.to],
                   "mission_id": mission_id, "kind": "command", "text": target.text}
        authorized = route(command, director=director, enabled=settings.enabled)
        tasks = [replace(task, worker_only=True) for task in authorized]
        try:
            if not enqueue(db, tasks, max_per_mission=settings.max_per_mission, phase=job["phase"]):
                raise ValueError("La corrección ya está registrada")
        except MissionLimit:
            raise ValueError("La etapa alcanzó su límite de tareas") from None
        db.execute("INSERT INTO agent_delegation_repairs (job_id,slot,message_id,agent,at) VALUES (?,?,?,?,?)",
                   (job_id, slot, mid, target.to, at))
        return {"accepted": True, "job_id": job_id_for(mid, target.to)}


def publish_repairs(store, github) -> None:
    """Drain the persisted record of repairs, using the same append-once mechanism."""
    with store.db() as db:
        rows = db.execute(
            "SELECT r.message_id, r.agent, r.at, i.mission_id, i.instruction FROM agent_delegation_repairs r "
            "JOIN agent_inbox i ON i.message_id=r.message_id AND i.agent=r.agent WHERE r.published=0 ORDER BY r.rowid"
        ).fetchall()
    for mid, agent, at, mission, task in rows:
        github.append({"id": mid, "at": at, "author": "owner", "to": [agent],
                       "mission_id": mission, "kind": "command", "text": task})
        with store.db() as db:
            db.execute("UPDATE agent_delegation_repairs SET published=1 WHERE message_id=?", (mid,))
