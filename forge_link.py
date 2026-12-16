#!/usr/bin/env python3
"""Forge Link: private controller and outbound Windows/Linux worker. Python 3.11+."""
from __future__ import annotations

import argparse
import agent_settings
import codecs
import csv
import hashlib
import hmac
import http.client
import http.cookies
import ipaddress
import json
import math
import os
import platform
import queue
import re
import secrets
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import deployment_maintenance
from agent_events import EventConflict, EventInvalid, IDENTIFIER, create_schema, feed, record
import job_pool
import github_publication
import integration_gate
import review_gate
import missions
import multi_agent_roadmap
from multi_agent_agents import DIRECTORS, IDENTITIES as _IDS, WORKERS as AGENT_WORKERS, env_key
from missions import Authority, AuthorityError
from notifications import (ChannelUnavailable, NotificationInvalid, NotificationNotFound,
                           NotificationStore, create_schema as create_notifications_schema,
                           enqueue as enqueue_notification,
                           snapshot_targets)

ROOT = Path(__file__).resolve().parent
MAX_BODY = 1_000_000
MAX_JOB_PAYLOAD = 1_000_000  # UTF-8 bytes of one job payload
MAX_DISCARD = 65_536
MAX_LOG = 60_000
LEASE_SECONDS = 90
ONLINE_SECONDS = 20
TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}
VERSION = "0.3.0"
COMPUTE_MODES = ("auto", "cpu", "gpu")
TOOL = re.compile(r"[a-zA-Z0-9_.:-]{1,80}")
OBJECT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
EXIT_UNAUTHORIZED = 78  # EX_CONFIG: the credential was revoked or is wrong; retrying will not help.
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)  # Not available on Windows.


def supports_compute(node, typ, mode):
    """Explicit requests only go to workers that implement the compute protocol."""
    if mode == "auto":
        return True  # v0.1 jobs keep the tool's original default behavior.
    try:
        modes = json.loads(node["info"]).get("compute_modes", {})
    except (ValueError, AttributeError):
        return False
    return isinstance(modes, dict) and isinstance(modes.get(typ), list) and mode in modes[typ]


class Fault(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


class WorkerUnauthorized(Exception):
    """The controller rejected this worker's credential (HTTP 401)."""


class UnsafeData(RuntimeError):
    """A data path is a link, foreign-owned or shared; its message is safe to show."""


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def finite_float(text):
    """1e400 is valid JSON syntax but parses to infinity, which parse_constant never sees."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Número JSON fuera de rango")
    return value


def strict_json(raw):
    """Standard JSON only: NaN/Infinity would poison sorting and comparisons. The hooks
    apply at every nesting level. Huge integers stay exact; validators bound them."""
    def reject(name):
        raise ValueError("Constante JSON no permitida: " + name)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    return json.loads(raw, parse_constant=reject, parse_float=finite_float)


def secure_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())


def durable_replace(temporary, path):
    """Atomic rename that survives a power cut once this returns."""
    os.replace(temporary, path)
    if os.name != "nt":
        fd = os.open(Path(path).parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def read_json(path):
    return strict_json(Path(path).read_text(encoding="utf-8"))


def open_owned(path, flags, mode=0o600, kind=stat.S_ISREG):
    """Open without following a final symlink and require an object of the expected
    type owned by this user. Checks run on the descriptor, so the path cannot be
    swapped between the check and the use."""
    try:
        fd = os.open(path, flags | NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0), mode)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise UnsafeData("No se abrió " + str(path) + ": no puede ser un enlace simbólico ni un fichero especial. "
                         "No se modificó nada.") from exc
    st = os.fstat(fd)
    if os.name != "nt" and (not kind(st.st_mode) or st.st_uid != os.geteuid()):
        os.close(fd)
        raise UnsafeData(str(path) + " no es un fichero normal de este usuario. No se modificó nada.")
    return fd


def read_private_json(path):
    """Controller configuration holds credential hashes: never read it through a link."""
    fd = open_owned(path, os.O_RDONLY)
    with os.fdopen(fd, "rb") as f:
        return strict_json(f.read())


def lock_file(path, blocking=False):
    """Exclusive OS advisory lock held until the returned descriptor is closed."""
    fd = open_owned(path, os.O_RDWR | os.O_CREAT)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    except OSError:
        os.close(fd)
        raise
    return fd


def lock_instance(data):
    try:
        return lock_file(Path(data) / "controller.lock")
    except OSError:
        raise SystemExit("Otro controlador ya está usando " + str(data) + ". No se inició un segundo servidor.") from None


def update_config(data, change):
    """Read-modify-write controller.json atomically, serialized between CLI commands."""
    data = Path(data)
    private_directory(data)
    fd = lock_file(data / "config.lock", blocking=True)
    try:
        config = read_private_json(data / "controller.json")
        result = change(config)
        temporary = data / (".controller-" + uuid.uuid4().hex + ".tmp")
        try:
            secure_write(temporary, config)
            durable_replace(temporary, data / "controller.json")
        finally:
            temporary.unlink(missing_ok=True)
        return result
    finally:
        os.close(fd)


def private_directory(path, create=False):
    """The controller's data directory must be a real directory owned by this user
    with no group or other access: only then can nobody else swap the database,
    its WAL or the config between our checks and SQLite's own opens. A missing
    directory is created as 0700 when `create` is set (parents keep default
    permissions, like mkdir -p). An existing one is never chmod-ed, since it may be
    shared (for example a home directory); the command refuses instead."""
    path = Path(path)
    created = create and not os.path.lexists(path)
    if created:
        path.mkdir(parents=True, mode=0o700)
    if os.name == "nt":
        return
    fd = open_owned(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0), kind=stat.S_ISDIR)
    try:
        if created:
            os.fchmod(fd, 0o700)  # A restrictive umask may have removed owner bits.
        if stat.S_IMODE(os.fstat(fd).st_mode) & 0o077:
            raise UnsafeData(str(path) + " es accesible por otros usuarios y no se usará. No se modificó nada. "
                             "Si el directorio es exclusivo de Forge Link, ejecuta: chmod 700 " + str(path) +
                             " ; si es compartido, usa --data con un directorio nuevo.")
    finally:
        os.close(fd)


def protect_database(path):
    """Refuse a database or SQLite sidecar (WAL, SHM, rollback journal) that is a
    symlink, hard link, special file or another user's file, so SQLite never
    initializes or writes through it. Our own files are tightened to 0600 through a
    descriptor, never by path. sqlite3 itself still opens by path: with the
    private data directory enforced by the server, nobody else can swap the names
    afterwards. A library caller choosing another directory owns that guarantee."""
    if os.name == "nt" or str(path) == ":memory:":
        return
    path = Path(path)
    try:
        # An empty file is a valid new SQLite database; WAL/SHM inherit its mode.
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600))
    except FileExistsError:
        pass  # Includes a dangling symlink, which the check below refuses.
    for item in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm"), Path(str(path) + "-journal")):
        try:
            fd = open_owned(item, os.O_RDONLY)
        except FileNotFoundError:
            continue
        try:
            st = os.fstat(fd)
            if st.st_nlink != 1:
                raise UnsafeData(str(item) + " tiene otros enlaces duros; no se usará. No se modificó nada.")
            if stat.S_IMODE(st.st_mode) & 0o077:
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)


def check_url(url):
    p = urllib.parse.urlsplit(url)
    if "@" in p.netloc or p.username or p.password or p.query or p.fragment or p.path not in ("", "/"):
        raise ValueError("Usa una URL base sin credenciales, ruta ni parámetros")
    if not p.hostname or not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", p.netloc):
        raise ValueError("Falta el nombre del servidor")
    p.port  # Raises ValueError for an invalid port.
    loopback = p.hostname == "localhost"
    try:
        loopback = loopback or ipaddress.ip_address(p.hostname).is_loopback
    except ValueError:
        pass
    if p.scheme != "https" and not (p.scheme == "http" and loopback):
        raise ValueError("La conexión remota necesita HTTPS; HTTP solo se permite en localhost")
    return url.rstrip("/")


def origin_key(url):
    """(scheme, host, port) with default ports, for exact Origin comparison."""
    p = urllib.parse.urlsplit(url or "")
    try:
        port = p.port or {"http": 80, "https": 443}.get(p.scheme)
    except ValueError:
        return None
    if not p.hostname or p.path not in ("", "/") or p.query or p.fragment or "@" in p.netloc:
        return None
    return p.scheme.lower(), p.hostname.lower(), port


def finite(value, low=0.0, high=1e12):
    # Range first: math.isfinite(10**400) raises OverflowError, an exact comparison never does.
    return value is None or (not isinstance(value, bool) and isinstance(value, (int, float))
                             and low <= value <= high and math.isfinite(value))


def clean_info(info):
    """Validated copy of worker-reported hardware info. Known keys are type-checked
    (Fault 400 when wrong); unknown keys from newer workers are dropped, not stored."""
    bad = Fault(400, "Datos de equipo inválidos")
    if not isinstance(info, dict):
        raise bad
    out = {}
    for key in ("hostname", "os", "python", "gpu", "worker_version"):
        if info.get(key) is not None:
            if not isinstance(info[key], str) or len(info[key]) > 500:
                raise bad
            out[key] = info[key]
    if info.get("cpu_count") is not None:
        if type(info["cpu_count"]) is not int or not 0 <= info["cpu_count"] <= 1_000_000:
            raise bad
        out["cpu_count"] = info["cpu_count"]
    for key in ("ram_gb", "disk_free_gb"):
        if key in info:
            if not finite(info[key]):
                raise bad
            out[key] = info[key]
    if "gpus" in info:
        gpus = info["gpus"]
        if not isinstance(gpus, list) or len(gpus) > 64:
            raise bad
        out["gpus"] = []
        for g in gpus:
            if (not isinstance(g, dict) or type(g.get("index")) is not int or not 0 <= g["index"] < 1024
                    or not isinstance(g.get("uuid"), str) or len(g["uuid"]) > 100
                    or not isinstance(g.get("name"), str) or len(g["name"]) > 200
                    or not all(finite(g.get(k)) for k in ("memory_mb", "free_mb", "utilization"))):
                raise bad
            out["gpus"].append({k: g.get(k) for k in ("index", "uuid", "name", "memory_mb", "free_mb", "utilization")})
    if "scoped_github_profiles" in info:
        profiles = info["scoped_github_profiles"]
        if (not isinstance(profiles, list) or len(profiles) > 16
                or any(not isinstance(x, str) or not x.startswith("profile:agent.") or not TOOL.fullmatch(x)
                       for x in profiles)):
            raise bad
        out["scoped_github_profiles"] = sorted(set(profiles))
    if "compute_modes" in info:
        modes = info["compute_modes"]
        if not isinstance(modes, dict) or len(modes) > 256:
            raise bad
        for typ, values in modes.items():
            if (not TOOL.fullmatch(typ) or not isinstance(values, list) or len(values) > 2
                    or any(not isinstance(v, str) or v not in ("cpu", "gpu") for v in values)
                    or len(set(values)) != len(values)):
                raise bad
        out["compute_modes"] = {typ: list(values) for typ, values in modes.items()}
    return out


class Store:
    def __init__(self, path):
        self.path = str(path)
        self._publication_schema_pending = False
        # Read once so a typo stops the controller at start instead of silently lifting a quota guard.
        self.limits = job_pool.parse_limits(os.environ.get("FORGE_PROVIDER_LIMITS"))
        self.quota_pause = job_pool.quota_pause_seconds()
        protect_database(self.path)
        with self.db() as c:
            c.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS nodes (
              id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
              token_hash TEXT NOT NULL, grants TEXT NOT NULL, capabilities TEXT NOT NULL DEFAULT '[]',
              paused INTEGER NOT NULL DEFAULT 0, last_seen REAL NOT NULL DEFAULT 0,
              info TEXT NOT NULL DEFAULT '{}');
            CREATE TABLE IF NOT EXISTS jobs (
              id TEXT PRIMARY KEY, title TEXT NOT NULL, type TEXT NOT NULL, payload TEXT NOT NULL,
              target TEXT, assigned TEXT, status TEXT NOT NULL, created REAL NOT NULL,
              started REAL, finished REAL, lease TEXT, touched REAL,
              timeout INTEGER NOT NULL, cancel_requested INTEGER NOT NULL DEFAULT 0,
              output TEXT NOT NULL DEFAULT '', result TEXT, error TEXT);
            CREATE INDEX IF NOT EXISTS job_queue ON jobs(status, created);
            CREATE TABLE IF NOT EXISTS agent_owner_intake (
              message_id TEXT PRIMARY KEY, mission_id TEXT NOT NULL, recovery_epoch REAL NOT NULL);
            """)
            c.execute("BEGIN IMMEDIATE")
            columns = {r[1] for r in c.execute("PRAGMA table_info(jobs)")}
            if "compute" not in columns:
                c.execute("ALTER TABLE jobs ADD COLUMN compute TEXT NOT NULL DEFAULT 'auto'")
            if "reconciled_at" not in columns:
                c.execute("ALTER TABLE jobs ADD COLUMN reconciled_at REAL")
            if "revoked_at" not in {r[1] for r in c.execute("PRAGMA table_info(nodes)")}:
                c.execute("ALTER TABLE nodes ADD COLUMN revoked_at REAL")
            job_pool.create_schema(c)
            self._publication_schema_pending = deployment_maintenance.fenced(c)
            if not self._publication_schema_pending:
                github_publication.create_schema(c)
            create_schema(c)
            create_notifications_schema(c)
            missions.create_schema(c)
            if not deployment_maintenance.fenced(c):
                multi_agent_roadmap.create_link_schema(c)
            agent_settings.create_schema(c)
        self.authority = Authority(self)

    @contextmanager
    def db(self):
        c = sqlite3.connect(self.path, timeout=20)
        c.row_factory = sqlite3.Row
        try:
            if self._publication_schema_pending and not deployment_maintenance.fenced(c):
                c.execute("BEGIN IMMEDIATE")
                if not deployment_maintenance.fenced(c):
                    github_publication.create_schema(c)
                    c.commit()
                    self._publication_schema_pending = False
                else:
                    c.rollback()
            deployment_maintenance.protect_schema(c)
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    @staticmethod
    def node(row):
        d = dict(row)
        d.pop("token_hash", None)
        for key in ("grants", "capabilities", "info"):
            d[key] = json.loads(d[key])
        try:
            # Rows written before server-side validation may hold malformed info.
            d["info"] = clean_info(d["info"])
        except Fault:
            d["info"] = {}
        d["online"] = not d["revoked_at"] and time.time() - d["last_seen"] < ONLINE_SECONDS
        return d

    @staticmethod
    def job(row, detail=True):
        d = dict(row)
        d.pop("lease", None)
        d.pop("github_write", None)
        d["result"] = json.loads(d["result"]) if d["result"] else None
        if detail:
            d["payload"] = json.loads(d["payload"])
        else:
            for k in ("payload", "output", "result"):
                d.pop(k, None)
        return d

    def recover(self):
        with self.db() as c:
            # A controller restart never silently repeats a potentially non-idempotent job.
            # Agent jobs are the exception: they run for minutes in a worker that outlives a
            # controller restart, so they stay running and the worker's lease decides: if the
            # worker is gone too, expire() interrupts the job after LEASE_SECONDS without heartbeat.
            c.execute("UPDATE jobs SET status='interrupted', finished=?, error=? "
                      "WHERE status='running' AND type NOT LIKE 'profile:agent.%'",
                      (time.time(), "El controlador reinició. Verifica el resultado antes de repetir el trabajo."))
            c.execute("UPDATE nodes SET last_seen=0")

    def expire(self, c):
        c.execute("UPDATE jobs SET status='interrupted',finished=?,error=? WHERE status='running' AND touched < ?",
                  (time.time(), "Se perdió la conexión con el equipo. Revisa su resultado antes de repetir.",
                   time.time() - LEASE_SECONDS))

    def snapshot(self):
        with self.db() as c:
            self.expire(c)
            state = {"nodes": [self.node(r) for r in c.execute("SELECT * FROM nodes ORDER BY rowid")],
                     "jobs": [self.job(r, False) for r in c.execute("SELECT * FROM jobs ORDER BY created DESC LIMIT 200")]}
            state.update(feed(c))
            return state

    def record_agent_event(self, data):
        # The outbox is inserted with the new event in the same SQLite transaction.
        # Duplicate event IDs never notify again; a notification failure never loses
        # the original event (the outbox helper uses a SAVEPOINT).
        return record(self, data, after_insert=enqueue_notification,
                      plan_targets=snapshot_targets)

    def add_node(self, data):
        name = data.get("name", "")
        name = name.strip()[:80] if isinstance(name, str) else ""
        kind = data.get("kind", "vps")
        # Remote code execution is opt-in: python.run must be granted explicitly.
        grants = data.get("grants", ["system.info"])
        if not name or kind not in ("vps", "pc") or not isinstance(grants, list) or not grants or len(grants) > 256:
            raise Fault(400, "Revisa nombre, tipo y herramientas del equipo")
        if any(not isinstance(s, str) or not TOOL.fullmatch(s) for s in grants):
            raise Fault(400, "Nombre de herramienta inválido")
        token, nid = secrets.token_urlsafe(32), uuid.uuid4().hex
        with self.db() as c:
            c.execute("INSERT INTO nodes(id,name,kind,token_hash,grants) VALUES(?,?,?,?,?)",
                      (nid, name, kind, digest(token), json.dumps(sorted(set(grants)))))
        return {"id": nid, "token": token, "name": name, "kind": kind, "grants": grants}

    def authenticate_node(self, nid, token):
        with self.db() as c:
            row = c.execute("SELECT * FROM nodes WHERE id=?", (nid,)).fetchone()
        if not row or row["revoked_at"] or not token or not hmac.compare_digest(row["token_hash"], digest(token)):
            raise Fault(401, "Credencial de equipo inválida")
        return row

    def revoke_node(self, nid):
        """Permanently disable a worker credential. Its running job is marked for review
        and jobs waiting only for it are cancelled, since nothing can claim them."""
        now = time.time()
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            if not c.execute("UPDATE nodes SET revoked_at=?, paused=1 WHERE id=? AND revoked_at IS NULL", (now, nid)).rowcount:
                if not c.execute("SELECT 1 FROM nodes WHERE id=?", (nid,)).fetchone():
                    raise Fault(404, "Equipo no encontrado")
                return {"ok": True}
            c.execute("UPDATE jobs SET status='interrupted',finished=?,error=? WHERE assigned=? AND status='running'",
                      (now, "Se revocó la credencial del equipo. Revisa su resultado antes de repetir.", nid))
            c.execute("UPDATE jobs SET status='cancelled',finished=?,error=? WHERE target=? AND status='queued'",
                      (now, "Se revocó la credencial del equipo de destino.", nid))
        return {"ok": True}

    def heartbeat(self, nid, data):
        caps = data.get("capabilities", [])
        if not isinstance(caps, list) or len(caps) > 256 or any(not isinstance(x, str) or not TOOL.fullmatch(x) for x in caps):
            raise Fault(400, "Herramientas inválidas")
        info = data.get("info", {})
        if not isinstance(info, dict) or len(json.dumps(info)) > 16_000:
            raise Fault(400, "Datos de equipo inválidos")
        info = clean_info(info)
        active = data.get("active")
        if active == {}:
            active = None
        if active is not None and (not isinstance(active, dict) or not isinstance(active.get("id"), str)
                                   or not isinstance(active.get("lease"), str)
                                   or not isinstance(active.get("output", ""), str)):
            raise Fault(400, "Trabajo activo inválido")
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            node = c.execute("SELECT grants,revoked_at FROM nodes WHERE id=?", (nid,)).fetchone()
            if not node or node["revoked_at"]:
                raise Fault(401, "Credencial de equipo inválida")
            grants = json.loads(node["grants"])
            c.execute("UPDATE nodes SET last_seen=?,capabilities=?,info=? WHERE id=?",
                      (time.time(), json.dumps(sorted(set(caps) & set(grants))), json.dumps(info), nid))
            self.expire(c)
            cancel = False
            if active:
                row = c.execute("SELECT * FROM jobs WHERE id=? AND assigned=?", (active["id"], nid)).fetchone()
                if not row or row["lease"] != active.get("lease") or row["status"] != "running":
                    cancel = True
                else:
                    c.execute("UPDATE jobs SET touched=?,output=? WHERE id=?",
                              (time.time(), str(active.get("output", ""))[:MAX_LOG], row["id"]))
                    cancel = bool(row["cancel_requested"])
            return {"cancel": cancel}

    def enqueue(self, data, job_id=None, *, inbox_claim=None):
        """`job_id` is internal (never taken from HTTP input) and makes repeats idempotent."""
        typ = data.get("type", "system.info")
        payload = data.get("payload", {})
        if not isinstance(typ, str) or not TOOL.fullmatch(typ):
            raise Fault(400, "Herramienta inválida")
        if not isinstance(payload, dict):
            raise Fault(400, "El contenido del trabajo debe ser un objeto JSON")
        # Bytes as stored and handed to the worker (UTF-8), not \uXXXX-escaped characters.
        if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > MAX_JOB_PAYLOAD:
            raise Fault(400, "Trabajo demasiado grande (máximo 1 MB)")
        if typ == "python.run" and (not isinstance(payload.get("code"), str) or not payload["code"].strip()):
            raise Fault(400, "Escribe el código Python")
        target = data.get("target")
        if target == "":
            target = None  # null or "" mean automatic; other falsy values are type errors.
        if target is not None and (not isinstance(target, str) or not OBJECT_ID.fullmatch(target)):
            raise Fault(400, "Destino inválido")
        compute = data.get("compute", "auto")
        if not isinstance(compute, str) or compute not in COMPUTE_MODES:
            raise Fault(400, "Elige CPU o GPU como recurso de cómputo")
        if typ == "system.info" and compute == "gpu":
            raise Fault(400, "Información del equipo es una herramienta de CPU")
        timeout = data.get("timeout", 600)
        if type(timeout) is not int or not 1 <= timeout <= 86400:
            raise Fault(400, "La duración máxima debe estar entre 1 y 86400 segundos")
        title = data.get("title", "")
        if title is not None and not isinstance(title, str):
            raise Fault(400, "Nombre del trabajo inválido")
        title = (title or "").strip()[:120] or typ
        jid = job_id or uuid.uuid4().hex
        with self.db() as c:
            github_write = False
            if inbox_claim is not None:
                c.execute("BEGIN IMMEDIATE")
                task = c.execute("SELECT mission_id FROM agent_inbox WHERE message_id=? AND agent=? AND attempts=? "
                                 "AND state='leased' AND lease_until>?", (*inbox_claim, time.time())).fetchone()
                if task is None:
                    raise Fault(409, "La tarea ya no tiene una asignación autorizada")
                if (github_publication.executor_identity(typ, payload) == inbox_claim[1]
                        and payload.get("mission_id") == task["mission_id"]):
                    from multi_agent_projects import job_context
                    binding = job_context(c, task["mission_id"])
                    github_write = bool(binding) and all(payload.get(k) == v for k, v in binding.items())
            if job_id and c.execute("SELECT 1 FROM jobs WHERE id=?", (jid,)).fetchone():
                return {"id": jid}
            if target:
                row = c.execute("SELECT * FROM nodes WHERE id=?", (target,)).fetchone()
                if not row:
                    raise Fault(404, "El equipo no existe")
                if row["revoked_at"]:
                    raise Fault(400, "La credencial de ese equipo fue revocada")
                if typ not in json.loads(row["grants"]):
                    raise Fault(400, "Ese equipo no tiene permiso para esta herramienta")
                if row["last_seen"] and not supports_compute(row, typ, compute):
                    raise Fault(400, "Ese equipo no reporta esta herramienta con " + compute.upper() + ". Revisa el agente y su configuración.")
            else:
                nodes = [r for r in c.execute("SELECT * FROM nodes WHERE revoked_at IS NULL") if typ in json.loads(r["grants"])]
                if payload.get("pool_only") is True:
                    nodes = [r for r in nodes if job_pool.POOL_GRANT in json.loads(r["grants"])]
                if not nodes:
                    raise Fault(400, "Primero conecta un equipo que permita esa herramienta")
                if not any(not n["last_seen"] or supports_compute(n, typ, compute) for n in nodes):
                    raise Fault(400, "Ningún equipo reporta esta herramienta con " + compute.upper())
            values = (jid, title, typ, json.dumps(payload), target, time.time(), timeout, compute)
            if self._publication_schema_pending and not github_publication.schema_available(c):
                if github_write:
                    raise Fault(503, "Asignación con publicación aplazada durante mantenimiento")
                c.execute("INSERT OR IGNORE INTO jobs(id,title,type,payload,target,status,created,timeout,compute) "
                          "VALUES(?,?,?,?,?,'queued',?,?,?)", values)
            else:
                c.execute("INSERT OR IGNORE INTO jobs(id,title,type,payload,target,status,created,timeout,compute,github_write) "
                          "VALUES(?,?,?,?,?,'queued',?,?,?,?)", (*values, github_write))
        return {"id": jid}

    def claim(self, nid):
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            if deployment_maintenance.fenced(c):
                return {"job": None}
            self.expire(c)
            node = c.execute("SELECT * FROM nodes WHERE id=?", (nid,)).fetchone()
            # Re-checked inside the write lock: the HTTP authentication may have run
            # just before a revocation committed, and the pause flag can be cleared later.
            if not node or node["revoked_at"]:
                return {"job": None}
            if node["paused"] or time.time() - node["last_seen"] >= ONLINE_SECONDS:
                return {"job": None}
            if c.execute("SELECT 1 FROM jobs WHERE assigned=? AND status='running'", (nid,)).fetchone():
                return {"job": None}
            running = c.execute("SELECT type, payload FROM jobs WHERE status='running'").fetchall()
            pauses = job_pool.active_pauses(c, time.time())
            blocked = job_pool.recovery_holds(c)
            candidates = c.execute("SELECT * FROM jobs WHERE status='queued' AND (target IS NULL OR target=?) ORDER BY created,rowid", (nid,))
            row = next((r for r in candidates if self.worker_matches(node, r, c)
                        and job_pool.wait_reason(r, running=running, limits=self.limits, pauses=pauses, blocked=blocked) is None), None)
            if not row:
                return {"job": None}
            lease, now = secrets.token_urlsafe(24), time.time()
            c.execute("UPDATE jobs SET status='running',assigned=?,started=?,touched=?,lease=? WHERE id=?",
                      (nid, now, now, lease, row["id"]))
            job = dict(row)
            job.pop("github_write", None)  # Older workers must never receive the historical write flag.
            if os.environ.get("FORGE_GITHUB_PUBLISH_CONFIG") and github_publication.can_request(c, row):
                job["github_publish"] = True
            job.update(lease=lease, payload=json.loads(row["payload"]), status="running", assigned=nid, started=now, touched=now)
            return {"job": job}

    def complete(self, nid, jid, data):
        if not isinstance(data.get("status"), str) or data["status"] not in ("succeeded", "failed", "cancelled", "interrupted"):
            raise Fault(400, "Estado de resultado inválido")
        if not isinstance(data.get("lease"), str):
            raise Fault(403, "Este trabajo no pertenece a este equipo")
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            now = time.time()
            node = c.execute("SELECT revoked_at FROM nodes WHERE id=?", (nid,)).fetchone()
            if not node or node["revoked_at"]:
                raise Fault(401, "Credencial de equipo inválida")
            row = c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            if not row or row["assigned"] != nid or row["lease"] != data.get("lease"):
                raise Fault(403, "Este trabajo no pertenece a este equipo")
            # A retry after an acknowledged completion is harmless.
            if row["status"] in ("succeeded", "failed", "cancelled") or (
                    row["status"] == "interrupted" and row["result"] is not None):
                return {"ok": True}
            if row["status"] != "running" or (row["touched"] or 0) < now - LEASE_SECONDS:
                raise Fault(409, "El trabajo ya no está activo")
            result = json.dumps(data.get("result"), ensure_ascii=False)
            if len(result) > MAX_LOG:
                raise Fault(400, "Resultado demasiado grande")
            c.execute("UPDATE jobs SET status=?,finished=?,output=?,result=?,error=? WHERE id=?",
                      (data["status"], now, str(data.get("output", ""))[:MAX_LOG], result,
                       str(data["error"])[:2000] if data.get("error") else None, jid))
            # A usage-limit failure rests that provider so the queue does not hammer the subscription.
            detail = (data.get("result") or {}).get("data") if isinstance(data.get("result"), dict) else None
            if data["status"] == "failed" and isinstance(detail, dict) and detail.get("quota") is True:
                job_pool.pause_provider(c, row["type"], self.quota_pause, "usage limit reported by the provider")
            if row["type"] == review_gate.REVIEWER_PROFILE:
                review_gate.record(c, row, data["status"], data.get("result"))
        return {"ok": True}

    def capacity(self):
        with self.db() as c:
            return job_pool.capacity(c, self.limits, ONLINE_SECONDS)

    def add_queue_status(self, db, detail):
        """Expose the admission decision for each queued job in a mission."""
        now = time.time()
        blocked = job_pool.recovery_holds(db)
        if jid := blocked.get(detail["id"]):
            detail.update(reconciliation_job=jid, state="interrupted", label="Revisión pendiente")
        if not any(job["status"] == "queued" for job in detail["jobs"]):
            return
        running = db.execute("SELECT type,payload,assigned FROM jobs WHERE status='running'").fetchall()
        busy = {row["assigned"] for row in running}
        pauses = job_pool.active_pauses(db, now)
        online = db.execute("SELECT * FROM nodes WHERE revoked_at IS NULL AND paused=0 AND last_seen>?",
                            (now - ONLINE_SECONDS,)).fetchall()
        rows = db.execute("SELECT * FROM jobs WHERE status='queued' AND json_extract(payload,'$.mission_id')=?",
                          (detail["id"],))
        reasons = {}
        for row in rows:
            reason = job_pool.wait_reason(row, running=running, limits=self.limits, pauses=pauses, blocked=blocked)
            if reason is None:
                eligible = [node for node in online if self.worker_matches(node, row, db)]
                if not eligible:
                    reason = "offline"
                elif all(node["id"] in busy for node in eligible):
                    reason = "capacity"
            reasons[row["id"]] = reason or "queued"
        for job in detail["jobs"]:
            if job["id"] in reasons:
                job["wait_reason"] = reasons[job["id"]]

    @staticmethod
    def worker_matches(node, job, db):
        if github_publication.requires_isolation(db, job):
            if (job_pool.POOL_GRANT not in json.loads(node["grants"])
                    or job["type"] not in json.loads(node["info"]).get("scoped_github_profiles", [])):
                return False
        return (not job["target"] or node["id"] == job["target"]) and job["type"] in json.loads(node["capabilities"]) and (
            not job_pool.pool_only(job["payload"]) or job_pool.POOL_GRANT in json.loads(node["grants"])
        ) and supports_compute(node, job["type"], job["compute"])

    def expire_unserved_job(self, job_id, queue_timeout):
        """Expire only a still-queued job that has no eligible online worker."""
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            if deployment_maintenance.fenced(c):
                return
            now = time.time()
            job = c.execute("SELECT * FROM jobs WHERE id=? AND status='queued'", (job_id,)).fetchone()
            if not job or now - job["created"] <= queue_timeout:
                return
            running = c.execute("SELECT type,payload FROM jobs WHERE status='running'").fetchall()
            if job_pool.wait_reason(job, running=running, limits=self.limits, pauses=job_pool.active_pauses(c, now),
                                    blocked=job_pool.recovery_holds(c)):
                return
            if job["target"]:
                if c.execute("SELECT 1 FROM jobs WHERE status='running' AND assigned=?", (job["target"],)).fetchone():
                    return
            else:
                nodes = c.execute("SELECT * FROM nodes WHERE revoked_at IS NULL AND paused=0 AND last_seen>?",
                                  (now - ONLINE_SECONDS,))
                if any(self.worker_matches(node, job, c) for node in nodes):
                    return
            c.execute("UPDATE jobs SET status='cancelled',finished=? WHERE id=?", (now, job_id))

    def cancel(self, jid):
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            r = c.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()
            if not r:
                raise Fault(404, "Trabajo no encontrado")
            if r[0] == "queued":
                c.execute("UPDATE jobs SET status='cancelled',finished=? WHERE id=?", (time.time(), jid))
            elif r[0] == "running":
                c.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (jid,))
        return {"ok": True}

    def reconcile_mission(self, mission_id, job_id):
        """Release an owner-reviewed interruption and discard superseded work."""
        if not isinstance(job_id, str) or not OBJECT_ID.fullmatch(job_id):
            raise Fault(400, "Trabajo inválido")
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            now = time.time()
            held = job_pool.recovery_holds(c).get(mission_id)
            if held != job_id:
                raise Fault(409, "La revisión pendiente cambió. Actualiza la misión.")
            c.execute("UPDATE jobs SET reconciled_at=? WHERE status='interrupted' AND reconciled_at IS NULL "
                      "AND json_extract(payload, '$.mission_id')=? AND json_extract(payload, '$.pool_only')=1",
                      (now, mission_id))
            c.execute("UPDATE jobs SET status='cancelled',finished=?,error=? WHERE status='queued' "
                      "AND type LIKE 'profile:agent.%' AND json_extract(payload, '$.mission_id')=?",
                      (now, "Trabajo descartado al conciliar la misión.", mission_id))
            if c.execute("SELECT 1 FROM sqlite_master WHERE name='agent_inbox'").fetchone():
                c.execute("UPDATE agent_inbox SET state='failed',lease_until=NULL "
                          "WHERE mission_id=? AND state IN ('pending','leased')", (mission_id,))
        return {"ok": True}


class Controller(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, store, config):
        self.store, self.config = store, config
        self.sessions, self.session_lock = {}, threading.Lock()
        self.login_attempts = {}
        # Notifications are opt-in and remain blocked without private configuration.
        self.notifications = NotificationStore(store.db, Path(store.path).parent / "notifications.json")
        super().__init__(address, Handler)


STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8"),
          "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json; charset=utf-8"),
          "/icon.svg": ("icon.svg", "image/svg+xml"),
          "/sw.js": ("sw.js", "text/javascript; charset=utf-8")}


class Handler(BaseHTTPRequestHandler):
    server_version = "ForgeLink/" + VERSION.rsplit(".", 1)[0]

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *args):
        pass  # No tokens, request payloads or query parameters in access logs.

    def send(self, status, data, content_type="application/json; charset=utf-8", headers=None):
        body = json.dumps(data, ensure_ascii=False).encode() if isinstance(data, (dict, list)) else data
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if self.server.config.get("url", "").startswith("https:"):
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise Fault(400, "Tamaño de solicitud inválido")
        if size < 0 or size > MAX_BODY:
            raise Fault(413, "Solicitud demasiado grande")
        if self.headers.get_content_type() != "application/json":
            raise Fault(415, "Se requiere application/json")
        self.body_pending = False
        try:
            data = strict_json(self.rfile.read(size))
        except (ValueError, UnicodeError, RecursionError):
            raise Fault(400, "JSON inválido")
        if not isinstance(data, dict):
            raise Fault(400, "Se requiere un objeto JSON")
        return data

    def read_publication_bundle(self, size, target=None):
        self.body_pending = False
        deadline = time.monotonic() + 90
        while size:
            chunk = self.rfile.read(min(size, 1024 * 1024))
            if not chunk or time.monotonic() >= deadline:
                raise Fault(400, "La carga del Git bundle se interrumpió")
            if target is not None:
                target.write(chunk)
            size -= len(chunk)

    def receive_publication(self, nid, jid):
        config = os.environ.get("FORGE_GITHUB_PUBLISH_CONFIG")
        if not config or not Path(config).is_absolute():
            raise Fault(409, "Publicación GitHub desactivada en el controlador")
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise Fault(400, "Tamaño de Git bundle inválido") from None
        if self.headers.get_content_type() != "application/octet-stream" or not 0 < size <= github_publication.MAX_BUNDLE:
            raise Fault(413, "Envía un Git bundle de hasta 64 MiB")
        store = self.server.store
        arguments = (store, nid, jid, self.headers.get("X-Forge-Lease", ""),
                     self.headers.get("X-Forge-Commit", ""), self.headers.get("X-Forge-Operation", ""))
        try:
            key, attempt, previous = github_publication.reserve(*arguments)
            receipt = None
            try:
                with tempfile.TemporaryDirectory(prefix="forge-publish-") as temporary:
                    directory = Path(temporary)
                    if previous is None:
                        with (directory / "upload.bundle").open("xb") as bundle:
                            self.read_publication_bundle(size, bundle)
                    else:
                        self.read_publication_bundle(size)
                    receipt = github_publication.publish(
                        directory, key, Path(config), lambda: github_publication.check_attempt(*arguments, attempt),
                        lambda branch_receipt: github_publication.checkpoint(store, attempt, branch_receipt),
                        previous=previous,
                    )
            finally:
                github_publication.finish(store, key, attempt, receipt)
            self.request_review(store, jid, receipt)
        except github_publication.PublicationError as exc:
            raise Fault(exc.status, str(exc)) from None
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError, KeyError, TypeError):
            raise Fault(502, "Forge no pudo confirmar la publicación en GitHub") from None
        return self.send(200, receipt)

    @staticmethod
    def request_review(store, jid, receipt):
        """An open PR confirmed at the published commit may call for an independent review (#62).
        The publication already happened: its answer never depends on queuing the review."""
        try:
            with store.db() as c:
                c.execute("BEGIN IMMEDIATE")
                job = c.execute("SELECT payload FROM jobs WHERE id=?", (jid,)).fetchone()
                repository = receipt.get("repository") if isinstance(receipt, dict) else None
                contract = github_publication.active_policy(c, repository) if job and isinstance(repository, str) else None
                if contract is None:
                    return
                payload = json.loads(job["payload"])
                review = review_gate.plan(c, receipt, json.loads(contract["policy"]),
                                          payload.get("mission_id"), payload.get("work_branch"))
            if review is not None:
                store.enqueue({key: review[key] for key in ("type", "target", "title", "timeout", "payload")},
                              job_id=review["job_id"])
        except (sqlite3.Error, Fault, ValueError, TypeError, KeyError) as exc:
            print(f"Forge no pudo solicitar la revisión independiente: {type(exc).__name__}", file=sys.stderr)

    def discard_body(self):
        """Drain a small unread body after an early rejection so the client reads the
        error instead of a TCP reset. Large bodies are not read; the socket closes."""
        self.body_pending = False
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if 0 < size <= MAX_DISCARD:
                self.rfile.read(size)
        except (ValueError, OSError):
            pass

    def token(self):
        value = self.headers.get("Authorization", "")
        return value[7:] if value.startswith("Bearer ") else ""

    def session_id(self):
        cookie = http.cookies.SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return ""
        return cookie["forge_session"].value if "forge_session" in cookie else ""

    def require_admin(self):
        """Returns "bearer" or "cookie"; only cookie callers are exposed to CSRF."""
        if self.token() and hmac.compare_digest(digest(self.token()), self.server.config["admin_hash"]):
            return "bearer"
        sid = self.session_id()
        with self.server.session_lock:
            exp = self.server.sessions.get(sid, 0) if sid else 0
        if exp <= time.time():
            raise Fault(401, "Inicia sesión")
        return "cookie"

    def require_reporter(self):
        expected = self.server.config.get("reporter_hash", "")
        token = self.token()
        if not expected or not token or not hmac.compare_digest(digest(token), expected):
            raise Fault(401, "Credencial de eventos inválida")

    def require_scope(self, key):
        """Bearer-only scoped credential (supervisor_hash or activity_hash). Cookies,
        admin, reporter and worker credentials never satisfy it."""
        expected = self.server.config.get(key, "")
        token = self.token()
        if not expected or not token or not hmac.compare_digest(digest(token), expected):
            raise Fault(401, "Credencial no válida para esta ruta")
        others = [v for k, v in self.server.config.items() if k.endswith("_hash") and k != key and v]
        if any(hmac.compare_digest(digest(token), v) for v in others):
            raise Fault(401, "Credencial no válida para esta ruta")

    def autonomy_admin(self, parts, post, data):
        """Admin routes under /api/autonomy (bearer admin or cookie + CSRF checks)."""
        a = self.server.store.authority
        rest = parts[2:]
        if not post and rest == ["status"]:
            return self.send(200, a.status())
        if not post and len(rest) == 2 and rest[0] == "missions":
            return self.send(200, a.mission(rest[1]))
        if not post:
            raise Fault(404, "Ruta no encontrada")
        if rest == ["settings"]:
            return self.send(200, a.update_settings(data))
        if rest == ["objectives"]:
            return self.send(201, a.create_objective(data))
        if len(rest) == 3 and rest[0] == "objectives" and rest[2] == "cancel":
            return self.send(200, a.cancel_objective(rest[1]))
        if rest == ["missions"]:
            return self.send(201, a.create_mission(data))
        if len(rest) == 3 and rest[0] == "missions":
            action = {"plan": a.change_plan, "authorize": a.authorize, "priority": a.set_priority,
                      "recover": a.recover, "human-actions": a.request_action}.get(rest[2])
            if action:
                return self.send(200, action(rest[1], data))
            if rest[2] in ("revoke", "cancel"):
                return self.send(200, getattr(a, rest[2])(rest[1]))
        if len(rest) == 5 and rest[0] == "missions" and rest[2] == "blocks" and rest[4] == "unblock":
            return self.send(200, a.unblock(rest[1], rest[3]))
        if len(rest) == 3 and rest[0] == "human-actions" and rest[2] == "resolve":
            return self.send(200, a.resolve_action(rest[1], data))
        if rest == ["collectors"]:
            return self.send(201, a.register_collector(data))
        if len(rest) == 3 and rest[0] == "collectors" and rest[2] == "remove":
            return self.send(200, a.remove_collector(rest[1]))
        if len(rest) == 3 and rest[0] == "providers" and rest[2] == "probe":
            return self.send(200, a.grant_probe(rest[1]))
        raise Fault(404, "Ruta no encontrada")

    def require_node(self, nid):
        self.server.store.authenticate_node(nid, self.token())

    def allowed_origins(self):
        configured = origin_key(self.server.config.get("url"))
        allowed = {configured} if configured else set()
        # Plain-HTTP loopback development only; an HTTPS deployment accepts its exact origin.
        if configured and configured[0] == "http":
            port = self.server.server_port
            allowed |= {("http", "localhost", port), ("http", "127.0.0.1", port)}
        return allowed

    def check_origin(self, required):
        origin = self.headers.get("Origin")
        if origin is None:
            if required:
                raise Fault(403, "Falta el origen de la solicitud")
            return
        if origin_key(origin) not in self.allowed_origins():
            raise Fault(403, "Origen no permitido")

    def check_fetch_site(self):
        # Fetch Metadata: browsers label cross-site requests even when Origin is absent.
        if self.headers.get("Sec-Fetch-Site", "").lower() in ("cross-site", "same-site"):
            raise Fault(403, "Solicitud entre sitios no permitida")

    def do_GET(self):
        self.dispatch(False)

    def do_POST(self):
        self.dispatch(True)

    def dispatch(self, post):
        self.body_pending = post
        try:
            path = urllib.parse.urlsplit(self.path).path
            if not post and path in STATIC:
                filename, typ = STATIC[path]
                return self.send(200, (ROOT / "static" / filename).read_bytes(), typ)
            if path == "/health" and not post:
                return self.send(200, {"ok": True, "version": VERSION})
            if path.startswith("/api/"):
                self.check_fetch_site()
            if post:
                # Any POST carrying an Origin must carry ours; workers and CLIs send none.
                self.check_origin(required=False)
            if path == "/api/login" and post:
                # A browser (cookie present) must prove the origin; a CLI without cookies may omit it.
                self.check_origin(required="Cookie" in self.headers)
                return self.login()
            parts = path.strip("/").split("/")
            # Authenticate from headers before reading or parsing any request body.
            if len(parts) >= 4 and parts[:2] == ["api", "worker"]:
                nid, action = parts[2], parts[3]
                self.require_node(nid)
                if post and action == "heartbeat":
                    return self.send(200, self.server.store.heartbeat(nid, self.body()))
                if post and action == "claim":
                    self.body()
                    return self.send(200, self.server.store.claim(nid))
                if post and action == "publication" and len(parts) == 5:
                    return self.receive_publication(nid, parts[4])
                if post and action == "complete" and len(parts) == 5:
                    return self.send(200, self.server.store.complete(nid, parts[4], self.body()))
                raise Fault(404, "Ruta no encontrada")
            if path == "/api/multi-agent/github-webhook" and post:
                # Optional, disabled unless an operator sets a webhook secret.
                secret = os.environ.get("FORGE_GITHUB_WEBHOOK_SECRET", "")
                if not secret:
                    raise Fault(404, "Webhook no habilitado")
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    raise Fault(400, "Tamaño inválido")
                if not 0 < size <= MAX_BODY:
                    raise Fault(413, "Solicitud demasiado grande")
                raw = self.rfile.read(size)
                self.body_pending = False
                from multi_agent_webhook_inbox import receive
                try:
                    with self.server.store.db() as c:
                        added = receive(
                            c,
                            body=raw,
                            signature=self.headers.get(
                                "X-Hub-Signature-256", ""
                            ),
                            secret=secret,
                            delivery_id=self.headers.get(
                                "X-GitHub-Delivery", ""
                            ),
                            event_type=self.headers.get(
                                "X-GitHub-Event", ""
                            ),
                            repository=os.environ.get(
                                "FORGE_GITHUB_REPOSITORY",
                                "example-org/forge-link",
                            ),
                            branch=os.environ.get(
                                "FORGE_GITHUB_BRANCH", "main"
                            ),
                        )
                except ValueError:
                    raise Fault(401, "Webhook inválido")
                return self.send(202, {"quarantined": added})
            if path == "/api/agent-events" and post:
                self.require_reporter()
                return self.send(201, self.server.store.record_agent_event(self.body()))
            if parts[:2] == ["api", "supervisor"]:
                # Scoped: read, claim and report only. Never authorizes or approves.
                self.require_scope("supervisor_hash")
                if not post:
                    raise Fault(404, "Ruta no encontrada")
                a, data = self.server.store.authority, self.body()
                if parts[2:] == ["poll"]:
                    return self.send(200, a.poll(data.get("projects")))
                if parts[2:] == ["claim"]:
                    return self.send(200, a.claim(data))
                if parts[2:] == ["capacity"]:
                    return self.send(201, a.report_capacity(data, allow_dispatch=True))
                if parts[2:] == ["capacity", "status"]:
                    return self.send(200, a.capacity_report_status(data))
                if len(parts) == 5 and parts[2] == "missions":
                    if parts[4] == "checkout-target":
                        return self.send(200, a.checkout_target(parts[3], data))
                    if parts[4] == "checkout-receipt":
                        return self.send(200, a.checkout_receipt(parts[3], data))
                if len(parts) == 5 and parts[2] == "missions" and parts[4] in ("heartbeat", "dispatch", "release"):
                    return self.send(200, getattr(a, parts[4])(parts[3], data))
                raise Fault(404, "Ruta no encontrada")
            if parts[:2] == ["api", "activity"]:
                # Collectors/wrappers: manual activity and provider capacity reports only.
                self.require_scope("activity_hash")
                if post and parts[2:] == ["report"]:
                    return self.send(201, self.server.store.authority.report_activity(self.body()))
                if post and parts[2:] == ["capacity"]:
                    return self.send(201, self.server.store.authority.report_capacity(self.body()))
                raise Fault(404, "Ruta no encontrada")
            via = self.require_admin()
            if post and via == "cookie":
                self.check_origin(required=True)
            data = self.body() if post else None
            if len(parts) == 5 and parts[:3] == ["api", "multi-agent", "github-projects"] and parts[4] == "ci" and post:
                # Owner action: read CI for the PR commits under review; the gate only reports.
                try:
                    return self.send(200, integration_gate.refresh(
                        self.server.store, parts[3], os.environ,
                        transport_for=getattr(self.server, "ci_transport_for", None)))
                except integration_gate.CIUnavailable as exc:
                    raise Fault(exc.status, str(exc)) from None
            if len(parts) == 4 and parts[:3] == ["api", "multi-agent", "github-projects"]:
                try:
                    with self.server.store.db() as c:
                        if not post:
                            return self.send(200, github_publication.project_view(c, parts[3]))
                        c.execute("BEGIN IMMEDIATE")
                        contract = github_publication.project_contract(c, parts[3], data, os.environ)
                except github_publication.PublicationError as exc:
                    raise Fault(exc.status, str(exc)) from None
                return self.send(200, contract)
            if path == "/api/logout" and post:
                with self.server.session_lock:
                    self.server.sessions.pop(self.session_id(), None)
                return self.send(200, {"ok": True}, headers={"Set-Cookie": "forge_session=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"})
            if path == "/api/agent-events" and not post:
                return self.send(200, {"agent_events": self.server.store.snapshot()["agent_events"]})
            if path == "/api/notifications" and not post:
                return self.send(200, self.server.notifications.state())
            if path == "/api/notifications/preferences" and post:
                return self.send(200, self.server.notifications.set_preferences(data))
            if path == "/api/notifications/push/subscriptions" and post:
                return self.send(201, self.server.notifications.register_subscription(data))
            if (len(parts) == 6 and parts[:4] == ["api", "notifications", "push", "subscriptions"]
                    and parts[5] == "revoke" and post):
                return self.send(200, self.server.notifications.revoke_subscription(parts[4]))
            if len(parts) == 4 and parts[:2] == ["api", "missions"] and not post:
                # Fetch older completed missions that no longer fit the summary list.
                project, mission_id = (urllib.parse.unquote(part) for part in parts[2:])
                if (not IDENTIFIER.fullmatch(project) or not IDENTIFIER.fullmatch(mission_id)
                        or project in (".", "..") or mission_id in (".", "..")):
                    raise Fault(400, "Identificador de misión inválido")
                with self.server.store.db() as c:
                    mission = c.execute(
                        "SELECT * FROM agent_missions WHERE project=? AND mission_id=?",
                        (project, mission_id)).fetchone()
                    if mission is None:
                        raise Fault(404, "Misión no encontrada")
                    events = c.execute(
                        "SELECT id,project,mission_id,agent,kind,message,occurred_at,retry_at,review_round "
                        "FROM agent_events WHERE project=? AND mission_id=? "
                        "ORDER BY occurred_at DESC, id DESC LIMIT 100",
                        (project, mission_id)).fetchall()
                return self.send(200, {"mission": dict(mission), "events": [dict(x) for x in events]})
            if path == "/api/state" and not post:
                state = self.server.store.snapshot()
                from subscription_usage import read_snapshot
                state["subscriptions"] = read_snapshot(Path(self.server.store.path).parent / "subscription-usage.json")
                from subscription_alerts import recent as recent_resets
                with self.server.store.db() as conn:
                    state["subscription_resets"] = recent_resets(conn)
                state["url"] = self.server.config.get("url", "")
                state["version"] = VERSION
                return self.send(200, state)
            if path == "/api/nodes" and post:
                url = data.get("url", self.server.config.get("url", ""))
                try:
                    url = check_url(url if isinstance(url, str) else "")
                except ValueError as e:
                    raise Fault(400, str(e))
                node = self.server.store.add_node(data)
                cfg = {"url": url, "node_id": node["id"], "token": node["token"],
                       "name": node["name"], "work_dir": "./forge-work", "allow_python": "python.run" in node["grants"],
                       "profiles": {}}
                return self.send(201, {"node": {k: v for k, v in node.items() if k != "token"}, "config": cfg})
            if len(parts) == 4 and parts[:2] == ["api", "nodes"] and parts[3] == "pause" and post:
                if type(data.get("paused")) is not bool:
                    raise Fault(400, "Estado inválido")
                with self.server.store.db() as c:
                    if not c.execute("UPDATE nodes SET paused=? WHERE id=?", (int(data["paused"]), parts[2])).rowcount:
                        raise Fault(404, "Equipo no encontrado")
                return self.send(200, {"ok": True})
            if len(parts) == 4 and parts[:2] == ["api", "nodes"] and parts[3] == "revoke" and post:
                return self.send(200, self.server.store.revoke_node(parts[2]))
            if path == "/api/multi-agent/overview" and not post:
                import multi_agent_processor, multi_agent_views
                return self.send(200, multi_agent_views.overview(
                    self.server.store, os.environ, multi_agent_processor.status(self.server.store, os.environ)))
            if path == "/api/multi-agent/missions" and not post:
                import multi_agent_views
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                with self.server.store.db() as c:
                    return self.send(200, {"missions": multi_agent_views.list_missions(
                        c, (query.get("q") or [""])[0][:100])})
            if len(parts) in (5, 6) and parts[:3] == ["api", "multi-agent", "missions"] and parts[4] == "roadmap":
                # Owner preview and manual read-only sync of the bound repository's issues. Observes only:
                # no authorization, queueing, dispatch or GitHub write; the token never leaves this process.
                import multi_agent_roadmap_service as roadmap_service
                from multi_agent_conversations import MISSION_RE
                mission = urllib.parse.unquote(parts[3])
                if not MISSION_RE.fullmatch(mission):
                    raise Fault(400, "Misión inválida")
                try:
                    if len(parts) == 5 and not post:
                        with self.server.store.db() as c:
                            return self.send(200, roadmap_service.preview(c, mission, os.environ))
                    if len(parts) == 6 and parts[5] == "link-options" and not post:
                        with self.server.store.db() as c:
                            return self.send(200, roadmap_service.link_options(c, mission, os.environ))
                    if len(parts) == 6 and parts[5] in ("link", "revalidate") and post:
                        return self.send(200, roadmap_service.request_link(
                            self.server.store, mission,
                            {key: data.get(key) for key in ("chat_mission_id", "authority_mission_id", "snapshot_hash", "version",
                                                            "plan_hash", "scope_key", "acknowledge_declared_only",
                                                            "confirm_revalidation")},
                            os.environ, revalidate=parts[5] == "revalidate"))
                    if len(parts) == 6 and parts[5] == "sync" and post:
                        return self.send(200, roadmap_service.request_sync(
                            self.server.store, mission, os.environ,
                            numbers=data.get("numbers"), milestone=data.get("milestone"),
                            transport_factory=getattr(self.server, "roadmap_transport_for", None)))
                except roadmap_service.ServiceError as exc:
                    raise Fault(exc.status, exc.message) from None
                raise Fault(404, "Ruta no encontrada")
            if len(parts) in (4, 5) and parts[:3] == ["api", "multi-agent", "missions"]:
                import multi_agent_views
                from multi_agent_conversations import MISSION_RE
                mission = urllib.parse.unquote(parts[3])
                if not MISSION_RE.fullmatch(mission):
                    raise Fault(400, "Misión inválida")
                if len(parts) == 4 and not post:
                    with self.server.store.db() as c:
                        detail = multi_agent_views.mission_detail(
                            c, mission, os.environ.get("FORGE_GITHUB_REPOSITORY", ""), os.environ.get("FORGE_GITHUB_BRANCH", ""))
                        if detail:
                            self.server.store.add_queue_status(c, detail)
                    if detail is None:
                        raise Fault(404, "Misión no encontrada")
                    detail["artifacts"] = multi_agent_views.verify_artifacts(
                        detail["artifacts"], os.environ.get("FORGE_GITHUB_TOKEN", ""))
                    return self.send(200, detail)
                if len(parts) == 5 and parts[4] == "halt" and post:
                    return self.send(200, multi_agent_views.halt(self.server.store, mission))
                if len(parts) == 5 and parts[4] == "reconcile" and post:
                    return self.send(200, self.server.store.reconcile_mission(mission, data.get("job_id")))
                if len(parts) == 5 and parts[4] == "retry-delegation" and post:
                    from multi_agent_processor import retry_delegation
                    try:
                        outcome = retry_delegation(self.server.store, os.environ, mission, data)
                    except ValueError as exc:
                        raise Fault(409, str(exc)) from None
                    return self.send(200, outcome)
                raise Fault(404, "Ruta no encontrada")
            if path == "/api/multi-agent/status" and not post:
                import multi_agent_processor
                return self.send(200, multi_agent_processor.status(self.server.store, os.environ))
            if path == "/api/multi-agent/director":
                # Only the authenticated owner reaches this point (require_admin above).
                from multi_agent_conversations import ConversationError
                from multi_agent_director import change
                if not post:
                    return self.send(200, self.agent_director())
                from multi_agent_processor import usable_agents
                new = data.get("director")
                if new not in usable_agents(os.environ):
                    raise Fault(409, "El director necesita credencial (y equipo de destino en modo autónomo)")
                try:
                    with self.server.store.db() as c:
                        state = change(c, actor="owner", new_director=new,
                                       expected_revision=data.get("expected_revision"),
                                       default=os.environ.get("FORGE_AGENT_DIRECTOR", ""))
                except ConversationError:
                    raise Fault(409, "Director o revisión inválidos")
                self.audit_director(state)
                return self.send(200, state)
            if path == "/api/multi-agent/agent-config":
                # Owner only (require_admin above). The browser never sends a CLI flag: only catalog identifiers.
                import agent_catalog, multi_agent_views
                from multi_agent_projects import allowed_repositories
                catalog = agent_catalog.load()
                with self.server.store.db() as c:
                    if post:
                        try:
                            if data.get("action") == "model":
                                changed = agent_settings.set_settings(c, catalog, data.get("provider"), data.get("model"), data.get("effort"))
                            elif data.get("action") == "skills":
                                repo = data.get("repository")
                                if repo not in allowed_repositories(os.environ):
                                    raise ValueError("El repositorio no está autorizado")
                                changed = {"provider": data.get("provider"), "repository": repo,
                                           "skills": agent_settings.set_grants(c, data.get("provider"), repo, data.get("skills"))}
                            else:
                                raise ValueError("unknown action")
                        except ValueError as exc:
                            raise Fault(400, str(exc))
                        print("agent-config changed by owner:", json.dumps(changed, ensure_ascii=False), file=sys.stderr, flush=True)
                    view = multi_agent_views.agent_config_view(c, catalog)
                return self.send(200, view)
            if path == "/api/multi-agent/owner-command" and post:
                # The owner's authenticated command: recorded on GitHub, then queued.
                from multi_agent_conversations import ConversationError
                from multi_agent_inbox import MissionLimit
                from multi_agent_promotion import UnauthorizedAgent, promote_owner
                from github_conversation_store import GitHubError, GitHubStore
                token = os.environ.get("FORGE_GITHUB_TOKEN", "")
                repo = os.environ.get("FORGE_GITHUB_REPOSITORY", "")
                branch = os.environ.get("FORGE_GITHUB_BRANCH", "")
                if not token or not repo or not branch:
                    raise Fault(409, "GitHub no configurado")
                director = self.agent_director()["director"]
                if director not in DIRECTORS:  # as in promote/publish-result: reject before anything is published
                    raise Fault(409, "Director no configurado")
                from multi_agent_dispatch import route
                from multi_agent_processor import mission_limit, usable_agents
                enabled = usable_agents(os.environ)
                if director not in enabled:
                    raise Fault(409, "Director sin credencial")
                message = data.get("message")
                try:
                    if not isinstance(message, dict) or message.get("author") != "owner":
                        raise UnauthorizedAgent("not an owner message")
                    route(message, director=director, enabled=enabled)  # dry run: never record what cannot run
                    from multi_agent_result import redact
                    # A pasted secret must not reach GitHub (same text is queued, so retries stay identical).
                    message = dict(message, text=redact(str(message.get("text", "")), [
                        *(os.environ.get("FORGE_AGENT_SECRET_" + env_key(n), "") for n in sorted(_IDS)),
                        token, os.environ.get("FORGE_GITHUB_WEBHOOK_SECRET", "")]))
                    from multi_agent_projects import BindingError, bind_mission, unbind_if_unused
                    from multi_agent_views import Recorder, resume
                    # The code repository is immutable, owner-selected and allowlisted.
                    # Bind before publication so no task can be dispatched without it.
                    with self.server.store.db() as c:
                        c.execute("BEGIN IMMEDIATE")
                        mission_id = message["mission_id"]
                        epoch = job_pool.recovery_epoch(c, mission_id)
                        c.execute("INSERT OR IGNORE INTO agent_owner_intake VALUES(?,?,?)",
                                  (message["id"], mission_id, epoch))
                        intake = c.execute("SELECT mission_id,recovery_epoch FROM agent_owner_intake WHERE message_id=?",
                                           (message["id"],)).fetchone()
                        if tuple(intake) != (mission_id, epoch) or mission_id in job_pool.recovery_holds(c):
                            raise Fault(409, "Concilia el trabajo interrumpido antes de continuar")
                        bind_mission(c, mission_id, data.get("repository"), os.environ)
                    try:
                        Recorder(self.server.store, GitHubStore(repo, branch, token)).append(message)
                    except Exception:
                        # nothing was recorded: do not leave the mission pinned to a repository it never used
                        with self.server.store.db() as c:
                            unbind_if_unused(c, message["mission_id"])
                        raise
                    with self.server.store.db() as c:
                        c.execute("BEGIN IMMEDIATE")
                        if job_pool.recovery_epoch(c, mission_id) != epoch or mission_id in job_pool.recovery_holds(c):
                            raise Fault(409, "La misión cambió durante el envío. Escribe una instrucción nueva.")
                        resume(c, mission_id)  # a new owner message continues a stopped mission
                        count = promote_owner(c, message=message, director=director, enabled=enabled,
                                              max_per_mission=mission_limit(os.environ) or 12)
                except UnauthorizedAgent:
                    raise Fault(403, "Orden no autorizada")
                except ConversationError:
                    raise Fault(400, "Mensaje inválido o no permitido")
                except MissionLimit:
                    raise Fault(429, "Límite de tareas de la misión alcanzado")
                except BindingError:
                    raise Fault(409, "Repositorio no permitido o distinto al de la misión")
                except GitHubError:
                    raise Fault(502, "Error al guardar en GitHub")
                return self.send(202, {"queued": count})
            if path == "/api/multi-agent/promote" and post:
                # Owner-only manual promotion; no autonomous dispatch.
                from multi_agent_inbox import MissionLimit
                from multi_agent_promotion import (
                    UnauthorizedAgent, promote,
                )
                from multi_agent_conversations import ConversationError
                director = self.agent_director()["director"]
                if director not in DIRECTORS:
                    raise Fault(409, "Director no configurado")
                from multi_agent_processor import mission_limit, usable_agents
                names = tuple(sorted(_IDS))
                secrets_by_agent = {
                    name: os.environ.get(
                        "FORGE_AGENT_SECRET_" + env_key(name), ""
                    )
                    for name in names
                }
                enabled = usable_agents(os.environ)
                if director not in enabled:
                    raise Fault(409, "Director sin credencial")
                try:
                    with self.server.store.db() as c:
                        count = promote(
                            c,
                            message=data.get("message"),
                            signature=data.get("signature", ""),
                            agent_secrets=secrets_by_agent,
                            director=director,
                            enabled=enabled,
                            max_per_mission=mission_limit(os.environ) or 12,
                        )
                except (UnauthorizedAgent, ConversationError):
                    raise Fault(403, "Orden no autorizada")
                except MissionLimit:
                    raise Fault(429, "Límite de tareas de la misión alcanzado")
                return self.send(202, {"queued": count})
            if path in ("/api/multi-agent/publish-result", "/api/multi-agent/dispatch") and post \
                    and os.environ.get("FORGE_AGENT_AUTONOMOUS") == "1":
                # The processor owns framing, roles and publication; manual steps would race it.
                raise Fault(409, "Modo autónomo activo: use el procesador")
            if path == "/api/multi-agent/publish-result" and post:
                # Owner-controlled publication from a completed worker job.
                from multi_agent_result import result_envelope
                from github_conversation_store import (
                    GitHubError, GitHubStore,
                )
                jid = data.get("job_id")
                if not isinstance(jid, str) or not OBJECT_ID.fullmatch(jid):
                    raise Fault(400, "Trabajo inválido")
                token = os.environ.get("FORGE_GITHUB_TOKEN", "")
                repo = os.environ.get("FORGE_GITHUB_REPOSITORY", "")
                branch = os.environ.get("FORGE_GITHUB_BRANCH", "")
                director = self.agent_director()["director"]
                if not token or not repo or not branch:
                    raise Fault(409, "GitHub no configurado")
                if director not in DIRECTORS:
                    raise Fault(409, "Director no configurado")
                with self.server.store.db() as c:
                    row = c.execute(
                        "SELECT * FROM jobs WHERE id=?", (jid,)
                    ).fetchone()
                    if row is None:
                        raise Fault(404, "Trabajo no encontrado")
                    job = self.server.store.job(row)
                from multi_agent_dispatch import identity_of
                agent = identity_of(job)
                if agent is not None and not (job.get("payload") or {}).get("agent"):
                    # A job queued without an identity but linked to one of its provider's identities.
                    with self.server.store.db() as c:
                        from multi_agent_job_bridge import linked_identity
                        agent = linked_identity(c, job, agent)
                    job = {**job, "payload": {**job["payload"], "agent": agent}}
                if agent is None:
                    raise Fault(400, "No es trabajo de agente")
                secret = os.environ.get(
                    "FORGE_AGENT_SECRET_" + env_key(agent), ""
                )
                if not secret:
                    raise Fault(409, "Agente sin credencial")
                try:
                    from datetime import datetime, timezone
                    finished = job.get("finished")
                    if not isinstance(finished, (int, float)):
                        raise Fault(409, "Falta fecha de finalización")
                    message, signature = result_envelope(
                        job, agent=agent, director=director,
                        secret=secret,
                        redact_secrets=[*(os.environ.get("FORGE_AGENT_SECRET_" + env_key(n), "")
                                          for n in sorted(_IDS)), token],
                        now=datetime.fromtimestamp(
                            finished, timezone.utc
                        ),
                    )
                    added = GitHubStore(repo, branch, token).append(
                        message
                    )
                except ValueError:
                    raise Fault(409, "Trabajo aún no finalizado")
                except GitHubError:
                    raise Fault(502, "Error al guardar en GitHub")
                return self.send(
                    200,
                    {"appended": added, "message_id": message["id"]},
                )
            if path == "/api/multi-agent/publish" and post:
                # Owner-reviewed signed message -> GitHub Markdown only.
                from multi_agent_identity import verify
                from github_conversation_store import GitHubStore
                names = tuple(sorted(_IDS))
                secrets_by_agent = {
                    name: os.environ.get(
                        "FORGE_AGENT_SECRET_" + env_key(name), ""
                    )
                    for name in names
                }
                message = data.get("message")
                signature = data.get("signature", "")
                if not verify(message, signature, secrets_by_agent):
                    raise Fault(403, "Firma de agente inválida")
                token = os.environ.get("FORGE_GITHUB_TOKEN", "")
                repo = os.environ.get("FORGE_GITHUB_REPOSITORY", "")
                branch = os.environ.get("FORGE_GITHUB_BRANCH", "")
                if not token or not repo or not branch:
                    raise Fault(409, "GitHub no configurado")
                store = GitHubStore(repo, branch, token)
                from multi_agent_conversations import ConversationError
                from github_conversation_store import GitHubError
                try:
                    added = store.append(message)
                except (ConversationError, ValueError, KeyError):
                    raise Fault(400, "Mensaje inválido")
                except GitHubError:
                    raise Fault(502, "Error al guardar en GitHub")
                return self.send(200, {"appended": added})
            if path == "/api/multi-agent/dispatch" and post:
                # Explicit owner action, disabled until operator opts in.
                if os.environ.get("FORGE_AGENT_MANUAL_DISPATCH") != "1":
                    raise Fault(404, "Despacho no habilitado")
                from multi_agent_dispatch import profile_for
                from multi_agent_job_bridge import dispatch_one
                from multi_agent_projects import job_context
                agent = data.get("agent")
                target = data.get("target")
                if agent not in AGENT_WORKERS:
                    raise Fault(400, "Agente inválido")
                if not isinstance(target, str) or not OBJECT_ID.fullmatch(target):
                    raise Fault(400, "Equipo inválido")
                # Profile is derived, never supplied by the caller. The logical identity travels in the payload
                # (as in autonomous mode) so a shared execution profile (claude / claude-worker) never makes the
                # result be signed with, or attributed to, the wrong identity.
                from multi_agent_agents import provider_of, spec as agent_spec
                pinned = agent_spec(agent).model

                def context(task):
                    project = job_context(c, task["mission_id"])
                    if pinned:  # identities pinned to a model get it frozen into the job, as the processor does
                        return {**project, "agent_config": agent_settings.resolve(
                            c, agent, project.get("repository"), "worker")}
                    return project

                with self.server.store.db() as c:
                    job_id = dispatch_one(
                        c,
                        agent=agent,
                        store=self.server.store,
                        profile=profile_for(agent),
                        target=target,
                        context=context,
                        meta={"agent": agent, "provider": provider_of(agent)},
                    )
                return self.send(202, {"job_id": job_id})
            if path == "/api/jobs" and post:
                return self.send(201, self.server.store.enqueue(data))
            if len(parts) == 3 and parts[:2] == ["api", "jobs"] and not post:
                with self.server.store.db() as c:
                    row = c.execute("SELECT * FROM jobs WHERE id=?", (parts[2],)).fetchone()
                    if not row:
                        raise Fault(404, "Trabajo no encontrado")
                    return self.send(200, self.server.store.job(row))
            if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "cancel" and post:
                return self.send(200, self.server.store.cancel(parts[2]))
            if parts[:2] == ["api", "autonomy"]:
                return self.autonomy_admin(parts, post, data)
            raise Fault(404, "Ruta no encontrada")
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception as e:
            if self.body_pending:
                self.discard_body()
            try:
                if isinstance(e, Fault):
                    self.send(e.status, {"error": e.message})
                elif isinstance(e, AuthorityError):
                    self.send(e.status, {"error": e.message, "reasons": e.reasons})
                elif isinstance(e, EventConflict):
                    self.send(409, {"error": str(e)})
                elif isinstance(e, EventInvalid):
                    self.send(400, {"error": str(e)})
                elif isinstance(e, NotificationInvalid):
                    self.send(400, {"error": str(e)})
                elif isinstance(e, NotificationNotFound):
                    self.send(404, {"error": str(e)})
                elif isinstance(e, ChannelUnavailable):
                    self.send(409, {"error": str(e)})
                elif isinstance(e, ValueError):
                    # Internal messages are not echoed to clients.
                    print("Solicitud rechazada:", type(e).__name__, file=sys.stderr)
                    self.send(400, {"error": "Solicitud inválida"})
                else:
                    print("Error del controlador:", type(e).__name__, file=sys.stderr)
                    self.send(500, {"error": "Error interno del controlador"})
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass

    def audit_director(self, state):
        """The change is already stored; record who/what/when in the GitHub conversation too."""
        token, repo, branch = (os.environ.get(k, "") for k in
                               ("FORGE_GITHUB_TOKEN", "FORGE_GITHUB_REPOSITORY", "FORGE_GITHUB_BRANCH"))
        if not (token and repo and branch):
            return
        from datetime import datetime, timezone
        from github_conversation_store import GitHubError, GitHubStore
        try:
            from multi_agent_views import Recorder
            Recorder(self.server.store, GitHubStore(repo, branch, token)).append({
                "id": f"director-rev-{state['revision']}-{state['director']}",
                "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), "author": "system",
                "to": ["owner"], "mission_id": "controller", "kind": "decision",
                "text": f"The owner changed the active director to {state['director']} (revision {state['revision']})."})
        except (GitHubError, ValueError) as exc:
            print("Auditoría del director no registrada en GitHub:", type(exc).__name__, file=sys.stderr)

    def agent_director(self):
        """Active director: stored value, else the operator's FORGE_AGENT_DIRECTOR default."""
        from multi_agent_director import current
        with self.server.store.db() as c:
            return current(c, os.environ.get("FORGE_AGENT_DIRECTOR", ""))

    def login(self):
        """Throttles the browser login form per client address. Bearer API calls are not
        throttled: the admin key is a high-entropy random token, not a password."""
        key, now = self.client_address[0], time.time()
        with self.server.session_lock:
            if len(self.server.login_attempts) > 1024:
                self.server.login_attempts = {k: v for k, v in self.server.login_attempts.items()
                                              if v and now - v[-1] < 60}
            attempts = [t for t in self.server.login_attempts.get(key, []) if now - t < 60]
            if len(attempts) >= 10:
                raise Fault(429, "Espera un minuto antes de volver a intentar")
            attempts.append(now)
            self.server.login_attempts[key] = attempts
        token = self.body().get("token")
        if not isinstance(token, str):
            raise Fault(400, "Escribe la clave de administración")
        if not hmac.compare_digest(digest(token), self.server.config["admin_hash"]):
            raise Fault(401, "La clave no es correcta")
        sid = secrets.token_urlsafe(32)
        with self.server.session_lock:
            self.server.sessions = {k: v for k, v in self.server.sessions.items() if v > now}
            self.server.sessions[sid] = now + 12 * 3600
        secure = "; Secure" if self.server.config.get("url", "").startswith("https:") else ""
        self.send(200, {"ok": True}, headers={"Set-Cookie": f"forge_session={sid}; Path=/; HttpOnly; SameSite=Strict; Max-Age=43200{secure}"})


def detect_gpus():
    """NVIDIA inventory, respecting an inherited CUDA visibility restriction."""
    try:
        reply = subprocess.run(["nvidia-smi", "--query-gpu=index,uuid,name,memory.total,memory.free,utilization.gpu",
                                "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=3, check=True)
    except (OSError, subprocess.SubprocessError):
        return []
    def number(raw):
        try:
            value = float(raw.strip())
        except ValueError:
            return None
        return value if math.isfinite(value) else None  # The controller rejects NaN/Infinity.
    inventory = []
    for row in csv.reader(reply.stdout.splitlines(), skipinitialspace=True):
        # ASCII digits only and bounded: str.isdigit() accepts "²" and unbounded lengths.
        if len(row) != 6 or not re.fullmatch(r"[0-9]{1,4}", row[0].strip()) or not re.fullmatch(r"GPU-[A-Fa-f0-9-]+", row[1].strip()):
            continue
        inventory.append({"index": int(row[0]), "uuid": row[1].strip(), "name": row[2].strip(),
                          "memory_mb": number(row[3]), "free_mb": number(row[4]), "utilization": number(row[5])})
    mask = os.environ.get("CUDA_VISIBLE_DEVICES")
    if mask is None:
        return inventory
    selected = []
    for item in mask.split(","):
        key = item.strip()
        matches = [g for g in inventory if (key.isdigit() and g["index"] == int(key)) or (key.startswith("GPU-") and g["uuid"].startswith(key))]
        if len(matches) != 1:
            break  # Empty / -1 / unsupported identifiers cannot expose another GPU.
        if matches[0] not in selected:
            selected.append(matches[0])
    return selected


def machine_info():
    info = {"hostname": socket.gethostname(), "os": platform.system(), "cpu_count": os.cpu_count(),
            "python": platform.python_version()}
    try:
        import shutil
        usage = shutil.disk_usage(Path.cwd())
        info.update(disk_free_gb=round(usage.free / 2**30, 1))
        if sys.platform.startswith("linux"):
            mem = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
            info["ram_gb"] = round(int(mem["MemTotal"].split()[0]) / 1024**2, 1)
        elif sys.platform == "win32":
            import ctypes
            class Memory(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [(n, ctypes.c_ulonglong) for n in ("total", "avail", "page", "avail_page", "virtual", "avail_virtual", "extended")]
            m = Memory()
            m.length = ctypes.sizeof(m)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                info["ram_gb"] = round(m.total / 2**30, 1)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    info["gpus"] = detect_gpus()
    if info["gpus"]:
        info["gpu"] = ", ".join(g["name"] for g in info["gpus"])[:500]
    return info


def read_job_result(folder):
    """Structured answer a profile may leave in result.json. No file: None. A file
    that cannot be used is reported as {"data_error": reason}, never silently dropped."""
    path = folder / "result.json"
    try:
        if path.is_symlink():
            return {"data_error": "result.json is not a regular file"}
        with os.fdopen(os.open(path, os.O_RDONLY | NOFOLLOW | getattr(os, "O_NONBLOCK", 0)), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return {"data_error": "result.json is not a regular file"}
            raw = stream.read(30_001)
            if len(raw) > 30_000:
                return {"data_error": "result.json is larger than 30000 bytes"}
            value = json.loads(raw)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, UnicodeError):
        return {"data_error": "result.json is unreadable or not valid JSON"}
    return value if isinstance(value, dict) else {"data_error": "result.json is not a JSON object"}


def stop_process(proc, *, grace=2):
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=10)
        else:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        proc.kill()


def scoped_github_profile(argv):
    return "--isolate" in argv and any(arg == "--github-read-config" or arg.startswith("--github-read-config=")
                                       for arg in argv)


class NoWorkerRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Worker:
    def __init__(self, config, config_dir):
        self.config = config
        self.url = check_url(config["url"])
        self.base = self.url + "/api/worker/" + config["node_id"]
        self.work = Path(config["work_dir"])
        if not self.work.is_absolute():
            self.work = Path(config_dir) / self.work
        self.work = self.work.resolve()
        self.work.mkdir(parents=True, exist_ok=True)
        self.stop = threading.Event()
        self.cancel = threading.Event()
        self.uncertain = threading.Event()
        self.lock = threading.Lock()
        self.active, self.thread = None, None
        self.output = ""
        self.log_generation = 0
        self.info = machine_info()
        self.profiles = config.get("profiles", {})
        for name, profile in self.profiles.items():
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", name) or not isinstance(profile, dict):
                raise ValueError("Perfil inválido")
            command = profile.get("argv")
            if not isinstance(command, list) or not command or any(not isinstance(x, str) for x in command):
                raise ValueError("Cada perfil necesita argv como lista de argumentos")
            modes = profile.get("compute", ["cpu"])
            if not isinstance(modes, list) or not modes or any(m not in ("cpu", "gpu") for m in modes):
                raise ValueError("El cómputo de cada perfil debe ser una lista con cpu y/o gpu")
        self.capabilities = ["system.info"] + (["python.run"] if config.get("allow_python", False) else [])
        self.capabilities += ["profile:" + name for name in self.profiles]
        self.refresh_compute()

    def refresh_compute(self):
        gpu = bool(self.info.get("gpus"))
        modes = {"system.info": ["cpu"]}
        if self.config.get("allow_python", False):
            modes["python.run"] = ["cpu", "gpu"] if gpu else ["cpu"]
        for name, profile in self.profiles.items():
            modes["profile:" + name] = [m for m in profile.get("compute", ["cpu"]) if m == "cpu" or gpu]
        self.info["compute_modes"] = modes
        self.info["worker_version"] = VERSION
        self.info["scoped_github_profiles"] = [
            "profile:" + name for name, profile in self.profiles.items()
            if name.startswith("agent.") and scoped_github_profile(profile["argv"])
        ]

    def compute_environment(self, typ, mode):
        if mode not in COMPUTE_MODES:
            raise ValueError("Recurso de cómputo inválido")
        if mode == "auto":
            return {"FORGE_COMPUTE": "auto", "FORGE_DEVICE": "auto"}
        if mode not in self.info.get("compute_modes", {}).get(typ, []):
            raise ValueError("La herramienta no admite " + mode.upper() + " en este equipo")
        if mode == "cpu":
            return {"FORGE_COMPUTE": "cpu", "FORGE_DEVICE": "cpu", "CUDA_VISIBLE_DEVICES": "-1"}
        gpus = detect_gpus()  # Recheck at launch, not only at the last heartbeat.
        if not gpus:
            raise ValueError("La GPU NVIDIA ya no está disponible. El trabajo no se ejecutó en CPU.")
        gpu = max(gpus, key=lambda g: g.get("free_mb") or 0)
        return {"FORGE_COMPUTE": "gpu", "FORGE_DEVICE": "cuda:0", "CUDA_VISIBLE_DEVICES": gpu["uuid"],
                "FORGE_GPU_NAME": gpu["name"], "FORGE_GPU_UUID": gpu["uuid"]}

    def api(self, action, data):
        req = urllib.request.Request(self.base + "/" + action, json.dumps(data, ensure_ascii=False).encode(),
                                     {"Content-Type": "application/json", "Authorization": "Bearer " + self.config["token"]}, method="POST")
        # Never forward machine credentials to redirects.
        try:
            with urllib.request.build_opener(NoWorkerRedirect()).open(req, timeout=10) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise WorkerUnauthorized() from None
            raise

    def publish_github(self, job, request, folder, *, deadline=None):
        if job.get("github_publish") is not True or job["type"] not in github_publication.EXECUTORS:
            raise ValueError("El trabajo carece de capacidad de publicación")
        now = time.monotonic()
        deadline = min(deadline, now + 280) if deadline is not None else now + 280
        cancelled = threading.Event()

        def remaining():
            seconds = deadline - time.monotonic()
            if seconds <= 0 or cancelled.is_set() or self.cancel.is_set() or self.stop.is_set():
                raise OSError("GitHub publication interrupted")
            return seconds

        def upload():
            remaining()
            stream, size = github_publication.open_bundle(folder / "publication.bundle")
            with stream:
                headers = {"Content-Type": "application/octet-stream", "Content-Length": str(size),
                           "Authorization": "Bearer " + self.config["token"], "X-Forge-Lease": job["lease"],
                           "X-Forge-Commit": request["commit"], "X-Forge-Operation": request["operation"]}
                req = urllib.request.Request(f"{self.base}/publication/{job['id']}", stream, headers, method="POST")
                with urllib.request.build_opener(NoWorkerRedirect()).open(req, timeout=remaining()) as response:
                    return json.load(response)

        def retry_upload():
            try:
                return upload()
            except urllib.error.HTTPError as exc:
                if exc.code < 500:
                    raise
                exc.close()
            except (urllib.error.URLError, TimeoutError, http.client.RemoteDisconnected, http.client.IncompleteRead):
                remaining()
            try:
                return upload()
            except urllib.error.HTTPError as exc:
                if exc.code >= 500:
                    raise
                exc.close()
                raise OSError("GitHub publication could not be reconciled after an ambiguous response") from exc
            except http.client.IncompleteRead as exc:
                raise OSError("GitHub publication returned an incomplete response") from exc

        result = queue.Queue(maxsize=1)

        def transfer():
            try:
                result.put((retry_upload(), None))
            except Exception as exc:
                result.put((None, exc))

        remaining()
        threading.Thread(target=transfer, daemon=True).start()
        try:
            while True:
                try:
                    receipt, error = result.get(timeout=min(0.2, remaining()))
                    if error is not None:
                        raise error
                    return receipt
                except queue.Empty:
                    continue
        finally:
            cancelled.set()

    def log(self, text, generation=None):
        with self.lock:
            if generation is not None and generation != self.log_generation:
                return
            if len(self.output) < MAX_LOG:
                self.output = (self.output + text)[:MAX_LOG]

    def execute(self, job):
        # The ID becomes a directory and file name: never trust it to stay inside work_dir.
        if not isinstance(job.get("id"), str) or not OBJECT_ID.fullmatch(job["id"]):
            raise ValueError("Identificador de trabajo inválido")
        with self.lock:
            self.log_generation += 1
            generation = self.log_generation
            self.output = ""
        result, error, status = None, None, "succeeded"
        proc = None
        stop_grace = 2
        pooled = job["type"].startswith("profile:agent.") and job["payload"].get("pool_only") is True
        try:
            if pooled:
                folder = Path(tempfile.mkdtemp(prefix=job["id"] + "-", dir=self.work))
            else:
                folder = self.work / job["id"]
                folder.mkdir(exist_ok=True)
            (folder / "payload.json").write_text(json.dumps(job["payload"], ensure_ascii=False, indent=2), encoding="utf-8")
            typ = job["type"]
            mode = job.get("compute", "auto")
            compute_env = self.compute_environment(typ, mode)
            if typ == "system.info":
                result = machine_info()
                self.log(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
            else:
                if typ == "python.run" and self.config.get("allow_python", False):
                    script = folder / "task.py"
                    script.write_text(job["payload"]["code"], encoding="utf-8")
                    argv, cwd = [sys.executable, "-u", str(script)], folder
                elif typ.startswith("profile:") and typ[8:] in self.profiles:
                    profile = self.profiles[typ[8:]]
                    argv = profile["argv"]
                    if typ.startswith("profile:agent.") and scoped_github_profile(argv):
                        # Allow the runner to revoke its GitHub App token before SIGKILL.
                        stop_grace = 10
                    cwd = Path(profile["cwd"]).expanduser().resolve() if profile.get("cwd") else folder
                else:
                    raise ValueError("Herramienta no habilitada en este equipo")
                env = dict(os.environ, FORGE_PAYLOAD_PATH=str(folder / "payload.json"), FORGE_JOB_DIR=str(folder), PYTHONIOENCODING="utf-8")
                env.update(compute_env)
                env.pop("FORGE_JOB_GITHUB_WRITE", None)
                env.pop("FORGE_JOB_GITHUB_PUBLISH", None)
                if typ in github_publication.EXECUTORS and job.get("github_publish") is True:
                    env["FORGE_JOB_GITHUB_PUBLISH"] = "1"
                opts = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
                proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **opts)
                def drain():
                    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                    try:
                        while True:
                            chunk = proc.stdout.read1(4096)
                            if not chunk:
                                self.log(decoder.decode(b"", final=True), generation)
                                break
                            self.log(decoder.decode(chunk), generation)
                    finally:
                        proc.stdout.close()
                reader = threading.Thread(target=drain, daemon=True)
                reader.start()
                deadline = time.monotonic() + job["timeout"]
                while proc.poll() is None:
                    if self.cancel.is_set() or self.stop.is_set():
                        uncertain = pooled and (self.stop.is_set() or self.uncertain.is_set())
                        status, error = ("interrupted", "Ejecución interrumpida. Revisa sus efectos antes de continuar.") if uncertain else (
                            "cancelled", "Trabajo detenido")
                        stop_process(proc, grace=stop_grace)
                        break
                    if time.monotonic() >= deadline:
                        status, error = ("interrupted" if pooled else "failed"), "Se agotó la duración máxima del trabajo"
                        stop_process(proc, grace=stop_grace)
                        break
                    self.stop.wait(0.2)
                proc.wait(timeout=10)
                reader.join(timeout=2)
                result = {"exit_code": proc.returncode, "work_dir": str(folder), "compute": mode,
                          "device": compute_env["FORGE_DEVICE"]}
                if "FORGE_GPU_NAME" in compute_env:
                    result["gpu"] = compute_env["FORGE_GPU_NAME"]
                if typ.startswith("profile:") and (data := read_job_result(folder)) is not None:
                    result["data"] = data
                    request = data.pop("github_request", None)
                    data.pop("github_publication", None)
                    if request is not None and status == "succeeded" and proc.returncode == 0:
                        try:
                            publication = self.publish_github(job, request, folder, deadline=deadline)
                            data["github_publication"] = publication
                            pull_state = publication.get("pull_request_state")
                            if publication.get("publication_state") == "reconciliation_required":
                                status, error = "interrupted", "La rama se publicó y el PR requiere reconciliación"
                            elif pull_state == "closed":
                                status, error = "failed", "Publicación bloqueada por el cierre del PR"
                            elif pull_state == "superseded":
                                status, error = "failed", "El PR abierto apunta a un commit diferente"
                            elif pull_state == "merged" and publication.get("pull_request_head_sha"):
                                status, error = "failed", "El PR se fusionó con un commit diferente"
                        except urllib.error.HTTPError as exc:
                            exc.close()
                            status = "interrupted" if exc.code >= 500 else "failed"
                            error = f"Forge no confirmó la publicación GitHub (HTTP {exc.code})"
                        except (OSError, ValueError, TypeError, KeyError):
                            status, error = "interrupted", "Forge no confirmó la publicación GitHub"
                if status == "succeeded" and proc.returncode != 0:
                    uncertain = pooled and (proc.returncode < 0 or result.get("data", {}).get("interrupted") is True)
                    status = "interrupted" if uncertain else "failed"
                    error = f"El proceso terminó con código {proc.returncode}"
        except Exception as exc:
            if proc is not None:
                stop_process(proc, grace=stop_grace)
            status, error = "failed", str(exc)[:2000]
        with self.lock:
            done = {"lease": job["lease"], "status": status, "result": result, "error": error, "output": self.output}
        # Keep a durable local receipt until the controller acknowledges it.
        outbox = self.work / (job["id"] + ".outbox.json")
        temporary = outbox.with_suffix(".tmp")
        with open(temporary, "w", encoding="utf-8") as f:
            f.write(json.dumps(done, ensure_ascii=False))
            f.flush()
            os.fsync(f.fileno())
        durable_replace(temporary, outbox)

    def set_aside(self, path, jid, suffix, reason):
        # Late or rejected results remain on disk for manual reconciliation, never silently discarded.
        path.rename(path.with_name(jid + suffix))
        print(reason, jid, flush=True)

    def flush_outbox(self):
        """Deliver pending results. Unreadable files and permanent rejections are set
        aside so one bad receipt cannot keep the worker offline; a 401 is raised as
        WorkerUnauthorized and the receipt stays queued."""
        for path in sorted(self.work.glob("*.outbox.json")):
            jid = path.name.split(".")[0]
            try:
                data = read_json(path)
            except (ValueError, UnicodeError, OSError):
                data = None
            if not OBJECT_ID.fullmatch(jid) or not isinstance(data, dict):
                self.set_aside(path, jid if OBJECT_ID.fullmatch(jid) else uuid.uuid4().hex, ".corrupt-outbox.json",
                               "Recibo local ilegible apartado para revisión:")
                continue
            try:
                self.api("complete/" + jid, data)
                path.rename(path.with_name(jid + ".receipt.json"))
            except urllib.error.HTTPError as exc:
                if exc.code in (403, 409):
                    self.set_aside(path, jid, ".unaccepted-result.json", "Resultado conservado localmente; trabajo interrumpido:")
                elif exc.code in (400, 413):
                    self.set_aside(path, jid, ".rejected-result.json", "El controlador rechazó el resultado; conservado localmente:")
                else:
                    raise

    def run(self):
        """Returns a process exit status: 0 after a requested stop, EXIT_UNAUTHORIZED
        when the controller rejects this worker's credential."""
        print("Forge Link ·", self.config.get("name", "Equipo"), "·", self.url, flush=True)
        print("Herramientas:", ", ".join(self.capabilities), flush=True)
        last_ok, last_report = time.monotonic(), 0
        status = 0
        try:
            while not self.stop.is_set():
                try:
                    # A finished thread may still have an undelivered result; flush before claiming.
                    self.flush_outbox()
                    if self.active and self.thread and not self.thread.is_alive():
                        self.active, self.thread = None, None
                    if time.monotonic() - last_report > 60:
                        self.info = machine_info()
                        self.refresh_compute()
                        last_report = time.monotonic()
                    with self.lock:
                        active = {"id": self.active["id"], "lease": self.active["lease"], "output": self.output} if self.active else None
                    reply = self.api("heartbeat", {"info": self.info, "capabilities": self.capabilities, "active": active})
                    last_ok = time.monotonic()
                    if reply.get("cancel"):
                        self.cancel.set()
                    if not self.active:
                        job = self.api("claim", {}).get("job")
                        if job and not (isinstance(job.get("id"), str) and OBJECT_ID.fullmatch(job["id"])):
                            print("Trabajo ignorado: identificador inválido del controlador", flush=True)
                        elif job:
                            self.active, self.output = job, ""
                            self.cancel.clear()
                            self.uncertain.clear()
                            self.thread = threading.Thread(target=self.execute, args=(job,), daemon=True)
                            self.thread.start()
                    self.stop.wait(3)
                except WorkerUnauthorized:
                    # Revoked or wrong credential: stop visibly instead of looking "pending" forever.
                    print("El controlador rechazó la credencial de este equipo (HTTP 401). "
                          "El agente se detiene; los recibos pendientes se conservan.", file=sys.stderr, flush=True)
                    status = EXIT_UNAUTHORIZED
                    break
                except (OSError, ValueError, urllib.error.URLError) as exc:
                    print("Conexión pendiente:", type(exc).__name__, getattr(exc, "code", ""), flush=True)
                    if time.monotonic() - last_ok > 55:
                        self.uncertain.set()
                        self.cancel.set()
                    self.stop.wait(5)
        finally:
            self.stop.set()
            self.cancel.set()
            if self.thread:
                self.thread.join(timeout=15)
            if status == 0:
                try:
                    self.flush_outbox()
                except (OSError, ValueError, urllib.error.URLError, WorkerUnauthorized):
                    pass
        return status


def main():
    if sys.version_info < (3, 11):
        raise SystemExit("Necesitas Python 3.11 o posterior")
    p = argparse.ArgumentParser(description="Forge Link · trabajos entre VPS y PC")
    sub = p.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="Crear controlador y clave de administración")
    init.add_argument("--data", default="./forge-data")
    init.add_argument("--url", default="http://127.0.0.1:8787")
    server = sub.add_parser("server", help="Iniciar panel y API")
    server.add_argument("--data", default="./forge-data")
    server.add_argument("--host", default="127.0.0.1")
    server.add_argument("--port", type=int, default=8787)
    reporter = sub.add_parser("reporter-token", help="Crear credencial de solo escritura para eventos")
    reporter.add_argument("--data", default="./forge-data")
    reporter.add_argument("--rotate", action="store_true", help="Revocar la credencial anterior")
    admin = sub.add_parser("admin-token", help="Reemplazar la clave de administración")
    admin.add_argument("--data", default="./forge-data")
    admin.add_argument("--rotate", action="store_true", help="Revocar la clave anterior")
    for name, text in (("supervisor-token", "Crear credencial del supervisor (leer, reclamar y reportar)"),
                       ("activity-token", "Crear credencial de colectores de actividad/capacidad")):
        scoped = sub.add_parser(name, help=text)
        scoped.add_argument("--data", default="./forge-data")
        scoped.add_argument("--rotate", action="store_true", help="Revocar la credencial anterior")
        scoped.add_argument("--output", help="Escribir el token en este fichero nuevo (0600) en vez de mostrarlo")
    agent = sub.add_parser("worker", help="Conectar equipo al controlador")
    agent.add_argument("--config", required=True)
    args = p.parse_args()
    try:
        run_command(args)
    except UnsafeData as exc:
        raise SystemExit(str(exc)) from None


def run_command(args):
    if args.command == "init":
        url = check_url(args.url)
        data = Path(args.data).resolve()
        if os.path.lexists(data / "controller.json"):
            raise SystemExit("Ya existe un controlador en " + str(data) + ". Usa admin-token --rotate para cambiar la clave.")
        private_directory(data, create=True)
        token = secrets.token_urlsafe(36)
        secure_write(data / "controller.json", {"url": url, "admin_hash": digest(token)})
        print("Controlador creado en", data)
        print("Clave de administración (guárdala, se muestra una sola vez):\n" + token)
    elif args.command in ("supervisor-token", "activity-token"):
        data = Path(args.data).resolve()
        key = args.command.split("-")[0] + "_hash"
        token = secrets.token_urlsafe(36)
        output = Path(args.output).resolve() if args.output else None
        if output and os.path.lexists(output):
            raise SystemExit("El fichero de salida ya existe; no se sobrescribe.")
        def change(config):
            if config.get(key) and not args.rotate:
                raise SystemExit("Ya existe esa credencial. Utiliza --rotate para revocarla expresamente.")
            config[key] = digest(token)
        update_config(data, change)
        if output:
            fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(token + "\n")
            print("Token guardado en", output, "(0600). Reinicia el controlador para cargarlo.")
        else:
            print("Token (se muestra una sola vez):\n" + token)
            print("Reinicia el controlador para cargar la credencial nueva.")
    elif args.command in ("reporter-token", "admin-token"):
        data = Path(args.data).resolve()
        key = "reporter_hash" if args.command == "reporter-token" else "admin_hash"
        token = secrets.token_urlsafe(36)
        def change(config):
            if config.get(key) and not args.rotate:
                raise SystemExit("Ya existe esa credencial. Utiliza --rotate para revocarla expresamente.")
            config[key] = digest(token)
        update_config(data, change)
        if key == "reporter_hash":
            print("Token de eventos (se muestra una sola vez):\n" + token)
            print("Reinicia el controlador para cargar la credencial nueva.")
        else:
            print("Clave de administración nueva (se muestra una sola vez):\n" + token)
            print("Reinicia el controlador: hasta entonces la clave anterior sigue activa. "
                  "El reinicio también cierra todas las sesiones del navegador.")
    elif args.command == "server":
        if os.name != "nt":
            os.umask(0o077)  # Files created by the controller (SQLite WAL, temp files) stay private.
        data = Path(args.data).resolve()
        if not (data / "controller.json").is_file():
            raise SystemExit("No hay controlador en " + str(data) + ". Ejecuta init primero.")
        private_directory(data)  # Refuses a shared or foreign directory; never chmods it.
        # Exclusive per-directory lock BEFORE recover(): a second instance must never
        # mark the first instance's running jobs as interrupted.
        instance_lock = lock_instance(data)  # noqa: F841 - held for the process lifetime
        config = read_private_json(data / "controller.json")
        store = Store(data / "forge.sqlite3")
        store.recover()
        server = Controller((args.host, args.port), store, config)
        print(f"Forge Link · http://{args.host}:{args.port} · Ctrl+C para detener", flush=True)
        processor = None
        import multi_agent_processor
        if multi_agent_processor.enabled(os.environ):
            # Opt-in autonomy: stays idle (and says why) unless fully configured.
            processor = multi_agent_processor.Runner(store, os.environ)
            processor.start()
            print("Procesador multiagente activado (FORGE_AGENT_AUTONOMOUS=1)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if processor:
                processor.stop()
            server.server_close()
    else:
        config_path = Path(args.config).resolve()
        worker = Worker(read_json(config_path), config_path.parent)
        def shutdown(*_):
            worker.stop.set()
        signal.signal(signal.SIGINT, shutdown)
        signal.signal(signal.SIGTERM, shutdown)
        raise SystemExit(worker.run())


if __name__ == "__main__":
    main()
