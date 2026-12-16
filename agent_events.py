"""Append-only telemetry for the Forge Link agent activity view.

These records are *reports*, not a command channel. The controller never launches
an agent or retries a mission because of an event received here.

Events are audit history and are never deleted automatically: the recent feed is
capped, the table is not. Operators must monitor disk usage (see docs/ARCHITECTURE.md).
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import sys
import time

from deployment_maintenance import fenced

AGENTS = {"claude", "codex", "system"}
PROVIDERS = ("claude", "codex")

# Status each kind sets on its mission; None marks informational events that never
# change the status (a review note must not hide a pending approval or quota wait).
TRANSITIONS = {
    "mission.started": "working", "mission.progress": "working", "agent.resumed": "working",
    "mission.round_started": "working",
    "mission.completed": "completed", "mission.failed": "failed",
    "mission.approval_required": "approval", "agent.rate_limited": "waiting_quota",
    "agent.waiting_reset": "waiting_quota", "mission.paused": "paused",
    "agent.review_requested": None, "agent.review_completed": None, "agent.context_handoff": None,
    "mission.corrections_requested": None, "mission.checkpoint": None,
    # Agent activity is projected per agent (agent_states), not onto the mission.
    "agent.working": None, "agent.available": None, "agent.auth_error": None,
    "agent.intervention_required": None, "agent.attempt_failed": None, "agent.attempt_interrupted": None,
}
KINDS = set(TRANSITIONS)
# Only these may carry retry_at, and only when the provider supplied the exact time.
RETRY_KINDS = {"agent.rate_limited", "agent.waiting_reset"}
# Activity state each kind sets on its agent (claude/codex). Anything else leaves it.
# "unknown" is explicit: an interrupted or failed attempt says nothing reliable about
# whether the agent is idle, blocked or still running.
AGENT_STATES = {
    "agent.working": "working", "agent.resumed": "working", "agent.available": "available",
    "agent.waiting_reset": "waiting_reset", "agent.rate_limited": "waiting_reset",
    "agent.auth_error": "auth_error", "agent.intervention_required": "intervention_required",
    "agent.attempt_failed": "unknown", "agent.attempt_interrupted": "unknown",
}
# Same-instant ties resolve towards the state needing most attention.
AGENT_PRECEDENCE = {"working": 1, "available": 2, "unknown": 3, "waiting_reset": 4,
                    "auth_error": 5, "intervention_required": 6}
FINISHED = {"completed", "failed"}
# Kinds allowed to change a completed/failed mission besides another final report.
# Progress, resumed, pause and quota reports never reopen it; an explicit restart
# does, and an explicit request for human approval must stay visible even when it
# follows a technical completion.
REOPENS = {"mission.started", "mission.approval_required"}
# Same-timestamp ties resolve towards the state needing most attention, so the
# summary never depends on arrival order. Approval ranks above the final states:
# a human decision pending at the same instant as completion is still pending.
PRECEDENCE = {None: 0, "working": 1, "paused": 2, "waiting_quota": 3, "completed": 4, "failed": 5, "approval": 6}


class EventInvalid(ValueError):
    """The report is malformed; its message is safe to return to the reporter."""


class EventConflict(ValueError):
    """A reused event ID must never overwrite a different report."""

FIELDS = {"id", "mission_id", "project", "agent", "kind", "message",
          "occurred_at", "retry_at", "review_round"}
COLUMNS = ("id", "mission_id", "project", "agent", "kind", "message",
           "occurred_at", "retry_at", "review_round")
IDENTIFIER = re.compile(r"^[a-zA-Z0-9._:-]{1,100}$")
# Best-effort guard against obvious credentials; it is not a secret scanner.
SECRET = re.compile(r"bearer\s+[a-z0-9._~+/=-]{16,}|-----begin [a-z ]*private key|\bsk-[a-z0-9_-]{20,}|"
                    r"\bgh[pousr]_[a-z0-9]{20,}|\bakia[0-9a-z]{16}\b|\bxox[abprs]-[a-z0-9-]{10,}|"
                    r"\beyj[a-z0-9_-]{10,}\.[a-z0-9_-]{10,}\.", re.IGNORECASE)
MAX_EVENTS = 200
MAX_FINISHED_MISSIONS = 200


def create_schema(conn: sqlite3.Connection) -> None:
    maintenance = fenced(conn)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS agent_events (
            id TEXT PRIMARY KEY,
            mission_id TEXT NOT NULL,
            project TEXT NOT NULL,
            agent TEXT NOT NULL,
            kind TEXT NOT NULL,
            message TEXT NOT NULL,
            occurred_at REAL NOT NULL,
            received_at REAL NOT NULL,
            retry_at REAL,
            review_round INTEGER,
            notification_targets TEXT NOT NULL DEFAULT '[]',
            notification_pending INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS agent_events_recent
            ON agent_events(received_at DESC);
        CREATE INDEX IF NOT EXISTS agent_events_mission
            ON agent_events(mission_id, received_at DESC);
        CREATE INDEX IF NOT EXISTS agent_events_occurred
            ON agent_events(occurred_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS agent_events_by_mission
            ON agent_events(project, mission_id, occurred_at);
        CREATE INDEX IF NOT EXISTS agent_events_by_agent
            ON agent_events(agent, occurred_at);
    """)
    # Rebuild this projection from immutable events. During a release, the
    # existing projection schema must remain usable by the previous revision.
    if maintenance:
        conn.execute("DELETE FROM agent_missions")
    else:
        conn.executescript("""
            DROP TABLE IF EXISTS agent_missions;
            CREATE TABLE agent_missions (
                project TEXT NOT NULL,
                mission_id TEXT NOT NULL,
                agent TEXT NOT NULL,
                status TEXT NOT NULL,
                technical TEXT,
                kind TEXT NOT NULL,
                message TEXT NOT NULL,
                retry_at REAL,
                status_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (project, mission_id)
            );
            CREATE INDEX agent_missions_recent
                ON agent_missions(updated_at DESC);
        """)
    # Existing events from the earlier build have no consent snapshot: never guess
    # the recipient set and never backfill those events retroactively.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_events)")}
    if "notification_targets" not in columns:
        conn.execute("ALTER TABLE agent_events ADD COLUMN notification_targets TEXT NOT NULL DEFAULT '[]'")
    if "notification_pending" not in columns:
        conn.execute("ALTER TABLE agent_events ADD COLUMN notification_pending INTEGER NOT NULL DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS agent_events_notify_pending ON agent_events(notification_pending, received_at)")
    for project, mission in conn.execute("SELECT DISTINCT project, mission_id FROM agent_events").fetchall():
        refresh_mission(conn, project, mission)


# JSON integers are unbounded: math.isfinite(10**400) and float(10**400) raise
# OverflowError. Python compares int and float exactly, so a range check first is safe
# for any size and also rejects NaN and infinities.
MAX_NUMBER = 1e15


def number(value) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and -MAX_NUMBER <= value <= MAX_NUMBER and math.isfinite(value))


def validate(data) -> dict:
    """Structural checks only; time windows relative to now are applied on first insert."""
    if not isinstance(data, dict):
        raise EventInvalid("Se requiere un objeto JSON")
    if set(data) - FIELDS:
        raise EventInvalid("Campos de evento no permitidos")
    out = {}
    for key in ("id", "mission_id", "project"):
        value = data.get(key)
        if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
            raise EventInvalid("Identificador inválido: " + key)
        out[key] = value
    # Require a meaningful, unique identifier; never generate one at ingestion.
    if len(out["id"]) < 8:
        raise EventInvalid("El id del evento debe contener al menos ocho caracteres")
    agent, kind = data.get("agent"), data.get("kind")
    if not isinstance(agent, str) or not isinstance(kind, str) or agent not in AGENTS or kind not in KINDS:
        raise EventInvalid("Agente o tipo de evento desconocido")
    out["agent"], out["kind"] = agent, kind
    message = data.get("message", "")
    if not isinstance(message, str) or len(message) > 400 or any(ord(ch) < 32 and ch not in "\n\t" for ch in message):
        raise EventInvalid("Mensaje de evento inválido")
    if any(SECRET.search(value) for value in (message, out["id"], out["mission_id"], out["project"])):
        raise EventInvalid("El evento parece contener una credencial; envía solo texto fijo o referencias")
    out["message"] = message
    occurred = data.get("occurred_at")
    if occurred is not None and not number(occurred):
        raise EventInvalid("Hora de evento fuera de rango")
    out["occurred_at"] = float(occurred) if occurred is not None else None
    retry = data.get("retry_at")
    if retry is not None:
        if not number(retry):
            raise EventInvalid("Hora de reintento inválida")
        if out["kind"] not in RETRY_KINDS:
            raise EventInvalid("Solo los límites pueden incluir retry_at")
    out["retry_at"] = float(retry) if retry is not None else None
    review = data.get("review_round")
    if review is not None and (type(review) is not int or not 0 <= review <= 10):
        raise EventInvalid("Ronda de revisión inválida")
    out["review_round"] = review
    return out


def check_times(item: dict, now: float) -> None:
    if not now - 30 * 86400 <= item["occurred_at"] <= now + 300:
        raise EventInvalid("Hora de evento fuera de rango")
    # retry_at is anchored to the event, not to now, so imported history stays valid.
    retry = item["retry_at"]
    if retry is not None and not item["occurred_at"] - 300 <= retry <= item["occurred_at"] + 366 * 86400:
        raise EventInvalid("Hora de reintento inválida")


def record(store, data: dict, after_insert=None, plan_targets=None) -> dict:
    item = validate(data)
    with store.db() as conn:
        # Serialize recipients and event idempotency together. Never infer recipients
        # later from preferences changed after the event.
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute("SELECT * FROM agent_events WHERE id=?", (item["id"],)).fetchone()
        if existing:
            if item["occurred_at"] is None:
                item["occurred_at"] = existing["occurred_at"]
            if any(existing[key] != item[key] for key in COLUMNS):
                raise EventConflict("El id ya existe con contenido distinto")
            if existing["notification_pending"] and after_insert is not None:
                targets = json.loads(existing["notification_targets"])
                try:
                    after_insert(conn, dict(existing), targets=targets, strict=True)
                except Exception as exc:
                    # The immutable event remains accepted. The pending marker is durable
                    # and the dispatcher will repair it after the underlying error clears.
                    print("Aviso pendiente de recuperación:", type(exc).__name__, file=sys.stderr)
                else:
                    conn.execute("UPDATE agent_events SET notification_pending=0 WHERE id=?", (item["id"],))
            return {"id": item["id"], "duplicate": True}
        now = time.time()
        if item["occurred_at"] is None:
            item["occurred_at"] = now
        check_times(item, now)
        # A failed consent snapshot must reject and roll back the event. Otherwise
        # we would accept it without knowing whom the user opted in to notify.
        targets = plan_targets(conn, item, now=now) if plan_targets is not None else []
        conn.execute(
            "INSERT INTO agent_events (id,mission_id,project,agent,kind,message,"
            "occurred_at,received_at,retry_at,review_round,notification_targets,notification_pending) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            tuple(item[key] for key in COLUMNS[:7]) +
            (now, item["retry_at"], item["review_round"], json.dumps(targets, separators=(",", ":")),
             int(bool(targets))),
        )
        refresh_mission(conn, item["project"], item["mission_id"])
        if after_insert is not None and targets:
            try:
                after_insert(conn, item, targets=targets, strict=True)
            except Exception as exc:
                # Notification insert uses its own savepoint. The event and durable
                # recipient snapshot commit, so a later retry can repair this exact set.
                print("Aviso pendiente de recuperación:", type(exc).__name__, file=sys.stderr)
            else:
                conn.execute("UPDATE agent_events SET notification_pending=0 WHERE id=?", (item["id"],))
    return {"id": item["id"], "duplicate": False}


def order_key(event) -> tuple:
    return (event["occurred_at"], PRECEDENCE[TRANSITIONS.get(event["kind"])], event["id"])


def summarize(events) -> dict:
    """Fold a mission's events in occurrence order into its current status."""
    events = sorted(events, key=order_key)
    status, source = None, None
    # The technical outcome is kept apart from the status: a human integration gate
    # (approval) shown after a technical completion must not erase that completion.
    technical = None
    for event in events:
        new = TRANSITIONS.get(event["kind"])
        if new in FINISHED:
            technical = new
        elif event["kind"] == "mission.started":
            technical = None
        if new is None:
            continue
        if status in FINISHED and new not in FINISHED and event["kind"] not in REOPENS:
            continue
        status, source = new, event
    last = events[-1]
    source = source or last
    return {
        "mission_id": last["mission_id"], "project": last["project"],
        "agent": source["agent"], "status": status or "working", "technical": technical,
        "kind": source["kind"], "message": source["message"],
        "retry_at": source["retry_at"] if status == "waiting_quota" else None,
        "status_at": source["occurred_at"], "updated_at": last["occurred_at"],
    }


def refresh_mission(conn: sqlite3.Connection, project: str, mission_id: str) -> None:
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM agent_events WHERE project=? AND mission_id=?", (project, mission_id))]
    s = summarize(rows)
    conn.execute(
        "INSERT OR REPLACE INTO agent_missions (project,mission_id,agent,status,technical,kind,message,"
        "retry_at,status_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (s["project"], s["mission_id"], s["agent"], s["status"], s["technical"], s["kind"], s["message"],
         s["retry_at"], s["status_at"], s["updated_at"]))


def agent_states(conn: sqlite3.Connection) -> dict:
    """Latest reported activity of each provider, by occurrence time. Quota is never
    inferred: it is "waiting_reset" only while the agent's current reported state is a
    reset wait, and retry_at is only ever the provider-supplied time (or null)."""
    kinds = sorted(AGENT_STATES)
    marks = ",".join("?" * len(kinds))
    out = {}
    for agent in PROVIDERS:
        rows = conn.execute(
            f"SELECT * FROM agent_events WHERE agent=? AND kind IN ({marks}) AND occurred_at = "
            f"(SELECT MAX(occurred_at) FROM agent_events WHERE agent=? AND kind IN ({marks}))",
            (agent, *kinds, agent, *kinds)).fetchall()
        handoff = conn.execute(
            "SELECT MAX(occurred_at) FROM agent_events WHERE agent=? AND kind='agent.context_handoff'",
            (agent,)).fetchone()[0]
        if not rows:
            out[agent] = {"state": "unknown", "quota": "unknown", "retry_at": None, "since": None,
                          "kind": None, "message": "", "project": None, "mission_id": None,
                          "session_changed_at": handoff}
            continue
        row = max((dict(r) for r in rows), key=lambda e: (AGENT_PRECEDENCE[AGENT_STATES[e["kind"]]], e["id"]))
        state = AGENT_STATES[row["kind"]]
        out[agent] = {"state": state, "quota": "waiting_reset" if state == "waiting_reset" else "unknown",
                      "retry_at": row["retry_at"] if state == "waiting_reset" else None,
                      "since": row["occurred_at"], "kind": row["kind"], "message": row["message"],
                      "project": row["project"], "mission_id": row["mission_id"],
                      "session_changed_at": handoff}
    return out


# The agent engine exposes no authorized, safe control API, so Forge Link offers no
# pause/resume command; the panel shows the control disabled with this reason.
AGENT_CONTROLS = {"pause": False, "resume": False,
                  "reason": "Pausar y reanudar agentes no está disponible: el motor de agentes no ofrece "
                            "una API de control autorizada y segura. Forge Link solo observa."}


def feed(conn: sqlite3.Connection) -> dict:
    rows = [dict(row) for row in conn.execute(
        "SELECT * FROM agent_events ORDER BY occurred_at DESC, id DESC LIMIT ?", (MAX_EVENTS,)
    )]
    # Consent recipient snapshots are private bookkeeping, never part of API state.
    for row in rows:
        row.pop("notification_targets", None)
        row.pop("notification_pending", None)
    # Every unfinished mission is always listed, however old; finished ones are capped.
    open_missions = conn.execute(
        "SELECT * FROM agent_missions WHERE status NOT IN ('completed','failed')").fetchall()
    finished = conn.execute(
        "SELECT * FROM agent_missions WHERE status IN ('completed','failed') "
        "ORDER BY updated_at DESC, project, mission_id LIMIT ?", (MAX_FINISHED_MISSIONS,)).fetchall()
    missions = sorted((dict(r) for r in open_missions + finished),
                      key=lambda m: (-m["updated_at"], m["project"], m["mission_id"]))
    total = conn.execute("SELECT COUNT(*) FROM agent_missions").fetchone()[0]
    return {"agent_events": rows, "missions": missions, "mission_count": total,
            "agents": agent_states(conn), "agent_controls": dict(AGENT_CONTROLS)}
