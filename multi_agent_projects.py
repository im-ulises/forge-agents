"""Owner-controlled repository binding for each Forge Link mission.

GitHub conversation records remain in the Forge Link audit repository.  A mission's
*code* repository is selected by the authenticated owner, immutable afterwards,
and propagated through every director/worker job payload.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MISSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")


class BindingError(ValueError):
    """The requested repository cannot be bound to the mission (not allowed, moved, or misconfigured)."""


def valid_repo(value: str) -> bool:
    return bool(isinstance(value, str) and REPO_RE.fullmatch(value)
                and all(part not in (".", "..") and not part.startswith(".")
                        for part in value.split("/")))


def allowed_repositories(env) -> list[str]:
    """Only explicit owner-configured repositories may receive agent work."""
    entries = [env.get("FORGE_GITHUB_REPOSITORY", "")]
    entries += env.get("FORGE_AGENT_REPOSITORIES", "").split(",")
    result = []
    for entry in entries:
        entry = entry.strip()
        if valid_repo(entry) and entry not in result:
            result.append(entry)
    return result


def default_repository(env) -> str:
    allowed = allowed_repositories(env)
    return allowed[0] if allowed else ""


def work_branch(repository: str, mission_id: str) -> str:
    digest = hashlib.sha256((repository + "\0" + mission_id).encode()).hexdigest()[:16]
    return "agent-work/forge-" + digest


def create_schema(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS agent_mission_projects (
            mission_id TEXT PRIMARY KEY,
            repository TEXT NOT NULL,
            branch TEXT NOT NULL
        )"""
    )


def mission_project(db: sqlite3.Connection, mission_id: str) -> dict | None:
    create_schema(db)
    row = db.execute(
        "SELECT repository, branch FROM agent_mission_projects WHERE mission_id = ?",
        (mission_id,),
    ).fetchone()
    return {"repository": row[0], "branch": row[1]} if row else None


def has_history(db: sqlite3.Connection, mission_id: str) -> bool:
    """True when the mission already has messages or queued work (it predates its binding)."""
    for table in ("agent_messages", "agent_inbox"):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() and \
                db.execute(f"SELECT 1 FROM {table} WHERE mission_id = ? LIMIT 1", (mission_id,)).fetchone():
            return True
    return False


def bind_mission(db: sqlite3.Connection, mission_id: str, requested: str | None, env) -> dict:
    """Bind a new mission once. Never permit moving it to a different repository.

    Pre-existing, unbound missions retain the legacy single workspace, even on a
    new owner turn; this prevents switching a running checkout under an old job.
    """
    if not isinstance(mission_id, str) or not MISSION_RE.fullmatch(mission_id):
        raise BindingError("invalid mission")
    allowed = allowed_repositories(env)
    if not allowed:
        raise BindingError("no repository configured")
    if requested is not None and (not isinstance(requested, str) or requested not in allowed):
        raise BindingError("repository is not authorized")
    selected = requested or allowed[0]
    existing = mission_project(db, mission_id)
    if existing:
        if selected != existing["repository"] and requested is not None:
            raise BindingError("cannot change a mission's repository")
        return existing
    # Calls from the original CLI/API do not select a repository. They must keep
    # their legacy shared workspace even when creating a brand-new mission.
    # Forge Chat sends an explicit selection, including for the default repo.
    if requested is None:
        return {"repository": allowed[0], "branch": None}
    # Old missions created before this feature must keep the original workspace.
    if has_history(db, mission_id):
        if requested != allowed[0]:
            raise BindingError("legacy mission cannot switch repository")
        return {"repository": allowed[0], "branch": None}
    value = {"repository": selected, "branch": work_branch(selected, mission_id)}
    with db:
        db.execute(
            "INSERT OR IGNORE INTO agent_mission_projects(mission_id, repository, branch) "
            "VALUES (?, ?, ?)", (mission_id, value["repository"], value["branch"]),
        )
    actual = mission_project(db, mission_id)
    if actual != value:
        raise BindingError("concurrent mission repository conflict")
    return actual


def unbind_if_unused(db: sqlite3.Connection, mission_id: str) -> None:
    """Forget a binding whose first message was never recorded, so the owner may choose again."""
    if not has_history(db, mission_id):
        with db:
            db.execute("DELETE FROM agent_mission_projects WHERE mission_id = ?", (mission_id,))


def job_context(db: sqlite3.Connection, mission_id: str) -> dict:
    """No context on legacy missions: their jobs keep the original workdir."""
    project = mission_project(db, mission_id)
    if not project:
        return {}
    return {"repository": project["repository"], "work_branch": project["branch"]}
