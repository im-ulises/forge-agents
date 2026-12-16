"""Owner-chosen model/effort per agent, and the skills the owner allows per agent and repository.

Stored in the controller database and changed only through the owner-authenticated controller route.
``resolve`` is called when a job is dispatched, and its answer is frozen into that job's payload: a later
change affects new jobs only and never mutates a running one.
"""
from __future__ import annotations

import re
import time

import agent_catalog
import multi_agent_agents

SKILL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MAX_SKILLS = 32
SKILL_PROVIDERS = ("claude", "codex")


def create_schema(db) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS agent_settings ("
               "provider TEXT PRIMARY KEY, model TEXT, effort TEXT, updated_at REAL NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS agent_skill_grants ("
               "provider TEXT NOT NULL, repository TEXT NOT NULL, skill TEXT NOT NULL, granted_at REAL NOT NULL, "
               "PRIMARY KEY (provider, repository, skill))")


def get_settings(db) -> dict[str, dict]:
    return {r["provider"]: {"model": r["model"], "effort": r["effort"], "updated_at": r["updated_at"]}
            for r in db.execute("SELECT provider, model, effort, updated_at FROM agent_settings")}


def set_settings(db, catalog: dict, provider: str, model: str | None, effort: str | None) -> dict:
    """Validate against the verified catalog, then store. ``model=None`` returns the agent to the CLI default."""
    model, effort = agent_catalog.validate(catalog, provider, model, effort)
    if model is None and effort is None:
        db.execute("DELETE FROM agent_settings WHERE provider = ?", (provider,))
    else:
        db.execute("INSERT INTO agent_settings (provider, model, effort, updated_at) VALUES (?, ?, ?, ?) "
                   "ON CONFLICT(provider) DO UPDATE SET model = excluded.model, effort = excluded.effort, "
                   "updated_at = excluded.updated_at", (provider, model, effort, time.time()))
    return {"provider": provider, "model": model, "effort": effort}


def get_grants(db) -> dict[str, dict[str, list[str]]]:
    grants: dict[str, dict[str, list[str]]] = {}
    for r in db.execute("SELECT provider, repository, skill FROM agent_skill_grants ORDER BY provider, repository, skill"):
        grants.setdefault(r["provider"], {}).setdefault(r["repository"], []).append(r["skill"])
    return grants


def set_grants(db, provider: str, repository: str, skills: list) -> list[str]:
    """Replace the set of skills ``provider`` may use in ``repository``. Names only: content is vetted at job time."""
    if provider not in SKILL_PROVIDERS:
        raise ValueError("provider does not support managed skills")
    if not isinstance(repository, str) or not REPOSITORY.fullmatch(repository):
        raise ValueError("invalid repository")
    if not isinstance(skills, list) or len(skills) > MAX_SKILLS or any(
            not isinstance(s, str) or not SKILL_NAME.fullmatch(s) for s in skills):
        raise ValueError("invalid skill list")
    names = sorted(set(skills))
    db.execute("DELETE FROM agent_skill_grants WHERE provider = ? AND repository = ?", (provider, repository))
    now = time.time()
    db.executemany("INSERT INTO agent_skill_grants (provider, repository, skill, granted_at) VALUES (?, ?, ?, ?)",
                   [(provider, repository, s, now) for s in names])
    return names


def resolve(db, identity: str, repository: str | None, role: str) -> dict:
    """What a job dispatched now will be asked to use. Directors never receive skills (they only plan).

    ``identity`` is a logical agent. The owner's model/effort/grants are stored per *provider*; an identity
    pinned to a model (``claude-worker`` -> Sonnet) overrides only the model, so a Claude Opus director and a
    Claude Sonnet worker can run on the same provider side by side. Legacy callers pass a provider name,
    which is also a legacy identity, and get exactly the previous answer."""
    found = multi_agent_agents.spec(identity)
    provider = found.provider if found else identity
    pinned = found.model if found else None
    stored = db.execute("SELECT model, effort FROM agent_settings WHERE provider = ?", (provider,)).fetchone()
    skills: list[str] = []
    if role == "worker" and repository and provider in SKILL_PROVIDERS:
        skills = [row[0] for row in db.execute("SELECT skill FROM agent_skill_grants "
                                             "WHERE provider = ? AND repository = ? ORDER BY skill", (provider, repository))]
    return {"model": pinned or (stored["model"] if stored else None), "effort": stored["effort"] if stored else None, "skills": skills}
