#!/usr/bin/env python3
"""ForgeLink unattended-delivery supervisor, adapter and CLIs (block G).

Subcommands (see docs/AUTONOMY.md):
  supervise         one supervisor tick: claim an authorized mission from ForgeLink and
                    run it through the REAL scripts/delivery_workflow.py Controller with
                    an authority adapter (revalidation, heartbeats, round sync).
  policy-approve    operator: approve a plan hash for a local project policy.
  checkout-observe  inspect the checkout of a locally approved plan.
  activity report   collector: report manual busy/idle for codex/claude.
  activity wrap     wrapper: run a manual agent command, reporting busy while it runs.
  capacity report   post a structured provider report (JSON) or parse a provider stream.
  admin ...         manage objectives/missions/authorization/human actions/settings.

Credentials are read only from private files (0600, owned, not symlinks). Redirects are
refused and plain HTTP is accepted only on loopback, never through a proxy. Provider
credentials, prompts and logs never leave this machine; ForgeLink receives only bounded
state, hashes and commit identifiers.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(1, str(HERE.parent))
import delivery_workflow as dw  # noqa: E402  The real, existing controller.
from emit_agent_event import base_url, strict_loads  # noqa: E402
from multi_agent_projects import valid_repo  # noqa: E402

MAX_FILE = 1_000_000
EXIT_OK, EXIT_CONFIG, EXIT_BLOCKED, EXIT_OFFLINE, EXIT_RECOVERY = 0, 1, 2, 3, 4


class Refused(Exception):
    """Local configuration or policy refusal; message is safe to print."""


class Offline(Exception):
    """ForgeLink unreachable or temporarily failing: start no new agent phases."""


class ApiError(Exception):
    def __init__(self, status, message, reasons=()):
        super().__init__(f"HTTP {status}: {message}")
        self.status, self.message, self.reasons = status, message, list(reasons)


class AuthorityDeferred(dw.Blocked):
    """Raised inside the controller to refuse a dispatch; the phase is preserved."""


# ---- private files ---------------------------------------------------------------------
def read_private(path, limit=MAX_FILE):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        raise Refused(f"No se pudo abrir {path} (no puede ser un enlace simbólico)") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077 or st.st_size > limit:
            raise Refused(f"{path} debe ser un fichero propio, normal y 0600")
        return os.read(fd, limit + 1).decode("utf-8")
    finally:
        os.close(fd)


def read_private_json(path):
    try:
        value = strict_loads(read_private(path))
    except ValueError:
        raise Refused(f"{path} no es JSON estándar") from None
    if not isinstance(value, dict):
        raise Refused(f"{path} debe contener un objeto JSON")
    return value


def read_token(path):
    token = read_private(path, 4096).strip()
    if not 16 <= len(token) <= 512 or any(ch.isspace() or ord(ch) < 33 for ch in token):
        raise Refused("Token inválido en " + str(path))
    return token


def write_private_json(path, value):
    path = Path(path)
    tmp = path.with_name("." + path.name + "." + secrets.token_hex(4) + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        # The rename itself is durable only once the directory entry is synced.
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def private_dir(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise Refused(f"{path} debe ser un directorio propio 0700")
    return path


def absolute(value, what):
    if not isinstance(value, str) or not value.startswith("/"):
        raise Refused(what + " debe ser una ruta absoluta")
    return Path(value)


# ---- HTTP client -------------------------------------------------------------------------
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    def __init__(self, url, token, timeout=15):
        self.url = base_url(url or "")
        if not self.url:
            raise Refused("URL inválida: HTTPS, o HTTP solo en loopback; sin ruta, credenciales ni parámetros")
        self.token, self.timeout = token, timeout

    def call(self, method, path, data=None):
        body = None if data is None else json.dumps(data, allow_nan=False).encode()
        headers = {"Authorization": "Bearer " + self.token}
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.url + path, body, headers, method=method)
        # Never follow redirects with the token; never hand it to a proxy.
        opener = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=self.timeout) as response:
                value = strict_loads(response.read(4_000_000).decode("utf-8"))
                return value if isinstance(value, dict) else {}
        except urllib.error.HTTPError as exc:
            if exc.code == 429 or exc.code >= 500:
                raise Offline(f"HTTP {exc.code}") from None
            message, reasons = "", []
            if 300 <= exc.code < 400:
                message = "redirección rechazada; el token no se reenvió"
            else:
                with contextlib.suppress(Exception):
                    reply = strict_loads(exc.read(65_536).decode("utf-8"))
                    message = str(reply.get("error", ""))[:500]
                    reasons = [str(r)[:300] for r in reply.get("reasons", [])[:20]]
            raise ApiError(exc.code, message, reasons) from None
        except (OSError, ValueError) as exc:
            raise Offline(type(exc).__name__) from None


# ---- local policy ------------------------------------------------------------------------
def load_policy(path):
    policy = read_private_json(path)
    projects = policy.get("projects")
    if not isinstance(projects, dict) or not projects:
        raise Refused("La política local necesita projects")
    for name, project in projects.items():
        if not dw.ID.fullmatch(name) or not isinstance(project, dict):
            raise Refused("Proyecto inválido en la política")
        absolute(project.get("source"), "source")
        absolute(project.get("run_root"), "run_root")
        hashes = project.get("approved_plan_hashes", [])
        if not isinstance(hashes, list) or not all(isinstance(h, str) and len(h) == 64 for h in hashes):
            raise Refused("approved_plan_hashes inválido")
    return policy


def check_policy(policy, project, plan, plan_hash):
    """Execution needs an operator-approved local policy: same repo and exact plan hash.
    The plan hash covers every argv, path, role and verifier the controller will run."""
    entry = policy["projects"].get(project)
    if entry is None:
        raise Refused("Proyecto sin política local")
    if dw.digest(plan) != plan_hash:
        raise Refused("El plan recibido no corresponde a su hash")
    if plan_hash not in entry.get("approved_plan_hashes", []):
        raise Refused("Hash de plan no aprobado en la política local")
    if Path(plan["source"]).resolve() != Path(entry["source"]).resolve():
        raise Refused("El repositorio del plan no es el de la política local")
    dw.validate(plan)
    return entry


GITHUB_ORIGIN = re.compile(
    r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)",
    re.ASCII | re.IGNORECASE,
)


def observe_checkout(policy, project, plan, plan_hash):
    """Observe a locally approved Git checkout without reading credentials or contacting GitHub."""
    entry = check_policy(policy, project, plan, plan_hash)
    declared = plan.get("repository")
    if not valid_repo(declared):
        raise Refused("El plan necesita una identidad de repositorio declarada")
    source = Path(entry["source"]).resolve()
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1",
           "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}

    def git(*args):
        try:
            return subprocess.check_output(
                ["/usr/bin/git", *args], cwd=source, env=env, stderr=subprocess.DEVNULL, timeout=5,
            ).splitlines()
        except (OSError, subprocess.SubprocessError):
            raise Refused("Git no pudo verificar el checkout aprobado") from None

    def directory_identity(path):
        try:
            info = path.stat()
        except OSError:
            raise Refused("El checkout aprobado cambió durante la observación") from None
        return info.st_dev, info.st_ino

    checkout_identity = directory_identity(source)
    git_dirs = git("rev-parse", "--absolute-git-dir")
    if len(git_dirs) != 1:
        raise Refused("Git no devolvió el directorio del checkout")
    git_dir = Path(os.fsdecode(git_dirs[0]))
    git_identity = directory_identity(git_dir)
    if git("rev-parse", "--show-toplevel") != [os.fsencode(source)]:
        raise Refused("El source aprobado no es la raíz del checkout")
    origin = git("remote", "get-url", "--all", "origin")
    match = GITHUB_ORIGIN.fullmatch(os.fsdecode(origin[0])) if len(origin) == 1 else None
    observed = match[1].lower().removesuffix(".git") if match else ""
    if not valid_repo(observed) or observed != declared.lower():
        raise Refused("El remoto origin no coincide con el repositorio declarado")
    commits = git("rev-parse", "--verify", "HEAD^{commit}")
    if len(commits) != 1 or not re.fullmatch(rb"[0-9a-f]{40}", commits[0]):
        raise Refused("Git no devolvió un commit HEAD válido")
    if (git("remote", "get-url", "--all", "origin") != origin
            or git("rev-parse", "--verify", "HEAD^{commit}") != commits
            or git("rev-parse", "--absolute-git-dir") != git_dirs
            or directory_identity(source) != checkout_identity
            or directory_identity(git_dir) != git_identity):
        raise Refused("El checkout aprobado cambió durante la observación")
    return {"project": project, "plan_hash": plan_hash, "repository": declared.lower(),
            "head": commits[0].decode("ascii"), "observed_at": time.time()}


def policy_approve(policy_path, project, plan_path):
    policy = load_policy(policy_path)
    if project not in policy["projects"]:
        raise Refused("Proyecto no definido en la política")
    plan = strict_loads(Path(plan_path).read_text(encoding="utf-8"))
    dw.validate(plan)
    if Path(plan["source"]).resolve() != Path(policy["projects"][project]["source"]).resolve():
        raise Refused("El source del plan no coincide con la política")
    plan_hash = dw.digest(plan)
    hashes = policy["projects"][project].setdefault("approved_plan_hashes", [])
    if plan_hash not in hashes:
        hashes.append(plan_hash)
    write_private_json(policy_path, policy)
    return plan_hash


def submit_checkout(client, policy, mission_id, project, *, expected_plan_hash=None):
    if not dw.ID.fullmatch(mission_id):
        raise Refused("Identificador de misión inválido")
    if project not in policy["projects"]:
        raise Refused("Proyecto sin política local")
    route = f"/api/supervisor/missions/{mission_id}"
    target = client.call("POST", route + "/checkout-target", {"project": project})
    if expected_plan_hash is not None and target["plan_hash"] != expected_plan_hash:
        raise Refused("El plan cambió después del sondeo del supervisor")
    observation = observe_checkout(policy, project, target["plan"], target["plan_hash"])
    observation.update(version=target["version"], snapshot_hash=target["snapshot_hash"])
    return client.call("POST", route + "/checkout-receipt", observation)


# ---- authority adapter (hooks into the real Controller) -----------------------------------
LOCAL_TO_SERVER = {"pending": "pending", "running": "running", "technical_approved": "technical_approved",
                   "max_rounds_reached": "max_rounds_reached"}


def block_summary(state):
    out = {}
    items = list(state["blocks"].items()) + [("integration", state["integration"])]
    for key, local in items:
        status = LOCAL_TO_SERVER.get(local.get("status"))
        if status is None:  # Local "blocked": classify honestly.
            error = local.get("error") or ""
            if error.startswith("ForgeLink"):
                status = "deferred"
            elif local.get("capacity") or "capacity" in error.lower() or "Provider" in error:
                status = "waiting_capacity"
            else:
                status = "blocked"
        checkpoint = local.get("checkpoint")
        item = {"status": status, "phase": local.get("phase", "prepare"),
                "checkpoint": checkpoint if isinstance(checkpoint, str) and len(checkpoint) == 40 else None}
        if key != "integration":
            item["round"] = min(local.get("round", 1), dw.MAX_ROUNDS + 1)
        if status in ("blocked", "waiting_capacity", "deferred"):
            item["error"] = (local.get("error") or "")[:300]
        if status == "technical_approved" and not item["checkpoint"]:
            item["status"] = "running"  # Never claim approval without a checkpoint reference.
        out[key] = item
    return out


class ForgeLinkAuthority:
    """Revalidates every controller execution with ForgeLink and keeps the lease alive.

    Refusals raise AuthorityDeferred; the controller preserves phase and round. A
    heartbeat stop signal (manual work, revocation, cancellation, plan change) never
    kills a running process: it only prevents the next dispatch (cooperative yield)."""

    def __init__(self, client, claim, run_id, heartbeat_seconds=60, capacity=None):
        self.client, self.claim, self.run_id = client, claim, run_id
        self.heartbeat_seconds = heartbeat_seconds
        self.capacity = capacity  # CapacityOutbox: durable, flushed before every dispatch.
        self.stop_reasons, self.offline, self.lost = [], False, False
        self.dispatched = []
        self.controller = None
        self._stop = threading.Event()
        self._thread = None
        self.lock = threading.Lock()

    def credentials(self):
        return {"generation": self.claim["generation"], "token": self.claim["token"],
                "version": self.claim["version"], "plan_hash": self.claim["plan_hash"]}

    def before_dispatch(self, controller, block_id, name, role, writable):
        """Called by the controller under its dispatch mutex, after the runtime lease and
        local gates, immediately before Popen. Returns the grant ticket."""
        with self.lock:
            if self.offline:
                raise AuthorityDeferred("ForgeLink offline: no new phases; in-flight work preserved")
            if self.lost:
                raise AuthorityDeferred("ForgeLink lease lost: no new phases")
            if self.stop_reasons:
                raise AuthorityDeferred("ForgeLink deferred: " + "; ".join(self.stop_reasons)[:250])
        if self.capacity is not None:
            try:
                self.capacity.flush(self.client)  # Observed quota first, then any new call.
            except Offline:
                with self.lock:
                    self.offline = True
                raise AuthorityDeferred("ForgeLink offline: pending capacity reports; no new phases") from None
            except Quarantined as exc:
                raise AuthorityDeferred("ForgeLink deferred: capacity reconciliation required: " + str(exc)) from None
        kind ="verifier" if role is None else ("developer" if writable else "reviewer")
        local = controller.state["integration" if block_id == "integration" else "blocks"]
        local = local if block_id == "integration" else local[block_id]
        payload = dict(self.credentials(), block_id=block_id, kind=kind, run_id=self.run_id,
                       round=local.get("round", 1))
        if role is not None:
            payload["provider"] = role["provider"]
        try:
            reply = self.client.call("POST", f"/api/supervisor/missions/{self.claim['mission_id']}/dispatch", payload)
        except Offline:
            with self.lock:
                self.offline = True
            raise AuthorityDeferred("ForgeLink offline: no new phases; in-flight work preserved") from None
        except ApiError as exc:
            if exc.status == 409 and "Lease" in exc.message:
                with self.lock:
                    self.lost = True
            raise AuthorityDeferred("ForgeLink deferred: " + exc.message[:250]) from None
        self.dispatched.append({"block": block_id, "name": name, "kind": kind, "rounds_used": reply.get("rounds_used")})
        return {"dispatch_id": reply.get("dispatch_id"), "block": block_id, "name": name}

    def after_result(self, ticket, role, report, artifact=None):
        """Live structured quota of the call just finished, linked to its grant. Queued
        durably (with the local artifact name that identifies any local rejection record)
        before delivery; an undelivered or refused report blocks every later dispatch."""
        windows = quota_windows(report.get("quotas", []))
        if not windows or self.capacity is None:
            return
        payload = {"provider": role["provider"], "source": "controller-live", "observed_at": None,
                   "windows": windows}
        if ticket and isinstance(ticket.get("dispatch_id"), int):
            payload["dispatch_id"] = ticket["dispatch_id"]
        else:  # No grant link (should not happen under an authority): still keyed and auditable.
            payload["report_id"] = "artifact-" + hashlib.sha256(str(artifact).encode()).hexdigest()[:32]
        self.capacity.add(payload, artifact)
        try:
            self.capacity.flush(self.client)
        except Offline:
            with self.lock:
                self.offline = True
        except Quarantined as exc:
            with self.lock:
                self.stop_reasons = self.stop_reasons or ["capacity reconciliation required: " + str(exc)]

    def snapshot(self):
        with self.controller.mutex:
            return json.loads(json.dumps(self.controller.state))

    def checkpoint(self, state):
        path = self.controller.run / "state.json"
        out = {"run_id": self.run_id, "state_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
               "phase": state.get("status") if state.get("status") in ("running", "blocked", "interrupted",
                                                                      "awaiting_human_approval") else "running"}
        packet = self.controller.run / "acceptance-packet.json"
        if state.get("status") == "awaiting_human_approval" and packet.exists():
            out["packet_sha256"] = hashlib.sha256(packet.read_bytes()).hexdigest()
            out["candidate"] = state["integration"]["checkpoint"]
        return out

    def heartbeat_once(self):
        state = self.snapshot()
        payload = dict(self.credentials(), blocks=block_summary(state), checkpoint=self.checkpoint(state))
        try:
            reply = self.client.call("POST", f"/api/supervisor/missions/{self.claim['mission_id']}/heartbeat", payload)
        except Offline:
            with self.lock:
                self.offline = True
            return
        except ApiError:
            with self.lock:
                self.lost = True
            return
        with self.lock:
            self.offline = False
            if reply.get("stop"):
                self.stop_reasons = [str(r) for r in reply.get("reasons", [])] or ["stop requested"]

    def start(self, controller):
        self.controller = controller

        def loop():
            while not self._stop.wait(self.heartbeat_seconds):
                self.heartbeat_once()
        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=30)


# ---- capacity extraction (structured provider data only) ----------------------------------
def quota_windows(quotas):
    """Normalize allowlisted quota events of ONE call into report windows. A rejection
    is sticky: once any event in the call rejected a window, a later event in the same
    call cannot turn it back to allowed. A rejection naming no known window becomes the
    explicit "unreported" window instead of disappearing. Resets are copied verbatim."""
    windows = {}
    for quota in quotas:
        status = quota.get("status")
        names = quota.get("windows", {}) or ({"unreported": None} if status == "rejected" else {})
        for window, reset in names.items():
            previous = windows.get(window)
            if previous and previous["status"] == "rejected" and status != "rejected":
                continue
            windows[window] = {"window": window, "status": status, "resets_at": reset}
    return list(windows.values())[:8]


def expected_key(payload):
    if isinstance(payload.get("dispatch_id"), int):
        return f"dispatch:{payload['dispatch_id']}"
    if isinstance(payload.get("report_id"), str):
        return f"report:{payload['report_id']}"
    return None


class Quarantined(Exception):
    """A capacity report ForgeLink refused or could not prove it stored: operator
    reconciliation is required before any new claim or dispatch."""


class CapacityOutbox:
    """Durable queue of structured quota reports (allowlisted fields only, no raw logs).

    Items carry the local artifact name of the call (identity of any local rejection).
    An item leaves "pending" only when ForgeLink returns a receipt whose report_key is
    the expected one; the receipt is kept under "acknowledged" by artifact, and is the
    only accepted proof that THIS report reached ForgeLink. A refused (400/409) or
    unprovable receipt moves the item to "quarantined", which blocks every claim and
    dispatch until an explicit operator release. Network failures raise Offline and keep
    the item pending. Delivery is at-least-once; the server deduplicates by report_key."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()

    def load(self):
        data = read_private_json(self.path) if self.path.exists() else {}
        data.setdefault("pending", [])
        data.setdefault("acknowledged", {})
        data.setdefault("quarantined", [])
        data.setdefault("operator_released", [])
        # Legacy round-2 format: bare payloads, "rejected", a counter. None of it is proof.
        data["pending"] = [i if "payload" in i else {"payload": i, "artifact": None} for i in data["pending"]]
        data["quarantined"] += [{"payload": i, "artifact": None, "error": "legacy rejected report"}
                                for i in data.pop("rejected", [])]
        data.pop("delivered", None)
        return data

    def save(self, data):
        write_private_json(self.path, data)

    def add(self, payload, artifact=None):
        with self.lock:
            data = self.load()
            data["pending"].append({"payload": payload, "artifact": artifact})
            self.save(data)

    def pending(self):
        with self.lock:
            return [i["payload"] for i in self.load()["pending"]]

    def quarantined(self):
        with self.lock:
            return list(self.load()["quarantined"])

    def receipt(self, artifact):
        with self.lock:
            return self.load()["acknowledged"].get(artifact) if artifact else None

    def known(self, artifact):
        with self.lock:
            data = self.load()
            return (artifact in data["acknowledged"] or
                    any(i.get("artifact") == artifact for i in data["pending"] + data["quarantined"]))

    def flush(self, client):
        with self.lock:
            data = self.load()
            if data["quarantined"]:
                raise Quarantined(f"{len(data['quarantined'])} capacity report(s) need operator reconciliation")
            while data["pending"]:
                item = data["pending"][0]
                key = expected_key(item["payload"])
                try:
                    reply = client.call("POST", "/api/supervisor/capacity", item["payload"])
                except ApiError as exc:
                    if exc.status in (401, 403):
                        raise Offline("capacity report not accepted by credential") from None
                    data["pending"].pop(0)
                    data["quarantined"].append(dict(item, status=exc.status, error=exc.message[:200]))
                    self.save(data)
                    raise Quarantined("ForgeLink refused a capacity report; operator reconciliation required") from None
                data["pending"].pop(0)
                if key is None or reply.get("report_key") != key or not isinstance(reply.get("content_hash"), str):
                    data["quarantined"].append(dict(item, error="receipt without the expected report_key"))
                    self.save(data)
                    raise Quarantined("capacity receipt could not be verified; operator reconciliation required")
                if item.get("artifact"):
                    data["acknowledged"][item["artifact"]] = {
                        "report_key": key, "content_hash": reply["content_hash"],
                        "received_at": reply.get("received_at"), "provider": item["payload"]["provider"],
                        "rejected": any(w["status"] == "rejected" for w in item["payload"]["windows"])}
                self.save(data)

    def release_quarantine(self):
        """Explicit operator action after manual reconciliation; kept for audit."""
        with self.lock:
            data = self.load()
            for item in data["quarantined"]:
                data["operator_released"].append(dict(item, released_at=time.time()))
            count, data["quarantined"] = len(data["quarantined"]), []
            self.save(data)
            return count


# ---- supervisor --------------------------------------------------------------------------
def load_supervisor_config(path):
    config = read_private_json(path)
    for key in ("url", "token_file", "executor", "policy_file", "state_dir"):
        if not isinstance(config.get(key), str) or not config[key]:
            raise Refused("Falta " + key + " en la configuración del supervisor")
    hb = config.get("heartbeat_seconds", 60)
    if isinstance(hb, bool) or not isinstance(hb, (int, float)) or not 0.05 <= hb <= 300:
        raise Refused("heartbeat_seconds fuera de rango")
    return config


class Supervisor:
    def __init__(self, config):
        self.config = config
        self.state_dir = private_dir(absolute(config["state_dir"], "state_dir"))
        private_dir(self.state_dir / "claims")
        self.client = Client(config["url"], read_token(config["token_file"]))
        self.policy = load_policy(config["policy_file"])
        self.capacity = CapacityOutbox(self.state_dir / "capacity-outbox.json")
        self.overview = {}

    def claim_path(self, mission_id):
        return self.state_dir / "claims" / (mission_id + ".json")

    def save_claim(self, claim):
        write_private_json(self.claim_path(claim["mission_id"]), claim)

    def send(self, claim, endpoint, payload):
        """Queue first (durable), then deliver; survives ForgeLink outages."""
        claim.setdefault("outbox", []).append({"endpoint": endpoint, "payload": payload})
        self.save_claim(claim)
        self.flush(claim)

    def flush(self, claim):
        while claim.get("outbox"):
            item = claim["outbox"][0]
            try:
                self.client.call("POST", f"/api/supervisor/missions/{claim['mission_id']}/{item['endpoint']}",
                                 item["payload"])
            except ApiError as exc:
                # Rejected late writes stay on disk for manual reconciliation.
                claim.setdefault("rejected", []).append(dict(item, status=exc.status, error=exc.message))
                if item["endpoint"] == "release" or exc.status == 409:
                    claim["superseded"] = True
            claim["outbox"].pop(0)
            if item["endpoint"] == "release" and not claim.get("superseded"):
                claim["released"] = True
            self.save_claim(claim)

    def pending_claims(self):
        out = []
        for path in sorted((self.state_dir / "claims").glob("*.json")):
            claim = read_private_json(path)
            if not claim.get("released") and not claim.get("superseded"):
                out.append(claim)
        return out

    def tick(self, respect_interval=True):
        lock = open(self.state_dir / "supervisor.lock", "a")
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return {"status": "busy", "reason": "otro ciclo del supervisor sigue activo"}
            try:
                return self._tick(respect_interval)
            except Offline:
                return {"status": "offline", "reason": "ForgeLink no disponible; estado conservado en el outbox local"}
        finally:
            lock.close()

    CHECKOUT_PER_TICK = 4

    def _checkout_turns(self):
        """Last time each mission was given a checkout turn, kept across ticks and restarts."""
        try:
            turns = read_private_json(self.state_dir / "checkout-turns.json").get("turns", {})
        except (Refused, OSError, ValueError, AttributeError):
            return {}
        return {key: value for key, value in turns.items()
                if isinstance(key, str) and type(value) in (int, float) and math.isfinite(value)}

    def refresh_pending_checkouts(self, missions, pending):
        active_id = pending[0]["mission_id"] if pending else None
        eligible = [mission for mission in missions
                    if mission.get("checkout_pending") and (active_id is None or mission["id"] == active_id)
                    and mission["plan_hash"] in self.policy["projects"].get(
                        mission["project"], {}).get("approved_plan_hashes", [])]
        # Receipts expire in minutes and ticks can be farther apart, so a fixed order would let the
        # first CHECKOUT_PER_TICK missions take every turn. Serve the mission that waited longest
        # (never-served first, then oldest turn, id as the final tie-break); the turn is stored
        # before the request so a refusal, an outage or a crash still counts and the next tick moves on.
        stored = self._checkout_turns()
        turns = {mission["id"]: stored.get(mission["id"], 0.0) for mission in eligible}  # bounded to eligible
        eligible.sort(key=lambda mission: (turns[mission["id"]], mission["id"]))
        results = []
        for mission in eligible[:self.CHECKOUT_PER_TICK]:
            outcome = {"mission_id": mission["id"]}
            turns[mission["id"]] = time.time()
            with contextlib.suppress(OSError, Refused):
                write_private_json(self.state_dir / "checkout-turns.json", {"turns": turns})
            try:
                receipt = submit_checkout(self.client, self.policy, mission["id"], mission["project"],
                                          expected_plan_hash=mission["plan_hash"])
                outcome.update(status="verified", expires_at=receipt["expires_at"])
            except Offline as exc:
                # The checkout route is failing; that says nothing about the other endpoints. Record
                # the specific failure and stop asking, and let the heartbeat of a stored lease
                # (or the claim gate) get the authority's own decision.
                results.append(dict(outcome, status="unavailable", reason=str(exc)))
                break
            except ApiError as exc:
                outcome.update(status="refused", http_status=exc.status)
            except (Refused, OSError, ValueError, KeyError, TypeError):
                outcome.update(status="refused", reason="No se pudo verificar el checkout con la política local")
            results.append(outcome)
        return {"checkout": results} if results else {}

    def _tick(self, respect_interval):
        try:
            # Observed quota is delivered before anything else, including a new claim:
            # first any unreported local rejection, then the queue.
            self.reconcile_local_rejections()
            self.capacity.flush(self.client)
            for claim in self.pending_claims():
                self.flush(claim)
        except Offline:
            return {"status": "offline", "reason": "ForgeLink no disponible; no se inician fases nuevas"}
        except Quarantined as exc:
            return {"status": "capacity_reconciliation_required", "reason": str(exc)}
        projects = sorted(self.policy["projects"])
        try:
            overview = self.client.call("POST", "/api/supervisor/poll", {"projects": projects})
        except Offline:
            return {"status": "offline", "reason": "ForgeLink no disponible; no se inician fases nuevas"}
        self.overview = overview
        interval = overview["settings"]["supervisor_interval_minutes"] * 60
        marker = self.state_dir / "last-tick.json"
        if respect_interval and marker.exists():
            last = read_private_json(marker).get("at", 0)
            if time.time() - last < interval - 60:
                return {"status": "too_soon", "reason": "intervalo del supervisor aún no cumplido"}
        write_private_json(marker, {"at": time.time()})
        pending = self.pending_claims()
        checkout = self.refresh_pending_checkouts(overview.get("missions", []), pending)
        if pending:
            # A checkout outage must not hide a stored lease from its heartbeat, which is where the
            # authority orders a stop or release; dispatch still needs the heartbeat to allow it.
            return {**self.resume(pending[0]), **checkout}
        if any(item["status"] == "unavailable" for item in checkout.get("checkout", [])):
            return {"status": "offline", "reason": "ForgeLink no pudo verificar el checkout; no se inician fases nuevas",
                    **checkout}
        try:
            reply = self.client.call("POST", "/api/supervisor/claim",
                                     {"executor": self.config["executor"], "projects": projects})
        except Offline:
            return {"status": "offline", "reason": "ForgeLink no disponible"}
        mission = reply.get("mission")
        if not mission:
            # No executable authorized work (or a gate failed): no model is invoked.
            return {"status": "idle", "reasons": reply.get("reasons", []), **checkout}
        claim = {"mission_id": mission["id"], "project": mission["project"], "generation": mission["generation"],
                 "token": mission["token"], "version": mission["version"], "plan_hash": mission["plan_hash"],
                 "server_blocks": mission["blocks"], "plan": mission["plan"], "claimed_at": time.time(), "outbox": []}
        self.save_claim(claim)  # Before execution: persist the leased contract with its credentials.
        return {**self.run(claim, mission["plan"]), **checkout}

    def resume(self, claim):
        auth = ForgeLinkAuthority(self.client, claim, "")
        payload = auth.credentials()
        try:
            reply = self.client.call("POST", f"/api/supervisor/missions/{claim['mission_id']}/heartbeat", payload)
        except Offline:
            return {"status": "offline", "reason": "ForgeLink no disponible"}
        except ApiError as exc:
            claim["superseded"] = True
            claim.setdefault("rejected", []).append({"endpoint": "heartbeat", "status": exc.status, "error": exc.message})
            self.save_claim(claim)
            return {"status": "recovery_required" if "recovery" in exc.message else "lease_lost", "reason": exc.message}
        if reply.get("stop"):
            self.send(claim, "release", dict(payload, outcome="yielded"))
            return {"status": "yielded", "reasons": reply.get("reasons", [])}
        run_dir = Path(claim.get("run_dir", ""))
        plan_file = run_dir / "plan.json"
        started = claim.get("run_dir") and (plan_file.exists() or (run_dir / "state.json").exists())
        if not started and isinstance(claim.get("plan"), dict):
            # No local state yet (the claim may already name its run directory): resume the leased
            # plan. run() revalidates the approved hash and source and reuses the same run id.
            return self.run(claim, claim["plan"])
        if not claim.get("run_dir") or not plan_file.exists():
            self.send(claim, "release", dict(payload, outcome="blocked", error="local run state missing"))
            return {"status": "blocked", "reason": "estado local ausente"}
        return self.run(claim, json.loads(plan_file.read_text()))

    def local_probes(self, run_dir, fresh):
        """A provider the local controller saw rejected is probed again only when its
        rejection was delivered to ForgeLink and ForgeLink shows it superseded by later
        live evidence or reports an explicit operator probe grant. Absence of the report
        on the server never counts as permission."""
        # Proof required for THIS local rejection (its artifact name): a durable local
        # receipt whose report_key/content_hash ForgeLink confirms, plus ForgeLink stating
        # that exactly that report's rejection is superseded by strictly later allowed
        # evidence, or that an operator probe was granted after its receipt. An old
        # positive server state, an empty outbox or a missing report is never proof.
        if fresh:
            return []
        try:
            previous = json.loads((run_dir / "state.json").read_text())
        except (OSError, ValueError):
            return []
        allowed = []
        for provider, local in previous.get("provider_capacity", {}).items():
            if local.get("status") != "rejected":
                continue
            receipt = self.capacity.receipt(local.get("artifact"))
            if not receipt or receipt.get("provider") != provider or not receipt.get("rejected"):
                continue
            try:
                status = self.client.call("POST", "/api/supervisor/capacity/status",
                                          {"report_key": receipt["report_key"]})
            except (ApiError, Offline):
                continue
            if (status.get("known") and status.get("provider") == provider
                    and status.get("content_hash") == receipt["content_hash"] and status.get("rejected_windows")
                    and (status.get("superseded") or status.get("probe_available"))):
                allowed.append(provider)
        return allowed

    def reconcile_local_rejections(self):
        """Queue any local controller rejection that has no receipt, pending or quarantined
        entry (legacy runs, lost outbox, restored backend). Rebuilt only from the structured
        quotas the controller persisted; observed_at stays null and the report is keyed by
        its artifact name so retries are idempotent. Untimed, it blocks the provider until
        strictly later live evidence or an explicit operator probe."""
        queued = 0
        for project in self.policy["projects"].values():
            for state_path in sorted(Path(project["run_root"]).glob("*/*/state.json")):
                try:
                    state = json.loads(state_path.read_text())
                except (OSError, ValueError):
                    continue
                for provider, local in state.get("provider_capacity", {}).items():
                    artifact = local.get("artifact")
                    if local.get("status") != "rejected" or not artifact or self.capacity.known(artifact):
                        continue
                    windows = quota_windows(local.get("quotas", [])) or [
                        {"window": "unreported", "status": "rejected", "resets_at": None}]
                    if not any(w["status"] == "rejected" for w in windows):
                        windows.append({"window": "unreported", "status": "rejected", "resets_at": None})
                    self.capacity.add({"provider": provider, "source": "controller-reconciled", "observed_at": None,
                                       "report_id": "artifact-" + hashlib.sha256(artifact.encode()).hexdigest()[:32],
                                       "windows": windows[:8]}, artifact)
                    queued += 1
        return queued

    def run(self, claim, plan):
        creds = {k: claim[k] for k in ("generation", "token", "version", "plan_hash")}
        try:
            entry = check_policy(self.policy, claim["project"], plan, claim["plan_hash"])
        except (Refused, ValueError, KeyError, TypeError) as exc:
            self.send(claim, "release", dict(creds, outcome="policy_rejected", error=str(exc)[:200]))
            return {"status": "policy_rejected", "reason": str(exc)}
        run_dir = Path(entry["run_root"]) / claim["mission_id"] / claim["plan_hash"][:16]
        private_dir(Path(entry["run_root"]))
        private_dir(run_dir.parent)
        private_dir(run_dir)
        meta_path = run_dir / "forgelink-run.json"
        fresh = not (run_dir / "state.json").exists()
        if meta_path.exists():
            run_id = read_private_json(meta_path)["run_id"]
        else:
            run_id = "run-" + claim["plan_hash"][:12] + "-" + secrets.token_hex(4)
            write_private_json(meta_path, {"run_id": run_id, "mission_id": claim["mission_id"]})
        claim.update(run_dir=str(run_dir), run_id=run_id)
        self.save_claim(claim)
        server = claim.get("server_blocks", {})
        if fresh and any(server.get(k, {}).get("status") == "technical_approved" for k in server):
            self.send(claim, "release", dict(creds, outcome="blocked",
                                             error="local checkpoints of approved blocks are missing; operator review"))
            return {"status": "blocked", "reason": "faltan checkpoints locales de bloques aprobados"}
        auth = ForgeLinkAuthority(self.client, claim, run_id, self.config.get("heartbeat_seconds", 60), self.capacity)
        try:
            probes = self.local_probes(run_dir, fresh)
            dw.ensure_no_live_attempts(run_dir)
            controller = dw.Controller(plan, run_dir, resume=not fresh, probe_providers=probes, authority=auth)
        except (dw.Blocked, ValueError, OSError) as exc:
            self.send(claim, "release", dict(creds, outcome="blocked", error=str(exc)[:200]))
            return {"status": "blocked", "reason": str(exc)}
        try:
            if fresh:
                # Authoritative rounds: a new local run never restarts the count.
                for key, local in controller.state["blocks"].items():
                    used = server.get(key, {}).get("rounds_used", 0)
                    if used >= dw.MAX_ROUNDS:
                        local.update(status="max_rounds_reached", phase="done", round=dw.MAX_ROUNDS)
                    elif used:
                        local["round"] = used + 1
                controller.persist()
            auth.start(controller)
            previous_handler = signal.getsignal(signal.SIGTERM)
            if threading.current_thread() is threading.main_thread():
                signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
            try:
                state = controller.execute_plan()
            finally:
                if threading.current_thread() is threading.main_thread():
                    signal.signal(signal.SIGTERM, previous_handler)
                auth.stop()
        finally:
            controller.lock.close()
        blocks = block_summary(state)
        summary = dict(creds, blocks=blocks, checkpoint=auth.checkpoint(state))
        if auth.lost:
            claim["superseded"] = True
            self.save_claim(claim)
            return {"status": "lease_lost", "state": state["status"]}
        statuses = {k: b["status"] for k, b in blocks.items()}
        failed = sorted(k for k, s in statuses.items() if s == "blocked")
        exhausted = sorted(k for k, s in statuses.items() if s == "max_rounds_reached")
        error = None
        if state["status"] == "awaiting_human_approval":
            outcome = status = "awaiting_human_approval"  # Technical candidate only.
        elif auth.stop_reasons:
            outcome = status = "yielded"
        elif auth.offline:
            outcome, status = "deferred", "offline"
        elif failed or exhausted:
            # Infrastructure/verification failures and exhausted rounds are not success.
            outcome, status = "blocked", "blocked" if failed else "exhausted"
            error = ("blocked: " + ",".join(failed) + " " if failed else "") + \
                    ("max_rounds_reached: " + ",".join(exhausted) if exhausted else "")
        elif "waiting_capacity" in statuses.values():
            outcome, status = "deferred", "waiting_capacity"
        elif "deferred" in statuses.values():
            outcome = status = "deferred"
        else:
            outcome = status = "finished"
        release = dict(summary, outcome=outcome)
        if error:
            release["error"] = error.strip()[:300]
        try:
            self.send(claim, "release", release)
        except Offline:
            return {"status": "offline", "state": state["status"], "reason": "release queued in local outbox",
                    "run_dir": str(run_dir)}
        return {"status": status, "state": state["status"], "dispatched": auth.dispatched,
                "run_dir": str(run_dir), "error": error}


# ---- activity collectors -------------------------------------------------------------------
def load_collector_config(path):
    config = read_private_json(path)
    for key in ("url", "token_file", "state_dir"):
        if not isinstance(config.get(key), str):
            raise Refused("Falta " + key)
    return config


def live_sessions(folder, collector):
    """Wrapped sessions of this collector still holding their lock (process alive)."""
    prefix = f"session-{hashlib.sha256(collector.encode()).hexdigest()[:16]}-"
    live = []
    for path in folder.glob(prefix + "*.lock"):
        with open(path, "a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                live.append(path.name[len(prefix):-5])
                continue
        path.unlink(missing_ok=True)  # Stale: its wrapper is gone.
    return live


def activity_report(config, collector, agent, state, last_active_at=None, session=None):
    """state: collector-level "idle"/"busy" (session=None), or per-session "busy"/"ended".
    observed_at is the local time this collector made the observation."""
    folder = private_dir(absolute(config["state_dir"], "state_dir"))
    if state == "idle" and session is None and live_sessions(folder, collector):
        # A periodic idle heartbeat never contradicts a wrapped session still running here.
        state, last_active_at = "busy", time.time()
    memory = folder / f"collector-{hashlib.sha256(collector.encode()).hexdigest()[:16]}.json"
    remembered = read_private_json(memory).get("last_active_at") if memory.exists() else None
    if last_active_at is None and state == "idle":
        last_active_at = remembered  # Unknown stays unknown (null): the server fails closed.
    if last_active_at is not None:
        write_private_json(memory, {"last_active_at": max(last_active_at, remembered or 0)})
    body = {"collector": collector, "agent": agent, "state": state, "observed_at": time.time()}
    if session is not None:
        body["session"] = session
    else:
        body["last_active_at"] = last_active_at
    client = Client(config["url"], read_token(config["token_file"]))
    return client.call("POST", "/api/activity/report", body)


def activity_wrap(config, collector, agent, argv, interval=60):
    """Run a manual agent CLI command under its own session id; report the session busy
    (even if silent) until it exits, then ended. Concurrent wrapped sessions on the same
    collector are separate rows in ForgeLink. Never kills the command; ForgeLink being
    offline does not affect it (a stale busy session then blocks automation). Covers
    only commands started through this wrapper, not desktop/web/IDE sessions."""
    session = "s" + secrets.token_hex(6)
    folder = private_dir(absolute(config["state_dir"], "state_dir"))
    lock_path = folder / f"session-{hashlib.sha256(collector.encode()).hexdigest()[:16]}-{session}.lock"
    lock = open(lock_path, "a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    with contextlib.suppress(Offline, ApiError):
        activity_report(config, collector, agent, "busy", time.time(), session)
    process = subprocess.Popen(argv)
    try:
        while True:
            try:
                return process.wait(timeout=interval)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(Offline, ApiError):
                    activity_report(config, collector, agent, "busy", time.time(), session)
    finally:
        if process.poll() is not None:
            lock_path.unlink(missing_ok=True)
            lock.close()
            with contextlib.suppress(Offline, ApiError):
                activity_report(config, collector, agent, "ended", time.time(), session)


def capacity_from_stream(provider, text):
    """Use the controller's own allowlisted parser; no derived resets or percentages."""
    report = dw.provider_result(0, text)
    windows = {}
    for quota in report["quotas"]:
        for name, reset in quota["windows"].items():
            windows[name] = {"window": name, "status": quota["status"], "resets_at": reset}
    if not windows:
        raise Refused("El stream no contiene ventanas de límite estructuradas")
    return {"provider": provider, "source": "provider-stream", "observed_at": None, "windows": list(windows.values())[:8]}


# ---- CLI -----------------------------------------------------------------------------------
ADMIN = {
    "status": ("GET", "/api/autonomy/status", False),
    "mission": ("GET", "/api/autonomy/missions/{id}", False),
    "objective-create": ("POST", "/api/autonomy/objectives", True),
    "objective-cancel": ("POST", "/api/autonomy/objectives/{id}/cancel", False),
    "mission-create": ("POST", "/api/autonomy/missions", True),
    "mission-plan": ("POST", "/api/autonomy/missions/{id}/plan", True),
    "mission-authorize": ("POST", "/api/autonomy/missions/{id}/authorize", True),
    "mission-revoke": ("POST", "/api/autonomy/missions/{id}/revoke", False),
    "mission-cancel": ("POST", "/api/autonomy/missions/{id}/cancel", False),
    "mission-priority": ("POST", "/api/autonomy/missions/{id}/priority", True),
    "mission-recover": ("POST", "/api/autonomy/missions/{id}/recover", True),
    "block-unblock": ("POST", "/api/autonomy/missions/{id}/blocks/{block}/unblock", False),
    "human-action": ("POST", "/api/autonomy/missions/{id}/human-actions", True),
    "human-resolve": ("POST", "/api/autonomy/human-actions/{id}/resolve", True),
    "collector-add": ("POST", "/api/autonomy/collectors", True),
    "collector-remove": ("POST", "/api/autonomy/collectors/{id}/remove", False),
    "settings": ("POST", "/api/autonomy/settings", True),
    "provider-probe": ("POST", "/api/autonomy/providers/{id}/probe", False),
}


def main(argv=None):
    if sys.version_info < (3, 11):
        raise SystemExit("Necesitas Python 3.11 o posterior")
    os.umask(0o077)
    p = argparse.ArgumentParser(description="ForgeLink supervisor desatendido y CLIs")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("supervise", help="Un ciclo del supervisor")
    s.add_argument("--config", required=True)
    s.add_argument("--ignore-interval", action="store_true", help="Ejecutar aunque no haya pasado el intervalo")
    q = sub.add_parser("capacity-quarantine", help="Ver o liberar (operador) reportes de capacidad en cuarentena")
    q.add_argument("--config", required=True)
    q.add_argument("--release", action="store_true", help="Liberar tras reconciliar manualmente con ForgeLink")
    pa = sub.add_parser("policy-approve", help="Aprobar un hash de plan en la política local")
    pa.add_argument("--policy", required=True)
    pa.add_argument("--project", required=True)
    pa.add_argument("--plan", required=True)
    co = sub.add_parser("checkout-observe", help="Observar el checkout de un plan aprobado")
    co.add_argument("--policy", required=True)
    co.add_argument("--project", required=True)
    co.add_argument("--plan", required=True)
    cs = sub.add_parser("checkout-submit", help="Registrar una observación de checkout sin reclamar la misión")
    cs.add_argument("--config", required=True)
    cs.add_argument("--project", required=True)
    cs.add_argument("--mission", required=True)
    a = sub.add_parser("activity", help="Colector de actividad manual")
    a.add_argument("mode", choices=["report", "wrap"])
    a.add_argument("--config", required=True)
    a.add_argument("--collector", required=True)
    a.add_argument("--agent", required=True, choices=["codex", "claude"])
    a.add_argument("--state", choices=["busy", "idle"])
    a.add_argument("--last-active-at", type=float)
    a.add_argument("--interval", type=int, default=60)
    a.add_argument("argv", nargs=argparse.REMAINDER)
    c = sub.add_parser("capacity", help="Publicar un reporte estructurado del proveedor")
    c.add_argument("--config", required=True)
    c.add_argument("--provider", required=True)
    group = c.add_mutually_exclusive_group(required=True)
    group.add_argument("--report", help="JSON {windows:[{window,status,resets_at,remaining_percent}]}")
    group.add_argument("--stream", help="Salida stream-json del proveedor (rate_limit_event)")
    ad = sub.add_parser("admin", help="Gestión con la clave de administración")
    ad.add_argument("action", choices=sorted(ADMIN))
    ad.add_argument("--url", required=True)
    ad.add_argument("--token-file", required=True)
    ad.add_argument("--id")
    ad.add_argument("--block")
    ad.add_argument("--json", help="Fichero JSON con el cuerpo de la solicitud")
    args = p.parse_args(argv)
    try:
        if args.command == "supervise":
            result = Supervisor(load_supervisor_config(args.config)).tick(not args.ignore_interval)
            print(json.dumps(result, ensure_ascii=False, default=str))
            return {"offline": EXIT_OFFLINE, "recovery_required": EXIT_RECOVERY, "lease_lost": EXIT_RECOVERY,
                    "policy_rejected": EXIT_BLOCKED, "blocked": EXIT_BLOCKED, "exhausted": EXIT_BLOCKED,
                    "waiting_capacity": EXIT_BLOCKED,
                    "capacity_reconciliation_required": EXIT_BLOCKED}.get(result["status"], EXIT_OK)
        if args.command == "capacity-quarantine":
            outbox = CapacityOutbox(private_dir(absolute(load_supervisor_config(args.config)["state_dir"], "state_dir"))
                                    / "capacity-outbox.json")
            if not args.release:
                print(json.dumps(outbox.quarantined(), ensure_ascii=False, indent=2))
                return EXIT_OK
            print(f"{outbox.release_quarantine()} reporte(s) liberados por el operador (conservados para auditoría)")
            return EXIT_OK
        if args.command == "policy-approve":
            print(policy_approve(args.policy, args.project, args.plan))
            return EXIT_OK
        if args.command == "checkout-observe":
            try:
                plan = strict_loads(Path(args.plan).read_text(encoding="utf-8"))
                observation = observe_checkout(load_policy(args.policy), args.project, plan, dw.digest(plan))
            except (OSError, ValueError, KeyError, TypeError):
                raise Refused("No se pudo leer o validar el contrato de checkout") from None
            print(json.dumps(observation, ensure_ascii=False))
            return EXIT_OK
        if args.command == "checkout-submit":
            config = load_supervisor_config(args.config)
            policy = load_policy(config["policy_file"])
            client = Client(config["url"], read_token(config["token_file"]))
            print(json.dumps(submit_checkout(client, policy, args.mission, args.project)))
            return EXIT_OK
        if args.command == "activity":
            config = load_collector_config(args.config)
            if args.mode == "report":
                if not args.state:
                    raise Refused("--state requerido")
                activity_report(config, args.collector, args.agent, args.state, args.last_active_at)
                return EXIT_OK
            command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
            if not command:
                raise Refused("Indica el comando tras --")
            return activity_wrap(config, args.collector, args.agent, command, args.interval)
        if args.command == "capacity":
            config = load_collector_config(args.config)
            client = Client(config["url"], read_token(config["token_file"]))
            if args.stream:
                body = capacity_from_stream(args.provider, Path(args.stream).read_text(encoding="utf-8"))
            else:
                body = strict_loads(Path(args.report).read_text(encoding="utf-8"))
                body.update(provider=args.provider, source=body.get("source", "manual-report"))
            print(json.dumps(client.call("POST", "/api/activity/capacity", body)))
            return EXIT_OK
        method, template, needs_body = ADMIN[args.action]
        path = template.replace("{id}", args.id or "").replace("{block}", args.block or "")
        if "//" in path or path.endswith("/"):
            raise Refused("Falta --id/--block")
        body = strict_loads(Path(args.json).read_text(encoding="utf-8")) if args.json else ({} if method == "POST" else None)
        if needs_body and not args.json:
            raise Refused("Esta acción requiere --json")
        if args.action == "mission-create" and isinstance(body.get("plan"), str):
            body["plan"] = strict_loads(Path(body["plan"]).read_text(encoding="utf-8"))  # Path to a plan file.
        client = Client(args.url, read_token(args.token_file))
        print(json.dumps(client.call(method, path, body), ensure_ascii=False, indent=2))
        return EXIT_OK
    except Refused as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_CONFIG
    except ApiError as exc:
        print(f"Rechazado (HTTP {exc.status}): {exc.message}", file=sys.stderr)
        for reason in exc.reasons:
            print(" - " + reason, file=sys.stderr)
        return EXIT_BLOCKED
    except Offline:
        print("ForgeLink no disponible", file=sys.stderr)
        return EXIT_OFFLINE


if __name__ == "__main__":
    sys.exit(main())
