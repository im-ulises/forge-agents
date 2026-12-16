"""Combined CI and independent review gate per pull request commit (#62, prerequisite of 3d).

A pull request commit is ready for integration only when BOTH of these hold for the same
``repository + PR + HEAD``: the independent review of that exact commit approved it technically (review_gate)
and CI on that exact commit is green. Each is recorded separately; neither one stands in for the other, and a
newer commit on the PR leaves both behind.

CI is observed by the controller on the owner's request, with a short-lived GitHub App token that can only read
checks, commit statuses and pull requests of one repository (scripts/mission_github.ci_env). The token is never
stored, returned or given to an agent. Check names and texts from GitHub are data for display.

This gate only reports. Automatic merge and deploy stay disabled whatever the gate says: integrating a ready
commit remains an owner decision.
"""
from __future__ import annotations

import json
import os
import re
import time
from urllib.parse import quote

import deployment_maintenance
import review_gate

CI_STATES = ("pending", "success", "failure", "superseded")
PASSING = {"success", "neutral", "skipped"}
MAX_REQUIRED_CHECKS = 20
CHECK_NAME = re.compile(r"[^\x00-\x1f\x7f]{1,100}\Z")
MAX_CHECK_PAGES = 3
MAX_REFRESH = 10
INTEGRATION = "disabled"
INTEGRATION_NOTE = "El merge y el despliegue automáticos están desactivados: integrar es decisión del propietario."


class CIUnavailable(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def create_schema(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS agent_pr_ci (
        repository TEXT NOT NULL, pull INTEGER NOT NULL, head TEXT NOT NULL, state TEXT NOT NULL,
        checks TEXT NOT NULL, reason TEXT, observed REAL NOT NULL,
        PRIMARY KEY (repository, pull, head))""")


def schema_available(db) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_pr_ci'").fetchone() is not None


def policy_settings(data: dict) -> dict:
    """Optional contract field: CI checks that must be present and green. Without it, every observed check
    must be green and at least one must exist."""
    required = data.get("required_checks", [])
    if (not isinstance(required, list) or len(required) > MAX_REQUIRED_CHECKS
            or any(not isinstance(name, str) or not CHECK_NAME.fullmatch(name) or name != name.strip()
                   for name in required)
            or len(set(required)) != len(required)):
        raise ValueError("Lista de checks de CI requeridos inválida")
    return {"required_checks": required}


def evaluate(head: str, check_runs: list, statuses: list, required=()) -> tuple[str, list, str | None]:
    """(state, checks, reason) of CI at ``head`` from GitHub's latest check runs and commit statuses."""
    checks = []
    for run in check_runs:
        if not isinstance(run, dict) or run.get("head_sha") != head or not isinstance(run.get("name"), str):
            raise ValueError("GitHub devolvió un check de otro commit o mal formado")
        app = run.get("app") if isinstance(run.get("app"), dict) else {}
        checks.append({"kind": "check_run", "name": run["name"][:100], "status": str(run.get("status")),
                       "conclusion": run.get("conclusion") if isinstance(run.get("conclusion"), str) else None,
                       "app": str(app.get("slug", ""))[:100]})
    seen = set()
    for status in statuses:
        if not isinstance(status, dict) or not isinstance(status.get("context"), str):
            raise ValueError("GitHub devolvió un estado de commit mal formado")
        if status["context"] in seen:
            continue  # Newest first: only the latest state of each context counts.
        seen.add(status["context"])
        state = str(status.get("state"))
        checks.append({"kind": "status", "name": status["context"][:100],
                       "status": "completed" if state in ("success", "failure", "error") else "in_progress",
                       "conclusion": state if state in ("success", "failure", "error") else None, "app": ""})
    failed = sorted(c["name"] for c in checks if c["status"] == "completed" and c["conclusion"] not in PASSING)
    if failed:
        return "failure", checks, "CI falló: " + ", ".join(failed[:10])
    if not checks:
        return "pending", checks, "Todavía no hay checks de CI para este commit"
    running = sorted(c["name"] for c in checks if c["status"] != "completed")
    if running:
        return "pending", checks, "CI en curso: " + ", ".join(running[:10])
    green = {c["name"] for c in checks}
    missing = [name for name in required if name not in green]
    if missing:
        return "pending", checks, "Faltan checks requeridos: " + ", ".join(missing[:10])
    return "success", checks, None


def observe(repository: str, pull: int, head: str, get, required=()) -> tuple[str, list, str | None]:
    """Read CI for one PR commit. ``get(path)`` returns parsed JSON from the GitHub API or raises."""
    path = "/repos/" + "/".join(quote(part, safe="") for part in repository.split("/"))
    pr = get(f"{path}/pulls/{pull}")
    head_sha = pr.get("head", {}).get("sha") if isinstance(pr, dict) and isinstance(pr.get("head"), dict) else None
    if not isinstance(pr, dict) or pr.get("state") != "open" or head_sha != head:
        return "superseded", [], "El PR ya no está abierto en este commit"
    runs = []
    for page in range(1, MAX_CHECK_PAGES + 1):
        data = get(f"{path}/commits/{head}/check-runs?filter=latest&per_page=100&page={page}")
        batch = data.get("check_runs") if isinstance(data, dict) else None
        if not isinstance(batch, list):
            raise ValueError("Respuesta de checks de GitHub inválida")
        runs.extend(batch)
        if len(batch) < 100:
            break
    else:
        return "pending", [], "Demasiados checks para evaluarlos con seguridad"
    combined = get(f"{path}/commits/{head}/status?per_page=100")
    statuses = combined.get("statuses") if isinstance(combined, dict) else None
    if not isinstance(statuses, list):
        raise ValueError("Respuesta de estados de commit de GitHub inválida")
    return evaluate(head, runs, statuses, required)


def store(db, repository: str, pull: int, head: str, outcome) -> None:
    """Inside the caller's transaction."""
    state, checks, reason = outcome
    if state not in CI_STATES:
        raise ValueError("invalid CI state")
    create_schema(db)
    db.execute("INSERT OR REPLACE INTO agent_pr_ci VALUES (?,?,?,?,?,?,?)",
               (repository, pull, head, state, json.dumps(checks), reason, time.time()))


def targets(db, repository: str) -> list[tuple[str, int, str]]:
    """The commit currently under review for each PR of the repository (never a superseded one)."""
    if not review_gate.schema_available(db):
        return []
    rows = db.execute("""SELECT repository, pull, head FROM agent_pr_reviews
                         WHERE repository=? COLLATE NOCASE AND skill_sha256=? AND state<>'superseded'
                         ORDER BY created DESC LIMIT ?""",
                      (repository, review_gate.REVIEW_SKILL_SHA256, MAX_REFRESH)).fetchall()
    return [(row["repository"], row["pull"], row["head"]) for row in rows]


def gate(db, repository: str, pull: int, head: str) -> dict:
    review = None
    if review_gate.schema_available(db):
        review = db.execute("""SELECT state, verdict, round, reason FROM agent_pr_reviews WHERE repository=?
                               COLLATE NOCASE AND pull=? AND head=? AND skill_sha256=?""",
                            (repository, pull, head, review_gate.REVIEW_SKILL_SHA256)).fetchone()
    ci = None
    if schema_available(db):
        ci = db.execute("""SELECT state, checks, reason, observed FROM agent_pr_ci WHERE repository=? COLLATE NOCASE
                           AND pull=? AND head=?""", (repository, pull, head)).fetchone()
    blockers = []
    if review is None:
        blockers.append("Sin revisión independiente de este commit")
    elif review["state"] != "reviewed" or review["verdict"] != "approved_technically":
        blockers.append("La revisión independiente no aprobó este commit")
    if ci is None:
        blockers.append("CI de este commit sin observar")
    elif ci["state"] != "success":
        blockers.append(ci["reason"] or "CI de este commit no está en verde")
    return {
        "repository": repository, "pull": pull, "head": head,
        "review": dict(review) if review else None,
        "ci": {**dict(ci), "checks": json.loads(ci["checks"])} if ci else None,
        "ready": not blockers, "blockers": blockers,
        "merge": INTEGRATION, "deploy": INTEGRATION, "note": INTEGRATION_NOTE,
    }


def view(db, repository: str) -> list[dict]:
    return [gate(db, *target) for target in targets(db, repository)]


def ci_transport(env, repository: str):
    """GET function holding a fresh CI read token scoped to ``repository``."""
    from multi_agent_github_reader import GitHubReadError, _get_json, urllib_transport
    from scripts import mission_github

    # The same App configuration as the roadmap reader; the host's gh login is never used.
    config = env.get("FORGE_GITHUB_READ_CONFIG", "")
    if not config or not os.path.isabs(config) or not os.path.isfile(config):
        raise CIUnavailable(503, "Sin configuración de lectura de GitHub en el controlador")
    try:
        grant = mission_github.ci_env(config, repository)
    except Exception:  # noqa: BLE001 - fixed text only: messages could name key paths or echo responses
        raise CIUnavailable(503, "La App de GitHub no emitió un token de lectura de CI (¿permisos checks y statuses?)") from None
    if not grant:
        raise CIUnavailable(503, "El repositorio no tiene vínculo de lectura de GitHub")
    transport = urllib_transport(grant["GH_TOKEN"])

    def get(path: str):
        try:
            return _get_json(transport, path, time.time)
        except GitHubReadError as exc:
            raise CIUnavailable(502, f"GitHub no permitió leer el CI ({exc.kind})") from None
    get.close = lambda: mission_github.revoke_token(grant["GH_TOKEN"])  # Expires in an hour regardless.
    return get


def refresh(store_, project: str, env, transport_for=None) -> dict:
    """Owner action: observe CI for each PR commit under review in the project, then return the gates.

    GitHub is read outside any database transaction; results are written in one short transaction each."""
    from github_publication import MISSION_RE, schema_available as contracts_available

    if not MISSION_RE.fullmatch(project):
        raise CIUnavailable(400, "Identificador de proyecto inválido")
    transport_for = transport_for or ci_transport
    with store_.db() as c:
        row = c.execute("SELECT * FROM agent_project_contracts WHERE project=?",
                        (project,)).fetchone() if contracts_available(c) else None
        if row is None or row["revoked"]:
            raise CIUnavailable(404, "Contrato de proyecto activo no encontrado")
        policy = json.loads(row["policy"])
        work = [(repository, targets(c, repository)) for repository in policy["repositories"]]
    required = policy.get("required_checks", [])
    observed, errors = 0, []
    for repository, heads in work:
        if not heads:
            continue
        try:
            get = transport_for(env, repository)
        except CIUnavailable as exc:
            errors.append({"repository": repository, "error": str(exc)})
            continue
        try:
            for target in heads:
                try:
                    outcome = observe(*target, get, required)
                except (CIUnavailable, ValueError) as exc:
                    errors.append({"repository": repository, "pull": target[1], "error": str(exc)})
                    continue
                with store_.db() as c:
                    c.execute("BEGIN IMMEDIATE")
                    if deployment_maintenance.fenced(c) and not schema_available(c):
                        raise CIUnavailable(503, "Observación de CI aplazada durante mantenimiento")
                    store(c, *target, outcome)
                observed += 1
        finally:
            close = getattr(get, "close", None)
            if close:
                close()
    with store_.db() as c:
        gates = [g for repository, _ in work for g in view(c, repository)]
    return {"project": project, "observed": observed, "errors": errors, "integration": gates}
