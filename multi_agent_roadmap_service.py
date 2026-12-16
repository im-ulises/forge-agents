"""Owner-facing roadmap preview and manual read-only sync (PR 2c).

Thin layer over multi_agent_roadmap / multi_agent_github_reader. It only observes: it never
authorizes, queues, dispatches or writes to GitHub. The controller is the secrets boundary: a
short-lived repository-scoped read token is minted per sync from the existing GitHub App
configuration (FORGE_GITHUB_READ_CONFIG, scripts/mission_github.py) and is never returned,
stored or logged. Without that configuration the answer is `not_configured`; the host's `gh`
login and any ambient GITHUB_TOKEN are never used.

Issue titles and states are untrusted data for display only.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from multi_agent_github_reader import (MAX_ISSUES, GitHubReadError, scope_key, sync_roadmap, urllib_transport,
                                       valid_id)
from multi_agent_roadmap import (CHECKOUT_PENDING_REASON, CANDIDATE_LIMIT, PROOF_PLAN_DECLARED, RoadmapError, authority_candidates, bound_repository, link_audit, link_mission,
                                 read_evidence, same_repository, reconcile, reviewed_scope, sync_state)

MIN_MAX_AGE, MAX_MAX_AGE = 60, 30 * 86400
MAX_SCOPE_KEY_CHARS = len(scope_key([2_147_483_647 - n for n in range(MAX_ISSUES)], None))
MANUAL_SYNC_BUDGET_SECONDS = 85  # Leave room in the 120-second gateway budget for SQLite and the response.
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
AUTHORITY_ID = re.compile(r"[a-z][a-z0-9-]{0,63}\Z")  # Same shape as missions.ID.
# What a NEW link records: the plan contract declares the repository (matched to binding and evidence).
# The supervisor provides any verified checkout observation.
PROOF_DECLARED = PROOF_PLAN_DECLARED
# Spanish, fixed texts keyed by RoadmapError.code (never by message text, never free-form data).
LINK_REFUSALS = {
    "stale_snapshot": "Los requisitos cambiaron desde que los revisaste. Actualiza y revisa de nuevo.",
    "plan_changed": "El plan de esa misión cambió. Vuelve a abrir la lista y revisa la versión vigente.",
    "authority_linked": "Esa misión de autoridad ya está vinculada a otra conversación.",
    "authority_closed": "Esa misión de autoridad está cerrada.",
    "authority_missing": "Esa misión de autoridad ya no existe.",
    "sync_unverifiable": "La última lectura de GitHub falló. Actualiza desde GitHub antes de vincular.",
    "no_evidence": "Todavía no hay evidencia de GitHub. Actualiza desde GitHub primero.",
    "link_missing": "La misión necesita un vínculo previo para revalidarlo.",
    "already_authorized": "Revoca la autorización vigente antes de revalidar el plan.",
    "already_linked": "La misión ya está vinculada; este panel no revalida vínculos.",
    "scope_changed": "El alcance de lectura cambió desde que lo revisaste. Actualiza y revisa de nuevo.",
    "binding_missing": "La conversación ya no tiene un repositorio vinculado.",
    "link_moved": "El vínculo de esta conversación no puede cambiar de misión de autoridad.",
    "needs_reversion": "Los requisitos cambiaron: primero hay que versionar de nuevo el plan.",
    "repository_mismatch": "El plan declara otro repositorio distinto del de esta conversación.",
    "repository_undeclared": "El plan no declara su repositorio. Versiona el plan con «repository» (owner/repo) y vuelve a intentarlo.",
}
_ACTIVE: set[str] = set()
_ACTIVE_LOCK = threading.Lock()


class ServiceError(Exception):
    """Request-level problem (HTTP status, safe message)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


class RoadmapUnavailable(Exception):
    """No usable read credential. kind: not_configured | config_error. Message is fixed text."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind, self.message = kind, message


def _mission_github():
    path = Path(__file__).resolve().parent / "scripts" / "mission_github.py"
    spec = importlib.util.spec_from_file_location("forge_mission_github", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_config_path(env) -> str | None:
    """The configured App file when it is an absolute path to an existing file, else None."""
    config = env.get("FORGE_GITHUB_READ_CONFIG", "")
    return config if config and os.path.isabs(config) and os.path.isfile(config) else None


def transport_for(env, repository: str):
    """GET transport holding a fresh token scoped to `repository`, or RoadmapUnavailable."""
    config = read_config_path(env)
    if config is None:
        raise RoadmapUnavailable("not_configured", "no usable GitHub read configuration for the controller")
    try:
        grant = _mission_github().read_env(config, repository)
    except Exception:  # noqa: BLE001 - fixed text only: messages could name key paths or echo responses
        raise RoadmapUnavailable("config_error", "the GitHub App configuration or token request failed") from None
    if not grant:
        raise RoadmapUnavailable("not_configured", "this repository has no GitHub read binding")
    return urllib_transport(grant["GH_TOKEN"])


def max_age_seconds(env) -> tuple[int | None, bool]:
    """Configured evidence-age threshold, OFF unless FORGE_ROADMAP_MAX_AGE_SECONDS is a valid number."""
    raw = env.get("FORGE_ROADMAP_MAX_AGE_SECONDS", "").strip()
    if not raw:
        return None, False
    try:
        value = int(raw)
    except ValueError:
        return None, True
    return (value, False) if MIN_MAX_AGE <= value <= MAX_MAX_AGE else (None, True)


def scope_view(raw) -> dict | None:
    try:
        scope = json.loads(raw) if raw else None
    except ValueError:
        return None
    return {"numbers": scope.get("numbers"), "milestone": scope.get("milestone")} if isinstance(scope, dict) else None


def preview(db, mission_id: str, env, *, now: float | None = None) -> dict:
    """What Forge currently sees for this mission's repository, and why work is or is not held."""
    if db.in_transaction:
        return _preview(db, mission_id, env, now)
    db.execute("BEGIN")
    try:
        return _preview(db, mission_id, env, now)
    finally:
        db.execute("ROLLBACK")


def _preview(db, mission_id, env, now):
    at = time.time() if now is None else now
    repository = bound_repository(db, mission_id)
    configured = read_config_path(env) is not None
    if repository is None:
        return {"mission_id": mission_id, "bound": False, "configured": configured, "state": "no_binding",
                "hold": False, "reasons": [], "codes": [], "issues": [], "removed": [], "evidence": None}
    state = reconcile(db, mission_id)
    unreadable = False
    try:
        evidence = read_evidence(db, mission_id)
        issues = [{"number": issue["number"], "url": issue["url"], "title": issue["title"],
                   "state": issue["state"], "updated_at": issue["updated_at"], "body_chars": len(issue["body"])}
                  for issue in (evidence["issues"] if evidence else [])]
    except (ValueError, KeyError, TypeError, AttributeError):
        evidence, issues, unreadable = None, [], True
    changes = state.get("changes") or {"added": [], "removed": [], "changed": {}}
    for issue in issues:
        issue["new"] = issue["number"] in changes["added"]
        issue["changed_fields"] = changes["changed"].get(issue["number"], [])
    threshold, invalid = max_age_seconds(env)
    sync = state.get("sync")
    age = None if not evidence else max(0.0, at - evidence["observed_at"])
    checkout_pending = state.get("checkout_pending", False)
    reasons = state["reasons"] + ([CHECKOUT_PENDING_REASON] if checkout_pending else [])
    return {
        "mission_id": mission_id, "bound": True, "repository": repository, "configured": configured,
        "state": state["state"], "hold": state["hold"] or checkout_pending,
        "reasons": reasons, "codes": state["codes"],
        "linked": state["state"] != "unlinked", "authority_mission_id": state.get("authority_mission_id"),
        "evidence": None if not evidence else {"snapshot_hash": evidence["snapshot_hash"],
                                              "observed_at": evidence["observed_at"],
                                              "issue_count": len(issues)},
        "revalidation": state.get("revalidation"),
        "checkout_pending": checkout_pending,
        "evidence_unreadable": unreadable,
        "issues": issues, "removed": changes["removed"],
        "freshness": {"age_seconds": age, "max_age_seconds": threshold, "max_age_config_invalid": invalid,
                      "stale": None if threshold is None or age is None else age > threshold,
                      "last_success_at": sync["succeeded_at"] if sync else None},
        "sync": None if not sync else {k: sync[k] for k in ("status", "detail", "attempted_at", "retry_at")},
        "scope": scope_view(sync["scope"] if sync else None),
        "link": None if state["state"] == "unlinked" else {
            "authority_mission_id": state.get("authority_mission_id"), "plan_version": state.get("plan_version"),
            "plan_hash": state.get("plan_hash"), "approved_hash": state.get("approved_hash"),
            "plan_repository": state.get("plan_repository"),
            "repository_verification": state.get("repository_verification"),
            **({"checkout_observation": state["checkout_observation"]} if state.get("checkout_observation") else {}),
            "audit": link_audit(db, mission_id)},
    }


def request_sync(store, mission_id: str, env, *, numbers=None, milestone=None, transport_factory=None,
                 now=time.time, monotonic=time.monotonic) -> dict:
    """Manually re-read the mission's bound repository (read-only) and return the new preview."""
    deadline = monotonic() + MANUAL_SYNC_BUDGET_SECONDS
    with store.db() as c:
        repository = bound_repository(c, mission_id)
        pinned = reviewed_scope(c, mission_id)
    if repository is None:
        raise ServiceError(409, "La misión no tiene un repositorio vinculado")
    # Owner input errors are refused here so they never count as a failed GitHub read.
    if numbers is not None and (not isinstance(numbers, list) or not 1 <= len(numbers) <= MAX_ISSUES
                                or len(set(map(repr, numbers))) != len(numbers)
                                or not all(valid_id(n) for n in numbers)):
        raise ServiceError(400, "numbers debe ser una lista de 1 a %d números de issue distintos" % MAX_ISSUES)
    if milestone is not None and not valid_id(milestone):
        raise ServiceError(400, "milestone inválido")
    if numbers is not None and milestone is not None:
        raise ServiceError(400, "Elige números de issue o un hito")
    if numbers is None and milestone is None and pinned is not None:
        try:
            scope = json.loads(pinned)
            numbers, milestone = scope.get("numbers"), scope.get("milestone")
        except (ValueError, AttributeError):
            raise ServiceError(409, "El alcance revisado de la misión es ilegible") from None
    with _ACTIVE_LOCK:
        if mission_id in _ACTIVE:
            return {"synced": False, "error": "in_progress", "message": "Ya hay una sincronización en curso"}
        _ACTIVE.add(mission_id)

    def outcome(c, **result):
        return {**result, "preview": preview(c, mission_id, env, now=now())}

    try:
        with store.db() as c:
            # Cheap local refusals first: no token is minted while the quota window is open or the
            # requested scope is not the reviewed one.
            previous = sync_state(c, mission_id)
            if previous and previous["retry_at"] and now() < previous["retry_at"]:
                return outcome(c, synced=False, error="rate_limited", message="rate_limited: waiting for the quota window",
                               retry_after=previous["retry_at"] - now())
            if pinned is not None and pinned != scope_key(numbers, milestone):
                return outcome(c, synced=False, error="rejected",
                               message="the read scope differs from the scope the owner reviewed")
            try:
                transport = (transport_factory or transport_for)(env, repository)
            except RoadmapUnavailable as exc:
                return outcome(c, synced=False, error=exc.kind, message=exc.message)
            def bounded_transport(url):
                if monotonic() >= deadline:
                    raise GitHubReadError("unavailable", "manual GitHub sync exceeded its time budget")
                response = transport(url)
                if response[0] == 200 and monotonic() >= deadline:
                    raise GitHubReadError("unavailable", "manual GitHub sync exceeded its time budget")
                return response

            try:
                sync_roadmap(c, mission_id, repository, transport=bounded_transport, numbers=numbers,
                             milestone=milestone, now=now)
            except GitHubReadError as exc:
                return outcome(c, synced=False, error=exc.kind, message=str(exc), retry_after=exc.retry_after)
            except RoadmapError as exc:
                return outcome(c, synced=False, error="rejected", message=str(exc))
            except Exception as exc:  # sync_roadmap already recorded it; never echo internals
                print("Roadmap sync error:", type(exc).__name__, file=sys.stderr, flush=True)
                return outcome(c, synced=False, error="error", message="La sincronización falló")
            return outcome(c, synced=True)
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE.discard(mission_id)


def link_options(db, mission_id: str, env, *, now: float | None = None) -> dict:
    """What the owner reviews before linking: the evidence, the scope and the open authority missions.

    Read-only. Each candidate shows the repository its plan DECLARES and whether it can be linked
    here (`link_blocker`). A current supervisor receipt reports an observed checkout for the pinned
    plan and evidence.
    """
    view = preview(db, mission_id, env, now=now)
    blockers = []
    if not view["bound"]:
        blockers.append("La misión no tiene un repositorio vinculado.")
    elif view["linked"]:
        blockers.append("La misión ya está vinculada; este panel no revalida vínculos.")
    elif view["evidence_unreadable"]:
        blockers.append("La evidencia guardada es ilegible: actualiza desde GitHub antes de vincular.")
    elif not view["evidence"]:
        blockers.append("Todavía no hay evidencia de GitHub: actualiza desde GitHub primero.")
    elif not view["sync"] or view["sync"]["status"] != "ok":
        blockers.append("La última lectura de GitHub no fue exitosa: actualiza antes de vincular.")
    elif view["freshness"]["stale"]:
        blockers.append("La evidencia es más antigua que el umbral configurado: actualiza antes de vincular.")
    candidates = [] if view["linked"] or not view["bound"] else authority_candidates(db, view.get("repository"))
    for candidate in candidates:
        declared = candidate["repository"]
        candidate["link_blocker"] = (
            "El plan no declara su repositorio: versiónalo con «repository»." if declared is None
            else "El plan declara otro repositorio: " + declared if not same_repository(declared, view.get("repository"))
            else None)
    scope = view.get("scope")
    return {"mission_id": mission_id, "can_link": not blockers, "blockers": blockers,
            "repository": view.get("repository"), "max_verification": "declared",
            "evidence": view["evidence"], "scope": scope, "scope_key": scope_key(**scope) if scope else None,
            "candidates": candidates[:CANDIDATE_LIMIT], "candidates_truncated": len(candidates) > CANDIDATE_LIMIT}


def request_link(store, mission_id: str, body: dict, env, *, now=time.time, revalidate=False) -> dict:
    """Pin the snapshot and authority plan explicitly confirmed by the owner."""
    authority_id, snapshot_hash = body.get("authority_mission_id"), body.get("snapshot_hash")
    version, plan_hash, scope = body.get("version"), body.get("plan_hash"), body.get("scope_key")
    if (not isinstance(authority_id, str) or not AUTHORITY_ID.fullmatch(authority_id)
            or not isinstance(snapshot_hash, str) or not HEX64.fullmatch(snapshot_hash)
            or not isinstance(plan_hash, str) or not HEX64.fullmatch(plan_hash)
            or type(version) is not int or version < 1
            or not (scope is None or (isinstance(scope, str) and len(scope) <= MAX_SCOPE_KEY_CHARS))):
        raise ServiceError(400, "Datos de vínculo inválidos")
    if body.get("chat_mission_id") != mission_id:
        raise ServiceError(409, "El vínculo se preparó para otra conversación. Ábrelo de nuevo.")
    if revalidate:
        if body.get("confirm_revalidation") is not True:
            raise ServiceError(400, "Confirma el snapshot y el plan vigentes para revalidar")
    elif body.get("acknowledge_declared_only") is not True:
        raise ServiceError(400, "Confirma que entiendes que el repositorio está declarado en el plan, no verificado con Git")
    with store.db() as c:
        if not revalidate:
            options = link_options(c, mission_id, env, now=now())
            if options["blockers"]:
                raise ServiceError(409, options["blockers"][0])
        try:
            link_mission(c, mission_id, authority_id, snapshot_hash=snapshot_hash, version=version,
                         plan_hash=plan_hash, linked_at=now(), repository_proof=PROOF_DECLARED,
                         initial_only=not revalidate, expected_scope=scope, require_plan_repository=True,
                         revalidate=revalidate, max_evidence_age=max_age_seconds(env)[0])
        except RoadmapError as exc:
            if exc.code not in LINK_REFUSALS:
                print("Roadmap link refused:", exc.code, file=sys.stderr, flush=True)
            raise ServiceError(409, LINK_REFUSALS.get(
                exc.code, "No se pudo vincular: el estado cambió. Actualiza y revisa de nuevo.")) from None
        except sqlite3.OperationalError:
            raise ServiceError(409, "La base de datos está ocupada. Reintenta en unos segundos.") from None
        return {"linked": True, "preview": preview(c, mission_id, env, now=now())}
