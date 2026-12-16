"""Controller-owned GitHub publication for an assigned mission."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

import deployment_maintenance
import integration_gate
import job_pool
import review_gate
from multi_agent_projects import MISSION_RE, allowed_repositories, mission_project, valid_repo, work_branch
from scripts import mission_github

MAX_BUNDLE = 64 * 1024 * 1024
SHA = re.compile(r"[0-9a-f]{40}")
BRANCH = re.compile(r"agent-work/forge-[0-9a-f]{16}")
LEASE_SECONDS = 300


class PublicationError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def create_schema(db):
    if "github_write" not in {row[1] for row in db.execute("PRAGMA table_info(jobs)")}:
        db.execute("ALTER TABLE jobs ADD COLUMN github_write INTEGER NOT NULL DEFAULT 0")
    db.execute("""CREATE TABLE IF NOT EXISTS agent_project_contracts (
        project TEXT PRIMARY KEY, revision INTEGER NOT NULL, policy TEXT NOT NULL, revoked INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS agent_project_repositories (
        repository TEXT PRIMARY KEY, project TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS agent_project_contract_history (
        project TEXT NOT NULL, revision INTEGER NOT NULL, policy TEXT NOT NULL,
        revoked INTEGER NOT NULL, changed REAL NOT NULL, PRIMARY KEY(project, revision))""")
    db.execute("""CREATE TABLE IF NOT EXISTS agent_github_publications (
        repository TEXT NOT NULL, branch TEXT NOT NULL, sha TEXT NOT NULL, open_pr INTEGER NOT NULL,
        project TEXT NOT NULL, revision INTEGER NOT NULL, job TEXT NOT NULL, attempt TEXT NOT NULL,
        started REAL NOT NULL, expires REAL NOT NULL, state TEXT NOT NULL, receipt TEXT, finished REAL,
        PRIMARY KEY(repository, branch, sha, open_pr))""")
    db.execute("""CREATE TABLE IF NOT EXISTS agent_github_publication_attempts (
        attempt TEXT PRIMARY KEY, project TEXT NOT NULL, revision INTEGER NOT NULL,
        repository TEXT NOT NULL, branch TEXT NOT NULL, sha TEXT NOT NULL, open_pr INTEGER NOT NULL,
        job TEXT NOT NULL, started REAL NOT NULL, finished REAL, receipt TEXT)""")


def project_contract(db, project, data, env):
    """Only called by the existing authenticated owner API, inside a transaction."""
    if deployment_maintenance.fenced(db):
        raise PublicationError(503, "Contrato de publicación aplazado durante mantenimiento")
    if not MISSION_RE.fullmatch(project):
        raise PublicationError(400, "Identificador de proyecto inválido")
    row = db.execute("SELECT * FROM agent_project_contracts WHERE project=?", (project,)).fetchone()
    if type(data.get("revision")) is not int or data["revision"] != (row["revision"] if row else 0):
        raise PublicationError(409, "La revisión del contrato cambió")
    action = data.get("action")
    if action == "revoke" and row is not None:
        policy = json.loads(row["policy"])
    elif action == "authorize":
        repos = data.get("repositories")
        allowed = {repo.lower() for repo in allowed_repositories(env)}
        if (not isinstance(repos, list) or not repos
                or any(not valid_repo(repo) or repo.lower() not in allowed for repo in repos)
                or len({repo.lower() for repo in repos}) != len(repos)):
            raise PublicationError(400, "Los repositorios del contrato deben estar en la lista de admisión")
        keys = ("publish", "pull_requests", "merge", "deploy")
        if any(type(data.get(key)) is not bool for key in keys) or data["pull_requests"] and not data["publish"]:
            raise PublicationError(400, "Política de publicación o integración inválida")
        budget = data.get("max_publications")
        if type(budget) is not int or not 1 <= budget <= 100000:
            raise PublicationError(400, "Presupuesto de publicaciones inválido")
        try:
            review = {**review_gate.policy_settings(data), **integration_gate.policy_settings(data)}
        except ValueError as exc:
            raise PublicationError(400, str(exc)) from None
        policy = {"repositories": repos, **{key: data[key] for key in keys}, "max_publications": budget,
                  **review, "exceptions": "owner_required"}
        if db.execute(
                "SELECT 1 FROM agent_project_repositories WHERE project<>? AND lower(repository) IN "
                "(SELECT lower(value) FROM json_each(?))", (project, json.dumps(repos))).fetchone():
            raise PublicationError(409, "Un repositorio pertenece a otro proyecto")
    else:
        raise PublicationError(400, "Acción de contrato inválida")
    revision, revoked = data["revision"] + 1, action == "revoke"
    serialized = json.dumps(policy)
    db.execute("INSERT OR REPLACE INTO agent_project_contracts VALUES(?,?,?,?)", (project, revision, serialized, revoked))
    db.execute("INSERT INTO agent_project_contract_history VALUES(?,?,?,?,?)",
               (project, revision, serialized, revoked, time.time()))
    db.execute("DELETE FROM agent_project_repositories WHERE project=?", (project,))
    if not revoked:
        db.executemany("INSERT INTO agent_project_repositories VALUES(?,?)",
                       [(repo, project) for repo in policy["repositories"]])
    return {"project": project, "revision": revision, "revoked": revoked, **policy}


def project_view(db, project):
    if not schema_available(db):
        raise PublicationError(404, "Contrato de proyecto no encontrado")
    row = db.execute("SELECT * FROM agent_project_contracts WHERE project=?", (project,)).fetchone()
    if row is None:
        raise PublicationError(404, "Contrato de proyecto no encontrado")
    attempts = db.execute("""SELECT repository,branch,sha,open_pr,job,started,finished,receipt
        FROM agent_github_publication_attempts WHERE project=? ORDER BY started DESC LIMIT 25""",
        (project,)).fetchall()
    return {"project": project, "revision": row["revision"], "revoked": bool(row["revoked"]),
            **json.loads(row["policy"]),
            "publications": [{**dict(attempt), "receipt": json.loads(attempt["receipt"]) if attempt["receipt"] else None}
                             for attempt in attempts],
            "reviews": [review for repository in json.loads(row["policy"])["repositories"]
                        for review in review_gate.view(db, repository)],
            "integration": [gate for repository in json.loads(row["policy"])["repositories"]
                            for gate in integration_gate.view(db, repository)]}


def active_policy(db, repository):
    if not schema_available(db):
        return None
    rows = db.execute("""SELECT DISTINCT c.* FROM agent_project_contracts c
        JOIN agent_project_repositories r USING(project)
        WHERE r.repository=? COLLATE NOCASE AND c.revoked=0 LIMIT 2""", (repository,)).fetchall()
    # Historical case aliases can reference competing active contracts.
    return rows[0] if len(rows) == 1 else None


def schema_available(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_project_contracts'").fetchone() is not None


def requires_isolation(db, job):
    if not job["type"].startswith("profile:agent.") or not schema_available(db):
        return False
    repository = json.loads(job["payload"]).get("repository")
    return isinstance(repository, str) and db.execute(
        """SELECT 1 FROM agent_project_contract_history h, json_each(h.policy, '$.repositories') r
           WHERE r.value=? COLLATE NOCASE LIMIT 1""", (repository,),
    ).fetchone() is not None


# The only identities that may publish, by job profile. Provenance is the pair: the profile that runs the
# job and the logical identity the controller wrote into its payload. Directors (Opus), the read-only
# auxiliary (Haiku) and independent reviewers never match, whatever they put in an instruction or result.
EXECUTORS = {"profile:agent.codex": "codex", "profile:agent.claude": "claude-worker"}


def executor_identity(job_type, payload):
    """The executing identity of a job that may hold publication rights, else None.

    Codex keeps its historical provenance (no ``agent`` in older payloads means ``codex``). The Sonnet
    executor must be named explicitly as ``claude-worker``: the plain ``claude`` identity, which is the
    director, is never accepted. Only a ``worker`` role can execute, so a reviewer or director job on the
    same profile is refused.
    """
    expected = EXECUTORS.get(job_type)
    if expected is None or not isinstance(payload, dict) or payload.get("role") != "worker":
        return None
    named = payload.get("agent")
    if named is None and expected == "codex":
        return expected
    return expected if named == expected else None


def can_request(db, job):
    """SQLite's dispatch provenance is private to the controller."""
    payload = json.loads(job["payload"])
    if (not job["github_write"] or executor_identity(job["type"], payload) is None
            or not isinstance(repository := payload.get("repository"), str)):
        return False
    row = active_policy(db, repository)
    return bool(row and json.loads(row["policy"])["publish"])


def authorize(db, node, jid, lease, sha, operation):
    if operation in ("merge", "deploy"):
        raise PublicationError(409, "Integración desactivada hasta disponer de CI y revisión independiente verificables")
    if operation not in ("publish", "pull_request") or not SHA.fullmatch(sha):
        raise PublicationError(400, "Operación o commit inválido")
    if deployment_maintenance.fenced(db):
        raise PublicationError(409, "Publicación suspendida durante mantenimiento")
    row = db.execute("""SELECT j.* FROM jobs j JOIN nodes n ON n.id=j.assigned
        WHERE j.id=? AND j.assigned=? AND j.lease=? AND j.status='running' AND j.type IN (?, ?)
        AND EXISTS (SELECT 1 FROM json_each(n.info, '$.scoped_github_profiles') WHERE value=j.type)
        AND EXISTS (SELECT 1 FROM json_each(n.grants) WHERE value=?)
        AND j.github_write=1 AND j.cancel_requested=0 AND n.revoked_at IS NULL AND n.paused=0
        AND j.touched>? AND j.started+j.timeout>?""", (jid, node, lease, *EXECUTORS, job_pool.POOL_GRANT, time.time() - 90, time.time())).fetchone()
    if row is None:
        raise PublicationError(403, "La publicación requiere una asignación vigente del ejecutor")
    payload = json.loads(row["payload"])
    if executor_identity(row["type"], payload) is None:
        raise PublicationError(403, "Solo el ejecutor autorizado puede publicar")
    mission, repository, branch = (payload.get(key) for key in ("mission_id", "repository", "work_branch"))
    binding = mission_project(db, mission)
    if (payload.get("role") != "worker" or not binding or binding != {"repository": repository, "branch": branch}
            or not BRANCH.fullmatch(branch) or branch != work_branch(repository, mission)):
        raise PublicationError(403, "La rama y el repositorio deben coincidir con la misión")
    contract = active_policy(db, repository)
    if not contract or repository.lower() not in {repo.lower() for repo in allowed_repositories(os.environ)}:
        raise PublicationError(403, "El repositorio carece de un contrato de publicación vigente")
    policy = json.loads(contract["policy"])
    if not policy["publish"] or operation == "pull_request" and not policy["pull_requests"]:
        raise PublicationError(403, "El contrato no autoriza la operación")
    return (repository, branch, sha, int(operation == "pull_request")), contract, policy


def reserve(store, node, jid, lease, sha, operation):
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        key, contract, policy = authorize(db, node, jid, lease, sha, operation)
        row = db.execute("""SELECT * FROM agent_github_publications
            WHERE repository=? AND branch=? AND sha=? AND open_pr=?""", key).fetchone()
        previous = json.loads(row["receipt"]) if row and row["receipt"] else None
        now = time.time()
        if db.execute("""SELECT 1 FROM agent_github_publications WHERE repository=? AND branch=?
                      AND state='publishing' AND expires>?""", (*key[:2], now)).fetchone():
            raise PublicationError(503, "Ya hay una publicación en curso para esta rama")
        project, revision = contract["project"], contract["revision"]
        if (row is None or (row["project"], row["revision"]) != (project, revision)) and db.execute(
                "SELECT COUNT(*) FROM agent_github_publications WHERE project=? AND revision=?",
                (project, revision)).fetchone()[0] >= policy["max_publications"]:
            raise PublicationError(409, "Presupuesto de publicaciones del proyecto agotado")
        attempt = uuid.uuid4().hex
        db.execute("""INSERT OR REPLACE INTO agent_github_publications
            (repository,branch,sha,open_pr,project,revision,job,attempt,started,expires,state,receipt)
            VALUES(?,?,?,?,?,?,?,?,?,?,'publishing',?)""",
            (*key, project, revision, jid, attempt, now, now + LEASE_SECONDS, row["receipt"] if row else None))
        db.execute("""INSERT INTO agent_github_publication_attempts
            (attempt,project,revision,repository,branch,sha,open_pr,job,started)
            VALUES(?,?,?,?,?,?,?,?,?)""", (attempt, project, revision, *key, jid, now))
        return key, attempt, previous


def check_attempt(store, node, jid, lease, sha, operation, attempt):
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        key, contract, _ = authorize(db, node, jid, lease, sha, operation)
        now = time.time()
        renewed = db.execute("""
            UPDATE agent_github_publications SET expires=MAX(expires, ?)
            WHERE repository=? AND branch=? AND sha=? AND open_pr=?
              AND attempt=? AND state='publishing' AND expires>? AND project=? AND revision=?
        """, (now + LEASE_SECONDS, *key, attempt, now, contract["project"], contract["revision"]))
        if renewed.rowcount != 1:
            raise PublicationError(409, "La reserva de publicación o el contrato cambiaron")


def checkpoint(store, attempt, receipt):
    with store.db() as db:
        db.execute("UPDATE agent_github_publication_attempts SET receipt=? WHERE attempt=?",
                   (json.dumps(receipt), attempt))
        db.execute("""
            UPDATE agent_github_publications SET receipt=?
            WHERE attempt=? AND state='publishing' AND receipt IS NULL
        """, (json.dumps({**receipt, "publication_state": "branch_confirmed"}), attempt))


def finish(store, key, attempt, receipt):
    finished, serialized = time.time(), json.dumps(receipt) if receipt else None
    state = "retryable"
    if receipt is not None:
        pull_state = receipt.get("pull_request_state")
        state = receipt.get("publication_state") or ("published" if pull_state in (None, "open") else pull_state)
    with store.db() as db:
        db.execute("""UPDATE agent_github_publications SET state=?,receipt=COALESCE(?,receipt),finished=?
            WHERE repository=? AND branch=? AND sha=? AND open_pr=? AND attempt=?""",
            (state, serialized, finished, *key, attempt))
        db.execute("UPDATE agent_github_publication_attempts SET finished=?,receipt=COALESCE(?,receipt) WHERE attempt=?",
                   (finished, serialized, attempt))


def open_bundle(path):
    stream = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_BUNDLE:
        stream.close()
        raise ValueError("bundle size or type is invalid")
    return stream, info.st_size


def copy_bundle(source, target):
    stream, size = open_bundle(source)
    with stream, target.open("xb") as out:
        remaining = size
        while remaining:
            chunk = stream.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise ValueError("bundle changed while copying")
            out.write(chunk)
            remaining -= len(chunk)


def git(directory, *args, credentials=None):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(directory), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"}
    done = subprocess.run(["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "http.followRedirects=false",
                           *args], cwd=directory, env=env | (credentials or {}), capture_output=True, timeout=60)
    if done.returncode:
        if credentials is not None:
            if args[:2] == ("push", "--porcelain"):
                ref = args[-1].rsplit(":", 1)[1].encode("ascii")
                for line in done.stdout.splitlines():
                    fields = line.split(b"\t")
                    if (len(fields) == 3 and fields[0] == b"!" and fields[1].endswith(b":" + ref)
                            and fields[2] in (b"[rejected] (non-fast-forward)", b"[rejected] (fetch first)")):
                        raise PublicationError(409, "La rama remota avanzó fuera del commit solicitado")
            raise PublicationError(502, "GitHub no confirmó la operación de Git")
        raise PublicationError(409, "Git rechazó el bundle")
    return done.stdout.decode("ascii").strip()


def pull_number(pull):
    number = pull.get("number") if isinstance(pull, dict) else None
    if type(number) is not int or number < 1:
        raise PublicationError(502, "GitHub no confirmó el número del PR")
    return number


def find_pull(token, path, repository, branch, base):
    head = f"{repository.split('/')[0]}:{branch}"
    query = urlencode({"state": "open", "head": head, "base": base, "per_page": 2})
    pulls = mission_github.repository_api(token, f"{path}/pulls?{query}")
    if not isinstance(pulls, list) or len(pulls) > 1:
        raise PublicationError(502, "GitHub no confirmó un PR abierto único para la rama de misión")
    if not pulls:
        # The newest historical entry is enough to block automatic replacement.
        query = urlencode({"state": "all", "head": head, "sort": "created", "direction": "desc", "per_page": 1})
        pulls = mission_github.repository_api(token, f"{path}/pulls?{query}")
        if not isinstance(pulls, list) or len(pulls) > 1:
            raise PublicationError(502, "GitHub no confirmó el historial de PRs de la rama de misión")
    return pull_number(pulls[0]) if pulls else None


def pull_receipt(pull, receipt, base, number):
    repository, branch, sha = (receipt[field] for field in ("repository", "branch", "sha"))
    if pull_number(pull) != number:
        raise PublicationError(502, "GitHub devolvió un número de PR distinto al solicitado")
    try:
        head, target = pull["head"], pull["base"]
        matches = (head["ref"] == branch and target["ref"] == base
                   and head["repo"]["full_name"].casefold() == repository.casefold()
                   and target["repo"]["full_name"].casefold() == repository.casefold())
        head_sha, state, merged_at = head["sha"], pull["state"], pull["merged_at"]
    except (KeyError, TypeError, AttributeError):
        raise PublicationError(502, "GitHub no devolvió los datos necesarios del PR") from None
    if not matches:
        raise PublicationError(409, "El PR existente tiene un repositorio, rama o base diferente")
    if (not isinstance(head_sha, str) or not SHA.fullmatch(head_sha) or state not in ("open", "closed")
            or (merged_at is not None and (state != "closed" or not isinstance(merged_at, str) or not merged_at))):
        raise PublicationError(502, "GitHub no confirmó el estado del PR")
    if state == "closed" and merged_at is not None:
        state = "merged"
    elif state == "open" and head_sha != sha:
        state = "superseded"
    return {**receipt, "pull_request": f"https://github.com/{repository}/pull/{number}", "pull_request_state": state,
            **({"pull_request_head_sha": head_sha} if head_sha != sha else {})}


def publish(directory, key, config, check, record_branch, *, previous=None):
    repository, branch, sha, open_pr = key
    if not valid_repo(repository) or not BRANCH.fullmatch(branch) or not SHA.fullmatch(sha):
        raise PublicationError(403, "Destino o commit fuera del alcance de publicación")
    ref = f"refs/heads/{branch}"
    if previous is None:
        git(directory, "init", "--bare", "--template=", ".")
        git(directory, "fetch", "--no-tags", "--no-recurse-submodules", str(directory / "upload.bundle"), f"{ref}:{ref}")
        if git(directory, "rev-parse", f"{ref}^{{commit}}") != sha or git(directory, "rev-parse", ref) != sha:
            raise PublicationError(409, "El bundle no contiene el commit solicitado en la rama de misión")
    check()
    credentials = mission_github.publication_env(config, repository)
    if not credentials:
        raise PublicationError(409, "La App del controlador carece de un binding para este repositorio")
    token = credentials["GH_TOKEN"]
    path = f"/repos/{repository}"
    receipt = {"repository": repository, "branch": branch, "sha": sha}
    remote = f"https://github.com/{repository}.git"
    try:
        repo = mission_github.repository_api(token, path)
        base = repo.get("default_branch")
        if not isinstance(base, str) or not base or base.casefold().startswith("agent-work/"):
            raise PublicationError(403, "La rama de misión coincide con la rama principal")

        def read_pull(number):
            pull = mission_github.repository_api(token, f"{path}/pulls/{number}")
            return pull_receipt(pull, receipt, base, number)

        if previous is not None and not open_pr:
            current = git(directory, "ls-remote", "--refs", remote, ref, credentials=credentials)
            check()
            if current != f"{sha}\t{ref}":
                raise PublicationError(409, "La rama publicada ya no apunta al commit del recibo")
            return receipt

        if previous is not None and previous.get("pull_request"):
            # Revalidation is read-only even if GitHub no longer lists the PR or its branch.
            prefix = f"https://github.com/{repository}/pull/"
            url = previous.get("pull_request")
            number = url.removeprefix(prefix) if isinstance(url, str) and url.startswith(prefix) else ""
            if not re.fullmatch(r"[1-9][0-9]{0,17}", number):
                raise PublicationError(409, "El recibo anterior carece de un número de PR válido")
            result = read_pull(int(number))
            check()
            if previous.get("publication_state") == "reconciliation_required" and (
                    result["pull_request_state"] in ("closed", "superseded") or "pull_request_head_sha" in result):
                return {**result, "publication_state": "reconciliation_required"}
            return result

        number = find_pull(token, path, repository, branch, base) if open_pr else None
        if number is not None:
            existing = read_pull(number)
            if existing["pull_request_state"] in ("closed", "merged"):
                check()
                if previous is not None and (existing["pull_request_state"] == "closed"
                                             or "pull_request_head_sha" in existing):
                    return {**existing, "publication_state": "reconciliation_required"}
                return existing

        current = git(directory, "ls-remote", "--refs", remote, ref, credentials=credentials)
        if current != f"{sha}\t{ref}":
            if previous is not None:
                return {**receipt, "publication_state": "reconciliation_required"}
            check()
            git(directory, "push", "--porcelain", remote, f"{sha}:{ref}", credentials=credentials)
        record_branch(receipt)
        if not open_pr:
            return receipt

        try:
            if number is None:
                number = find_pull(token, path, repository, branch, base)
            if number is not None:
                result = read_pull(number)
            else:
                check()
                pull = mission_github.repository_api(token, f"{path}/pulls", {
                    "head": branch, "base": base, "title": f"Forge · {branch}",
                })
                result = pull_receipt(pull, receipt, base, pull_number(pull))
            if (result["pull_request_state"] in ("closed", "superseded")
                    or (result["pull_request_state"] == "merged" and "pull_request_head_sha" in result)):
                return {**result, "publication_state": "reconciliation_required"}
        except PublicationError as exc:
            if exc.status >= 500:
                raise
            return {**receipt, "publication_state": "reconciliation_required"}
        return result
    finally:
        mission_github.revoke_token(token)
