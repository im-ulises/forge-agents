#!/usr/bin/env python3
"""Read-only importer: Codex <-> Claude pilot history -> Forge Link agent events.

    FORGE_LINK_REPORTER_TOKEN=... python3 scripts/import_pilot.py \
        --run-dir runs/controlled-001 --url https://forge.example.ts.net \
        --project client --mission-id controlled-001 --once

Only bounded regular files directly beneath --run-dir whose names match a fixed
allowlist are opened, without following symlinks; stdout/stderr logs, prompts,
patches and anything else are never read. Sources are never written. Published
messages are fixed Spanish templates: no error text, findings, argv, prompts, logs or
full session IDs leave the run directory. A private evidence manifest (file, line or
JSON pointer, SHA-256, event ID, original timestamp) is kept outside the browser so
every event can be re-derived and checked against the originals (--verify).

The derivation rules and the limits of this evidence are described in the module code below.

Exit status: 0 ok, 1 configuration/refused, 2 some events rejected by the
controller, 3 temporary failure (retry later), 4 an already published event no
longer matches its sources (import publishes nothing then) or --verify found a mismatch.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import signal
import stat
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(1, str(ROOT))
from emit_agent_event import base_url, post_event, strict_loads  # noqa: E402
from agent_events import IDENTIFIER, PROVIDERS, SECRET, EventInvalid, check_times, validate  # noqa: E402

FORMAT = "forge-link-pilot-evidence/2"  # /2: field-value evidence hashes, carried-over events.
ID_VERSION = "pilot-v1"  # Part of every event ID: changing a template needs a new version.
MAX_LOG = 4 * 1024 * 1024
MAX_JSON = 256 * 1024
MAX_STATUS = 1024 * 1024
MAX_LINE = 65_536
MAX_STATUS_LINE = 2048
MAX_ATTEMPTS = 300
MAX_TOKEN_FILE = 4096

CONTROLLER_LOG, STATE_FILE, STATUS_FILE = "controller.log", "state.json", "agent-status.jsonl"
ATTEMPT = re.compile(r"round-([1-9][0-9]?)-(claude|codex-review)\.([1-9][0-9]{0,2})\.meta\.json")
REVIEW = re.compile(r"round-([1-9][0-9]?)-review\.json")
FEEDBACK = re.compile(r"round-([1-9][0-9]?)-feedback\.json")
TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})")
SESSION = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
SHA = re.compile(r"[0-9a-f]{40}")
STAGES = {"new", "develop", "review", "done"}
STATUSES = {"running", "failed", "approved", "max_rounds_reached"}
VERDICTS = {"approve", "changes_requested", "blocked"}
ATTEMPT_STATUSES = {"running", "finished", "interrupted"}
# Structured provider status (agent-status.jsonl): exactly these states and keys.
# rate_limited (limit reached), waiting_reset (waiting for it) and resumed are kept
# apart so the API kind tells them apart even when the agent state is the same.
STATUS_STATES = {"available", "working", "rate_limited", "waiting_reset", "resumed", "auth_error",
                 "intervention_required"}
RETRY_STATES = {"rate_limited", "waiting_reset"}
STATUS_KEYS = {"provider", "state", "occurred_at", "retry_at"}
LABELS = {"claude": "Claude", "codex": "Codex", "codex-review": "Codex (revisión)"}

# Every published message comes from here. Placeholders are only small integers
# ({n}, {k}), a 12-hex commit prefix ({sha}), an 8-hex session fingerprint ({fp})
# and an agent label ({who}); nothing copied from the sources.
MESSAGES = {
    "prep_failed": "El controlador registró un fallo durante la preparación; la misión aún no había empezado. "
                   "Detalle no publicado.",
    "failed": "El controlador registró un fallo en la ronda {n}. Detalle no publicado.",
    "max_rounds": "El controlador alcanzó el máximo de rondas sin aprobación (ronda {n}).",
    "observed_start": "Inicio observado: primer estado en ejecución registrado por el controlador. "
                      "La hora real de inicio no consta.",
    "round_started": "Ronda {n} iniciada según el estado del controlador.",
    "corrections": "Revisión de la ronda {n}: se solicitaron correcciones. Detalle no publicado.",
    "corrections_updated": "Revisión de la ronda {n}: las correcciones solicitadas se actualizaron. "
                           "Detalle no publicado.",
    "checkpoint": "Checkpoint registrado por el controlador: commit {sha}.",
    "handoff": "Nueva sesión de Claude (huella {fp}); la conversación anterior no se reanudó.",
    "completed": "Revisión técnica aprobada en la ronda {n}: misión completada técnicamente. "
                 "No implica integración.",
    "gate": "Puerta de integración de Forge Link: integrar requiere aprobación humana. "
            "No es un estado del controlador original.",
    "attempt_started": "{who}:intento {k} de la ronda {n} iniciado.",
    "attempt_finished": "{who}:intento {k} de la ronda {n} terminó con código 0.",
    "attempt_failed": "{who}:intento {k} de la ronda {n} terminó con un código distinto de 0. "
                      "Detalle no publicado.",
    "attempt_interrupted_end": "{who}:intento {k} de la ronda {n} interrumpido; código de salida no registrado.",
    "review_approve": "Revisión de Codex de la ronda {n}: aprobada.",
    "review_changes_requested": "Revisión de Codex de la ronda {n}: solicita correcciones. Detalle no publicado.",
    "review_blocked": "Revisión de Codex de la ronda {n}: bloqueada. Detalle no publicado.",
    "status_available": "{who}:disponible según el estado estructurado del motor.",
    "status_working": "{who}:trabajando según el estado estructurado del motor.",
    "status_waiting_reset": "{who}:esperando restablecimiento de cuota; hora informada por el proveedor.",
    "status_waiting_unknown": "{who}:esperando restablecimiento de cuota; hora de restablecimiento desconocida.",
    "status_rate_limited": "{who}:límite de uso alcanzado según el proveedor; hora de restablecimiento informada.",
    "status_rate_limited_unknown": "{who}:límite de uso alcanzado según el proveedor; "
                                   "hora de restablecimiento desconocida.",
    "status_resumed": "{who}:reanudado según el estado estructurado del motor.",
    "status_auth_error": "{who}:error de autenticación informado por el motor. Requiere revisión humana.",
    "status_intervention_required": "{who}:el motor informa que se requiere intervención humana.",
}
PLACEHOLDERS = {"n": r"[0-9]{1,3}", "k": r"[0-9]{1,3}", "sha": r"[0-9a-f]{12}", "fp": r"[0-9a-f]{8}",
                "who": r"(?:Claude|Codex|Codex \(revisión\))"}


def message_patterns():
    """Compiled allowlist, used by tests and as a final check before publishing."""
    out = []
    for template in MESSAGES.values():
        parts = re.split(r"\{(\w+)\}", template)
        out.append(re.compile("".join(re.escape(p) if i % 2 == 0 else PLACEHOLDERS[p]
                                      for i, p in enumerate(parts))))
    return out


ALLOWED = message_patterns()


class Refused(Exception):
    """Configuration or safety refusal; the message is fixed and safe to print."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def member(value, allowed) -> bool:
    """Enum check for untrusted JSON: lists, dicts and numbers are simply not members
    (a bare `in` on a set raises TypeError for unhashable values)."""
    return isinstance(value, str) and value in allowed


def pointed(name, obj, pointer):
    """Evidence for one field of a JSON document: the hash of that field's canonical
    value, so a file rewritten for an unrelated field (running -> finished) keeps
    the evidence of the fields an event was derived from."""
    return {"file": name, "pointer": pointer, "sha256": canonical(obj.get(pointer[1:]) if pointer else obj)}


def parse_time(value):
    """Explicit ISO-8601 time with offset -> UNIX seconds, else None. Never 'now'."""
    if not isinstance(value, str) or len(value) > 40 or not TIME.fullmatch(value):
        return None
    try:
        moment = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None or not 2000 <= moment.year <= 2100:
        return None
    return moment.timestamp()


def fingerprint(session: str) -> str:
    """Short one-way label for a session ID; the ID itself is never published."""
    return sha256(("forge-link-session:" + session.lower()).encode())[:8]


# --------------------------------------------------------------------------- sources

class RunDir:
    """Bounded, symlink-free, read-only access to files directly under the run root.
    Names are matched against the allowlist before anything is opened, so path
    separators, '..', dotfiles and secret files are never touched."""

    def __init__(self, path):
        if os.name != "posix" or not getattr(os, "O_NOFOLLOW", 0) or os.open not in os.supports_dir_fd:
            raise Refused("Este importador solo funciona en Linux/POSIX")
        try:
            self.fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            raise Refused("--run-dir debe ser un directorio real y legible, no un enlace simbólico") from None
        try:
            self.names = sorted(os.listdir(self.fd))
        except OSError:
            os.close(self.fd)
            raise Refused("No se pudo listar --run-dir") from None
        self.sources, self.rejected, self.parsed = {}, [], {}

    def close(self):
        os.close(self.fd)

    def reject(self, name, reason):
        self.rejected.append({"file": name, "reason": reason})

    def read(self, name, limit):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC
        try:
            fd = os.open(name, flags, dir_fd=self.fd)
        except FileNotFoundError:
            return None
        except OSError:
            self.reject(name, "enlace_simbolico_o_ilegible")
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                self.reject(name, "no_es_fichero_normal")
                return None
            if st.st_size > limit:
                self.reject(name, "demasiado_grande")
                return None
            chunks, size = [], 0
            while size <= limit:
                chunk = os.read(fd, min(65_536, limit + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            if size > limit:
                self.reject(name, "demasiado_grande")  # Grew after fstat.
                return None
        finally:
            os.close(fd)
        data = b"".join(chunks)
        self.sources[name] = {"sha256": sha256(data), "size": len(data)}
        return data

    def read_json(self, name, limit=MAX_JSON):
        if name in self.parsed:
            return self.parsed[name]
        data = self.read(name, limit)
        value = None
        if data is not None:
            try:
                value = strict_loads(data.decode("utf-8"))
            except (UnicodeError, ValueError, RecursionError):
                pass
            if not isinstance(value, dict):
                self.reject(name, "json_invalido")
                value = None
        self.parsed[name] = value
        return value


# ------------------------------------------------------------------------ derivation

class Derivation:
    def __init__(self, project, mission):
        self.project, self.mission = project, mission
        self.events, self.notes, self.correlation = {}, [], []
        self.lines_skipped = 0
        self.ignored_names = 0
        self.approved = None  # (round, review sha, time, raw time, evidence) of an approved state.
        self.state_reviews = set()  # Canonical hashes of every review the controller recorded.

    def add(self, key, agent, kind, template, when, source_time, evidence, origin=None,
            review_round=None, retry_at=None, **values):
        event_id = "pilot-" + sha256("\x1f".join(
            (ID_VERSION, self.project, self.mission) + tuple(str(k) for k in key)).encode())[:32]
        if event_id in self.events:
            # The same semantic event seen again (repeated snapshot, state.json mirroring
            # the log): keep the first occurrence, collect the extra evidence.
            existing = self.events[event_id]
            for item in evidence:
                if item not in existing["evidence"]:
                    existing["evidence"].append(item)
            return
        event = {"id": event_id, "mission_id": self.mission, "project": self.project, "agent": agent,
                 "kind": kind, "message": MESSAGES[template].format(**values), "occurred_at": when}
        if retry_at is not None:
            event["retry_at"] = retry_at
        if review_round is not None:
            event["review_round"] = review_round
        self.events[event_id] = {"event": event, "source_time": source_time, "evidence": list(evidence),
                                 "origin": origin, "seq": len(self.events)}

    def ordered(self):
        # Same-instant events keep derivation order (an attempt starts before it is
        # marked interrupted). The controller's projections do not depend on it.
        return sorted(self.events.values(), key=lambda d: (d["event"]["occurred_at"], d["seq"]))


def parse_state(obj):
    """Allowlisted view of one controller state snapshot, or None. Fields such as
    error, base, baseline and checks are never read into events."""
    if not isinstance(obj, dict):
        return None
    t = parse_time(obj.get("updated_at"))
    rnd, stage, status = obj.get("round"), obj.get("stage"), obj.get("status")
    if (t is None or type(rnd) is not int or not 1 <= rnd <= 10 or not member(stage, STAGES)
            or not member(status, STATUSES)):
        return None
    session, checkpoint, review = obj.get("claude_session"), obj.get("checkpoint"), obj.get("review")
    if session is not None and not (isinstance(session, str) and SESSION.fullmatch(session)):
        return None
    if checkpoint is not None and not (isinstance(checkpoint, str) and SHA.fullmatch(checkpoint)):
        return None
    if review is not None:
        if not isinstance(review, dict) or not member(review.get("verdict"), VERDICTS):
            return None
        review = {"verdict": review["verdict"], "sha": canonical(review)}
    return {"t": t, "updated_at": obj["updated_at"], "round": rnd, "stage": stage, "status": status,
            "session": session, "checkpoint": checkpoint, "review": review}


def semantic(state):
    return (state["round"], state["stage"], state["status"], state["session"], state["checkpoint"],
            state["review"] and state["review"]["sha"])


def collect_states(run, d):
    states = {}  # updated_at -> state with evidence

    def offer(state, evidence):
        prior = states.get(state["updated_at"])
        if prior is None:
            states[state["updated_at"]] = dict(state, evidence=[evidence])
        elif semantic(prior) == semantic(state):
            prior["evidence"].append(evidence)
        else:
            d.notes.append({**{k: evidence[k] for k in ("file", "line", "pointer") if k in evidence},
                            "reason": "estado_distinto_con_la_misma_hora"})

    data = run.read(CONTROLLER_LOG, MAX_LOG)
    if data is not None:
        for number, raw in enumerate(data.split(b"\n"), 1):
            line = raw.rstrip(b"\r")
            if not line.startswith(b"{") or len(line) > MAX_LINE:
                if line.strip():
                    d.lines_skipped += 1  # Tracebacks and other text: never parsed or published.
                continue
            try:
                state = parse_state(strict_loads(line.decode("utf-8")))
            except (UnicodeError, ValueError, RecursionError):
                state = None
            if state is None:
                d.notes.append({"file": CONTROLLER_LOG, "line": number, "reason": "estado_no_reconocido"})
                continue
            offer(state, {"file": CONTROLLER_LOG, "line": number, "sha256": sha256(line)})
    snapshot = run.read_json(STATE_FILE)
    if snapshot is not None:
        state = parse_state(snapshot)
        if state is None:
            d.notes.append({"file": STATE_FILE, "pointer": "", "reason": "estado_no_reconocido"})
        else:
            offer(state, pointed(STATE_FILE, snapshot, ""))
    return sorted(states.values(), key=lambda s: (s["t"], s["evidence"][0].get("line", 1 << 30)))


def derive_states(states, d, gate):
    started, rounds, reviews = False, set(), {}
    session = checkpoint = None
    for s in states:
        ev, t, at, rnd = s["evidence"], s["t"], s["updated_at"], s["round"]
        if s["status"] == "failed":
            if not started and s["stage"] == "new":
                d.add(("failed", at), "system", "mission.failed", "prep_failed", t, at, ev)
            else:
                d.add(("failed", at), "system", "mission.failed", "failed", t, at, ev, review_round=rnd, n=rnd)
        if s["status"] == "max_rounds_reached":
            d.add(("max_rounds", rnd), "system", "mission.failed", "max_rounds", t, at, ev, review_round=rnd, n=rnd)
        if s["status"] == "running" and s["stage"] in ("develop", "review"):
            # Failed preparation attempts are not a start: the earliest running state
            # is the first *observed* start, labelled as such.
            if not started:
                d.add(("observed_start",), "system", "mission.started", "observed_start", t, at, ev)
                started = True
            if s["stage"] == "develop" and rnd not in rounds:
                rounds.add(rnd)
                d.add(("round_started", rnd), "system", "mission.round_started", "round_started", t, at, ev,
                      review_round=rnd, n=rnd)
        review = s["review"]
        if review:
            d.state_reviews.add(review["sha"])
        if review and review["verdict"] == "changes_requested" and s["status"] == "running":
            # While running (develop or review stage of round r) the controller still
            # carries the verdict of round r-1; it is replaced only at the next transition.
            reviewed = rnd - 1
            if reviewed >= 1 and reviews.get(reviewed) != review["sha"]:
                template = "corrections_updated" if reviewed in reviews else "corrections"
                reviews[reviewed] = review["sha"]
                d.add(("corrections", reviewed, review["sha"]), "system", "mission.corrections_requested",
                      template, t, at, ev, review_round=reviewed, n=reviewed)
        if s["session"] and s["session"].lower() != (session or "").lower():
            # Only an explicit change of recorded session identity is a handoff.
            if session is not None:
                fp = fingerprint(s["session"])
                d.add(("handoff", "claude", fp), "claude", "agent.context_handoff", "handoff", t, at, ev, fp=fp)
            session = s["session"]
        if s["checkpoint"] and s["checkpoint"] != checkpoint:
            checkpoint = s["checkpoint"]
            d.add(("checkpoint", checkpoint), "system", "mission.checkpoint", "checkpoint", t, at, ev,
                  review_round=rnd, sha=checkpoint[:12])
        if s["status"] == "approved":
            d.add(("completed",), "system", "mission.completed", "completed", t, at, ev, review_round=rnd, n=rnd)
            if review and review["verdict"] == "approve":
                d.approved = (rnd, review["sha"], t, at, ev)
            if gate:
                # Forge Link's own integration requirement, explicitly enabled by the
                # operator; the original controller never recorded an approval request.
                d.add(("integration_gate", "human"), "system", "mission.approval_required", "gate", t, at, ev,
                      origin="forge_link_integration_gate")


def derive_attempts(run, d):
    """Process attempts from round-N-(claude|codex-review).K.meta.json. Only started_at,
    status, exit_code and ended_at are read; argv and any reason text are not."""
    attempts = []
    for name in run.names:
        m = ATTEMPT.fullmatch(name)
        if not m:
            continue
        if len(attempts) >= MAX_ATTEMPTS:
            run.reject(name, "demasiados_intentos")
            continue
        meta = run.read_json(name)
        if meta is None:
            continue
        rnd, role, k = int(m.group(1)), m.group(2), int(m.group(3))
        agent = "claude" if role == "claude" else "codex"
        started_raw, status = meta.get("started_at"), meta.get("status")
        started = parse_time(started_raw)
        if started is None or not member(status, ATTEMPT_STATUSES):
            d.notes.append({"file": name, "pointer": "/started_at", "reason": "intento_no_reconocido"})
            continue
        base = dict(who=LABELS[role], k=k, n=rnd)
        d.add(("attempt", name, "started"), agent, "agent.working", "attempt_started", started, started_raw,
              [pointed(name, meta, "/started_at")], review_round=rnd, **base)
        ended_raw, code = meta.get("ended_at"), meta.get("exit_code")
        ended = parse_time(ended_raw)
        if ended is not None and ended < started:
            # An end before the start is not a usable time; nothing is dated from it.
            d.notes.append({"file": name, "pointer": "/ended_at", "reason": "fin_anterior_al_inicio"})
            continue
        if status == "interrupted":
            if ended is None:
                # No end or observation time is recorded. Dating the interruption at
                # started_at would invent an ordering (interrupted before anything that
                # happened during the attempt), so it is not published; the attempt
                # start and any later real handoff are. Kept in the private notes.
                d.notes.append({"file": name, "pointer": "/ended_at", "reason": "interrupcion_sin_hora"})
                continue
            d.add(("attempt", name, "interrupted"), agent, "agent.attempt_interrupted", "attempt_interrupted_end",
                  ended, ended_raw, [pointed(name, meta, "/status"), pointed(name, meta, "/ended_at")],
                  review_round=rnd, **base)
        elif status == "finished" and ended is not None and type(code) is int:
            d.add(("attempt", name, "ended"), agent, "agent.available" if code == 0 else "agent.attempt_failed",
                  "attempt_finished" if code == 0 else "attempt_failed", ended, ended_raw,
                  [pointed(name, meta, "/ended_at"), pointed(name, meta, "/exit_code")], review_round=rnd, **base)
            attempts.append((rnd, role, k, code, ended, ended_raw, name, pointed(name, meta, "/ended_at")))
        else:
            # Running, or a finish without ended_at/exit_code: never treated as an exit.
            d.notes.append({"file": name, "pointer": "/ended_at", "reason": "fin_no_registrado"})
    return attempts


def derive_reviews(run, d, attempts):
    """Codex verdicts from round-N-review.json, timed by the end of the review process
    that wrote them. Feedback files are only correlated by hash, never published."""
    reviewed = set()
    for name in run.names:
        m = REVIEW.fullmatch(name)
        if not m:
            continue
        rnd = int(m.group(1))
        review = run.read_json(name)
        if review is None:
            continue
        if not member(review.get("verdict"), VERDICTS) or not isinstance(review.get("findings"), list):
            d.notes.append({"file": name, "pointer": "/verdict", "reason": "revision_no_reconocida"})
            continue
        done = [a for a in attempts if a[0] == rnd and a[1] == "codex-review" and a[3] == 0]
        if not done:
            d.notes.append({"file": name, "pointer": "", "reason": "revision_sin_hora_de_proceso"})
            continue
        _, _, _, _, ended, ended_raw, _, ended_evidence = max(done, key=lambda a: a[2])
        sha = canonical(review)
        d.add(("review", rnd, sha), "codex", "agent.review_completed", "review_" + review["verdict"], ended, ended_raw,
              [pointed(name, review, ""), ended_evidence], review_round=rnd, n=rnd)
        reviewed.add(rnd)
    if d.approved and d.approved[0] not in reviewed:
        rnd, sha, t, at, ev = d.approved
        d.add(("review", rnd, sha), "codex", "agent.review_completed", "review_approve", t, at, ev,
              review_round=rnd, n=rnd)
    for name in run.names:
        m = FEEDBACK.fullmatch(name)
        if not m:
            continue
        feedback = run.read_json(name)
        if feedback is None:
            continue
        review_name = "round-%s-review.json" % m.group(1)
        review = run.read_json(review_name) if review_name in run.names else None
        # A feedback file that differs from the reviewer's JSON was edited after the
        # review (for example by the director); recorded, never resolved or published.
        d.correlation.append({"round": int(m.group(1)), "feedback": name,
                              "feedback_sha256": run.sources[name]["sha256"],
                              "matches_review": review is not None and canonical(review) == canonical(feedback),
                              "matches_controller_state": canonical(feedback) in d.state_reviews})


def derive_status(run, d):
    """Structured provider status, one JSON object per line:
    {"provider": "claude"|"codex", "state": ..., "occurred_at": ISO, "retry_at": ISO|null}.
    Any other key, type, provider or state rejects the line; nothing is guessed."""
    data = run.read(STATUS_FILE, MAX_STATUS)
    if data is None:
        return
    for number, raw in enumerate(data.split(b"\n"), 1):
        line = raw.rstrip(b"\r")
        if not line.strip():
            continue
        reason = None
        obj = None
        if len(line) > MAX_STATUS_LINE:
            reason = "linea_demasiado_larga"
        else:
            try:
                text = line.decode("utf-8")
                obj = strict_loads(text)
            except (UnicodeError, ValueError, RecursionError):
                reason = "json_invalido"
            else:
                if SECRET.search(text):
                    reason = "posible_credencial"
        if reason is None:
            if not isinstance(obj, dict) or set(obj) - STATUS_KEYS or not {"provider", "state", "occurred_at"} <= set(obj):
                reason = "campos_no_permitidos"
            elif not member(obj["provider"], PROVIDERS) or not member(obj["state"], STATUS_STATES):
                reason = "proveedor_o_estado_desconocido"
            elif parse_time(obj["occurred_at"]) is None:
                reason = "hora_invalida"
            elif obj.get("retry_at") is not None and (obj["state"] not in RETRY_STATES
                                                      or parse_time(obj["retry_at"]) is None):
                reason = "retry_at_invalido"
        if reason:
            d.notes.append({"file": STATUS_FILE, "line": number, "reason": reason})
            continue
        provider, state = obj["provider"], obj["state"]
        retry = parse_time(obj["retry_at"]) if obj.get("retry_at") is not None else None
        # Only the explicit report maps to an event: a reached limit, a wait and a
        # resumption are three kinds; no timing is synthesized for the others.
        template = "status_" + state
        if state == "waiting_reset" and retry is None:
            template = "status_waiting_unknown"
        elif state == "rate_limited" and retry is None:
            template = "status_rate_limited_unknown"
        d.add(("status", provider, state, obj["occurred_at"], obj.get("retry_at")), provider, "agent." + state,
              template, parse_time(obj["occurred_at"]), obj["occurred_at"],
              [{"file": STATUS_FILE, "line": number, "sha256": sha256(line)}], retry_at=retry,
              who=LABELS[provider])


def derive(run_dir, project, mission, gate=False):
    """Re-derive every event from the originals. Deterministic: same sources, same output."""
    for value in (project, mission):
        if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
            raise Refused("--project y --mission-id solo admiten letras, números y . _ : -")
    run = RunDir(run_dir)
    try:
        d = Derivation(project, mission)
        allow = {CONTROLLER_LOG, STATE_FILE, STATUS_FILE}
        d.ignored_names = sum(1 for n in run.names
                              if n not in allow and not (ATTEMPT.fullmatch(n) or REVIEW.fullmatch(n) or FEEDBACK.fullmatch(n)))
        derive_states(collect_states(run, d), d, gate)
        derive_reviews(run, d, derive_attempts(run, d))
        derive_status(run, d)
        d.sources, d.rejected = run.sources, run.rejected
    finally:
        run.close()
    for item in d.events.values():
        event = item["event"]
        validate(event)  # The controller's own schema; a failure here is a bug, not data.
        if not any(p.fullmatch(event["message"]) for p in ALLOWED):
            raise AssertionError("mensaje fuera de la lista permitida")
    return d


# -------------------------------------------------------------------------- manifest

def manifest(d, acks, previous=None, discrepancies=()):
    """Current derivation plus, from the previous manifest, every record that must not
    be lost: events no longer re-derived, and the stored version of any event whose
    re-derivation disagrees (it is kept as published, never replaced)."""
    flagged = {x["event_id"]: x for x in discrepancies}
    kept = {e["event_id"]: e for e in (previous or {}).get("events", [])
            if isinstance(e, dict) and isinstance(e.get("event_id"), str)}
    events = []
    for item in d.ordered():
        event = item["event"]
        if event["id"] in flagged and event["id"] in kept:
            continue  # Added below from the previous manifest.
        events.append({"event_id": event["id"], "kind": event["kind"], "agent": event["agent"],
                       "original_time": item["source_time"], "origin": item["origin"],
                       "content_sha256": canonical(event), "evidence": item["evidence"],
                       "acknowledged": acks.get(event["id"]) == canonical(event), "rederived": True})
    current = {e["event_id"] for e in events}
    for event_id, old in kept.items():
        if event_id not in current:
            entry = dict(old, rederived=event_id in d.events)
            if event_id in flagged:
                entry["discrepancy"] = flagged[event_id]["reason"]
            events.append(entry)
    recorded = [x for x in (previous or {}).get("discrepancies", []) if isinstance(x, dict)]
    for item in discrepancies:
        if item not in recorded:
            recorded.append(item)
    return {"format": FORMAT, "project": d.project, "mission_id": d.mission,
            "sources": dict(sorted(d.sources.items())), "rejected_files": d.rejected,
            "notes": d.notes, "feedback_correlation": d.correlation, "discrepancies": recorded,
            "skipped_log_lines": d.lines_skipped, "ignored_files": d.ignored_names, "events": events}


def evidence_kept(old, new):
    """Old evidence must still be found, except state.json, a snapshot that is
    overwritten by design (the log line of the same state stays)."""
    return isinstance(old, list) and all(item in new for item in old
                                         if not (isinstance(item, dict) and item.get("file") == STATE_FILE))


def compare(previous_events, d, only_acknowledged):
    """Discrepancies between recorded events and a fresh derivation."""
    current = {e["event_id"]: e for e in manifest(d, {})["events"]}
    out = []
    for old in previous_events:
        if not isinstance(old, dict) or (only_acknowledged and old.get("acknowledged") is not True):
            continue
        now = current.get(old.get("event_id"))
        if now is None:
            reason = "no_rederivable"
        elif any(now[k] != old.get(k) for k in ("kind", "agent", "original_time", "origin", "content_sha256")):
            reason = "contenido_distinto"
        elif not evidence_kept(old.get("evidence"), now["evidence"]):
            reason = "evidencia_distinta"
        else:
            continue
        out.append({"event_id": old.get("event_id"), "reason": reason})
    return out


def private_path(path, run_dir):
    path = Path(path).absolute()
    real_run, real = os.path.realpath(run_dir), os.path.realpath(path)
    for forbidden in (real_run, os.path.realpath(ROOT / "static")):
        if real == forbidden or real.startswith(forbidden.rstrip(os.sep) + os.sep):
            raise Refused("El manifiesto de evidencia no puede guardarse dentro de --run-dir ni de static/")
    return path


def load_manifest(path, d):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError:
        raise Refused("El manifiesto de evidencia no puede ser un enlace simbólico") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077 or st.st_size > 16 * MAX_LOG:
            raise Refused("El manifiesto de evidencia debe ser un fichero propio con permisos 0600")
        with os.fdopen(os.dup(fd), "rb") as f:
            data = strict_loads(f.read().decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise Refused("El manifiesto de evidencia es ilegible") from None
    finally:
        os.close(fd)
    if (not isinstance(data, dict) or data.get("format") != FORMAT or data.get("project") != d.project
            or data.get("mission_id") != d.mission or not isinstance(data.get("events"), list)):
        raise Refused("El manifiesto de evidencia pertenece a otra misión o tiene otro formato")
    return data


def acknowledged(previous):
    acks = {}
    for item in (previous or {}).get("events", []):
        if isinstance(item, dict) and item.get("acknowledged") is True and isinstance(item.get("event_id"), str):
            acks[item["event_id"]] = item.get("content_sha256")
    return acks


def write_manifest(path, data):
    parent = path.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = parent / (".%s.%d.tmp" % (path.name, os.getpid()))
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


# ------------------------------------------------------------------------ publishing

def read_token(token_file):
    """Reporter token from a protected file (0600, owned, not a link) or the
    environment. Never from arguments; never printed."""
    if token_file:
        try:
            fd = os.open(token_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            raise Refused("No se pudo abrir el fichero del token (no puede ser un enlace simbólico)") from None
        try:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077
                    or st.st_size > MAX_TOKEN_FILE):
                raise Refused("El fichero del token debe ser propio, normal y con permisos 0600")
            token = os.read(fd, MAX_TOKEN_FILE).decode("utf-8", "replace").strip()
        finally:
            os.close(fd)
    else:
        token = os.environ.get("FORGE_LINK_REPORTER_TOKEN", "").strip()
    if not 16 <= len(token) <= 512 or any(ch.isspace() or ord(ch) < 33 for ch in token):
        raise Refused("Configura FORGE_LINK_REPORTER_TOKEN o --token-file con el token de eventos")
    return token


def import_once(run_dir, project, mission, evidence, url=None, token=None, gate=False, sender=post_event,
                now=None):
    """One pass: derive, publish what the controller has not acknowledged, record
    evidence. Returns counters and an exit status. url=None means dry run."""
    d = derive(run_dir, project, mission, gate)
    path = private_path(evidence, run_dir) if evidence else None
    previous = load_manifest(path, d) if path else None
    acks = acknowledged(previous)
    # Sources are read live: the log grows, state.json advances, attempts finish. Any
    # of that keeps every acknowledged event identical. If not (a rewritten source),
    # nothing is published in this pass and the stored version is kept, not replaced.
    discrepancies = compare(previous["events"], d, only_acknowledged=True) if previous else []
    counts = {"derived": len(d.events), "published": 0, "duplicates": 0, "already": 0, "rejected": 0,
              "outside_window": 0, "files_rejected": len(d.rejected), "discrepancies": len(discrepancies),
              "status": 0}
    now = time.time() if now is None else now
    temporary = False
    for item in d.ordered():
        event = item["event"]
        digest = canonical(event)
        if acks.get(event["id"]) == digest:
            counts["already"] += 1
            continue
        if url is None or temporary or discrepancies:
            continue
        try:
            check_times(dict(event, retry_at=event.get("retry_at")), now)
        except EventInvalid:
            # Older than the controller's 30-day window for new events: not sent.
            counts["outside_window"] += 1
            continue
        status, reply, code = sender(url, token, event)
        if status == 0:
            acks[event["id"]] = digest
            counts["duplicates" if reply and reply.get("duplicate") else "published"] += 1
        elif status == 3:
            temporary = True  # Possibly stored without an answer: the next pass gets "duplicate".
        elif code == 409:
            # The controller holds this ID with other content: recorded, never overwritten.
            discrepancies.append({"event_id": event["id"], "reason": "conflicto_en_controlador"})
            counts["discrepancies"] += 1
            break
        else:
            counts["rejected"] += 1
            if code in (401, 403) or (code is not None and 300 <= code < 400):
                break  # Credential or barrier problem: every other event would fail the same way.
    if path and url is not None:
        write_manifest(path, manifest(d, acks, previous, discrepancies))
    counts["status"] = 4 if discrepancies else 3 if temporary else 2 if counts["rejected"] else 0
    return counts, d


def verify(run_dir, project, mission, evidence, gate=False):
    """Re-derive from the originals and compare with the stored manifest."""
    d = derive(run_dir, project, mission, gate)
    path = private_path(evidence, run_dir)
    previous = load_manifest(path, d)
    if previous is None:
        raise Refused("No existe el manifiesto de evidencia indicado")
    mismatched = len(compare(previous["events"], d, only_acknowledged=False))
    known = {i.get("event_id") for i in previous["events"] if isinstance(i, dict)}
    return {"verified": len(previous["events"]) - mismatched, "mismatched": mismatched,
            "new": sum(1 for k in d.events if k not in known)}


def summary(counts):
    return ("Eventos derivados: {derived} · publicados: {published} · duplicados: {duplicates} · "
            "ya confirmados: {already} · rechazados: {rejected} · fuera de la ventana de 30 días: "
            "{outside_window} · ficheros rechazados: {files_rejected} · "
            "discrepancias con lo ya publicado: {discrepancies}").format(**counts)


def main(argv=None):
    p = argparse.ArgumentParser(description="Importa (solo lectura) el historial del piloto Codex ↔ Claude")
    p.add_argument("--run-dir", required=True, help="Directorio del run, p. ej. runs/controlled-001")
    p.add_argument("--project", required=True)
    p.add_argument("--mission-id", required=True)
    p.add_argument("--url", help="URL base de Forge Link (https://host[:puerto]; http solo en loopback)")
    p.add_argument("--evidence", help="Manifiesto privado (por defecto ./pilot-evidence/<proyecto>--<misión>.json)")
    p.add_argument("--token-file", default=os.environ.get("FORGE_LINK_REPORTER_TOKEN_FILE"),
                   help="Fichero 0600 con el token de eventos (alternativa a FORGE_LINK_REPORTER_TOKEN)")
    p.add_argument("--integration-gate", choices=["human"],
                   help="Publicar la puerta de integración de Forge Link (aprobación humana) tras la aprobación técnica")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--interval", type=int, help="Sondeo cada N segundos (5–3600)")
    mode.add_argument("--dry-run", action="store_true", help="Derivar y contar, sin red ni escritura")
    mode.add_argument("--verify", action="store_true", help="Comprobar el manifiesto contra los originales")
    args = p.parse_args(argv)
    gate = args.integration_gate == "human"
    evidence = args.evidence or str(Path.cwd() / "pilot-evidence" / f"{args.project}--{args.mission_id}.json")
    try:
        if args.dry_run:
            counts, _ = import_once(args.run_dir, args.project, args.mission_id, None, gate=gate)
            print(summary(counts))
            return 0
        if args.verify:
            result = verify(args.run_dir, args.project, args.mission_id, evidence, gate)
            print("Verificados: {verified} · discrepancias: {mismatched} · nuevos en origen: {new}".format(**result))
            return 4 if result["mismatched"] else 0
        url = base_url(args.url or "")
        if not url:
            raise Refused("--url debe ser una URL base HTTPS sin credenciales, ruta ni parámetros "
                          "(HTTP solo en localhost)")
        if args.interval is not None and not 5 <= args.interval <= 3600:
            raise Refused("--interval debe estar entre 5 y 3600 segundos")
        token = read_token(args.token_file)
        if args.once:
            counts, _ = import_once(args.run_dir, args.project, args.mission_id, evidence, url, token, gate)
            print(summary(counts))
            return counts["status"]
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        while not stop.is_set():
            try:
                counts, _ = import_once(args.run_dir, args.project, args.mission_id, evidence, url, token, gate)
                print(summary(counts), flush=True)
            except Refused as exc:
                print(str(exc), file=sys.stderr, flush=True)
            except OSError:
                print("Error local de lectura o escritura; se reintentará", file=sys.stderr, flush=True)
            stop.wait(args.interval)
        return 0
    except Refused as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
