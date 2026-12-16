"""Authoritative software-mission store for unattended delivery (block G).

ForgeLink SQLite is the single source of truth for objectives, mission contracts
(the full delivery plan of scripts/delivery_workflow.py), explicit unattended
authorization, priorities, per-block round counters, checkpoints, cancellation and
human-action requests. It is deliberately separate from agent_events (derived
telemetry) and from worker jobs.

Nothing here launches agents or calls providers. The supervisor (scripts/
forge_autonomy.py) asks this module, through the HTTP API, whether it may claim a
mission and whether each agent phase may be dispatched.

Fail-closed rules implemented here:
- Activity: both Codex and Claude need registered collectors with fresh reports;
  missing, stale, busy or "idle without a known last-activity time" blocks dispatch.
  agent_events telemetry is never consulted.
- Capacity: only structured provider reports. A rejected window blocks the provider
  until a newer allowed report arrives or the operator grants a one-shot probe after
  the provider-reported reset. Remaining capacity is used only while its window has
  not reset; otherwise an explicit operational cap is required (not a quota reserve).
- Leases: an expired lease becomes recovery_required, never requeued. Only an
  explicit operator recovery clears it. Every write checks generation + token.
- Rounds: at most MAX_ROUNDS developer dispatches per block, counted here before the
  model is called, across restarts, recoveries and new local run directories.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
import time
import uuid

import deployment_maintenance
import multi_agent_roadmap
from multi_agent_projects import valid_repo

MAX_ROUNDS = 3
CHECKOUT_RECEIPT_TTL_SECONDS = 900
AGENTS = ("codex", "claude")
ID = re.compile(r"[a-z][a-z0-9-]{0,63}\Z")  # Same as delivery_workflow.ID.
KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}\Z")
PROVIDER = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")
SHA1 = re.compile(r"[0-9a-f]{40}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
SHORT_WINDOWS = {"five_hour", "primary"}
LONG_WINDOWS = {"seven_day", "seven_day_opus", "seven_day_sonnet", "secondary"}
# "unreported": the provider rejected without naming a window. It never supplies remaining
# capacity, and any later allowed evidence must exceed it in some window to clear it.
UNREPORTED = "unreported"
WINDOWS = SHORT_WINDOWS | LONG_WINDOWS | {UNREPORTED}
WINDOW_STATUS = {"allowed", "allowed_warning", "rejected"}
BLOCK_STATUS = {"pending", "running", "deferred", "waiting_capacity", "blocked",
                "technical_approved", "max_rounds_reached"}
TERMINAL_BLOCK = {"technical_approved", "max_rounds_reached"}
PHASES = {"prepare", "baseline", "develop", "checkpoint", "verify", "review", "done"}
ACTION_KINDS = {"tablet_test", "physical_device_test", "information", "decision", "merge_approval"}
SUPERVISOR_ACTION_KINDS = {"tablet_test", "physical_device_test", "information"}
OUTCOMES = {"yielded", "deferred", "finished", "awaiting_human_approval", "policy_rejected", "blocked"}
MAX_PLAN = 256_000
MAX_NUMBER = 1e15
# Best-effort guard (same idea as agent_events.SECRET): reject obvious credentials.
SECRET = re.compile(r"bearer\s+[a-z0-9._~+/=-]{16,}|-----begin [a-z ]*private key|\bsk-[a-z0-9_-]{20,}|"
                    r"\bgh[pousr]_[a-z0-9]{20,}|\bakia[0-9a-z]{16}\b|\bxox[abprs]-[a-z0-9-]{10,}|"
                    r"\beyj[a-z0-9_-]{10,}\.[a-z0-9_-]{10,}\.", re.IGNORECASE)

DEFAULTS = {
    "supervisor_interval_minutes": 45,  # Timer period, 30..45. Not a quota measure.
    "manual_idle_minutes": 45,          # Separate: required manual inactivity.
    "activity_stale_seconds": 300,
    "lease_seconds": 900,
    "max_running_missions": 1,
    "capacity_max_age_seconds": 10800,
    "reserve_percent": {},
    "operational_caps": {},
}
RANGES = {"supervisor_interval_minutes": (30, 45), "manual_idle_minutes": (1, 1440),
          "activity_stale_seconds": (30, 3600), "lease_seconds": (120, 7200),
          "max_running_missions": (1, 4), "capacity_max_age_seconds": (300, 86400)}


class AuthorityError(Exception):
    """Safe-to-show rejection with an HTTP status (400/403/404/409)."""

    def __init__(self, status, message, reasons=None):
        super().__init__(message)
        self.status, self.message, self.reasons = status, message, list(reasons or [])


def bad(message):
    return AuthorityError(400, message)


def member(value, allowed):
    """Typed membership: a JSON list/object is unhashable and must be a 400, not a 500."""
    return isinstance(value, str) and value in allowed


def plan_digest(plan):
    """Identical to delivery_workflow.digest so local policy and controller agree."""
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()


def token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def bounded(value, depth=0):
    """Reject NaN/inf, huge numbers, deep nesting and oversized containers."""
    if depth > 32:
        raise bad("Estructura demasiado anidada")
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int):
        if not -MAX_NUMBER <= value <= MAX_NUMBER:
            raise bad("Número fuera de rango")
    elif isinstance(value, float):
        if not math.isfinite(value) or not -MAX_NUMBER <= value <= MAX_NUMBER:
            raise bad("Número fuera de rango")
    elif isinstance(value, str):
        if len(value) > 20_000:
            raise bad("Texto demasiado largo")
    elif isinstance(value, list):
        if len(value) > 1000:
            raise bad("Lista demasiado larga")
        for item in value:
            bounded(item, depth + 1)
    elif isinstance(value, dict):
        if len(value) > 1000:
            raise bad("Objeto demasiado grande")
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > 200:
                raise bad("Clave inválida")
            bounded(item, depth + 1)
    else:
        raise bad("Tipo no permitido")


def text(data, key, limit, required=True):
    value = data.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise bad("Campo inválido: " + key)
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in value) or SECRET.search(value):
        raise bad("Campo inválido o con apariencia de credencial: " + key)
    return value.strip()


def integer(data, key, low, high, default=None):
    value = data.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise bad(f"{key} debe ser un entero entre {low} y {high}")
    return value


def timestamp(value, now, key, required=False):
    if value is None:
        if required:
            raise bad("Falta " + key)
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= now + 300 \
            or not math.isfinite(value):
        raise bad("Hora inválida: " + key)
    return float(value)


def ident(value, what, pattern=ID):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise bad("Identificador inválido: " + what)
    return value


def plan_providers(plan):
    roles = [p[r] for b in plan["blocks"] for p in b["profiles"] for r in ("developer", "reviewer")]
    roles.append(plan["integration"]["reviewer"])
    return sorted({r["provider"] for r in roles})


OPUS_MODEL = re.compile(r"opus|claude-opus-[a-z0-9-]{1,64}\Z")
SONNET_MODEL = re.compile(r"sonnet|claude-sonnet-[a-z0-9-]{1,64}\Z")
HAIKU_MODEL = re.compile(r"haiku|claude-haiku-[a-z0-9-]{1,64}\Z")


def _role(roles, name, fields, provider, model_pattern=None, what=""):
    """One declared actor: exact fields, a fixed provider and, for Claude, a model family."""
    actor = roles[name]
    if not isinstance(actor, dict) or set(actor) != fields:
        raise bad(f"Contrato de {what} inválido")
    identity = ident(actor["identity"], f"{name}.identity", KEY)
    model = actor.get("model")
    if actor["provider"] != provider or (model_pattern is not None and (
            not isinstance(model, str) or not model_pattern.fullmatch(model))):
        raise bad(what[0].upper() + what[1:] + " no usa el proveedor o modelo requerido")
    return identity, actor


def _check_roles_v1(plan, roles):
    """Historical contract (Opus director, Codex executor and reviewer). Kept as it was accepted."""
    if set(roles) != {"version", "director"}:
        raise bad("Versión de roles de ingeniería inválida")
    director_id, _ = _role(roles, "director", {"identity", "provider", "model"}, "claude", OPUS_MODEL,
                           "director")
    executor_ids, reviewer_ids = set(), set()
    for block in plan["blocks"]:
        for profile in block["profiles"]:
            executor, reviewer = profile["developer"], profile["reviewer"]
            if executor["provider"] != "codex" or reviewer["provider"] != "codex":
                raise bad("La ejecución y la revisión requieren Codex")
            executor_ids.add(ident(executor.get("identity"), "developer.identity", KEY))
            reviewer_ids.add(ident(reviewer.get("identity"), "reviewer.identity", KEY))
    integration = plan["integration"]["reviewer"]
    if integration["provider"] != "codex":
        raise bad("La revisión de integración requiere Codex")
    reviewer_ids.add(ident(integration.get("identity"), "integration.reviewer.identity", KEY))
    if director_id in executor_ids | reviewer_ids or executor_ids & reviewer_ids:
        raise bad("Director, ejecutores y revisores requieren identidades lógicas separadas")


def _check_roles_v2(plan, roles):
    """Current contract: Opus directs, Sonnet executes, Haiku assists read-only, Codex reviews.

    The contract only names the actors and what the plan may ask of them. It grants no permission:
    GitHub writes stay with the controller, and a prepared contract still cannot be authorized for
    unattended execution until the full engineering cycle and its gates are connected.
    """
    if set(roles) != {"version", "director", "executor", "auxiliary", "reviewer"}:
        raise bad("Versión de roles de ingeniería inválida")
    director_id, _ = _role(roles, "director", {"identity", "provider", "model"}, "claude", OPUS_MODEL,
                           "director")
    executor_id, executor = _role(roles, "executor", {"identity", "provider", "model"}, "claude",
                                  SONNET_MODEL, "ejecutor")
    auxiliary_id, auxiliary = _role(roles, "auxiliary", {"identity", "provider", "model", "access"},
                                    "claude", HAIKU_MODEL, "auxiliar")
    reviewer_id, reviewer = _role(roles, "reviewer", {"identity", "provider", "access"}, "codex",
                                  None, "revisor")
    if auxiliary["access"] != "read_only" or reviewer["access"] != "read_only":
        raise bad("El auxiliar y el revisor son de solo lectura")
    if len({director_id, executor_id, auxiliary_id, reviewer_id}) != 4:
        raise bad("Director, ejecutor, auxiliar y revisor requieren identidades lógicas separadas")
    for block in plan["blocks"]:
        for profile in block["profiles"]:
            developer, review = profile["developer"], profile["reviewer"]
            if (developer["provider"] != "claude" or developer.get("identity") != executor_id
                    or developer.get("model") != executor["model"]):
                raise bad("Solo el ejecutor Sonnet declarado puede implementar")
            if review["provider"] != "codex" or review.get("identity") != reviewer_id:
                raise bad("Solo el revisor Codex declarado puede revisar")
    integration = plan["integration"]["reviewer"]
    if integration["provider"] != "codex" or integration.get("identity") != reviewer_id:
        raise bad("Solo el revisor Codex declarado puede revisar la integración")


ENGINEERING_CONTRACTS = {1: _check_roles_v1, 2: _check_roles_v2}


def check_engineering_roles(plan):
    """Validate the proposed actors for a versioned autonomous engineering plan.

    Plans without the field are legacy and untouched. A version listed in ENGINEERING_CONTRACTS is
    validated by its own rules; earlier versions stay valid so persisted missions keep their meaning.
    """
    if "engineering_roles" not in plan:
        return
    roles = plan["engineering_roles"]
    version = roles.get("version") if isinstance(roles, dict) else None
    if type(version) is not int or version not in ENGINEERING_CONTRACTS:
        raise bad("Versión de roles de ingeniería inválida")
    ENGINEERING_CONTRACTS[version](plan, roles)


def check_plan(plan):
    """Structural server-side validation. The supervisor additionally runs the full
    delivery_workflow.validate() locally and requires an operator-approved plan hash."""
    if not isinstance(plan, dict):
        raise bad("El plan debe ser un objeto")
    bounded(plan)
    if len(json.dumps(plan, sort_keys=True)) > MAX_PLAN:
        raise bad("Plan demasiado grande")
    ident(plan.get("id"), "plan.id")
    if not isinstance(plan.get("base"), str) or not SHA1.fullmatch(plan["base"]):
        raise bad("El plan necesita un SHA base completo")
    if not isinstance(plan.get("source"), str) or not plan["source"].startswith("/") or len(plan["source"]) > 4096:
        raise bad("El plan necesita un source absoluto")
    # Optional so contracts created before this field stay valid and executable. When present it is
    # part of the plan, hence of plan_hash/version: changing it revokes authorization like any edit.
    # It is a declaration of identity (owner/repo), not proof that the source checkout matches.
    repository = plan.get("repository")
    if repository is not None and (not isinstance(repository, str) or len(repository) > 140
                                   or not valid_repo(repository)):
        raise bad("repository debe ser owner/repo (ASCII, sin espacios)")
    blocks = plan.get("blocks")
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= 64:
        raise bad("El plan necesita entre 1 y 64 bloques")
    ids = set()
    for block in blocks:
        if not isinstance(block, dict):
            raise bad("Bloque inválido")
        ident(block.get("id"), "block.id")
        if block["id"] == "integration" or block["id"] in ids:
            raise bad("Identificadores de bloque únicos requeridos")
        ids.add(block["id"])
    for block in blocks:
        deps = block.get("deps", [])
        if not isinstance(deps, list) or any(not member(d, ids) for d in deps):
            raise bad("Dependencia desconocida")
        profiles = block.get("profiles")
        if not isinstance(profiles, list) or not profiles or not all(isinstance(p, dict) for p in profiles):
            raise bad("Perfiles requeridos")
        for profile in profiles:
            for role in ("developer", "reviewer"):
                if not isinstance(profile.get(role), dict):
                    raise bad("Rol requerido")
                ident(profile[role].get("provider"), "provider", PROVIDER)
    integration = plan.get("integration")
    if not isinstance(integration, dict) or not isinstance(integration.get("reviewer"), dict):
        raise bad("Integración requerida")
    ident(integration["reviewer"].get("provider"), "provider", PROVIDER)
    by_id = {b["id"]: b for b in blocks}
    for block in blocks:
        ancestors(block["id"], by_id)  # Raises on cycles.
    check_engineering_roles(plan)
    return plan_digest(plan)


def ancestors(key, by_id):
    """Transitive dependencies. Each node's dependency list is read once (memoized), so a
    shared DAG costs O(nodes + edges) instead of one walk per path; a node revisited
    while still on the current path is a cycle."""
    memo, visiting = {}, set()

    def visit(current):
        if current in memo:
            return memo[current]
        if current in visiting:
            raise bad("Ciclo de dependencias")
        if current not in by_id:
            raise bad("Dependencia desconocida")
        visiting.add(current)
        found = set()
        for dep in by_id[current].get("deps", []):
            found.add(dep)
            found |= visit(dep)
        visiting.discard(current)
        memo[current] = found
        return found
    return set(visit(key))


def create_schema(c):
    """Additive only: CREATE IF NOT EXISTS keeps pre-existing data intact."""
    c.executescript("""
    CREATE TABLE IF NOT EXISTS autonomy_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS objectives (
      id TEXT PRIMARY KEY, title TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0,
      status TEXT NOT NULL DEFAULT 'active', created_at REAL NOT NULL, updated_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS missions (
      id TEXT PRIMARY KEY, objective_id TEXT NOT NULL REFERENCES objectives(id), project TEXT NOT NULL,
      title TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0, plan TEXT NOT NULL, plan_hash TEXT NOT NULL,
      providers TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'idle',
      authorized INTEGER NOT NULL DEFAULT 0, authorized_version INTEGER, authorized_at REAL,
      cancelled_at REAL, claim_generation INTEGER NOT NULL DEFAULT 0, claim_token_hash TEXT,
      claim_executor TEXT, lease_expires REAL, heartbeat_at REAL, yield_requested INTEGER NOT NULL DEFAULT 0,
      checkpoint TEXT NOT NULL DEFAULT '{}', error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS mission_blocks (
      mission_id TEXT NOT NULL, block_id TEXT NOT NULL, rounds_used INTEGER NOT NULL DEFAULT 0,
      round_key TEXT, status TEXT NOT NULL DEFAULT 'pending', phase TEXT NOT NULL DEFAULT 'prepare',
      checkpoint TEXT, error TEXT, updated_at REAL NOT NULL, PRIMARY KEY (mission_id, block_id));
    CREATE TABLE IF NOT EXISTS human_actions (
      id TEXT PRIMARY KEY, mission_id TEXT NOT NULL, block_id TEXT, kind TEXT NOT NULL,
      instructions TEXT NOT NULL, expected_result TEXT NOT NULL, evidence_required TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending', requested_by TEXT NOT NULL, refs TEXT NOT NULL DEFAULT '{}',
      created_at REAL NOT NULL, resolved_at REAL, resolution_note TEXT, evidence_ref TEXT);
    CREATE TABLE IF NOT EXISTS activity_collectors (
      id TEXT PRIMARY KEY, agent TEXT NOT NULL, description TEXT NOT NULL, created_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS activity_reports (
      collector TEXT PRIMARY KEY, agent TEXT NOT NULL, state TEXT NOT NULL, session TEXT,
      last_active_at REAL, observed_at REAL, received_at REAL NOT NULL, last_busy_received_at REAL);
    CREATE TABLE IF NOT EXISTS capacity_reports (
      id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT NOT NULL, source TEXT NOT NULL,
      window TEXT NOT NULL, status TEXT NOT NULL, resets_at REAL, remaining_percent REAL,
      observed_at REAL, received_at REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS capacity_latest ON capacity_reports(provider, window, id);
    CREATE TABLE IF NOT EXISTS provider_probes (
      id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT NOT NULL, granted_at REAL NOT NULL,
      consumed_at REAL, mission_id TEXT);
    CREATE TABLE IF NOT EXISTS dispatch_log (
      id INTEGER PRIMARY KEY AUTOINCREMENT, mission_id TEXT NOT NULL, block_id TEXT NOT NULL,
      generation INTEGER NOT NULL, kind TEXT NOT NULL, provider TEXT, round INTEGER, at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS activity_sessions (
      collector TEXT NOT NULL, session TEXT NOT NULL, agent TEXT NOT NULL, state TEXT NOT NULL,
      observed_at REAL, received_at REAL NOT NULL, started_received_at REAL NOT NULL,
      PRIMARY KEY (collector, session));
    CREATE TABLE IF NOT EXISTS capacity_receipts (
      report_key TEXT PRIMARY KEY, provider TEXT NOT NULL, content_hash TEXT NOT NULL,
      received_at REAL NOT NULL);
    """)
    # Additive columns for databases created by an earlier revision of this schema.
    for table, column, kind in (("dispatch_log", "probe_id", "INTEGER"),
                                ("capacity_reports", "dispatch_id", "INTEGER"),
                                ("capacity_reports", "report_key", "TEXT")):
        if column not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    if not deployment_maintenance.fenced(c):
        create_checkout_receipts_schema(c)
        create_engineering_contract_schema(c)


def create_checkout_receipts_schema(c):
    c.execute("""
        CREATE TABLE IF NOT EXISTS roadmap_checkout_receipts (
          mission_id TEXT NOT NULL REFERENCES missions(id),
          project TEXT NOT NULL, version INTEGER NOT NULL, plan_hash TEXT NOT NULL,
          snapshot_hash TEXT NOT NULL, repository TEXT NOT NULL, head TEXT NOT NULL,
          observed_at REAL NOT NULL, received_at REAL NOT NULL, expires_at REAL NOT NULL,
          invalidated_at REAL, PRIMARY KEY(mission_id, observed_at))
    """)


def create_engineering_contract_schema(c):
    c.execute("""
        CREATE TABLE IF NOT EXISTS prepared_engineering_contracts (
            plan_hash TEXT NOT NULL, mission_id TEXT PRIMARY KEY REFERENCES missions(id))
    """)


def has_engineering_contract_schema(c):
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prepared_engineering_contracts'").fetchone() is not None


class Authority:
    """Mission authority over a forge_link.Store (uses its db() connections)."""

    def __init__(self, store):
        self.store = store

    # ---- settings -------------------------------------------------------------------
    def settings(self, c):
        out = json.loads(json.dumps(DEFAULTS))
        for row in c.execute("SELECT key, value FROM autonomy_settings"):
            if row[0] in out:
                out[row[0]] = json.loads(row[1])
        return out

    def update_settings(self, data):
        bounded(data)
        if not isinstance(data, dict) or not data or set(data) - set(DEFAULTS):
            raise bad("Ajustes desconocidos")
        clean = {}
        for key, (low, high) in RANGES.items():
            if key in data:
                clean[key] = integer(data, key, low, high)
        if "reserve_percent" in data:
            value = data["reserve_percent"]
            if not isinstance(value, dict) or len(value) > 16:
                raise bad("reserve_percent inválido")
            for provider, pct in value.items():
                ident(provider, "provider", PROVIDER)
                if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not 0 <= pct <= 90:
                    raise bad("La reserva debe estar entre 0 y 90")
            clean["reserve_percent"] = value
        if "operational_caps" in data:
            value = data["operational_caps"]
            if not isinstance(value, dict) or len(value) > 16:
                raise bad("operational_caps inválido")
            for provider, cap in value.items():
                ident(provider, "provider", PROVIDER)
                if not isinstance(cap, dict) or set(cap) != {"max_active_missions", "max_dispatches_per_24h"}:
                    raise bad("Cada límite operativo necesita max_active_missions y max_dispatches_per_24h")
                integer(cap, "max_active_missions", 1, 4)
                integer(cap, "max_dispatches_per_24h", 1, 500)
            clean["operational_caps"] = value
        with self.store.db() as c:
            for key, value in clean.items():
                c.execute("INSERT OR REPLACE INTO autonomy_settings(key, value) VALUES(?,?)", (key, json.dumps(value)))
            return self.settings(c)

    # ---- objectives and missions (admin) ---------------------------------------------
    def create_objective(self, data):
        oid = ident(data.get("id"), "objective.id")
        title = text(data, "title", 200)
        priority = integer(data, "priority", -1000, 1000, 0)
        now = time.time()
        with self.store.db() as c:
            try:
                c.execute("INSERT INTO objectives(id,title,priority,created_at,updated_at) VALUES(?,?,?,?,?)",
                          (oid, title, priority, now, now))
            except Exception as exc:  # sqlite3.IntegrityError
                raise AuthorityError(409, "El objetivo ya existe") from exc
        return {"id": oid}

    def cancel_objective(self, oid):
        now = time.time()
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            if not c.execute("UPDATE objectives SET status='cancelled',updated_at=? WHERE id=?", (now, oid)).rowcount:
                raise AuthorityError(404, "Objetivo no encontrado")
            for row in c.execute("SELECT id FROM missions WHERE objective_id=?", (oid,)).fetchall():
                self._cancel(c, row[0], now)
        return {"ok": True}

    def create_mission(self, data):
        mid = ident(data.get("id"), "mission.id")
        oid = ident(data.get("objective_id"), "objective_id")
        project = ident(data.get("project"), "project")
        title = text(data, "title", 200)
        priority = integer(data, "priority", -1000, 1000, 0)
        plan = data.get("plan")
        plan_hash = check_plan(plan)
        now = time.time()
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            objective = c.execute("SELECT status FROM objectives WHERE id=?", (oid,)).fetchone()
            if not objective:
                raise AuthorityError(404, "Objetivo no encontrado")
            if objective[0] != "active":
                raise AuthorityError(409, "El objetivo no está activo")
            if c.execute("SELECT 1 FROM missions WHERE id=?", (mid,)).fetchone():
                raise AuthorityError(409, "La misión ya existe")
            c.execute("INSERT INTO missions(id,objective_id,project,title,priority,plan,plan_hash,providers,"
                      "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (mid, oid, project, title, priority, json.dumps(plan), plan_hash,
                       json.dumps(plan_providers(plan)), now, now))
            self._set_engineering_contract(c, mid, plan, plan_hash)
            self._ensure_blocks(c, mid, plan, now)
        return {"id": mid, "version": 1, "plan_hash": plan_hash}

    def _set_engineering_contract(self, c, mid, plan, plan_hash):
        if "engineering_roles" in plan:
            if deployment_maintenance.fenced(c):
                raise AuthorityError(503, "Contrato de ingeniería aplazado durante mantenimiento")
            create_engineering_contract_schema(c)
            c.execute("INSERT OR REPLACE INTO prepared_engineering_contracts VALUES (?, ?)", (plan_hash, mid))
        elif has_engineering_contract_schema(c):
            c.execute("DELETE FROM prepared_engineering_contracts WHERE mission_id=?", (mid,))

    def _ensure_blocks(self, c, mid, plan, now):
        # Existing counters are kept for block ids that survive a plan change.
        for key in [b["id"] for b in plan["blocks"]] + ["integration"]:
            c.execute("INSERT OR IGNORE INTO mission_blocks(mission_id,block_id,updated_at) VALUES(?,?,?)",
                      (mid, key, now))

    def change_plan(self, mid, data):
        plan = data.get("plan")
        expected = integer(data, "expected_version", 1, 10**9)
        plan_hash = check_plan(plan)
        snapshot_hash, expected_hash = data.get("roadmap_snapshot_hash"), data.get("expected_plan_hash")
        if "roadmap_snapshot_hash" in data or "expected_plan_hash" in data:
            if not all(isinstance(value, str) and SHA256.fullmatch(value) for value in (snapshot_hash, expected_hash)):
                raise bad("La revisión requiere roadmap_snapshot_hash y expected_plan_hash")
        now = time.time()
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = self._mission(c, mid)
            if row["version"] != expected:
                raise AuthorityError(409, "La versión del plan cambió; vuelve a leerla")
            if expected_hash is not None:
                self._check_plan_revision_evidence(c, mid, row, plan, expected_hash, snapshot_hash)
            if row["status"] in ("cancelled", "human_approved"):
                raise AuthorityError(409, "La misión está cerrada")
            # Authorization never carries over to a new contract. A live executor keeps
            # its lease only to checkpoint and release; every dispatch now fails.
            status = row["status"] if row["status"] in ("running", "recovery_required") else "idle"
            c.execute("UPDATE missions SET plan=?,plan_hash=?,providers=?,version=version+1,authorized=0,"
                      "authorized_version=NULL,status=?,updated_at=? WHERE id=?",
                      (json.dumps(plan), plan_hash, json.dumps(plan_providers(plan)), status, now, mid))
            c.execute("UPDATE human_actions SET status='superseded',resolved_at=? WHERE mission_id=? "
                      "AND kind='merge_approval' AND status='pending'", (now, mid))
            self._set_engineering_contract(c, mid, plan, plan_hash)
            self._ensure_blocks(c, mid, plan, now)
        return {"id": mid, "version": expected + 1, "plan_hash": plan_hash}

    def _check_plan_revision_evidence(self, c, mid, row, plan, expected_hash, snapshot_hash):
        if row["plan_hash"] != expected_hash:
            raise AuthorityError(409, "El hash del plan cambió; vuelve a leerlo")
        link = c.execute("SELECT chat_mission_id FROM agent_mission_roadmap_links WHERE authority_mission_id=?",
                         (mid,)).fetchone()
        if not link:
            raise AuthorityError(409, "La misión requiere un vínculo al roadmap para revisar el plan")
        try:
            evidence = multi_agent_roadmap.load_snapshot(c, link[0])
            if not evidence or evidence["snapshot_hash"] != snapshot_hash:
                raise AuthorityError(409, "El snapshot del roadmap cambió; vuelve a revisarlo")
            multi_agent_roadmap.scope_for_evidence(c, link[0], snapshot_hash)
        except multi_agent_roadmap.RoadmapError:
            raise AuthorityError(409, "La evidencia del roadmap requiere una lectura válida") from None
        sync = multi_agent_roadmap.sync_state(c, link[0])
        if not sync or sync["status"] != "ok" or sync.get("unverifiable_reason"):
            raise AuthorityError(409, "Actualiza la evidencia desde GitHub antes de revisar el plan")
        if not multi_agent_roadmap.same_repository(plan.get("repository"), evidence["repository"]):
            raise AuthorityError(409, "El plan revisado debe declarar el repositorio vinculado")

    def authorize(self, mid, data):
        if data.get("unattended") is not True:
            raise bad("Confirma unattended=true para autorizar ejecución desatendida")
        version = integer(data, "version", 1, 10**9)
        if not isinstance(data.get("plan_hash"), str) or not SHA256.fullmatch(data["plan_hash"]):
            raise bad("plan_hash inválido")
        now = time.time()
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = self._mission(c, mid)
            if row["version"] != version or row["plan_hash"] != data["plan_hash"]:
                raise AuthorityError(409, "El plan autorizado no coincide con la versión vigente")
            if row["cancelled_at"] or row["status"] in ("cancelled", "human_approved"):
                raise AuthorityError(409, "La misión está cerrada")
            roadmap = multi_agent_roadmap.authority_roadmap(c, mid)
            if roadmap and roadmap["checkout_pending"]:
                raise AuthorityError(409, "El plan revalidado requiere una observación de checkout vigente")
            objective = c.execute("SELECT status FROM objectives WHERE id=?", (row["objective_id"],)).fetchone()
            if objective[0] != "active":
                raise AuthorityError(409, "El objetivo no está activo")
            if has_engineering_contract_schema(c) and c.execute(
                    "SELECT 1 FROM prepared_engineering_contracts WHERE mission_id=? AND plan_hash=?",
                    (mid, row["plan_hash"])).fetchone():
                raise AuthorityError(409, "El ciclo de ingeniería aún no admite ejecución desatendida")
            c.execute("UPDATE missions SET authorized=1,authorized_version=?,authorized_at=?,updated_at=? WHERE id=?",
                      (version, now, now, mid))
        return {"ok": True}

    def revoke(self, mid):
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._mission(c, mid)
            c.execute("UPDATE missions SET authorized=0,authorized_version=NULL,updated_at=? WHERE id=?",
                      (time.time(), mid))
        return {"ok": True}

    def _cancel(self, c, mid, now):
        row = self._mission(c, mid)
        if row["status"] in ("cancelled", "human_approved"):
            return
        # A running executor keeps its lease only to checkpoint and release.
        status = row["status"] if row["status"] in ("running", "recovery_required") else "cancelled"
        c.execute("UPDATE missions SET cancelled_at=COALESCE(cancelled_at, ?),authorized=0,status=?,updated_at=? "
                  "WHERE id=?", (now, status, now, mid))
        c.execute("UPDATE human_actions SET status='superseded',resolved_at=? WHERE mission_id=? AND status='pending'",
                  (now, mid))

    def cancel(self, mid):
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._cancel(c, mid, time.time())
        return {"ok": True}

    def set_priority(self, mid, data):
        priority = integer(data, "priority", -1000, 1000)
        with self.store.db() as c:
            self._mission(c, mid)
            c.execute("UPDATE missions SET priority=?,updated_at=? WHERE id=?", (priority, time.time(), mid))
        return {"ok": True}

    def recover(self, mid, data):
        """Explicit operator confirmation after inspecting processes and checkpoints."""
        if data.get("confirm") != "executor-stopped":
            raise bad('Confirma con confirm="executor-stopped" tras comprobar procesos y checkpoints')
        generation = integer(data, "generation", 1, 10**9)
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c, time.time())
            row = self._mission(c, mid)
            if row["status"] != "recovery_required":
                raise AuthorityError(409, "Solo una misión en recovery_required se recupera")
            if row["claim_generation"] != generation:
                raise AuthorityError(409, "La generación confirmada no es la vigente")
            status = "cancelled" if row["cancelled_at"] else "idle"
            # Round counters and checkpoints are untouched; the old token stops working.
            c.execute("UPDATE missions SET status=?,claim_token_hash=NULL,claim_executor=NULL,lease_expires=NULL,"
                      "yield_requested=0,updated_at=? WHERE id=?", (status, time.time(), mid))
            c.execute("UPDATE mission_blocks SET status='deferred' WHERE mission_id=? AND status='running'", (mid,))
        return {"ok": True, "status": status}

    def unblock(self, mid, block_id):
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = self._mission(c, mid)
            changed = c.execute("UPDATE mission_blocks SET status='deferred',error=NULL,updated_at=? WHERE mission_id=? "
                                "AND block_id=? AND status IN ('blocked','waiting_capacity')",
                                (time.time(), mid, block_id)).rowcount
            if not changed:
                raise AuthorityError(409, "El bloque no está bloqueado")
            if row["status"] == "blocked":
                c.execute("UPDATE missions SET status='idle',error=NULL WHERE id=?", (mid,))
        return {"ok": True}

    # ---- human actions ----------------------------------------------------------------
    def request_action(self, mid, data, by="admin", c=None):
        kinds = ACTION_KINDS - {"merge_approval"} if by == "admin" else SUPERVISOR_ACTION_KINDS
        if not member(data.get("kind"), kinds):
            raise bad("Tipo de acción humana no permitido")
        fields = {k: text(data, k, 2000) for k in ("instructions", "expected_result", "evidence_required")}
        block_id = data.get("block_id")
        if block_id is not None and not isinstance(block_id, str):
            raise bad("Bloque desconocido")
        aid = uuid.uuid4().hex

        def insert(conn):
            row = self._mission(conn, mid)
            plan = json.loads(row["plan"])
            if block_id is not None and block_id not in {b["id"] for b in plan["blocks"]}:
                raise bad("Bloque desconocido")
            conn.execute("INSERT INTO human_actions(id,mission_id,block_id,kind,instructions,expected_result,"
                         "evidence_required,requested_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                         (aid, mid, block_id, data["kind"], fields["instructions"], fields["expected_result"],
                          fields["evidence_required"], by, time.time()))
        if c is not None:
            insert(c)
        else:
            with self.store.db() as conn:
                insert(conn)
        return {"id": aid}

    def resolve_action(self, aid, data):
        """Admin only. merge_approval resolution is the human acceptance record; nothing
        merges or deploys here."""
        status = data.get("status")
        if status not in ("completed", "rejected"):
            raise bad("status debe ser completed o rejected")
        note = text(data, "note", 2000, required=False)
        evidence = text(data, "evidence_ref", 500, required=False)
        now = time.time()
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT * FROM human_actions WHERE id=?", (aid,)).fetchone()
            if not row:
                raise AuthorityError(404, "Acción no encontrada")
            if row["status"] != "pending":
                raise AuthorityError(409, "La acción ya fue resuelta")
            c.execute("UPDATE human_actions SET status=?,resolved_at=?,resolution_note=?,evidence_ref=? WHERE id=?",
                      (status, now, note, evidence, aid))
            if row["kind"] == "merge_approval":
                c.execute("UPDATE missions SET status=?,updated_at=? WHERE id=? AND status='awaiting_human_approval'",
                          ("human_approved" if status == "completed" else "human_rejected", now, row["mission_id"]))
        return {"ok": True}

    # ---- activity and capacity input ------------------------------------------------
    def register_collector(self, data):
        cid = ident(data.get("id"), "collector.id", KEY)
        if data.get("agent") not in AGENTS:
            raise bad("agent debe ser codex o claude")
        description = text(data, "description", 300)
        with self.store.db() as c:
            c.execute("INSERT OR REPLACE INTO activity_collectors(id,agent,description,created_at) VALUES(?,?,?,?)",
                      (cid, data["agent"], description, time.time()))
        return {"id": cid}

    def remove_collector(self, cid):
        with self.store.db() as c:
            if not c.execute("DELETE FROM activity_collectors WHERE id=?", (cid,)).rowcount:
                raise AuthorityError(404, "Colector no encontrado")
            c.execute("DELETE FROM activity_reports WHERE collector=?", (cid,))
            c.execute("DELETE FROM activity_sessions WHERE collector=?", (cid,))
        return {"ok": True}

    @staticmethod
    def _newer(observed, existing):
        """Order by known observation only. An untimed stored report is bounded above by
        its receipt time (it was observed no later than that), never by a guessed clock."""
        if existing is None:
            return True
        if observed is None:
            return False
        upper = existing["observed_at"] if existing["observed_at"] is not None else existing["received_at"]
        return observed > upper

    def report_activity(self, data):
        """Manual activity from a registered collector. Collector-level reports (no
        session) carry the collector heartbeat and idle evidence; each wrapped session
        has its own row (busy heartbeats, then ended), so concurrent sessions never
        overwrite each other. Out-of-order idle/ended reports are ignored; a busy report
        is always conservatively applied (except to resurrect an ended session).
        Automatic work of this supervisor is represented by mission leases only."""
        bounded(data)
        if set(data) - {"collector", "agent", "state", "session", "last_active_at", "observed_at"}:
            raise bad("Campos no permitidos")
        cid = ident(data.get("collector"), "collector", KEY)
        state, session = data.get("state"), data.get("session")
        if not member(state, ("busy", "idle", "ended")):
            raise bad("state debe ser busy, idle o ended")
        if session is not None:
            ident(session, "session", KEY)
        if (state == "ended" and session is None) or (state == "idle" and session is not None):
            raise bad("ended requiere session; idle es un reporte del colector sin session")
        now = time.time()
        last = timestamp(data.get("last_active_at"), now, "last_active_at")
        observed = timestamp(data.get("observed_at"), now, "observed_at")
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT agent FROM activity_collectors WHERE id=?", (cid,)).fetchone()
            if not row:
                raise AuthorityError(403, "Colector no registrado por el administrador")
            if row[0] != data.get("agent"):
                raise AuthorityError(403, "El colector está registrado para otro agente")
            if state == "busy":
                # Owner priority: running automatic missions yield at the next safe checkpoint.
                c.execute("UPDATE missions SET yield_requested=1 WHERE status='running'")
            c.execute("DELETE FROM activity_sessions WHERE state='ended' AND received_at<?", (now - 7 * 86400,))
            if session is not None:
                existing = c.execute("SELECT * FROM activity_sessions WHERE collector=? AND session=?",
                                     (cid, session)).fetchone()
                newer = self._newer(observed, existing)
                if not newer and not (state == "busy" and existing["state"] == "busy"):
                    return {"ok": True, "ignored": "out_of_order"}
                if not newer:  # Busy heartbeat without a newer observation: refresh receipt only.
                    c.execute("UPDATE activity_sessions SET received_at=? WHERE collector=? AND session=?",
                              (now, cid, session))
                    return {"ok": True}
                c.execute("INSERT OR REPLACE INTO activity_sessions(collector,session,agent,state,observed_at,"
                          "received_at,started_received_at) VALUES(?,?,?,?,?,?,?)",
                          (cid, session, row[0], state, observed, now, existing["started_received_at"] if existing else now))
                return {"ok": True}
            existing = c.execute("SELECT * FROM activity_reports WHERE collector=?", (cid,)).fetchone()
            if not self._newer(observed, existing) and state != "busy":
                return {"ok": True, "ignored": "out_of_order"}
            busy_at = now if state == "busy" else (existing["last_busy_received_at"] if existing else None)
            if existing and existing["last_active_at"] is not None and (last is None or last < existing["last_active_at"]):
                last = existing["last_active_at"]  # Last activity never moves backwards.
            c.execute("INSERT OR REPLACE INTO activity_reports(collector,agent,state,session,last_active_at,observed_at,"
                      "received_at,last_busy_received_at) VALUES(?,?,?,?,?,?,?,?)",
                      (cid, row[0], state, None, last, observed, now, busy_at))
        return {"ok": True}

    def report_capacity(self, data, allow_dispatch=False):
        """Only structured provider reports. observed_at stays null when unknown; the
        ingestion time is recorded separately and never substituted for it. The
        supervisor may link a report to the ForgeLink dispatch grant of the live call
        that produced it (dispatch_id): the observation then lies between that grant
        and this receipt, both on the server clock."""
        bounded(data)
        if set(data) - {"provider", "source", "observed_at", "windows", "dispatch_id", "report_id"}:
            raise bad("Campos no permitidos")
        provider = ident(data.get("provider"), "provider", PROVIDER)
        source = ident(data.get("source"), "source", KEY)
        now = time.time()
        observed = timestamp(data.get("observed_at"), now, "observed_at")
        dispatch_id = data.get("dispatch_id")
        if dispatch_id is not None and (not allow_dispatch or type(dispatch_id) is not int or not 1 <= dispatch_id <= 10**12):
            raise bad("dispatch_id inválido o no permitido para esta credencial")
        report_id = data.get("report_id")
        if report_id is not None:
            ident(report_id, "report_id", KEY)
        if dispatch_id is not None and report_id is not None:
            raise bad("Usa dispatch_id o report_id, no ambos")
        # Immutable identity: a live report is scoped by its authenticated grant (one
        # provider call); other reports may carry a client report_id. Without either the
        # report is an anonymous historic import (no idempotency, no acknowledgment proof).
        report_key = (f"dispatch:{dispatch_id}" if dispatch_id is not None
                      else f"report:{report_id}" if report_id is not None else None)
        windows = data.get("windows")
        if not isinstance(windows, list) or not 1 <= len(windows) <= 8:
            raise bad("windows debe contener entre 1 y 8 ventanas")
        names = [w.get("window") if isinstance(w, dict) else None for w in windows]
        if any(not member(n, WINDOWS) for n in names) or len(set(names)) != len(names):
            raise bad("Ventanas desconocidas o duplicadas")
        rows = []
        for window in windows:
            if not isinstance(window, dict) or set(window) - {"window", "status", "resets_at", "remaining_percent"}:
                raise bad("Ventana inválida")
            if not member(window.get("window"), WINDOWS) or not member(window.get("status"), WINDOW_STATUS):
                raise bad("Ventana o estado desconocido")
            reset = window.get("resets_at")
            if reset is not None and (isinstance(reset, bool) or not isinstance(reset, (int, float))
                                      or not 0 <= reset < 253402300800):
                raise bad("resets_at inválido")
            remaining = window.get("remaining_percent")
            if remaining is not None and (isinstance(remaining, bool) or not isinstance(remaining, (int, float))
                                          or not 0 <= remaining <= 100):
                raise bad("remaining_percent debe estar entre 0 y 100")
            rows.append((provider, source, window["window"], window["status"],
                         None if reset is None else float(reset),
                         None if remaining is None else float(remaining), observed, now, dispatch_id, report_key))
        canonical = {"provider": provider, "source": source, "observed_at": observed, "dispatch_id": dispatch_id,
                     "windows": sorted(([r[2], r[3], r[4], r[5]] for r in rows), key=lambda w: w[0])}
        content_hash = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")  # Serializes concurrent retries of the same report.
            if report_key is not None:
                seen = c.execute("SELECT * FROM capacity_receipts WHERE report_key=?", (report_key,)).fetchone()
                if seen:
                    if seen["content_hash"] != content_hash:
                        raise AuthorityError(409, "El mismo report_key ya existe con contenido distinto")
                    # Replay after a lost acknowledgment: first receipt bound is kept, no new rows.
                    return {"ok": True, "duplicate": True, "report_key": report_key,
                            "content_hash": content_hash, "received_at": seen["received_at"]}
            if dispatch_id is not None:
                grant = c.execute("SELECT provider FROM dispatch_log WHERE id=?", (dispatch_id,)).fetchone()
                if not grant or grant[0] != provider:
                    raise AuthorityError(409, "dispatch_id no corresponde a una llamada de ese proveedor")
            if report_key is not None:
                c.execute("INSERT INTO capacity_receipts(report_key,provider,content_hash,received_at) VALUES(?,?,?,?)",
                          (report_key, provider, content_hash, now))
            c.executemany("INSERT INTO capacity_reports(provider,source,window,status,resets_at,remaining_percent,"
                          "observed_at,received_at,dispatch_id,report_key) VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
        return {"ok": True, "duplicate": False, "report_key": report_key, "content_hash": content_hash,
                "received_at": now}

    def capacity_report_status(self, data):
        """Exact acknowledgment proof for one keyed report: was it received with this
        content, are its rejections superseded by strictly later allowed evidence, and is
        an explicit operator probe (granted after its receipt) available?"""
        bounded(data)
        key = data.get("report_key")
        if not isinstance(key, str) or not re.fullmatch(r"(dispatch:[0-9]{1,13}|report:" + KEY.pattern[:-2] + r")\Z", key):
            raise bad("report_key inválido")
        with self.store.db() as c:
            seen = c.execute("SELECT * FROM capacity_receipts WHERE report_key=?", (key,)).fetchone()
            if not seen:
                return {"known": False}
            rows = {r["window"]: dict(r) for r in self._evidence(c, seen["provider"]) if r["report_key"] == key}
            rejected = [r for r in rows.values() if r["status"] == "rejected"]
            active = self._active_rejections(c, seen["provider"])
            probe = c.execute("SELECT id FROM provider_probes WHERE provider=? AND granted_at>? AND consumed_at IS NULL",
                              (seen["provider"], seen["received_at"])).fetchone()
            return {"known": True, "provider": seen["provider"], "content_hash": seen["content_hash"],
                    "received_at": seen["received_at"], "rejected_windows": sorted(r["window"] for r in rejected),
                    "superseded": bool(rejected) and not any(r["id"] in {a["id"] for a in active} for r in rejected),
                    "probe_available": probe is not None}

    def grant_probe(self, provider):
        """One explicit dispatch after a provider-reported reset; never automatic."""
        ident(provider, "provider", PROVIDER)
        with self.store.db() as c:
            c.execute("INSERT INTO provider_probes(provider,granted_at) VALUES(?,?)", (provider, time.time()))
        return {"ok": True}

    # ---- gates ------------------------------------------------------------------------
    def activity_gate(self, c, now, settings):
        reasons, detail = [], {}
        stale = settings["activity_stale_seconds"]
        idle_needed = settings["manual_idle_minutes"] * 60
        for agent in AGENTS:
            collectors = c.execute("SELECT id FROM activity_collectors WHERE agent=?", (agent,)).fetchall()
            state = "idle"
            if not collectors:
                state = "unknown"
                reasons.append(agent + ": no hay cobertura de actividad configurada (desconocido)")
            for (cid,) in collectors:
                problem = None
                r = c.execute("SELECT * FROM activity_reports WHERE collector=?", (cid,)).fetchone()
                sessions = c.execute("SELECT * FROM activity_sessions WHERE collector=?", (cid,)).fetchall()
                for s in sessions:
                    if s["state"] != "busy":
                        continue
                    if s["observed_at"] is None or now - s["received_at"] > stale or now - s["observed_at"] > stale:
                        problem = problem or ("unknown", f"{agent}: sesión manual {s['session']} sin heartbeat reciente "
                                                         "(desconocido)")
                    else:
                        problem = ("busy", f"{agent}: sesión manual activa {s['session']} ({cid})")
                if problem and problem[0] == "busy":
                    pass
                elif not r:
                    problem = ("unknown", f"{agent}: el colector {cid} no ha reportado (desconocido)")
                elif r["observed_at"] is None:
                    problem = ("unknown", f"{agent}: el reporte de {cid} no tiene hora de observación (desconocido)")
                elif now - r["received_at"] > stale or now - r["observed_at"] > stale:
                    problem = ("unknown", f"{agent}: observación de {cid} caducada (desconocido)")
                elif r["state"] == "busy":
                    problem = ("busy", f"{agent}: trabajo manual en curso ({cid})")
                elif not problem:
                    marks = [t for t in (r["last_active_at"], r["last_busy_received_at"]) if t is not None]
                    # An ended session's true end is no later than its receipt.
                    marks += [s["observed_at"] if s["observed_at"] is not None else s["received_at"] for s in sessions]
                    if r["last_active_at"] is None and not sessions:
                        problem = ("unknown", f"{agent}: {cid} no conoce la última actividad manual (desconocido)")
                    elif now - max(marks) < idle_needed:
                        problem = ("recent", f"{agent}: actividad manual hace menos de "
                                             f"{settings['manual_idle_minutes']} min")
                if problem:
                    reasons.append(problem[1])
                    rank = {"idle": 0, "recent": 1, "unknown": 2, "busy": 3}
                    state = max(state, problem[0], key=rank.get)
            detail[agent] = state
        return not reasons, reasons, detail

    @staticmethod
    def _evidence(c, provider):
        rows = [dict(r) for r in c.execute(
            "SELECT cr.*, d.at AS dispatch_at FROM capacity_reports cr LEFT JOIN dispatch_log d ON d.id=cr.dispatch_id "
            "WHERE cr.provider=? ORDER BY cr.id", (provider,))]
        for r in rows:
            r["lower"] = r["observed_at"] if r["observed_at"] is not None else r["dispatch_at"]
            r["upper"] = r["observed_at"] if r["observed_at"] is not None else r["received_at"]
        return rows

    def _active_rejections(self, c, provider, rows=None):
        """A rejection is active until an allowed report of the same window (any window
        for an "unreported" rejection) has a lower bound strictly after its upper bound."""
        rows = self._evidence(c, provider) if rows is None else rows
        allowed = {}
        for r in rows:
            if r["status"] != "rejected" and r["lower"] is not None:
                allowed[r["window"]] = max(allowed.get(r["window"], r["lower"]), r["lower"])
        any_allowed = max(allowed.values(), default=None)
        active = []
        for r in rows:
            if r["status"] != "rejected":
                continue
            later = any_allowed if r["window"] == UNREPORTED else allowed.get(r["window"])
            if not (later is not None and later > r["upper"]):
                active.append(r)
        return active

    def capacity_gate(self, c, now, settings, provider, exclude_mission=None):
        """Order by evidence bounds, never by arrival order or receipt-as-observation.

        lower bound: observed_at, else the server time of the linked dispatch grant, else
                     unknown (untimed history can never be positive current evidence);
        upper bound: observed_at, else the receipt time (it was observed no later).
        A rejection stays active until an allowed report of the same window has a lower
        bound strictly after the rejection's upper bound. Reset times never clear it."""
        reasons, basis = [], None
        rows = self._evidence(c, provider)
        windows = {}
        for r in rows:
            windows.setdefault(r["window"], []).append(r)
        active = self._active_rejections(c, provider, rows)
        active_ids = {r["id"] for r in active}
        fresh, view = [], {}
        for name, items in windows.items():
            rejections = [r for r in items if r["id"] in active_ids]
            timed = [r for r in items if r["lower"] is not None]
            latest = max(timed, key=lambda r: (r["lower"], r["id"])) if timed else None
            if (latest and not rejections and latest["status"] != "rejected" and latest["remaining_percent"] is not None
                    and latest["resets_at"] is not None and latest["resets_at"] > now
                    and now - latest["lower"] <= settings["capacity_max_age_seconds"]):
                fresh.append(latest)
            shown = latest or items[-1]
            view[name] = {"active_rejection": bool(rejections), "status": shown["status"],
                          "resets_at": shown["resets_at"], "remaining_percent": shown["remaining_percent"],
                          "observed_at": shown["observed_at"], "received_at": shown["received_at"],
                          "dispatch_id": shown["dispatch_id"], "source": shown["source"],
                          "timed": shown["lower"] is not None}
        probe = None
        if active:
            since = max(r["received_at"] for r in active)
            probe = c.execute("SELECT id FROM provider_probes WHERE provider=? AND granted_at>? AND consumed_at IS NULL "
                              "ORDER BY id LIMIT 1", (provider, since)).fetchone()
            if not probe:
                for r in active:
                    reasons.append(f"{provider}: ventana {r['window']} rechazada por el proveedor (reset "
                                   f"{'desconocido' if r['resets_at'] is None else int(r['resets_at'])}); "
                                   "requiere evidencia viva posterior o sonda explícita del operador")
            elif any(r["resets_at"] is None or r["resets_at"] > now for r in active):
                reasons.append(f"{provider}: el reset reportado aún no llegó o es desconocido; sin sonda")
        reserve = settings["reserve_percent"].get(provider)
        latest = view
        for r in fresh:
            if r["remaining_percent"] <= (reserve or 0):
                reasons.append(f"{provider}: restante reportado {r['remaining_percent']}% en {r['window']} "
                               f"no supera la reserva {reserve or 0}%")
        if {r["window"] for r in fresh} & SHORT_WINDOWS and {r["window"] for r in fresh} & LONG_WINDOWS:
            basis = "reported_remaining" + ("_above_reserve" if reserve is not None else "")
        else:
            cap = settings["operational_caps"].get(provider)
            if not cap:
                reasons.append(f"{provider}: capacidad restante no reportada en ventanas corta y larga y sin "
                               "límite operativo configurado (desconocido)")
            else:
                basis = "operational_cap_not_guaranteed_quota_reserve"
                used = c.execute("SELECT COUNT(*) FROM dispatch_log WHERE provider=? AND at>?",
                                 (provider, now - 86400)).fetchone()[0]
                if used >= cap["max_dispatches_per_24h"]:
                    reasons.append(f"{provider}: límite operativo de {cap['max_dispatches_per_24h']} llamadas/24h alcanzado")
                running = sum(1 for r in c.execute("SELECT id, providers FROM missions WHERE status='running'")
                              if r["id"] != exclude_mission and provider in json.loads(r["providers"]))
                if running >= cap["max_active_missions"]:
                    reasons.append(f"{provider}: límite operativo de misiones activas alcanzado")
        return not reasons, reasons, {"basis": basis, "probe": probe[0] if probe and not reasons else None,
                                      "windows": latest}

    # ---- executability ----------------------------------------------------------------
    def runnable(self, c, row):
        plan = json.loads(row["plan"])
        by_id = {b["id"]: b for b in plan["blocks"]}
        blocks = {r["block_id"]: dict(r) for r in c.execute("SELECT * FROM mission_blocks WHERE mission_id=?", (row["id"],))}
        actions = c.execute("SELECT block_id FROM human_actions WHERE mission_id=? AND status='pending' "
                            "AND kind!='merge_approval'", (row["id"],)).fetchall()
        held = {a[0] for a in actions}
        out = []
        for key in by_id:
            state = blocks[key]
            if state["status"] in TERMINAL_BLOCK or state["status"] == "blocked":
                continue
            ups = ancestors(key, by_id)
            if None in held or ups & held:
                continue  # A pending human action holds only its dependents.
            if any(blocks[u]["status"] in ("max_rounds_reached", "blocked") for u in ups):
                continue
            out.append(key)
        integration = blocks["integration"]
        if (not out and not held and all(blocks[k]["status"] == "technical_approved" for k in by_id)
                and integration["status"] not in TERMINAL_BLOCK | {"blocked"}):
            out.append("integration")
        return out

    def held_blocks(self, c, row):
        """Blocks whose dispatch is held by a pending human action on an ancestor."""
        plan = json.loads(row["plan"])
        by_id = {b["id"]: b for b in plan["blocks"]}
        held = {a[0] for a in c.execute("SELECT block_id FROM human_actions WHERE mission_id=? AND status='pending' "
                                        "AND kind!='merge_approval'", (row["id"],))}
        if not held:
            return set()
        if None in held:
            return set(by_id) | {"integration"}
        return {k for k in by_id if ancestors(k, by_id) & held} | {"integration"}

    def executable(self, c, row):
        if row["status"] != "idle" or not row["authorized"] or row["authorized_version"] != row["version"] \
                or row["cancelled_at"]:
            return []
        objective = c.execute("SELECT status FROM objectives WHERE id=?", (row["objective_id"],)).fetchone()
        if not objective or objective[0] != "active":
            return []
        if multi_agent_roadmap.hold_reasons(c, row["id"]):
            return []  # GitHub requirements or plan moved since the owner reviewed them.
        return self.runnable(c, row)

    # ---- supervisor -------------------------------------------------------------------
    def _mission(self, c, mid):
        row = c.execute("SELECT * FROM missions WHERE id=?", (mid,)).fetchone()
        if not row:
            raise AuthorityError(404, "Misión no encontrada")
        return row

    def _expire(self, c, now):
        # A clock running out does not prove the executor died: never requeue.
        c.execute("UPDATE missions SET status='recovery_required',updated_at=? WHERE status='running' "
                  "AND lease_expires<?", (now, now))

    def _claimed(self, c, mid, data, now):
        """Validate the fencing generation and token of the current claim."""
        generation = integer(data, "generation", 1, 10**9)
        token = data.get("token")
        if not isinstance(token, str) or not 20 <= len(token) <= 200:
            raise AuthorityError(409, "Lease inválido")
        self._expire(c, now)
        row = self._mission(c, mid)
        if row["claim_generation"] != generation or not row["claim_token_hash"] \
                or not hmac.compare_digest(row["claim_token_hash"], token_digest(token)):
            raise AuthorityError(409, "Lease obsoleto: otra generación es la vigente o ya se liberó")
        if row["status"] == "recovery_required":
            raise AuthorityError(409, "Lease vencido: recovery_required; se requiere recuperación explícita")
        if row["status"] != "running":
            raise AuthorityError(409, "La misión no está en ejecución")
        return row

    def stop_reasons(self, c, row, data=None):
        reasons = []
        if row["cancelled_at"]:
            reasons.append("misión cancelada")
        if not row["authorized"] or row["authorized_version"] != row["version"]:
            reasons.append("autorización revocada o no vigente para esta versión")
        if data is not None and data.get("version") != row["version"]:
            reasons.append("el plan cambió; el claim anterior quedó invalidado")
        if data is not None and "plan_hash" in data and data["plan_hash"] != row["plan_hash"]:
            reasons.append("plan_hash no coincide")
        objective = c.execute("SELECT status FROM objectives WHERE id=?", (row["objective_id"],)).fetchone()
        if objective[0] != "active":
            reasons.append("objetivo no activo")
        if row["yield_requested"]:
            reasons.append("trabajo manual del propietario: ceder en un checkpoint seguro")
        reasons += ["roadmap GitHub: " + r for r in multi_agent_roadmap.hold_reasons(c, row["id"])]
        return reasons

    def _checkout_target(self, c, mid, project):
        row = self._mission(c, mid)
        if row["project"] != project:
            raise AuthorityError(403, "El proyecto no coincide con la misión")
        if row["cancelled_at"] or row["status"] in ("cancelled", "human_approved"):
            raise AuthorityError(409, "La misión está cerrada")
        if not multi_agent_roadmap._has_table(c, "agent_mission_roadmap_links"):
            raise AuthorityError(409, "La misión requiere un vínculo vigente al roadmap")
        link = c.execute("SELECT chat_mission_id FROM agent_mission_roadmap_links WHERE authority_mission_id=?",
                         (mid,)).fetchone()
        if not link:
            raise AuthorityError(409, "La misión requiere un vínculo vigente al roadmap")
        state = multi_agent_roadmap.reconcile(c, link[0])
        repository = state.get("plan_repository")
        if state["hold"] or not repository or not state.get("evidence_hash"):
            raise AuthorityError(409, "La identidad del repositorio requiere revalidación")
        try:
            evidence = multi_agent_roadmap.load_snapshot(c, link[0])
        except multi_agent_roadmap.RoadmapError:
            raise AuthorityError(409, "La evidencia del roadmap no pudo verificarse") from None
        if evidence is None or evidence["snapshot_hash"] != state["evidence_hash"]:
            raise AuthorityError(409, "La evidencia del roadmap cambió")
        return {"project": project, "version": row["version"], "plan_hash": row["plan_hash"],
                "snapshot_hash": state["evidence_hash"], "repository": repository.lower()}

    def checkout_target(self, mid, data):
        project = ident(data.get("project"), "project")
        with self.store.db() as c:
            c.execute("BEGIN")
            target = self._checkout_target(c, mid, project)
            return {**target, "plan": json.loads(self._mission(c, mid)["plan"])}

    def checkout_receipt(self, mid, data):
        project = ident(data.get("project"), "project")
        version = integer(data, "version", 1, 10**9)
        head = data.get("head")
        if not isinstance(head, str) or not SHA1.fullmatch(head):
            raise bad("El recibo necesita un HEAD completo")
        if not valid_repo(data.get("repository")):
            raise bad("El recibo necesita un repositorio GitHub válido")
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            if deployment_maintenance.fenced(c):
                raise AuthorityError(503, "Observación aplazada durante el mantenimiento")
            now = time.time()
            observed = timestamp(data.get("observed_at"), now, "observed_at", required=True)
            if observed > now + 30 or observed <= now - CHECKOUT_RECEIPT_TTL_SECONDS:
                raise bad("La observación de checkout no está vigente")
            target = self._checkout_target(c, mid, project)
            received = {"project": project, "version": version, "plan_hash": data.get("plan_hash"),
                        "snapshot_hash": data.get("snapshot_hash"), "repository": data["repository"].lower()}
            if received != target:
                raise AuthorityError(409, "El recibo no coincide con el plan y la evidencia vigentes")
            create_checkout_receipts_schema(c)
            previous = c.execute("""
                SELECT * FROM roadmap_checkout_receipts WHERE mission_id=? ORDER BY observed_at DESC LIMIT 1
            """, (mid,)).fetchone()
            if previous and observed <= previous["observed_at"]:
                if (observed == previous["observed_at"] and head == previous["head"]
                        and previous["invalidated_at"] is None
                        and all(previous[key] == value for key, value in target.items())):
                    return dict(previous)
                raise AuthorityError(409, "El recibo es anterior o contradice una observación existente")
            receipt = {"mission_id": mid, **target, "head": head, "observed_at": observed, "received_at": now,
                       "expires_at": min(now, observed) + CHECKOUT_RECEIPT_TTL_SECONDS, "invalidated_at": None}
            c.execute("""
                INSERT INTO roadmap_checkout_receipts
                  (mission_id, project, version, plan_hash, snapshot_hash, repository, head,
                   observed_at, received_at, expires_at, invalidated_at)
                VALUES (:mission_id, :project, :version, :plan_hash, :snapshot_hash, :repository, :head,
                        :observed_at, :received_at, :expires_at, :invalidated_at)
            """, receipt)
            return receipt

    def poll(self, projects):
        projects = self._projects(projects)
        now = time.time()
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c, now)
            return self._overview(c, now, projects)

    def _projects(self, projects):
        if not isinstance(projects, list) or not 1 <= len(projects) <= 64:
            raise bad("projects debe listar los proyectos con política local")
        return {ident(p, "project") for p in projects}

    def _overview(self, c, now, projects=None):
        settings = self.settings(c)
        ok, reasons, detail = self.activity_gate(c, now, settings)
        missions = []
        for row in c.execute("SELECT * FROM missions ORDER BY priority DESC, created_at"):
            if projects is not None and row["project"] not in projects:
                continue
            mission = {"id": row["id"], "project": row["project"], "status": row["status"],
                       "version": row["version"], "plan_hash": row["plan_hash"],
                       "authorized": bool(row["authorized"] and row["authorized_version"] == row["version"]),
                       "runnable_blocks": self.executable(c, row)}
            if projects is not None and row["status"] in ("idle", "running") and not row["cancelled_at"]:
                roadmap = multi_agent_roadmap.authority_roadmap(c, row["id"])
                if roadmap and roadmap["checkout_pending"] and not roadmap["hold"]:
                    mission["checkout_pending"] = True
            missions.append(mission)
        providers = sorted({p for row in c.execute("SELECT providers FROM missions") for p in json.loads(row[0])})
        capacity = {}
        for provider in providers:
            p_ok, p_reasons, p_detail = self.capacity_gate(c, now, settings, provider)
            capacity[provider] = {"ok": p_ok, "reasons": p_reasons, **p_detail}
        return {"settings": settings, "activity": {"ok": ok, "reasons": reasons, "agents": detail},
                "capacity": capacity, "missions": missions}

    def claim(self, data):
        bounded(data)
        executor = ident(data.get("executor"), "executor", KEY)
        projects = self._projects(data.get("projects"))
        now = time.time()
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            if deployment_maintenance.fenced(c):
                return {"mission": None, "reasons": ["mantenimiento de despliegue"]}
            self._expire(c, now)
            settings = self.settings(c)
            candidates = []
            for row in c.execute("SELECT m.* FROM missions m JOIN objectives o ON o.id=m.objective_id "
                                 "ORDER BY m.priority DESC, o.priority DESC, m.created_at"):
                if row["project"] in projects and self.executable(c, row):
                    candidates.append(row)
            if not candidates:
                return {"mission": None, "reasons": ["no hay misión autorizada ejecutable"]}
            running = c.execute("SELECT COUNT(*) FROM missions WHERE status IN ('running','recovery_required')").fetchone()[0]
            if running >= settings["max_running_missions"]:
                return {"mission": None, "reasons": ["ya hay una ejecución automática activa o pendiente de recuperación"]}
            ok, reasons, _ = self.activity_gate(c, now, settings)
            if not ok:
                return {"mission": None, "reasons": reasons}
            blocked = []
            for row in candidates:
                problems = []
                for provider in json.loads(row["providers"]):
                    p_ok, p_reasons, _ = self.capacity_gate(c, now, settings, provider, row["id"])
                    problems += p_reasons
                if problems:
                    blocked += [row["id"] + ": " + p for p in problems]
                    continue
                token = secrets.token_urlsafe(32)
                generation = row["claim_generation"] + 1
                c.execute("UPDATE missions SET status='running',claim_generation=?,claim_token_hash=?,claim_executor=?,"
                          "lease_expires=?,heartbeat_at=?,yield_requested=0,updated_at=? WHERE id=?",
                          (generation, token_digest(token), executor, now + settings["lease_seconds"], now, now, row["id"]))
                blocks = {r["block_id"]: {k: r[k] for k in ("rounds_used", "status", "phase", "checkpoint")}
                          for r in c.execute("SELECT * FROM mission_blocks WHERE mission_id=?", (row["id"],))}
                return {"mission": {"id": row["id"], "project": row["project"], "version": row["version"],
                                    "plan_hash": row["plan_hash"], "plan": json.loads(row["plan"]),
                                    "generation": generation, "token": token, "blocks": blocks,
                                    "lease_seconds": settings["lease_seconds"], "max_rounds": MAX_ROUNDS}}
            return {"mission": None, "reasons": blocked}

    def dispatch(self, mid, data):
        """Revalidate immediately before one controller execution; record rounds first."""
        bounded(data)
        now = time.time()
        block_id = data.get("block_id")
        if not isinstance(block_id, str):
            raise bad("Bloque desconocido")
        kind = data.get("kind")
        if not member(kind, ("developer", "reviewer", "verifier")):
            raise bad("kind inválido")
        run_id = ident(data.get("run_id"), "run_id", KEY)
        round_number = integer(data, "round", 1, 10, 1)
        provider = data.get("provider")
        if kind != "verifier":
            ident(provider, "provider", PROVIDER)
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = self._claimed(c, mid, data, now)
            plan = json.loads(row["plan"])
            if block_id not in {b["id"] for b in plan["blocks"]} | {"integration"}:
                raise bad("Bloque desconocido")
            reasons = self.stop_reasons(c, row, data)
            if "plan_hash" not in data:
                reasons.append("plan_hash requerido")
            if block_id in self.held_blocks(c, row):
                reasons.append(block_id + ": depende de una acción humana pendiente")
            state = c.execute("SELECT * FROM mission_blocks WHERE mission_id=? AND block_id=?", (mid, block_id)).fetchone()
            if state["status"] in TERMINAL_BLOCK:
                reasons.append(block_id + ": bloque terminado (" + state["status"] + ")")
            settings = self.settings(c)
            probe = None
            if kind != "verifier":
                if provider not in json.loads(row["providers"]):
                    raise bad("Proveedor fuera del plan")
                ok, more, _ = self.activity_gate(c, now, settings)
                reasons += more
                ok, more, detail = self.capacity_gate(c, now, settings, provider, mid)
                reasons += more
                probe = detail["probe"]
            if kind == "developer" and not reasons:
                key = f"{run_id}:{round_number}"
                if state["round_key"] != key:
                    if state["rounds_used"] >= MAX_ROUNDS:
                        c.execute("UPDATE mission_blocks SET status='max_rounds_reached',phase='done',updated_at=? "
                                  "WHERE mission_id=? AND block_id=?", (now, mid, block_id))
                        reasons.append(f"{block_id}: máximo de {MAX_ROUNDS} rondas alcanzado")
                    else:
                        c.execute("UPDATE mission_blocks SET rounds_used=rounds_used+1,round_key=?,status='running',"
                                  "phase='develop',updated_at=? WHERE mission_id=? AND block_id=?",
                                  (key, now, mid, block_id))
            if reasons:
                # Commit the max-rounds marker, but refuse the dispatch.
                c.commit()
                raise AuthorityError(409, "Despacho rechazado: " + "; ".join(reasons), reasons)
            if probe:
                c.execute("UPDATE provider_probes SET consumed_at=?,mission_id=? WHERE id=?", (now, mid, probe))
            dispatch_id = None
            if kind != "verifier":
                # Linearization point: this commit is the grant. Revocations, cancellations
                # or manual-busy reports committed before it refuse the call; those committed
                # after it reach the executor through its next heartbeat/dispatch.
                dispatch_id = c.execute(
                    "INSERT INTO dispatch_log(mission_id,block_id,generation,kind,provider,round,at,probe_id) "
                    "VALUES(?,?,?,?,?,?,?,?)", (mid, block_id, row["claim_generation"], kind, provider,
                                                round_number, now, probe)).lastrowid
            c.execute("UPDATE missions SET lease_expires=?,heartbeat_at=? WHERE id=?",
                      (now + settings["lease_seconds"], now, mid))
            used = c.execute("SELECT rounds_used FROM mission_blocks WHERE mission_id=? AND block_id=?",
                             (mid, block_id)).fetchone()[0]
            return {"ok": True, "rounds_used": used, "dispatch_id": dispatch_id, "granted_at": now}

    def _sync_blocks(self, c, row, blocks, now):
        if blocks is None:
            return
        plan = json.loads(row["plan"])
        known = {b["id"] for b in plan["blocks"]} | {"integration"}
        if not isinstance(blocks, dict) or len(blocks) > 65:
            raise bad("blocks inválido")
        for key, item in blocks.items():
            if key not in known or not isinstance(item, dict) or set(item) - {"status", "phase", "round", "checkpoint", "error"}:
                raise bad("Estado de bloque inválido")
            if not member(item.get("status"), BLOCK_STATUS) or not member(item.get("phase"), PHASES):
                raise bad("Estado o fase de bloque inválido")
            if item.get("round") is not None and (type(item["round"]) is not int or not 1 <= item["round"] <= MAX_ROUNDS + 1):
                raise bad("Ronda inválida")
            checkpoint = item.get("checkpoint")
            if checkpoint is not None and (not isinstance(checkpoint, str) or not SHA1.fullmatch(checkpoint)):
                raise bad("Checkpoint inválido")
            error = item.get("error")
            if error is not None:
                if not isinstance(error, str):
                    raise bad("Error inválido")
                error = "[redactado]" if SECRET.search(error) else error[:300]
            if item["status"] == "technical_approved" and not checkpoint:
                raise bad("Una aprobación técnica necesita checkpoint")
            current = c.execute("SELECT * FROM mission_blocks WHERE mission_id=? AND block_id=?", (row["id"], key)).fetchone()
            if current["status"] in TERMINAL_BLOCK:
                continue  # Monotonic: terminal outcomes never regress.
            c.execute("UPDATE mission_blocks SET status=?,phase=?,checkpoint=COALESCE(?,checkpoint),error=?,updated_at=? "
                      "WHERE mission_id=? AND block_id=?",
                      (item["status"], item["phase"], checkpoint, error, now, row["id"], key))

    @staticmethod
    def _checkpoint(value):
        if value is None:
            return None
        if not isinstance(value, dict) or set(value) - {"run_id", "state_sha256", "candidate", "packet_sha256", "phase"}:
            raise bad("Checkpoint inválido")
        if "run_id" in value:
            ident(value["run_id"], "run_id", KEY)
        for key, pattern in (("state_sha256", SHA256), ("packet_sha256", SHA256), ("candidate", SHA1)):
            if value.get(key) is not None and (not isinstance(value[key], str) or not pattern.fullmatch(value[key])):
                raise bad("Checkpoint inválido: " + key)
        if value.get("phase") is not None and value["phase"] not in ("running", "blocked", "interrupted",
                                                                     "awaiting_human_approval"):
            raise bad("Checkpoint inválido: phase")
        return value

    def heartbeat(self, mid, data):
        """Extend the lease, sync monotonic state and return stop signals."""
        bounded(data)
        checkpoint = self._checkpoint(data.get("checkpoint"))
        requests = data.get("human_action_requests") or []
        if not isinstance(requests, list) or len(requests) > 8:
            raise bad("Solicitudes inválidas")
        now = time.time()
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = self._claimed(c, mid, data, now)
            settings = self.settings(c)
            self._sync_blocks(c, row, data.get("blocks"), now)
            for request in requests:
                if not isinstance(request, dict):
                    raise bad("Solicitud inválida")
                self.request_action(mid, request, by="supervisor", c=c)
            if checkpoint:
                c.execute("UPDATE missions SET checkpoint=? WHERE id=?", (json.dumps(checkpoint), mid))
            c.execute("UPDATE missions SET lease_expires=?,heartbeat_at=? WHERE id=?",
                      (now + settings["lease_seconds"], now, mid))
            reasons = self.stop_reasons(c, row, data)
            return {"ok": True, "stop": bool(reasons), "reasons": reasons, "lease_seconds": settings["lease_seconds"]}

    def release(self, mid, data):
        bounded(data)
        outcome = data.get("outcome")
        if not member(outcome, OUTCOMES):
            raise bad("outcome inválido")
        checkpoint = self._checkpoint(data.get("checkpoint"))
        error = data.get("error")
        if error is not None and (not isinstance(error, str) or len(error) > 300 or SECRET.search(error)):
            raise bad("error inválido")
        now = time.time()
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = self._claimed(c, mid, data, now)
            self._sync_blocks(c, row, data.get("blocks"), now)
            if checkpoint:
                c.execute("UPDATE missions SET checkpoint=? WHERE id=?", (json.dumps(checkpoint), mid))
            status = "idle"
            if outcome == "awaiting_human_approval":
                states = {r["block_id"]: r["status"] for r in c.execute(
                    "SELECT block_id,status FROM mission_blocks WHERE mission_id=?", (mid,))}
                if (not checkpoint or not checkpoint.get("candidate") or not checkpoint.get("packet_sha256")
                        or any(s != "technical_approved" for s in states.values())):
                    raise AuthorityError(409, "Faltan aprobaciones técnicas o referencias del paquete")
                if [r for r in self.stop_reasons(c, row, data) if not r.startswith("trabajo manual")]:
                    raise AuthorityError(409, "La misión ya no está autorizada; el candidato queda solo local")
                status = "awaiting_human_approval"
                aid = uuid.uuid4().hex
                c.execute("INSERT INTO human_actions(id,mission_id,block_id,kind,instructions,expected_result,"
                          "evidence_required,requested_by,refs,created_at) VALUES(?,?,NULL,'merge_approval',?,?,?,"
                          "'supervisor',?,?)",
                          (aid, mid, "Revisar el paquete de aceptación local antes de integrar, publicar o desplegar.",
                           "Decisión humana explícita sobre el candidato técnico.",
                           "Revisión del candidato y del paquete por su hash.",
                           json.dumps({k: checkpoint[k] for k in ("candidate", "packet_sha256", "run_id")
                                       if k in checkpoint}), now))
            elif outcome in ("policy_rejected", "blocked"):
                status = "blocked"
            if row["cancelled_at"]:
                status = "cancelled"
            c.execute("UPDATE missions SET status=?,claim_token_hash=NULL,claim_executor=NULL,lease_expires=NULL,"
                      "yield_requested=0,error=?,updated_at=? WHERE id=?", (status, error, now, mid))
            return {"ok": True, "status": status}

    # ---- views ------------------------------------------------------------------------
    def mission_view(self, c, row, plan=False):
        out = {k: row[k] for k in ("id", "objective_id", "project", "title", "priority", "version", "plan_hash",
                                   "status", "authorized_version", "authorized_at", "cancelled_at",
                                   "claim_generation", "claim_executor", "lease_expires", "heartbeat_at", "error")}
        out["authorized"] = bool(row["authorized"] and row["authorized_version"] == row["version"])
        out["yield_requested"] = bool(row["yield_requested"])
        out["providers"] = json.loads(row["providers"])
        out["checkpoint"] = json.loads(row["checkpoint"])
        out["blocks"] = {r["block_id"]: {k: r[k] for k in ("rounds_used", "status", "phase", "checkpoint", "error")}
                         for r in c.execute("SELECT * FROM mission_blocks WHERE mission_id=?", (row["id"],))}
        out["human_actions"] = [dict(r, refs=json.loads(r["refs"])) for r in c.execute(
            "SELECT * FROM human_actions WHERE mission_id=? ORDER BY created_at", (row["id"],))]
        out["runnable_blocks"] = self.executable(c, row)
        declared = multi_agent_roadmap.displayed_repository(row["plan_hash"], row["plan"])
        if declared:
            out["repository"] = declared  # Declared by the contract; never "verified" here.
        hold = multi_agent_roadmap.hold_reasons(c, row["id"])
        if hold:
            out["roadmap_hold"] = hold
        if plan:
            out["plan"] = json.loads(row["plan"])
        return out

    def mission(self, mid):
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c, time.time())
            return self.mission_view(c, self._mission(c, mid), plan=True)

    def status(self):
        now = time.time()
        with self.store.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self._expire(c, now)
            out = self._overview(c, now)
            out["objectives"] = [dict(r) for r in c.execute("SELECT * FROM objectives ORDER BY priority DESC, created_at")]
            out["missions"] = [self.mission_view(c, r) for r in c.execute(
                "SELECT * FROM missions ORDER BY priority DESC, created_at")]
            out["collectors"] = [dict(r) for r in c.execute("SELECT * FROM activity_collectors ORDER BY id")]
            out["activity_reports"] = [dict(r) for r in c.execute("SELECT * FROM activity_reports ORDER BY collector")]
            out["activity_sessions"] = [dict(r) for r in c.execute(
                "SELECT * FROM activity_sessions ORDER BY collector, session")]
            out["automatic_work"] = [{"mission_id": r["id"], "executor": r["claim_executor"],
                                      "generation": r["claim_generation"], "heartbeat_at": r["heartbeat_at"]}
                                     for r in c.execute("SELECT * FROM missions WHERE status='running'")]
            return out
