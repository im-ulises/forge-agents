"""Read model and stop control for Forge Chat, on top of the existing controller data.

GitHub stays the persistent record. Every message the controller appends there is also
indexed in SQLite (``agent_messages``) so the web UI can list and poll conversations
without hitting GitHub's API; the state shown is derived from the real jobs and inbox.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from hashlib import sha256

import deployment_maintenance
import job_pool
from multi_agent_conversations import _check_message, daily_path
from multi_agent_inbox import current_phase
from multi_agent_job_bridge import AUTO_TARGET
from multi_agent_outcomes import create_schema as create_outcomes, report, schema_ready
from multi_agent_agents import SPECS, env_key, target_for
from multi_agent_dispatch import WORKERS, agent_of, identity_of, profile_for


def _identity(job) -> str | None:
    """Logical agent of a job row (legacy rows without an identity belong to their provider's legacy one)."""
    try:
        payload = json.loads(job["payload"] or "{}")
    except (TypeError, ValueError):
        payload = {}
    return identity_of({"type": job["type"], "payload": payload if isinstance(payload, dict) else {}})
from multi_agent_projects import allowed_repositories, default_repository, mission_project


def create_schema(db: sqlite3.Connection) -> None:
    if not deployment_maintenance.fenced(db):
        create_outcomes(db)
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_messages (
            id TEXT PRIMARY KEY,
            mission_id TEXT NOT NULL,
            at TEXT NOT NULL,
            author TEXT NOT NULL,
            recipients TEXT NOT NULL,
            kind TEXT NOT NULL,
            text TEXT NOT NULL
        )
        """
    )
    db.execute("CREATE INDEX IF NOT EXISTS agent_messages_mission ON agent_messages(mission_id, at)")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_mission_state (
            mission_id TEXT PRIMARY KEY,
            halted_at REAL
        )
        """
    )


def record(db: sqlite3.Connection, message: dict) -> None:
    msg = _check_message(message)
    create_schema(db)
    with db:
        db.execute(
            "INSERT OR IGNORE INTO agent_messages (id, mission_id, at, author, recipients, kind, text) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (msg["id"], msg["mission_id"], msg["at"], msg["author"], json.dumps(msg["to"]), msg["kind"], msg["text"]),
        )


MESSAGE_BLOCK = re.compile(r"<!-- forge-message:[a-zA-Z0-9._:-]+ -->\n```json\n(.*?)\n```", re.S)


def import_document(db: sqlite3.Connection, document: str) -> int:
    """Index the messages of a daily conversation file (rebuilds the UI index from GitHub).
    Blocks that are not valid messages are skipped; nothing here executes anything."""
    imported = 0
    for block in MESSAGE_BLOCK.findall(document):
        try:
            record(db, json.loads(block))
            imported += 1
        except (ValueError, TypeError):
            continue
    return imported


class Recorder:
    """Wraps a conversation store: whatever reaches GitHub is also indexed locally."""

    def __init__(self, store, inner):
        self.store, self.inner = store, inner

    @property
    def token(self):
        return getattr(self.inner, "token", "")

    def append(self, message: dict) -> bool:
        added = self.inner.append(message)  # raises before anything is indexed
        with self.store.db() as db:
            record(db, message)
        return added


# --- stop / resume -------------------------------------------------------------------

def is_halted(db: sqlite3.Connection, mission_id: str) -> bool:
    create_schema(db)
    return db.execute(
        "SELECT 1 FROM agent_mission_state WHERE mission_id = ? AND halted_at IS NOT NULL", (mission_id,)
    ).fetchone() is not None


def resume(db: sqlite3.Connection, mission_id: str) -> None:
    """A new owner message continues a stopped conversation."""
    create_schema(db)
    db.execute("DELETE FROM agent_mission_state WHERE mission_id = ?", (mission_id,))


def _mission_jobs(db, mission_id):
    return db.execute(
        "SELECT id, type, status, created, started, finished, error, payload, reconciled_at, result FROM jobs "
        "WHERE json_extract(payload, '$.mission_id') = ? ORDER BY created, rowid",
        (mission_id,),
    ).fetchall()


def halt(store, mission_id: str) -> dict:
    """Stop a mission safely: nothing new starts, queued jobs are cancelled and running
    ones are asked to stop (the worker kills the provider process). Later results of the
    mission are still recorded, but they delegate nothing."""
    with store.db() as db:
        create_schema(db)
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        db.execute("INSERT OR REPLACE INTO agent_mission_state (mission_id, halted_at) VALUES (?, ?)",
                   (mission_id, now))
        dropped = db.execute(
            "UPDATE agent_inbox SET state = 'failed', lease_until = NULL "
            "WHERE mission_id = ? AND state IN ('pending', 'leased')", (mission_id,)
        ).rowcount if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'agent_inbox'").fetchone() else 0
        queued = db.execute("UPDATE jobs SET status='cancelled',finished=? WHERE status='queued' "
                            "AND json_extract(payload,'$.mission_id')=?", (now, mission_id)).rowcount
        active = db.execute("UPDATE jobs SET cancel_requested=1 WHERE status='running' "
                            "AND json_extract(payload,'$.mission_id')=?", (mission_id,)).rowcount
    return {"halted": True, "jobs_stopped": queued + active, "tasks_dropped": dropped}


# --- derived state -------------------------------------------------------------------

STATE_LABELS = {
    "queued": "En cola", "thinking": "Pensando", "delegating": "Delegando", "working": "Trabajando",
    "delegation_failed": "Delegación fallida", "completed": "Completado", "interrupted": "Interrumpido", "failed": "Fallido", "halted": "Detenida",
}


def delegation_reports(db, mission_id):
    """Read accepted commands and rejected proposals without reading model claims as state."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_job_links'").fetchone():
        return []
    jobs = db.execute(
        "SELECT j.*, i.phase, l.agent, l.state AS link_state FROM jobs j "
        "JOIN agent_job_links l ON l.job_id=j.id JOIN agent_inbox i ON i.message_id=l.message_id AND i.agent=l.agent "
        "WHERE i.mission_id=? AND json_extract(j.payload,'$.mission_id')=? "
        "AND json_extract(j.payload,'$.role')='director' AND j.status='succeeded' ORDER BY j.created, j.rowid",
        (mission_id, mission_id),
    ).fetchall()
    phase = current_phase(db, mission_id)
    retries_allowed = not is_halted(db, mission_id) and mission_id not in job_pool.recovery_holds(db)
    epoch = job_pool.recovery_epoch(db, mission_id)
    reports = []
    ledger_ready = schema_ready(db)
    for job in jobs:
        outcome = report(db, job, phase=job["phase"], mission_id=mission_id, agent=job["agent"],
                         allow_retry=retries_allowed and job["phase"] == phase and job["created"] >= epoch
                         and job["link_state"] == "published", ledger_ready=ledger_ready)
        if job["link_state"] == "publish_failed":
            outcome["rejected"].append({"reason": "No se pudo registrar la respuesta del director.", "retryable": False})
        reports.append(outcome)
    return reports


def mission_state(db: sqlite3.Connection, mission_id: str, reports=None) -> dict:
    """What is really happening, from the jobs and the inbox (never an estimate)."""
    create_schema(db)
    jobs = _mission_jobs(db, mission_id)
    if is_halted(db, mission_id) and not any(j["status"] == "running" for j in jobs):
        return {"state": "halted", "label": STATE_LABELS["halted"], "agent": None}
    for job in jobs:
        if job["status"] == "running":
            payload = json.loads(job["payload"] or "{}")
            director = payload.get("role") == "director"
            return {"state": "thinking" if director else "working",
                    "label": STATE_LABELS["thinking" if director else "working"], "agent": _identity(job)}
    pending = 0
    if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'agent_inbox'").fetchone():
        pending = db.execute("SELECT COUNT(*) FROM agent_inbox WHERE mission_id = ? AND state IN ('pending','leased')",
                             (mission_id,)).fetchone()[0]
    queued = [j for j in jobs if j["status"] == "queued"]
    if queued:
        return {"state": "queued", "label": STATE_LABELS["queued"], "agent": _identity(queued[0])}
    last_author = db.execute("SELECT author FROM agent_messages WHERE mission_id = ? ORDER BY at DESC, rowid DESC LIMIT 1",
                             (mission_id,)).fetchone()
    if pending:
        # waiting for the owner's own command to be picked up, or for a director's delegation to start
        waiting = "queued" if last_author and last_author["author"] == "owner" else "delegating"
        return {"state": waiting, "label": STATE_LABELS[waiting], "agent": None}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'agent_job_links'").fetchone():
        unpublished = {r[0] for r in db.execute("SELECT job_id FROM agent_job_links WHERE state = 'submitted'")}
        if any(j["id"] in unpublished for j in jobs):
            return {"state": "working", "label": STATE_LABELS["working"], "agent": None}
    last = db.execute("SELECT author, kind FROM agent_messages WHERE mission_id = ? ORDER BY at DESC, rowid DESC LIMIT 1",
                      (mission_id,)).fetchone()
    if not jobs:
        # an owner command that was accepted but not yet dispatched
        return {"state": "queued" if last and last["author"] == "owner" else "completed",
                "label": STATE_LABELS["queued" if last and last["author"] == "owner" else "completed"], "agent": None}
    reports = delegation_reports(db, mission_id) if reports is None else reports
    if reports:
        phase = current_phase(db, mission_id)
        relevant = [r for r in reports if r["phase"] == phase]
        unsent = any(not task["received"] and task["status"] in ("failed", "cancelled", "interrupted")
                     for outcome in relevant for task in outcome["accepted"])
        if unsent or any(r["rejected"] for r in relevant):
            return {"state": "delegation_failed", "label": STATE_LABELS["delegation_failed"], "agent": None}
        if (jobs[-1]["status"] == "succeeded" and relevant
                and (relevant[-1]["job_id"] != jobs[-1]["id"] or relevant[-1]["accepted"])):
            return {"state": "delegation_failed", "label": "Falta el cierre del director", "agent": None}
    final = jobs[-1]["status"]
    if final == "succeeded":
        return {"state": "completed", "label": STATE_LABELS["completed"], "agent": None}
    if final == "interrupted":
        return {"state": "interrupted", "label": STATE_LABELS["interrupted"], "agent": _identity(jobs[-1])}
    if final == "cancelled":
        return {"state": "halted", "label": STATE_LABELS["halted"], "agent": _identity(jobs[-1])}
    return {"state": "failed", "label": STATE_LABELS["failed"], "agent": _identity(jobs[-1])}


def _title(text: str) -> str:
    line = " ".join(text.split())
    return line[:90] + ("…" if len(line) > 90 else "")


def list_missions(db: sqlite3.Connection, query: str = "", limit: int = 60) -> list[dict]:
    create_schema(db)
    like = "%" + query.replace("%", r"\%").replace("_", r"\_") + "%"
    rows = db.execute(
        """
        SELECT mission_id, MIN(at) AS started, MAX(at) AS updated, COUNT(*) AS messages
        FROM agent_messages
        WHERE mission_id != 'controller'
        GROUP BY mission_id
        HAVING ? = '' OR SUM(text LIKE ? ESCAPE '\\') > 0 OR mission_id LIKE ? ESCAPE '\\'
        ORDER BY updated DESC LIMIT ?
        """,
        (query, like, like, max(1, min(limit, 200))),
    ).fetchall()
    out = []
    for row in rows:
        first = db.execute("SELECT text FROM agent_messages WHERE mission_id = ? AND author = 'owner' "
                           "ORDER BY at, rowid LIMIT 1", (row["mission_id"],)).fetchone()
        project = mission_project(db, row["mission_id"])
        out.append({"id": row["mission_id"], "title": _title(first["text"]) if first else row["mission_id"],
                    "repository": project["repository"] if project else None,
                    "started": row["started"], "updated": row["updated"], "messages": row["messages"],
                    **mission_state(db, row["mission_id"])})
    return out


# --- artifacts -----------------------------------------------------------------------

COMMIT = re.compile(r"(?i)commit[^0-9a-fA-F\n]{0,24}([0-9a-f]{7,40})\b")
BRANCH = re.compile(r"\b((?:agent-work|agent-conversations|feature|feat|fix)/[A-Za-z0-9._][A-Za-z0-9._/-]{1,80})")
URL = re.compile(r"https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._~/%#?=&:+-]*)?")


def find_artifacts(texts: list[str], repo: str) -> dict:
    """References the agents actually mentioned; verification happens separately."""
    commits, branches, urls = [], [], []
    for text in texts:
        commits += [m.lower() for m in COMMIT.findall(text)]
        branches += [m.rstrip(".,;:)`") for m in BRANCH.findall(text)]
        urls += [u.rstrip(".,;:)`'\"") for u in URL.findall(text)]
    dedupe = lambda items: list(dict.fromkeys(items))
    # an abbreviated hash of a commit that is also quoted in full is the same commit
    commits = [c for c in dedupe(commits) if not any(o != c and o.startswith(c) for o in commits)]
    return {"commits": commits[:12], "branches": dedupe(branches)[:12], "urls": dedupe(urls)[:12], "repo": repo}


_verified: dict[str, tuple[float, bool]] = {}  # api path -> (checked at, exists)


def _exists(repo: str, path: str, token: str) -> bool | None:
    """Does this commit/branch really exist on GitHub? None when it cannot be checked."""
    key = repo + path
    hit = _verified.get(key)
    if hit and time.time() - hit[0] < (900 if hit[1] else 60):
        return hit[1]
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{path}",
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                 "User-Agent": "forge-chat", "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.urlopen(request, timeout=4):
            found = True
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            return None
        found = False
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None
    _verified[key] = (time.time(), found)
    return found


def verify_artifacts(found: dict, token: str, check=_exists) -> dict:
    """Turn mentioned commits/branches into links, marked verified only when GitHub confirms them."""
    repo = found["repo"]
    budget = 6
    commits, branches = [], []
    for sha in found["commits"]:
        ok = None
        if token and repo and budget:
            ok, budget = check(repo, "/commits/" + sha, token), budget - 1
        commits.append({"sha": sha, "verified": ok, "url": f"https://github.com/{repo}/commit/{sha}" if ok else None})
    for name in found["branches"]:
        ok = None
        if token and repo and budget:
            ok, budget = check(repo, "/branches/" + urllib.parse.quote(name, safe=""), token), budget - 1
        branches.append({"name": name, "verified": ok,
                         "url": f"https://github.com/{repo}/tree/{urllib.parse.quote(name, safe='/')}" if ok else None})
    return {"commits": commits, "branches": branches, "urls": found["urls"], "repo": repo}


def record_urls(messages: list[dict], repo: str, branch: str) -> list[dict]:
    """Links to the daily GitHub files that hold this conversation."""
    if not (repo and branch):
        return []
    days = []
    for message in messages:
        path = daily_path(datetime.fromisoformat(message["at"].replace("Z", "+00:00")))
        if path not in days:
            days.append(path)
    return [{"path": p, "url": f"https://github.com/{repo}/blob/{urllib.parse.quote(branch, safe='/')}/{p}"} for p in days]


def mission_detail(db: sqlite3.Connection, mission_id: str, repo: str = "", branch: str = "") -> dict | None:
    create_schema(db)
    rows = db.execute("SELECT id, at, author, recipients, kind, text FROM agent_messages WHERE mission_id = ? "
                      "ORDER BY at, rowid", (mission_id,)).fetchall()
    if not rows:
        return None
    messages = [{"id": r["id"], "at": r["at"], "author": r["author"], "to": json.loads(r["recipients"]),
                 "kind": r["kind"], "text": r["text"]} for r in rows]
    jobs = []
    for j in _mission_jobs(db, mission_id):
        payload = json.loads(j["payload"] or "{}")
        meta = _job_meta(j) or {}
        jobs.append({"id": j["id"], "agent": _identity(j), "provider": agent_of(j["type"]), "role": payload.get("role", "worker"),
                     "status": j["status"], "created": j["created"], "started": j["started"],
                     "finished": j["finished"], "error": j["error"], "reconciled_at": j["reconciled_at"],
                     # what this job was asked to use, frozen at dispatch, next to what the provider evidenced
                     "requested": payload.get("agent_config"), "model": meta.get("model"), "skills": meta.get("skills")})
    reports = delegation_reports(db, mission_id)
    report_version = sha256(json.dumps(reports).encode()).hexdigest()[:16]
    agent_texts = [m["text"] for m in messages if m["author"] != "owner"]
    project = mission_project(db, mission_id)
    code_repo = project["repository"] if project else repo
    return {"id": mission_id, "repository": code_repo,
            "work_branch": project["branch"] if project else None, "title": _title(next((m["text"] for m in messages if m["author"] == "owner"), mission_id)),
            **mission_state(db, mission_id, reports), "delegation_reports": reports, "halted": is_halted(db, mission_id), "messages": messages, "jobs": jobs,
            "artifacts": find_artifacts(agent_texts, code_repo), "record": record_urls(messages, repo, branch),
            "version": f"{len(messages)}:{len(jobs)}:{report_version}:{max([j['finished'] or j['started'] or j['created'] or 0 for j in jobs] or [0])}"}


# --- agent configuration (models and skills) ------------------------------------------------

def _job_meta(row) -> dict | None:
    """Model/skills evidence the runner wrote into a finished job's result."""
    try:
        result = json.loads(row["result"] or "{}")
    except ValueError:
        return None
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, dict):
        return None
    return data.get("meta") if isinstance(data.get("meta"), dict) else None


def agent_config_view(db, catalog: dict) -> dict:
    """Catalog, owner settings and grants, plus per agent the evidence of its latest jobs: the model it was
    asked for, the model actually observed, and which skills were available, allowed and really invoked."""
    import agent_settings
    providers = {}
    for name, provider in catalog["providers"].items():
        providers[name] = {"efforts": provider["efforts"], "recommended": provider.get("recommended"),
                           "supports_skills": name in agent_settings.SKILL_PROVIDERS, "models": [
            {"id": m["id"], "label": m["label"], "efforts": m["efforts"], "default_effort": m.get("default_effort"),
             "unavailable": (m.get("canary") or {}).get("unavailable"),
             "verified": name == "claude" and bool((m.get("canary") or {}).get("observed"))}
            for m in provider["models"]],
                           # logical agents that run on this provider (evidence is kept per identity)
                           "identities": [{"id": s.identity, "roles": sorted(s.roles), "pinned_model": s.model}
                                          for s in SPECS.values() if s.provider == name]}
    # Evidence is keyed by logical identity, never by provider: a Sonnet worker's job must not appear as
    # evidence of the Opus director that shares its CLI. Jobs without payload.agent belong to the legacy identity.
    latest, repositories = {}, {}
    rows = db.execute("SELECT id, type, status, finished, payload, result FROM jobs WHERE type LIKE 'profile:agent.%' "
                      "AND status IN ('succeeded', 'failed') ORDER BY finished DESC, rowid DESC LIMIT 200").fetchall()
    for row in rows:
        agent = _identity(row)
        meta = _job_meta(row)
        if not agent or not meta:
            continue
        repo = json.loads(row["payload"] or "{}").get("repository")
        entry = {"job": row["id"], "finished": row["finished"], "repository": repo, "model": meta.get("model"), "skills": meta.get("skills")}
        latest.setdefault(agent, entry)
        if repo and meta.get("skills"):
            repositories.setdefault(agent, {}).setdefault(repo, entry["skills"])
    return {"cli_versions": catalog.get("cli_versions", {}), "catalog_generated_at": catalog.get("generated_at"),
            "providers": providers, "settings": agent_settings.get_settings(db),
            "grants": agent_settings.get_grants(db), "latest": latest, "repositories": repositories}


# --- overview ------------------------------------------------------------------------

def overview(store, env, status: dict) -> dict:
    """Director plus a real availability reading for each provider."""
    now = time.time()
    agents = []
    with store.db() as db:
        capacity = job_pool.capacity(db, store.limits, 20, now)
        pooled = job_pool.capacity(db, store.limits, 20, now, pool_only=True)
        for name in sorted(WORKERS):
            secret = bool(env.get("FORGE_AGENT_SECRET_" + env_key(name)))
            target = target_for(env, name)
            profile = profile_for(name)
            choices = pooled if target == AUTO_TARGET else capacity
            slots = choices.get(profile, {"workers": 0, "running": 0, "queued": 0, "limit": None, "paused_until": None})
            if target == AUTO_TARGET:
                online = slots["workers"] > 0
            else:
                node = db.execute("SELECT last_seen, revoked_at, paused FROM nodes WHERE id = ?", (target,)).fetchone() if target else None
                online = node is not None and not node["revoked_at"] and not node["paused"] and now - (node["last_seen"] or 0) < 20
            free = min(slots["workers"], slots["limit"] or slots["workers"]) - slots["running"]
            if not (secret and target):
                state = "not_configured"
            elif not online:
                state = "offline"
            elif slots["paused_until"]:
                state = "quota_paused"
            else:
                state = "busy" if slots["running"] and free <= 0 else "available"
            agents.append({"name": name, "state": state, "capacity": slots, "provider": SPECS[name].provider,
                           "roles": sorted(SPECS[name].roles), "pinned_model": SPECS[name].model})
    from multi_agent_director import current
    with store.db() as db:
        director = current(db, env.get("FORGE_AGENT_DIRECTOR", ""))
    return {"director": director["director"], "revision": director["revision"], "autonomous": status.get("autonomous"),
            "problem": status.get("problem"), "agents": agents, "agent_config": True,
            "repositories": allowed_repositories(env), "default_repository": default_repository(env)}
