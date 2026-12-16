"""Persist read-only GitHub issue evidence for an already-bound Forge Chat mission,
and reconcile it with the mission contract that missions.py already authorizes.

This is NOT an execution plan, authorization, scheduler or GitHub client. GitHub
issue text is untrusted input. Operational authority stays in missions.py: this
module only records which snapshot of the requirements an owner reviewed against
which authorized plan version, and reports when either side has since moved.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime

from multi_agent_projects import create_schema as create_project_schema
from multi_agent_projects import valid_repo

MAX_ISSUES = 50
MAX_BODY = 20_000
MAX_SNAPSHOT_BYTES = 256_000
MAX_OBSERVATION_CLOCK_SKEW_SECONDS = 300
GITHUB_UPDATED = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", re.ASCII)


class RoadmapError(ValueError):
    """A source is malformed, or the mission does not authorize this repository.

    `code` is a stable machine-readable reason for link refusals (callers must not match on text).
    """

    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


class StaleObservationError(RoadmapError):
    """The source read lost a race with rebind, scope review, or a fresher observation."""


def _issue(repository: str, raw: dict) -> dict:
    if not isinstance(raw, dict) or raw.get("pull_request") is not None:
        raise RoadmapError("expected a GitHub issue, not a pull request")
    number = raw.get("number")
    if type(number) is not int or not 1 <= number <= 2_147_483_647:
        raise RoadmapError("invalid GitHub issue number")
    expected_repo_url = f"https://api.github.com/repos/{repository}"
    expected_issue_url = f"https://github.com/{repository}/issues/{number}"
    for field, expected in (("repository_url", expected_repo_url), ("html_url", expected_issue_url)):
        url = raw.get(field)
        if not isinstance(url, str) or not url.isascii() or url.lower() != expected.lower():
            raise RoadmapError("GitHub issue does not belong to the bound repository")
    title, body, state, updated = (raw.get("title"), raw.get("body"),
                                   raw.get("state"), raw.get("updated_at"))
    if not isinstance(title, str) or not title.strip() or len(title) > 500:
        raise RoadmapError("invalid GitHub issue title")
    if body is None:
        body = ""
    if not isinstance(body, str) or len(body) > MAX_BODY:
        raise RoadmapError("invalid or oversized GitHub issue body")
    if state not in ("open", "closed"):
        raise RoadmapError("invalid GitHub issue state")
    if not isinstance(updated, str) or not GITHUB_UPDATED.fullmatch(updated):
        raise RoadmapError("invalid GitHub issue revision timestamp")
    try:
        datetime.fromisoformat(updated)
    except ValueError as exc:
        raise RoadmapError("invalid GitHub issue revision timestamp") from exc
    return {
        "number": number, "url": expected_issue_url,
        "title": title, "body": body, "state": state, "updated_at": updated,
    }


def make_snapshot(repository: str, issues: list[dict]) -> tuple[str, str]:
    """Canonical UTF-8 evidence and hash; issue order cannot change its identity.

    No checkboxes, issue states or prose are interpreted as acceptance or commands.
    The caller must retrieve issues using a separately scoped, read-only client.
    """
    if not valid_repo(repository) or not isinstance(issues, list) or len(issues) > MAX_ISSUES:
        raise RoadmapError("invalid repository or too many issues")
    normalized = [_issue(repository, item) for item in issues]
    normalized.sort(key=lambda item: item["number"])
    numbers = [item["number"] for item in normalized]
    if len(set(numbers)) != len(numbers):
        raise RoadmapError("duplicate GitHub issue number")
    evidence = {"schema_version": 1, "repository": repository, "issues": normalized}
    payload = json.dumps(evidence, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    try:
        encoded = payload.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise RoadmapError("GitHub issue text is not valid UTF-8") from exc
    if len(encoded) > MAX_SNAPSHOT_BYTES:
        raise RoadmapError("GitHub backlog snapshot is too large")
    return hashlib.sha256(encoded).hexdigest(), payload


def create_schema(db: sqlite3.Connection) -> None:
    # Additive evidence only. A snapshot never grants authority or queues a job.
    create_project_schema(db)
    db.execute("""
        CREATE TABLE IF NOT EXISTS agent_mission_roadmap_evidence (
            mission_id TEXT PRIMARY KEY,
            repository TEXT NOT NULL,
            snapshot_hash TEXT NOT NULL,
            snapshot_json TEXT NOT NULL,
            observed_at REAL NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS agent_mission_roadmap_binding_generations (
            mission_id TEXT PRIMARY KEY,
            generation TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS agent_mission_roadmap_generation_on_bind
        AFTER INSERT ON agent_mission_projects
        BEGIN
            INSERT OR REPLACE INTO agent_mission_roadmap_binding_generations
                (mission_id, generation) VALUES (NEW.mission_id, lower(hex(randomblob(16))));
        END
    """)
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS agent_mission_roadmap_generation_on_unbind
        AFTER DELETE ON agent_mission_projects
        BEGIN
            DELETE FROM agent_mission_roadmap_binding_generations WHERE mission_id = OLD.mission_id;
        END
    """)
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS agent_mission_roadmap_evidence_delete_on_unbind
        AFTER DELETE ON agent_mission_projects
        BEGIN
            DELETE FROM agent_mission_roadmap_evidence WHERE mission_id = OLD.mission_id;
        END
    """)


def _binding_generation(db: sqlite3.Connection, mission_id: str, repository: str) -> str | None:
    row = db.execute("""
        SELECT generation
        FROM agent_mission_projects AS binding
        LEFT JOIN agent_mission_roadmap_binding_generations USING (mission_id)
        WHERE binding.mission_id = ? AND binding.repository = ? AND binding.branch <> ''
    """, (mission_id, repository)).fetchone()
    if row is None:
        raise RoadmapError("mission has no matching explicit repository binding")
    return row[0]


def snapshot_binding_generation(db: sqlite3.Connection, mission_id: str, repository: str) -> str:
    """Capture the current binding before reading issues for this mission."""
    create_schema(db)
    generation = _binding_generation(db, mission_id, repository)
    if generation is not None:
        return generation
    # Older bindings predate the generation trigger. Initialize on first observation.
    db.execute("SAVEPOINT initialize_roadmap_generation")
    try:
        db.execute("""
            INSERT OR IGNORE INTO agent_mission_roadmap_binding_generations (mission_id, generation)
            SELECT mission_id, lower(hex(randomblob(16))) FROM agent_mission_projects
            WHERE mission_id = ? AND repository = ? AND branch <> ''
        """, (mission_id, repository)).fetchall()
        generation = _binding_generation(db, mission_id, repository)
        db.execute("RELEASE initialize_roadmap_generation")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK TO initialize_roadmap_generation")
            db.execute("RELEASE initialize_roadmap_generation")
        raise
    return generation


def record_snapshot(db: sqlite3.Connection, mission_id: str, repository: str,
                    issues: list[dict], *, observed_at: float, binding_generation: str) -> dict:
    """Record latest source evidence for an immutable, explicitly bound mission."""
    if not isinstance(binding_generation, str) or not re.fullmatch(r"[0-9a-f]{32}", binding_generation):
        raise RoadmapError("invalid mission repository binding generation")
    digest, payload = make_snapshot(repository, issues)
    at = observed_at
    if type(at) not in (int, float) or not 0 <= at <= time.time() + MAX_OBSERVATION_CLOCK_SKEW_SECONDS:
        raise RoadmapError("invalid observation timestamp")
    # Acquire the write lock before reading schema or evidence on standalone calls.
    nested = db.in_transaction
    if nested:
        db.execute("SAVEPOINT record_roadmap_snapshot")
    else:
        db.execute("BEGIN IMMEDIATE")
    try:
        create_schema(db)
        previous = db.execute("SELECT snapshot_json FROM agent_mission_roadmap_evidence WHERE mission_id=?",
                              (mission_id,)).fetchone()
        written = db.execute("""
            INSERT INTO agent_mission_roadmap_evidence
                (mission_id, repository, snapshot_hash, snapshot_json, observed_at)
            SELECT binding.mission_id, binding.repository, ?, ?, ?
            FROM agent_mission_projects AS binding
            LEFT JOIN agent_mission_roadmap_binding_generations USING (mission_id)
            WHERE binding.mission_id = ? AND binding.repository = ? AND binding.branch <> ''
              AND generation = ?
            ON CONFLICT(mission_id) DO UPDATE SET
                repository=excluded.repository,
                snapshot_hash=excluded.snapshot_hash,
                snapshot_json=excluded.snapshot_json,
                observed_at=excluded.observed_at
            WHERE excluded.observed_at > agent_mission_roadmap_evidence.observed_at
        """, (digest, payload, at, mission_id, repository, binding_generation))
        written.fetchall()  # Finalize the statement also with PRAGMA count_changes enabled.
        if written.rowcount == 0:
            if _binding_generation(db, mission_id, repository) != binding_generation:
                raise StaleObservationError("mission repository binding changed during the observation")
            stored_hash, stored_payload, stored_at = db.execute("""
                SELECT snapshot_hash, snapshot_json, observed_at FROM agent_mission_roadmap_evidence
                WHERE mission_id = ?
            """, (mission_id,)).fetchone()
            if stored_hash == digest:
                if stored_payload != payload:
                    raise RoadmapError("roadmap snapshot hash does not match stored evidence")
                at = stored_at
            elif stored_at == at:
                raise RoadmapError("different roadmap evidence has the same observation timestamp")
            else:
                raise StaleObservationError("a newer observation of this roadmap is already stored")
        _note_drift(db, mission_id, payload, previous_json=previous[0] if previous else None)
        if nested:
            db.execute("RELEASE record_roadmap_snapshot")
        else:
            db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            if nested:
                db.execute("ROLLBACK TO record_roadmap_snapshot")
                db.execute("RELEASE record_roadmap_snapshot")
            else:
                db.execute("ROLLBACK")
        raise
    return {"mission_id": mission_id, "repository": repository,
            "snapshot_hash": digest, "observed_at": at}


def load_snapshot(db: sqlite3.Connection, mission_id: str) -> dict | None:
    create_schema(db)
    row = db.execute("""
        SELECT evidence.repository, evidence.snapshot_hash, evidence.snapshot_json,
               evidence.observed_at, binding.repository, binding.branch
        FROM agent_mission_roadmap_evidence AS evidence
        LEFT JOIN agent_mission_projects AS binding ON binding.mission_id = evidence.mission_id
        WHERE evidence.mission_id = ?
    """, (mission_id,)).fetchone()
    if not row:
        return None
    repository, digest, payload, at, bound_repository, bound_branch = row
    if bound_repository != repository or not bound_branch:
        raise RoadmapError("roadmap evidence no longer matches the mission binding")
    evidence = _decode_snapshot(repository, digest, payload)
    return {**evidence, "mission_id": mission_id,
            "snapshot_hash": digest, "observed_at": at}


def _decode_snapshot(repository: str, digest: str, payload: str) -> dict:
    if not isinstance(payload, str) or hashlib.sha256(payload.encode("utf-8")).hexdigest() != digest:
        raise RoadmapError("roadmap snapshot hash does not match stored evidence")
    try:
        evidence = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RoadmapError("invalid stored roadmap snapshot") from exc
    if (not isinstance(evidence, dict) or evidence.get("schema_version") != 1
            or evidence.get("repository") != repository or not isinstance(evidence.get("issues"), list)):
        raise RoadmapError("invalid stored roadmap snapshot")
    return evidence


# ---- Reconciliation with the authorized mission contract (PR 2b) ---------------------
# A link pairs one bound chat mission with one missions.py mission and pins what the owner
# reviewed: the snapshot content and the plan version/hash. It grants nothing and never
# writes to missions.py tables; missions.py reads hold_reasons() to refuse NEW dispatches.

MATERIAL_FIELDS = ("title", "body", "state")
CLOSED_AUTHORITY = ("cancelled", "human_approved")
# Failures after which the stored evidence can no longer be trusted to track GitHub: the scope moved,
# the token lost access, or the content no longer validates. Quota and outages are only "stale".
UNVERIFIABLE_SYNC = ("denied", "not_found", "redirected", "invalid", "too_large", "error")
DEFAULT_QUOTA_BACKOFF = 60.0
FULL_REPOSITORY_SCOPE = json.dumps({"milestone": None, "numbers": None}, sort_keys=True)


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def create_link_schema(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS agent_mission_roadmap_links (
            chat_mission_id TEXT PRIMARY KEY,
            authority_mission_id TEXT NOT NULL UNIQUE,
            repository TEXT NOT NULL,
            approved_hash TEXT NOT NULL,
            approved_snapshot_json TEXT NOT NULL,
            plan_version INTEGER NOT NULL,
            plan_hash TEXT NOT NULL,
            scope TEXT,
            drift_plan_version INTEGER,
            linked_at REAL NOT NULL,
            plan_repository TEXT,
            repository_verification TEXT
        )
    """)
    # Append-only record of every owner link/relink. It is evidence, never authority.
    db.execute("""
        CREATE TABLE IF NOT EXISTS agent_mission_roadmap_link_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_mission_id TEXT NOT NULL,
            authority_mission_id TEXT NOT NULL,
            repository TEXT NOT NULL,
            snapshot_hash TEXT NOT NULL,
            plan_version INTEGER NOT NULL,
            plan_hash TEXT NOT NULL,
            scope TEXT,
            repository_proof TEXT NOT NULL,
            linked_at REAL NOT NULL,
            plan_repository TEXT,
            repository_verification TEXT
        )
    """)
    # Databases created by PR 2d lack the identity columns; ADD COLUMN is additive and keeps old rows.
    for table in ("agent_mission_roadmap_links", "agent_mission_roadmap_link_audit"):
        have = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        for column in ("plan_repository", "repository_verification"):
            if column not in have:
                try:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc):  # Another process migrated first: fine.
                        raise
    for verb in ("UPDATE", "DELETE"):
        db.execute(f"""
            CREATE TRIGGER IF NOT EXISTS agent_mission_roadmap_link_audit_no_{verb.lower()}
            BEFORE {verb} ON agent_mission_roadmap_link_audit
            BEGIN SELECT RAISE(ABORT, 'roadmap link audit is append-only'); END
        """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS agent_mission_roadmap_sync (
            chat_mission_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            detail TEXT NOT NULL,
            attempted_at REAL NOT NULL,
            retry_at REAL,
            succeeded_at REAL,
            scope TEXT
        )
    """)

    db.execute("""
        CREATE TABLE IF NOT EXISTS agent_mission_roadmap_sync_holds (
            chat_mission_id TEXT PRIMARY KEY,
            reason TEXT NOT NULL,
            attempted_at REAL
        )
    """)
    if not any(column[1] == "attempted_at" for column in db.execute(
            "PRAGMA table_info(agent_mission_roadmap_sync_holds)")):
        db.execute("ALTER TABLE agent_mission_roadmap_sync_holds ADD COLUMN attempted_at REAL")

    db.execute("""
        CREATE TABLE IF NOT EXISTS agent_mission_roadmap_sync_evidence (
            chat_mission_id TEXT PRIMARY KEY,
            snapshot_hash TEXT NOT NULL,
            observed_at REAL NOT NULL,
            scope TEXT
        )
    """)


def material_changes(approved: list[dict], current: list[dict]) -> dict:
    """Added/removed issues and changed title/body/state. updated_at alone is not material."""
    before = {issue["number"]: issue for issue in approved}
    after = {issue["number"]: issue for issue in current}
    changed = {}
    for number in sorted(before.keys() & after.keys()):
        fields = [name for name in MATERIAL_FIELDS if before[number][name] != after[number][name]]
        if fields:
            changed[number] = fields
    return {"added": sorted(after.keys() - before.keys()),
            "removed": sorted(before.keys() - after.keys()), "changed": changed}


def is_material(changes: dict) -> bool:
    return bool(changes["added"] or changes["removed"] or changes["changed"])


def _finite_time(value: float | None) -> float:
    at = time.time() if value is None else value
    if type(at) not in (int, float) or not math.isfinite(at) or at < 0:
        raise RoadmapError("invalid timestamp")
    return at


# How a link ties the authority plan to the repository. "declared" means the plan contract names the
# repository and it matches the binding and the evidence; it does NOT mean a Git checkout or remote was
# checked. Nothing in this module can produce a stronger level.
VERIFICATION_DECLARED = "declared"
PROOF_PLAN_DECLARED = "plan_declared"
PROOF_PLAN_REVALIDATED = "plan_revalidated"
CHECKOUT_PENDING_REASON = "El plan revalidado requiere una observación de checkout vigente del supervisor."


def declared_repository(plan_json) -> str | None:
    """`repository` of a plan contract when it is a well-formed owner/repo, else None (legacy plan)."""
    try:
        value = json.loads(plan_json).get("repository") if isinstance(plan_json, str) else None
    except (ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and valid_repo(value) else None


_DISPLAY_CACHE: dict[str, str | None] = {}


def displayed_repository(plan_hash: str, plan_json) -> str | None:
    """declared_repository() for display only, memoized by plan_hash (a new plan has a new hash).

    Never used for a decision: link_mission and reconcile always read the current plan.
    """
    if plan_hash not in _DISPLAY_CACHE:
        if len(_DISPLAY_CACHE) > 512:
            _DISPLAY_CACHE.clear()
        _DISPLAY_CACHE[plan_hash] = declared_repository(plan_json)
    return _DISPLAY_CACHE[plan_hash]


def same_repository(left: str | None, right: str | None) -> bool:
    """GitHub owner/repo names are case-insensitive; both sides are ASCII-only by valid_repo()."""
    return bool(left and right and valid_repo(left) and valid_repo(right) and left.casefold() == right.casefold())


def _plan_json(db: sqlite3.Connection, authority_id: str):
    if not _has_table(db, "missions"):
        return None
    row = db.execute("SELECT plan FROM missions WHERE id = ?", (authority_id,)).fetchone()
    return row[0] if row else None


def _authority(db: sqlite3.Connection, authority_id: str):
    if not _has_table(db, "missions"):
        return None
    return db.execute("SELECT version, plan_hash, status, cancelled_at FROM missions WHERE id = ?",
                      (authority_id,)).fetchone()


def _binding(db: sqlite3.Connection, mission_id: str):
    """Read-only variant of mission_project(): no DDL on the dispatch hot path."""
    if not _has_table(db, "agent_mission_projects"):
        return None
    return db.execute("SELECT repository, branch FROM agent_mission_projects WHERE mission_id = ?",
                      (mission_id,)).fetchone()


def _evidence(db: sqlite3.Connection, mission_id: str):
    if not _has_table(db, "agent_mission_roadmap_evidence"):
        return None
    return db.execute("SELECT repository, snapshot_hash, snapshot_json FROM agent_mission_roadmap_evidence "
                      "WHERE mission_id = ?", (mission_id,)).fetchone()


def _pinned_link(db: sqlite3.Connection, chat_mission_id: str):
    if not _has_table(db, "agent_mission_roadmap_links"):
        return None
    return db.execute("SELECT authority_mission_id, approved_snapshot_json, plan_version, drift_plan_version "
                      "FROM agent_mission_roadmap_links WHERE chat_mission_id = ?", (chat_mission_id,)).fetchone()


# What reading a stored snapshot raises when it is not the JSON make_snapshot() produced.
_UNREADABLE = (ValueError, KeyError, TypeError, AttributeError)


def _changes_between(approved_json: str, current_json: str) -> dict:
    """material_changes() of two stored snapshots; raises one of _UNREADABLE when either is corrupt."""
    return material_changes(json.loads(approved_json)["issues"], json.loads(current_json)["issues"])


def _drifted(approved_json: str, current_json: str) -> bool:
    """True when the current evidence differs materially from the reviewed one (corrupt data counts)."""
    try:
        return is_material(_changes_between(approved_json, current_json))
    except _UNREADABLE:
        return True


def _invalidate_checkout_receipts(db: sqlite3.Connection, chat_mission_id: str) -> None:
    if _has_table(db, "roadmap_checkout_receipts"):
        db.execute("""
            UPDATE roadmap_checkout_receipts SET invalidated_at = ?
            WHERE invalidated_at IS NULL AND mission_id IN (
                SELECT authority_mission_id FROM agent_mission_roadmap_links WHERE chat_mission_id = ?
            )
        """, (time.time(), chat_mission_id))


@contextmanager
def roadmap_write_transaction(db: sqlite3.Connection):
    """Close an explicit SQLite transaction in both legacy and autocommit modes."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def _note_drift(db: sqlite3.Connection, mission_id: str, current_json: str, *, previous_json: str | None) -> None:
    """Make a detected source change sticky, inside the transaction that stored the evidence.

    Later observations (a stale read, a concurrent older sync, or an edit reverted on GitHub) can
    therefore never lift the hold: only an explicit link_mission() revalidation does. The plan
    version in force when the latest distinct material change was observed is kept so revalidation
    can require a plan re-versioned *after* it.
    """
    link = _pinned_link(db, mission_id)
    if not link:
        return
    authority_id, approved_json, plan_version, drift_plan_version = link
    if not _drifted(approved_json, current_json):
        return
    if drift_plan_version is not None and previous_json is not None and not _drifted(previous_json, current_json):
        return
    authority = _authority(db, authority_id)
    current_version = authority[0] if authority else plan_version
    if drift_plan_version is None or current_version > drift_plan_version:
        db.execute("UPDATE agent_mission_roadmap_links SET drift_plan_version = ? WHERE chat_mission_id = ?",
                   (current_version, mission_id))
    _invalidate_checkout_receipts(db, mission_id)


def link_mission(db: sqlite3.Connection, chat_mission_id: str, authority_mission_id: str, *,
                 snapshot_hash: str, version: int, plan_hash: str, linked_at: float | None = None,
                 repository_proof: str = "none", initial_only: bool = False,
                 expected_scope: str | None = FULL_REPOSITORY_SCOPE, require_plan_repository: bool = False,
                 revalidate: bool = False, max_evidence_age: int | None = None) -> dict:
    """Record the owner's review of `snapshot_hash` against authority plan `version`/`plan_hash`.

    The pairing is immutable; calling again for the same pair is the explicit revalidation
    after a change. It never authorizes: authorization still goes through missions.py. After a
    material source change the plan must also have been re-versioned *after* the change was first
    observed (which already revoked its authorization there), so changed requirements cannot ride
    on an older approval. The sync scope in force is pinned with the review. `repository_proof`
    records how the plan was tied to the repository (missions.py cannot prove it); every successful
    call is audited. `initial_only` refuses (inside the transaction) when the chat mission is already
    linked, so that path can never act as a revalidation that lifts a hold. `expected_scope` pins the
    read scope the owner saw (the stored canonical scope string, or None when never synced).
    `require_plan_repository` demands that the plan contract declare the same repository as the chat
    binding and the evidence (compared inside this transaction, case-insensitively); a plan that
    declares a different repository is refused whether or not it is required. The result is recorded
    as `declared`, never as verified against a Git checkout.
    """
    at = _finite_time(linked_at)
    if db.in_transaction:
        raise RoadmapError("link_mission needs its own transaction", "internal_transaction")
    with roadmap_write_transaction(db):
        create_schema(db)
        create_link_schema(db)
        binding = _binding(db, chat_mission_id)
        if not binding or not binding[1]:
            raise RoadmapError("mission has no explicit repository binding", "binding_missing")
        repository = binding[0]
        evidence = _evidence(db, chat_mission_id)
        if not evidence or evidence[0] != repository:
            raise RoadmapError("no roadmap evidence for the bound repository", "no_evidence")
        _, evidence_hash, evidence_json = evidence
        if evidence_hash != snapshot_hash:
            raise RoadmapError("the reviewed snapshot is no longer the latest observation", "stale_snapshot")
        _decode_snapshot(repository, evidence_hash, evidence_json)
        authority = _authority(db, authority_mission_id)
        if not authority:
            raise RoadmapError("authority mission not found", "authority_missing")
        current_version, current_plan_hash, status, cancelled_at = authority
        if cancelled_at or status in CLOSED_AUTHORITY:
            raise RoadmapError("authority mission is closed", "authority_closed")
        if type(version) is not int or current_version != version or current_plan_hash != plan_hash:
            raise RoadmapError("the reviewed plan is not the current authority plan version", "plan_changed")
        plan_repository = declared_repository(_plan_json(db, authority_mission_id))
        if plan_repository is not None and not (same_repository(plan_repository, repository)
                                                and same_repository(plan_repository, evidence[0])):
            raise RoadmapError("the plan declares a different repository than the mission binding", "repository_mismatch")
        previous_declaration = None
        if _has_table(db, "agent_mission_roadmap_links"):
            row = db.execute("SELECT plan_repository FROM agent_mission_roadmap_links WHERE chat_mission_id = ?",
                             (chat_mission_id,)).fetchone()
            previous_declaration = row[0] if row else None
        if plan_repository is None and (require_plan_repository or previous_declaration is not None):
            # A link that recorded a declaration can never be revalidated into a legacy (undeclared) one.
            raise RoadmapError("the plan does not declare its repository", "repository_undeclared")
        existing = _pinned_link(db, chat_mission_id)
        if revalidate:
            if not existing:
                raise RoadmapError("revalidation needs an existing link", "link_missing")
            snapshot = load_snapshot(db, chat_mission_id)
            if max_evidence_age is not None and at - snapshot["observed_at"] > max_evidence_age:
                raise RoadmapError("the snapshot is beyond the configured freshness limit", "stale_snapshot")
        if existing and initial_only:
            raise RoadmapError("the mission is already linked", "already_linked")
        if existing:
            linked_authority_id, approved_json, approved_version, drift_plan_version = existing
            if linked_authority_id != authority_mission_id:
                raise RoadmapError("a mission's roadmap link cannot be moved to another authority mission", "link_moved")
            floor = approved_version if drift_plan_version is None else drift_plan_version
            if _drifted(approved_json, evidence_json) and version <= floor:
                raise RoadmapError("changed requirements need a re-versioned authority plan before revalidation", "needs_reversion")
        elif db.execute("SELECT 1 FROM agent_mission_roadmap_links WHERE authority_mission_id = ?",
                        (authority_mission_id,)).fetchone():
            raise RoadmapError("the authority mission is already linked to another chat mission", "authority_linked")
        sync = sync_state(db, chat_mission_id)
        if initial_only and (not sync or sync["status"] != "ok"):
            raise RoadmapError("sync successfully before linking", "sync_unverifiable")
        if sync and (sync.get("unverifiable_reason") or sync["status"] in UNVERIFIABLE_SYNC):
            raise RoadmapError("the last GitHub read failed; sync successfully before linking", "sync_unverifiable")
        if revalidate and (not sync or sync["status"] != "ok"):
            raise RoadmapError("sync successfully before revalidating", "sync_unverifiable")
        scope = scope_for_evidence(db, chat_mission_id, evidence_hash)
        if scope != expected_scope:
            raise RoadmapError("the reviewed read scope is no longer current", "scope_changed")
        if revalidate and existing[3] is None and db.execute("""
                SELECT 1 FROM agent_mission_roadmap_links
                WHERE chat_mission_id=? AND approved_hash=? AND plan_version=? AND plan_hash=?
                  AND plan_repository=? AND scope IS ?
        """, (chat_mission_id, snapshot_hash, version, plan_hash, plan_repository, scope)).fetchone():
            return {"chat_mission_id": chat_mission_id, "authority_mission_id": authority_mission_id,
                    "approved_hash": snapshot_hash, "plan_version": version, "plan_hash": plan_hash}
        if revalidate:
            if db.execute("SELECT 1 FROM missions WHERE id=? AND authorized=1 AND authorized_version=version",
                          (authority_mission_id,)).fetchone():
                raise RoadmapError("this plan is already authorized: revoke it before revalidation", "already_authorized")
        db.execute("""
            INSERT INTO agent_mission_roadmap_links
                (chat_mission_id, authority_mission_id, repository, approved_hash,
                 approved_snapshot_json, plan_version, plan_hash, scope, drift_plan_version, linked_at,
                 plan_repository, repository_verification)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
            ON CONFLICT(chat_mission_id) DO UPDATE SET
                approved_hash=excluded.approved_hash,
                approved_snapshot_json=excluded.approved_snapshot_json,
                plan_version=excluded.plan_version, plan_hash=excluded.plan_hash,
                scope=excluded.scope, drift_plan_version=NULL, linked_at=excluded.linked_at,
                plan_repository=excluded.plan_repository,
                repository_verification=excluded.repository_verification
        """, (chat_mission_id, authority_mission_id, repository, evidence_hash, evidence_json,
              version, plan_hash, scope, at, plan_repository,
              VERIFICATION_DECLARED if plan_repository else None))
        db.execute("""
            INSERT INTO agent_mission_roadmap_link_audit
                (chat_mission_id, authority_mission_id, repository, snapshot_hash, plan_version, plan_hash,
                 scope, repository_proof, linked_at, plan_repository, repository_verification)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (chat_mission_id, authority_mission_id, repository, evidence_hash, version, plan_hash,
              scope, PROOF_PLAN_REVALIDATED if revalidate else repository_proof, at, plan_repository,
              VERIFICATION_DECLARED if plan_repository else None))
    return {"chat_mission_id": chat_mission_id, "authority_mission_id": authority_mission_id,
            "approved_hash": snapshot_hash, "plan_version": version, "plan_hash": plan_hash}


def scope_for_evidence(db: sqlite3.Connection, mission_id: str, snapshot_hash: str) -> str | None:
    receipt = db.execute("""
        SELECT sync.scope FROM agent_mission_roadmap_sync_evidence AS sync
        JOIN agent_mission_roadmap_evidence AS evidence ON evidence.mission_id = sync.chat_mission_id
        WHERE sync.chat_mission_id = ? AND sync.snapshot_hash = ?
          AND evidence.snapshot_hash = sync.snapshot_hash AND evidence.observed_at = sync.observed_at
    """, (mission_id, snapshot_hash)).fetchone()
    if receipt is None:
        raise RoadmapError("sync successfully before linking: no verified scope for this snapshot", "sync_unverifiable")
    return receipt[0]


def reviewed_scope(db: sqlite3.Connection, chat_mission_id: str) -> str | None:
    """Return the reviewed scope. Unknown historical scopes can only read the full repository."""
    if not _has_table(db, "agent_mission_roadmap_links"):
        return None
    row = db.execute("SELECT scope FROM agent_mission_roadmap_links WHERE chat_mission_id = ?",
                     (chat_mission_id,)).fetchone()
    if row is None:
        return None
    return row[0] if row[0] is not None else FULL_REPOSITORY_SCOPE


def record_sync_attempt(db: sqlite3.Connection, chat_mission_id: str, status: str, detail: str, *,
                        at: float, retry_at: float | None = None, scope: str | None = None,
                        snapshot_hash: str | None = None) -> None:
    """Latest GitHub read outcome. A failure never discards the stored evidence, but see
    UNVERIFIABLE_SYNC: some failures hold new work until a read succeeds again."""
    at = _finite_time(at)
    with nullcontext() if db.in_transaction else roadmap_write_transaction(db):
        create_link_schema(db)
        placeholders = ",".join("?" for _ in UNVERIFIABLE_SYNC)
        db.execute(f"""
            INSERT OR IGNORE INTO agent_mission_roadmap_sync_holds (chat_mission_id, reason, attempted_at)
            SELECT chat_mission_id, status, attempted_at FROM agent_mission_roadmap_sync
            WHERE chat_mission_id = ? AND status IN ({placeholders})
        """, (chat_mission_id, *UNVERIFIABLE_SYNC))
        attempt = db.execute("""
            INSERT INTO agent_mission_roadmap_sync
                (chat_mission_id, status, detail, attempted_at, retry_at, succeeded_at, scope)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_mission_id) DO UPDATE SET
                status=excluded.status, detail=excluded.detail, attempted_at=excluded.attempted_at,
                retry_at=excluded.retry_at,
                succeeded_at=COALESCE(excluded.succeeded_at, agent_mission_roadmap_sync.succeeded_at),
                scope=CASE WHEN excluded.status = 'ok' THEN excluded.scope
                           ELSE agent_mission_roadmap_sync.scope END
            WHERE excluded.attempted_at >= agent_mission_roadmap_sync.attempted_at
        """, (chat_mission_id, status, detail[:300], at, retry_at, at if status == "ok" else None, scope))

        attempt.fetchall()
        if status == "ok" and snapshot_hash is not None:
            db.execute("INSERT OR REPLACE INTO agent_mission_roadmap_sync_evidence VALUES (?, ?, ?, ?)",
                       (chat_mission_id, snapshot_hash, at, scope))
            if not attempt.rowcount:
                db.execute("""
                    UPDATE agent_mission_roadmap_sync SET succeeded_at=?, scope=?
                    WHERE chat_mission_id=? AND (succeeded_at IS NULL OR succeeded_at<?)
                """, (at, scope, chat_mission_id, at))
            # Tie-break shared with the status upsert above (`>=`) and the hold upsert below: attempts
            # are ordered by their start time and, at the same instant, by arrival (the write that
            # commits later wins). The hold must therefore be cleared at `<=`, never `<`, or a 403
            # followed by a 200 in the same tick would leave status `ok` with the hold still raised.
            db.execute("""
                DELETE FROM agent_mission_roadmap_sync_holds
                WHERE chat_mission_id=? AND (attempted_at IS NULL OR attempted_at<=?)
            """, (chat_mission_id, at))
        elif status in UNVERIFIABLE_SYNC:
            hold = db.execute("""
                INSERT INTO agent_mission_roadmap_sync_holds (chat_mission_id, reason, attempted_at)
                SELECT chat_mission_id, ?, ? FROM agent_mission_roadmap_sync
                WHERE chat_mission_id=? AND (succeeded_at IS NULL OR succeeded_at<=?)
                ON CONFLICT(chat_mission_id) DO UPDATE SET reason=excluded.reason, attempted_at=excluded.attempted_at
                WHERE attempted_at IS NULL OR excluded.attempted_at>=attempted_at
            """, (status, at, chat_mission_id, at))
            hold.fetchall()
            if hold.rowcount:
                _invalidate_checkout_receipts(db, chat_mission_id)


def sync_state(db: sqlite3.Connection, chat_mission_id: str) -> dict | None:
    if not _has_table(db, "agent_mission_roadmap_sync"):
        return None
    row = db.execute("SELECT status, detail, attempted_at, retry_at, succeeded_at, scope "
                     "FROM agent_mission_roadmap_sync WHERE chat_mission_id = ?", (chat_mission_id,)).fetchone()
    if row is None:
        return None
    state = dict(zip(("status", "detail", "attempted_at", "retry_at", "succeeded_at", "scope"), tuple(row)))
    if _has_table(db, "agent_mission_roadmap_sync_holds"):
        hold = db.execute("SELECT reason FROM agent_mission_roadmap_sync_holds WHERE chat_mission_id = ?",
                          (chat_mission_id,)).fetchone()
        if hold:
            state["unverifiable_reason"] = hold[0]
    return state


def reconcile(db: sqlite3.Connection, chat_mission_id: str) -> dict:
    """Compare the latest evidence and the authority plan with what the owner reviewed.

    `hold` is true while NEW work must not start. Missions without a link are legacy or
    unreconciled: no hold. A transient GitHub failure (quota, outage) keeps the last evidence and
    reports state `stale` without a hold: not being able to read is not a change. A failure that
    means the evidence no longer tracks GitHub (access lost, redirect, content that does not
    validate, backlog too large) does hold, as does any drift, which stays until revalidated.
    """
    sync = sync_state(db, chat_mission_id)
    base = {"chat_mission_id": chat_mission_id, "sync": sync}
    link = None
    if _has_table(db, "agent_mission_roadmap_links"):
        columns = "plan_repository, repository_verification"
        for identity in (columns, "NULL, NULL"):  # The second form reads a database not yet migrated by PR 2e.
            try:
                link = db.execute("SELECT authority_mission_id, repository, approved_hash, approved_snapshot_json, "
                                  f"plan_version, plan_hash, drift_plan_version, {identity} "
                                  "FROM agent_mission_roadmap_links WHERE chat_mission_id = ?",
                                  (chat_mission_id,)).fetchone()
                break
            except sqlite3.OperationalError as exc:
                if "no such column" not in str(exc) or identity != columns:
                    raise
    if not link:
        return {**base, "state": "unlinked", "hold": False, "reasons": [], "codes": [], "changes": None}
    (authority_id, repository, approved_hash, approved_json, plan_version, plan_hash, drift_plan_version,
     linked_plan_repository, verification) = link
    codes: list[tuple[str, str]] = []
    changes = None
    evidence = None
    binding = _binding(db, chat_mission_id)
    if not binding or binding[0] != repository or not binding[1]:
        codes.append(("binding_mismatch", "el binding del repositorio ya no coincide con el vínculo"))
    else:
        evidence = _evidence(db, chat_mission_id)
        if evidence is None:
            codes.append(("evidence_missing", "falta la evidencia GitHub revisada"))
        elif evidence[0] != repository:
            codes.append(("binding_mismatch", "la evidencia pertenece a otro repositorio"))
        else:
            try:
                approved = _decode_snapshot(repository, approved_hash, approved_json)
                current = _decode_snapshot(repository, evidence[1], evidence[2])
                changes = material_changes(approved["issues"], current["issues"])
            except _UNREADABLE:
                codes.append(("evidence_corrupt", "la evidencia o el snapshot revisado no son legibles"))
            else:
                if is_material(changes):
                    codes.append(("source_changed", "los requisitos de GitHub cambiaron tras la revisión: "
                                  f"añadidos {changes['added']}, quitados {changes['removed']}, "
                                  f"modificados {sorted(changes['changed'])}"))
    if drift_plan_version is not None and not any(code == "source_changed" for code, _ in codes):
        codes.append(("source_changed", "se detectó un cambio de requisitos tras la revisión y no se ha "
                      "revalidado (aunque la evidencia actual coincida otra vez)"))
    if sync and (sync.get("unverifiable_reason") or sync["status"] in UNVERIFIABLE_SYNC):
        reason = sync.get("unverifiable_reason", sync["status"])
        codes.append(("sync_unverifiable", f"la lectura de GitHub quedó sin verificar ({reason}): "
                      "la evidencia no puede darse por vigente"))
    authority = _authority(db, authority_id)
    if not authority:
        codes.append(("authority_missing", "la misión de autoridad vinculada no existe"))
    elif authority[0] != plan_version or authority[1] != plan_hash:
        codes.append(("plan_changed", "el plan de la misión cambió tras la revisión de la evidencia"))
    elif linked_plan_repository is not None and not same_repository(
            declared_repository(_plan_json(db, authority_id)), repository):
        codes.append(("repository_mismatch", "el plan de la misión ya no declara el repositorio vinculado"))
    if codes:
        state = codes[0][0]
    elif sync and sync["status"] not in ("ok",) + UNVERIFIABLE_SYNC:
        state = "stale"
    else:
        state = "in_sync"
    checkout = None
    if (not codes and verification == VERIFICATION_DECLARED
            and _has_table(db, "roadmap_checkout_receipts")):
        checkout = db.execute("""
            SELECT head, observed_at, expires_at FROM roadmap_checkout_receipts
            WHERE mission_id = ? AND version = ? AND plan_hash = ? AND snapshot_hash = ?
              AND repository = ? COLLATE NOCASE AND expires_at > ? AND invalidated_at IS NULL
            ORDER BY observed_at DESC LIMIT 1
        """, (authority_id, plan_version, plan_hash, evidence[1], repository, time.time())).fetchone()
    if checkout:
        verification = "verified"
        base["checkout_observation"] = dict(zip(("head", "observed_at", "expires_at"), checkout))
    if authority and {"source_changed", "plan_changed", "repository_mismatch"}.intersection(code for code, _ in codes):
        version, current_hash, status, cancelled_at = authority
        plan_repository = declared_repository(_plan_json(db, authority_id))
        authorized = db.execute("SELECT authorized=1 AND authorized_version=version FROM missions WHERE id=?",
                                (authority_id,)).fetchone()[0]
        blocked = None
        if cancelled_at or status in CLOSED_AUTHORITY:
            blocked = "La misión de autoridad está cerrada."
        elif not same_repository(plan_repository, repository):
            blocked = "El plan vigente debe declarar el repositorio vinculado."
        elif changes and is_material(changes) and version <= (drift_plan_version or plan_version):
            blocked = "Versiona el plan para los requisitos actualizados y vuelve a abrir el roadmap."
        elif authorized:
            blocked = "Revoca la autorización vigente antes de revalidar el plan."
        base["revalidation"] = {"version": version, "plan_hash": current_hash, "repository": plan_repository,
                                "blocker": blocked, "scope_key": sync["scope"] if sync else None}
    action = db.execute("""
        SELECT repository_proof FROM agent_mission_roadmap_link_audit
        WHERE chat_mission_id=? ORDER BY id DESC LIMIT 1
    """, (chat_mission_id,)).fetchone() if _has_table(db, "agent_mission_roadmap_link_audit") else None
    base["checkout_pending"] = bool(action and action[0] == PROOF_PLAN_REVALIDATED and checkout is None)
    return {**base, "state": state, "hold": bool(codes),
            "reasons": [text for _, text in codes], "codes": [code for code, _ in codes], "changes": changes,
            "evidence_hash": evidence[1] if evidence else None, "approved_hash": approved_hash,
            "authority_mission_id": authority_id, "plan_version": plan_version, "plan_hash": plan_hash,
            "plan_repository": linked_plan_repository, "repository_verification": verification}


def authority_roadmap(db: sqlite3.Connection, authority_mission_id: str) -> dict | None:
    if not _has_table(db, "agent_mission_roadmap_links"):
        return None
    row = db.execute("SELECT chat_mission_id FROM agent_mission_roadmap_links WHERE authority_mission_id=?",
                     (authority_mission_id,)).fetchone()
    return reconcile(db, row[0]) if row else None


def hold_reasons(db: sqlite3.Connection, authority_mission_id: str) -> list[str]:
    """Reasons the authority must refuse new work for a linked mission."""
    state = authority_roadmap(db, authority_mission_id)
    if state is None:
        return []
    if state["checkout_pending"]:
        return state["reasons"] + [CHECKOUT_PENDING_REASON]
    return state["reasons"]


def bound_repository(db: sqlite3.Connection, mission_id: str) -> str | None:
    """Repository of an explicit mission binding (None for legacy or unbound missions). No DDL."""
    binding = _binding(db, mission_id)
    return binding[0] if binding and binding[1] else None


def read_evidence(db: sqlite3.Connection, mission_id: str) -> dict | None:
    """Stored evidence for display, without DDL. Unreadable JSON raises ValueError."""
    if not _has_table(db, "agent_mission_roadmap_evidence"):
        return None
    row = db.execute("SELECT repository, snapshot_hash, snapshot_json, observed_at "
                     "FROM agent_mission_roadmap_evidence WHERE mission_id = ?", (mission_id,)).fetchone()
    if not row:
        return None
    try:
        issues = json.loads(row[2])["issues"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("unreadable roadmap evidence") from exc
    return {"repository": row[0], "snapshot_hash": row[1], "observed_at": row[3], "issues": issues}


CANDIDATE_LIMIT = 100


def authority_candidates(db: sqlite3.Connection, repository: str | None = None) -> list[dict]:
    """Open missions.py missions that no chat mission is linked to yet, for the owner to choose from.

    Read-only view of the existing authority table (no catalogue of our own). `authorized` is shown
    for information; linking never changes it. Plans declaring `repository` come first so that
    truncation to CANDIDATE_LIMIT never hides the ones that can actually be linked.
    """
    if not _has_table(db, "missions"):
        return []
    where = ("WHERE cancelled_at IS NULL AND status NOT IN ('cancelled', 'human_approved') "
             + ("AND id NOT IN (SELECT authority_mission_id FROM agent_mission_roadmap_links) "
                if _has_table(db, "agent_mission_roadmap_links") else ""))
    columns = "id, project, title, version, plan_hash, status, authorized, authorized_version"
    tail = f" LIMIT {CANDIDATE_LIMIT + 1}"
    repository_column = "CASE WHEN json_valid(plan) THEN json_extract(plan, '$.repository') END"
    try:  # json_extract keeps full plans (up to 256 KB each) out of Python.
        rows = db.execute(
            f"SELECT {columns}, {repository_column} AS declared FROM missions {where}"
            "ORDER BY (lower(declared) = lower(?)) DESC, created_at DESC, id" + tail,
            (repository or "",)).fetchall()
        declared = [r[8] if isinstance(r[8], str) and valid_repo(r[8]) else None for r in rows]
    except sqlite3.OperationalError as exc:
        if "no such function: json_" not in str(exc):
            raise
        matching, other = [], []
        for row in db.execute(f"SELECT {columns}, plan FROM missions {where}ORDER BY created_at DESC, id"):
            repo = declared_repository(row[8])
            bucket = matching if same_repository(repo, repository) else other
            if len(bucket) <= CANDIDATE_LIMIT:
                bucket.append((tuple(row[:8]), repo))
            if len(matching) > CANDIDATE_LIMIT:
                break
        rows, declared = zip(*(matching + other)[:CANDIDATE_LIMIT + 1]) if matching or other else ([], [])
    return [{"id": r[0], "project": r[1], "title": r[2], "version": r[3], "plan_hash": r[4], "status": r[5],
             "authorized": bool(r[6] and r[7] == r[3]), "repository": repo} for r, repo in zip(rows, declared)]


def link_audit(db: sqlite3.Connection, chat_mission_id: str) -> list[dict]:
    if not _has_table(db, "agent_mission_roadmap_link_audit"):
        return []
    for identity in ("plan_repository, repository_verification", "NULL, NULL"):
        try:
            rows = db.execute("SELECT authority_mission_id, snapshot_hash, plan_version, plan_hash, repository_proof, "
                              f"linked_at, {identity} FROM agent_mission_roadmap_link_audit "
                              "WHERE chat_mission_id = ? ORDER BY id", (chat_mission_id,)).fetchall()
            break
        except sqlite3.OperationalError as exc:
            if "no such column" not in str(exc) or identity == "NULL, NULL":
                raise
    return [dict(zip(("authority_mission_id", "snapshot_hash", "plan_version", "plan_hash", "repository_proof",
                      "linked_at", "plan_repository", "repository_verification"), tuple(r))) for r in rows]
