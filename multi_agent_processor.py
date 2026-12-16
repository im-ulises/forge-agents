"""Automatic processing of authorized agent tasks (disabled by default).

One pass: dispatch queued tasks to the configured workers, publish finished
job results to the daily GitHub conversation, turn a director's valid
delegations into signed commands, and hand worker results back to the director.
Every step is idempotent (inbox primary key, deterministic job/message IDs and
GitHub's append-once rule), so a crash or a repeated pass never runs or
publishes anything twice. GitHub text never triggers execution: the only inputs
are the controller's own database and the owner's authenticated API.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime, timezone

import deployment_maintenance
import job_pool
from agent_catalog import PROVIDERS
from github_conversation_store import GitHubError, GitHubStore
import agent_settings
from multi_agent_conversations import ConversationError
from multi_agent_director import current
from multi_agent_agents import DIRECTORS, env_key, provider_of, same_agent, target_for
from multi_agent_dispatch import WORKERS, Dispatch, identity_of, profile_for
from multi_agent_identity import sign, verify
from multi_agent_inbox import (
    MAX_PER_MISSION, MissionLimit, create_schema as create_inbox, enqueue, exhausted, mark_failed,
)
from multi_agent_job_bridge import (
    create_schema as create_links, dispatch_one, mark_published, submitted,
)
from multi_agent_outcomes import (
    command_id, decision, publish_repairs, retry as retry_rejected, schema_ready,
    stable_id as _stable_id,
)
from multi_agent_prompts import (
    MAX_DELEGATIONS, check_delegation, continuation, conversation_context, director_frame, history_line,
    parse_director_reply, worker_frame,
)
from multi_agent_promotion import promote
from multi_agent_projects import job_context
from multi_agent_views import Recorder, create_schema as create_views, is_halted
from multi_agent_result import TERMINAL, redact, result_envelope

NAMES = tuple(sorted(WORKERS))
QUEUE_TIMEOUT = 1800  # seconds a job may wait for its worker before it is cancelled
JOB_TIMEOUT = 1800    # seconds a provider may run one job (real work takes longer than chat)
RETRY_CAP = 300       # longest wait between attempts to publish one result


def enabled(env) -> bool:
    return env.get("FORGE_AGENT_AUTONOMOUS") == "1"


def mission_limit(env) -> int | None:
    try:
        value = int(env.get("FORGE_AGENT_MAX_TASKS_PER_MISSION", MAX_PER_MISSION))
    except ValueError:
        return None
    return value if value >= 1 else None


def usable_agents(env) -> set[str]:
    """Agents that may receive work: an identity, plus a worker when autonomous."""
    return {
        n for n in NAMES
        if env.get("FORGE_AGENT_SECRET_" + env_key(n)) and (not enabled(env) or target_for(env, n))
    }


class Settings:
    """Everything one pass needs, read from the operator's environment."""

    def __init__(self, store, env, github=None):
        self.secrets = {n: env.get("FORGE_AGENT_SECRET_" + env_key(n), "") for n in NAMES}
        self.targets = {n: target_for(env, n) for n in NAMES}
        self.enabled = usable_agents(env)
        with store.db() as db:
            self.director = current(db, env.get("FORGE_AGENT_DIRECTOR", ""))["director"]
        self.can_act = env.get("FORGE_AGENT_ACCESS") == "full"  # must match the runner's --access
        self.max_per_mission = mission_limit(env)
        try:
            self.queue_timeout = int(env.get("FORGE_AGENT_QUEUE_TIMEOUT", QUEUE_TIMEOUT))
            self.job_timeout = int(env.get("FORGE_AGENT_JOB_TIMEOUT", JOB_TIMEOUT))
        except ValueError:
            self.queue_timeout = self.job_timeout = 0
        if github is None and env.get("FORGE_GITHUB_TOKEN"):
            try:
                github = GitHubStore(env.get("FORGE_GITHUB_REPOSITORY", ""),
                                     env.get("FORGE_GITHUB_BRANCH", ""), env["FORGE_GITHUB_TOKEN"])
            except ValueError:
                github = None
        # Everything published to GitHub is also indexed for Forge Chat.
        self.github = Recorder(store, github) if github is not None else None
        self.redact_secrets = [*self.secrets.values(), getattr(self.github, "token", ""),
                               env.get("FORGE_GITHUB_WEBHOOK_SECRET", "")]

    def problem(self) -> str | None:
        if self.director not in DIRECTORS:
            return "the active director cannot hold the director role"
        shared = sorted(n for n, secret in self.secrets.items()
                        if secret and sum(secret == other for other in self.secrets.values()) > 1)
        if shared:
            return "each agent identity needs its own secret; identical: " + ", ".join(
                "FORGE_AGENT_SECRET_" + env_key(n) for n in shared)
        if self.director not in self.enabled:
            return "the active director needs a secret and a worker target"
        if len(self.enabled) < 2:
            return "at least two enabled agents are required"
        if self.max_per_mission is None or self.queue_timeout < 1 or not 1 <= self.job_timeout <= 86400:
            return "FORGE_AGENT_MAX_TASKS_PER_MISSION / _QUEUE_TIMEOUT / _JOB_TIMEOUT must be positive integers"
        if self.github is None:
            return "GitHub is not configured (token, repository and branch are required)"
        return None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _system_note(settings, mission_id: str, key: str, text: str, at: str) -> None:
    try:
        settings.github.append({
            "id": _stable_id("system-", key), "at": at, "author": "system", "to": ["owner"],
            "mission_id": mission_id, "kind": "decision", "text": text,
        })
    except ConversationError as exc:
        if "reused" not in str(exc):  # already recorded by an earlier attempt (its timestamp differs)
            raise


def _job_context(db, agent: str, director: bool, mission_id: str) -> dict:
    """Mission binding plus the owner's model/effort/skills as they are *now*, frozen into this job."""
    project = job_context(db, mission_id)
    provider = provider_of(agent)
    if provider not in PROVIDERS:
        return project
    config = agent_settings.resolve(db, agent, project.get("repository"), "director" if director else "worker")
    return {**project, "agent_config": config}


def dispatch_pending(store, settings, log) -> int:
    started = 0
    for agent in sorted(settings.enabled):
        director = same_agent(agent, settings.director)

        def frame(task, agent=agent, director=director):
            project = job_context(db, task["mission_id"])
            scope = (f"Mission repository: {project['repository']}\n"
                     f"Work branch: {project['work_branch']}\n"
                     "Inspect relevant GitHub issues/PRs when asked. Work only in the bound repository; "
                     "do not push to default branches or merge PRs without owner approval.\n\n") if project else ""
            if director and not task["worker_only"]:
                body = scope + _earlier_context(store, task["mission_id"], task["message_id"]) + task["instruction"]
                return director_frame(agent, task["mission_id"], body, settings.can_act, enabled=settings.enabled)
            # Do not rely on a short director delegation to carry every owner
            # constraint. Attach the full, trusted owner instruction to workers.
            # Use the instruction of the stage that queued this task, not the newest one.
            history = _history(db, task["mission_id"], phase=_task_phase(db, task["message_id"], agent))
            owner_brief = ("OWNER INSTRUCTION (VERBATIM):\n" + history[0] + "\n\n") if history else ""
            return worker_frame(agent, settings.director, task["mission_id"],
                                scope + owner_brief + "DELEGATED TASK:\n" + task["instruction"],
                                settings.can_act)
        def context(task, agent=agent, director=director):
            is_director = director and not task["worker_only"]
            return {**_job_context(db, agent, is_director, task["mission_id"]),
                    "role": "director" if is_director else "worker",
                    **({"director_contract": 1} if is_director else {})}

        while True:
            try:
                with store.db() as db:
                    job = dispatch_one(db, agent=agent, store=store, profile=profile_for(agent),
                                       target=settings.targets[agent], frame=frame,
                                       context=context,
                                       timeout=settings.job_timeout,
                                       meta={"director": settings.director, "agent": agent, "provider": provider_of(agent)})
            except Exception as exc:  # the claim lease expires and the task is retried, bounded
                detail = getattr(exc, "message", type(exc).__name__)
                log(f"dispatch to {agent} failed: {detail}")
                break
            if job is None:
                break
            started += 1
    return started


def _task_phase(db, message_id: str, agent: str) -> int:
    """Stage that queued a task. A missing row is legacy data: keep it in phase 0, never spend a newer budget."""
    row = db.execute("SELECT phase FROM agent_inbox WHERE message_id = ? AND agent = ?", (message_id, agent)).fetchone()
    return int(row[0]) if row else 0


def _history(db, mission_id: str, phase: int | None = None) -> list[str]:
    """Keep the original owner instruction attached to the originating stage.

    A late worker result from stage N must never be resumed using an owner's
    newer stage N+1 instruction. The full owner text is not silently clipped.
    """
    if phase is None:
        owner = db.execute("SELECT text FROM agent_messages WHERE mission_id = ? AND author = 'owner' "
                           "ORDER BY at DESC, rowid DESC LIMIT 1", (mission_id,)).fetchone()
        rows = db.execute("SELECT agent, instruction FROM agent_inbox WHERE mission_id = ? ORDER BY rowid DESC LIMIT 12",
                          (mission_id,)).fetchall()[::-1]
    else:
        owner = db.execute(
            "SELECT m.text FROM agent_messages m "
            "JOIN agent_owner_phases p ON m.id = p.owner_message_id "
            "WHERE m.mission_id = ? AND p.phase = ? ORDER BY m.at DESC, m.rowid DESC LIMIT 1",
            (mission_id, phase),
        ).fetchone()
        if owner is None and phase == 0:
            # Pre-migration tasks belonged to the original owner request.
            owner = db.execute("SELECT text FROM agent_messages WHERE mission_id = ? AND author='owner' "
                               "ORDER BY at, rowid LIMIT 1", (mission_id,)).fetchone()
        rows = db.execute("SELECT agent, instruction FROM agent_inbox WHERE mission_id = ? AND phase = ? "
                          "ORDER BY rowid DESC LIMIT 12", (mission_id, phase)).fetchall()[::-1]
    if owner is None:
        owner_line, rows = (f"- [{rows[0][0]}] {rows[0][1]}", rows[1:]) if rows else (None, rows)
    else:
        owner_line, rows = "- [owner] " + owner[0], [r for r in rows if r[1] != owner[0]]
    return ([owner_line] if owner_line else []) + [history_line(agent, instruction) for agent, instruction in rows]


def _earlier_context(store, mission_id: str, message_id: str) -> str:
    """For a new owner message in an existing conversation: what was said before it, so
    the stateless director keeps the thread. Agent text goes in an UNTRUSTED block."""
    with store.db() as db:
        now = db.execute("SELECT at, rowid FROM agent_messages WHERE id = ? AND author = 'owner'", (message_id,)).fetchone()
        if now is None:
            return ""
        before = db.execute("SELECT author, text FROM agent_messages WHERE mission_id = ? AND (at < ? OR (at = ? AND rowid < ?)) "
                            "ORDER BY at DESC, rowid DESC LIMIT 14", (mission_id, now[0], now[0], now[1])).fetchall()[::-1]
        brief = db.execute("SELECT text FROM agent_messages WHERE mission_id = ? AND author = 'owner' "
                           "AND (at < ? OR (at = ? AND rowid < ?)) ORDER BY at, rowid LIMIT 1",
                           (mission_id, now[0], now[0], now[1])).fetchone()
    return conversation_context([(a, t) for a, t in before], brief=brief[0] if brief else None)


def _stop_followup(db, job):
    mission = job["payload"].get("mission_id", "")
    if is_halted(db, mission):
        return "the owner stopped this mission"
    if mission in job_pool.recovery_holds(db) or job_pool.recovery_epoch(db, mission) > job["created"]:
        return "the mission needed reconciliation after this job"
    return None


def _accept_delegations(store, settings, job, result, proposals, notes, phase):
    """Freeze the outcome and the authorized inbox rows in one transaction."""
    agent, mission_id = result["author"], result["mission_id"]
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        saved = decision(db, job["id"])
        if saved is None:
            command_ids = [command_id(job["id"], i) for i in range(MAX_DELEGATIONS)]
            prior_commands = db.execute(
                "SELECT message_id, agent FROM agent_inbox WHERE mission_id=? AND phase=? AND message_id IN (?,?)",
                (mission_id, phase, *command_ids),
            ).fetchall()
            # Old versions could promote some commands before crashing without saving an outcome.
            accepted = [tuple(row) for row in prior_commands]
            notes = list(notes)
            director = current(db, settings.director)["director"]
            stopped = _stop_followup(db, job)
            if stopped and proposals:
                notes.append(f"{stopped}; the director's delegations were not run")
            elif not same_agent(agent, director):
                if "the director changed while this job ran; its delegations were ignored" not in notes:
                    notes.append("the director changed while this job ran; its delegations were ignored")
            else:
                for index, item in enumerate(proposals):
                    try:
                        task = check_delegation({"to": item.to, "text": redact(item.text, settings.redact_secrets)},
                                                director=director, enabled=settings.enabled)
                    except ValueError as exc:
                        notes.append(f"delegation dropped: {exc}")
                        continue
                    mid = command_ids[index]
                    if any(mid == prior_id for prior_id, _ in accepted):
                        if (mid, task.to) not in accepted:
                            notes.append(f"delegation to '{task.to}' conflicts with a registered task")
                        continue
                    command = {"id": mid, "at": result["at"], "author": agent, "to": [task.to],
                               "mission_id": mission_id, "kind": "command", "text": task.text}
                    prior_message = db.execute("SELECT author, recipients, text FROM agent_messages WHERE id=?",
                                               (mid,)).fetchone()
                    if prior_message and (prior_message["author"] != agent or json.loads(prior_message["recipients"]) != [task.to]
                                          or prior_message["text"] != task.text):
                        notes.append(f"delegation to '{task.to}' conflicts with a recorded command")
                        continue
                    try:
                        inserted = promote(db, message=command, signature=sign(command, settings.secrets[agent]),
                                           agent_secrets=settings.secrets, director=director, enabled=settings.enabled,
                                           max_per_mission=settings.max_per_mission, phase=phase)
                    except MissionLimit:
                        notes.append(f"mission task limit reached for '{task.to}' in this stage")
                        continue
                    except ConversationError:
                        notes.append(f"delegation to '{task.to}' failed command validation")
                        continue
                    prior = db.execute("SELECT instruction, phase FROM agent_inbox "
                                       "WHERE message_id=? AND agent=? AND mission_id=?", (mid, task.to, mission_id)).fetchone()
                    if not inserted and (not prior or tuple(prior) != (task.text, phase)):
                        notes.append(f"delegation to '{task.to}' conflicts with a registered task")
                        continue
                    accepted.append((mid, task.to))
                # Each accepted command has an inbox row, even after it has run.
            db.execute("INSERT INTO agent_director_outcomes (job_id,commands,notes) VALUES (?,?,?)",
                       (job["id"], json.dumps(accepted), json.dumps(notes)))
        else:
            accepted, notes = json.loads(saved["commands"]), json.loads(saved["notes"])
        commands = []
        for mid, target in accepted:
            row = db.execute("SELECT instruction FROM agent_inbox WHERE message_id=? AND agent=?",
                             (mid, target)).fetchone()
            if row:
                commands.append({"id": mid, "at": result["at"], "author": agent, "to": [target],
                                 "mission_id": mission_id, "kind": "command", "text": row[0]})
        return commands, notes


def _publish(store, settings, message_id, agent, job) -> None:
    """Record the terminal job, then record only delegations the inbox accepted."""
    secret = settings.secrets[agent]
    director = settings.director
    payload = job["payload"]
    addressee = payload.get("director") or director
    was_director = payload.get("role") == "director"
    with store.db() as db:
        origin_phase = _task_phase(db, message_id, agent)

    result = job.get("result")
    data = result.get("data") if isinstance(result, dict) else None
    summary, proposals, notes = None, [], []
    successful_director = was_director and job["status"] == "succeeded"
    if successful_director:
        if not isinstance(data, dict) or not isinstance(data.get("text"), str) or data.get("quota"):
            notes = ["the director returned no usable answer; no delegation made"]
        elif not same_agent(agent, director):
            notes = ["the director changed while this job ran; its delegations were ignored"]
        else:
            summary, proposals, notes = parse_director_reply(
                data["text"], director=director, enabled=settings.enabled, require_status=bool(payload.get("director_contract")))
        # Free-form claims about proposed work are unverified. The accepted command records are the evidence.
        summary = f"Job `{job['id']}` · succeeded\n\n" + (
            summary if summary and not (proposals or notes) else "El director terminó de preparar su respuesta."
        )
    message, signature = result_envelope(
        job, agent=agent, director=addressee, secret=secret,
        now=datetime.fromtimestamp(job["finished"], timezone.utc),
        redact_secrets=settings.redact_secrets, text=summary)
    if not verify(message, signature, settings.secrets):
        raise ConversationError("own result failed verification")
    with store.db() as db:
        recorded = db.execute("SELECT 1 FROM agent_messages WHERE id=? AND mission_id=? AND author=? AND kind=?",
                              (message["id"], message["mission_id"], agent, message["kind"])).fetchone()
    if not recorded:
        settings.github.append(message)
    if successful_director:
        commands, notes = _accept_delegations(store, settings, job, message, proposals, notes, origin_phase)
        for command in commands:
            settings.github.append(command)
    elif not was_director:
        try:
            with store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                if not _stop_followup(db, job):
                    enqueue(db, [Dispatch(message["mission_id"], message["id"], director,
                                          continuation(agent, message["kind"], message["mission_id"], message["text"],
                                                       _history(db, message["mission_id"], phase=origin_phase)))],
                            max_per_mission=settings.max_per_mission, phase=origin_phase)
        except MissionLimit:
            notes.append("mission task limit reached for this stage; a new owner message starts another bounded stage")
    if notes:
        _system_note(settings, message["mission_id"], job["id"] + ":notes",
                     "Controller notes: " + "; ".join(notes), message["at"])
    with store.db() as db:
        mark_published(db, message_id, agent)


def _retries(store) -> dict:
    """job id -> (failures, earliest next attempt); in memory, so a restart retries at once."""
    return store.__dict__.setdefault("publish_retries", {})


def _backoff(store, job_id: str) -> None:
    table = _retries(store)
    failures = table.get(job_id, (0, 0))[0] + 1
    table[job_id] = (failures, time.monotonic() + min(2 ** failures, RETRY_CAP))


def _give_up(store, settings, message_id, agent, job_id, reason, log) -> None:
    """A result that can never be published: say so on GitHub (best effort), stop retrying."""
    log(f"job {job_id} cannot be published: {reason}")
    try:
        _system_note(settings, "controller", job_id + ":unpublishable",
                     f"The result of job {job_id} ({agent}) could not be published: {reason}.", _now())
    except (GitHubError, ConversationError):
        pass
    with store.db() as db:
        mark_published(db, message_id, agent, state="publish_failed")


def collect_results(store, settings, log) -> int:
    done = 0
    with store.db() as db:
        links = submitted(db)
    for message_id, agent, job_id in links:
        try:
            with store.db() as db:
                row = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                continue
            if row["status"] == "queued" and time.time() - row["created"] > settings.queue_timeout:
                store.expire_unserved_job(job_id, settings.queue_timeout)
                continue
            if row["status"] not in TERMINAL or time.monotonic() < _retries(store).get(job_id, (0, 0))[1]:
                continue
            job = store.job(row)
            payload = job.get("payload") or {}
            if payload.get("agent") is None and agent in WORKERS and provider_of(agent) == identity_of(job):
                # Queued without an identity (13771cd's manual dispatch) but linked to one of its provider's
                # identities: the link names who ran it, exactly as publish-result recovers it.
                job = {**job, "payload": {**payload, "agent": agent}}
            if identity_of(job) != agent or not isinstance(job.get("finished"), (int, float)):
                _give_up(store, settings, message_id, agent, job_id, "job is not a finished job of that agent", log)
                continue
            try:
                _publish(store, settings, message_id, agent, job)
            except (ConversationError, ValueError, TypeError, KeyError) as exc:
                _give_up(store, settings, message_id, agent, job_id, f"{type(exc).__name__}: {exc}", log)
                continue
            _retries(store).pop(job_id, None)
            done += 1
        except Exception as exc:  # one stuck result must not block the others
            _backoff(store, job_id)
            log(f"publishing job {job_id} failed: {type(exc).__name__}; retrying with backoff")
    return done


def abandon(store, settings, log) -> None:
    """Tasks that could not be dispatched: tell GitHub and the director, then drop them."""
    with store.db() as db:
        lost = exhausted(db)
    for message_id, agent, mission_id in lost:
        text = f"Task for {agent} could not be dispatched after repeated attempts and was abandoned."
        try:
            _system_note(settings, mission_id, f"{message_id}:{agent}", text, _now())
            with store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                current = db.execute("SELECT 1 FROM agent_inbox WHERE message_id=? AND agent=? AND state IN ('pending','leased')",
                                     (message_id, agent)).fetchone()
                if not current:
                    continue
                if not same_agent(agent, settings.director) and mission_id not in job_pool.recovery_holds(db) and not is_halted(db, mission_id):
                    try:
                        enqueue(db, [Dispatch(mission_id, _stable_id("abandon-", message_id, agent), settings.director,
                                              continuation(agent, "failure", mission_id, text))],
                                max_per_mission=settings.max_per_mission)
                    except MissionLimit:
                        pass  # the note above already told the owner; the mission is at its cap
                mark_failed(db, message_id, agent)
        except (GitHubError, ConversationError) as exc:
            log(f"abandoning {message_id}/{agent} failed: {type(exc).__name__}; will retry")


_pass = threading.Lock()


def process_once(store, env, github=None, log=lambda text: print(text, file=sys.stderr)) -> dict:
    """One idempotent pass. Does nothing unless fully and safely configured."""
    if not enabled(env):
        return {"skipped": "autonomous processing is disabled"}
    settings = Settings(store, env, github)
    problem = settings.problem()
    if problem:
        return {"skipped": problem}
    with _pass:
        with store.db() as db:
            if deployment_maintenance.fenced(db):
                columns = {row[1] for row in db.execute("PRAGMA table_info(agent_inbox)")}
                if not schema_ready(db) or "worker_only" not in columns:
                    # An upgrade may start under the fence. Let existing releases drain terminal results.
                    return {"skipped": "delegation schema migration awaits maintenance release"}
            create_inbox(db)
            create_links(db)
            create_views(db)
            store.expire(db)  # a dead worker must not leave its job running forever
        abandon(store, settings, log)
        # Collect first so tasks queued by a result are dispatched in the same pass.
        published = collect_results(store, settings, log)
        try:
            publish_repairs(store, settings.github)
        except (GitHubError, ConversationError) as exc:
            log(f"publishing delegation corrections failed: {type(exc).__name__}; will retry")
        return {"published": published, "dispatched": dispatch_pending(store, settings, log)}


def retry_delegation(store, env, mission_id, body):
    settings = Settings(store, env)
    if not enabled(env) or settings.problem():
        raise ValueError("El controlador autónomo no está disponible")
    return retry_rejected(store, settings, mission_id, body,
                          lambda db: current(db, env.get("FORGE_AGENT_DIRECTOR", ""))["director"])


def status(store, env) -> dict:
    """What the owner needs to see why nothing is happening."""
    settings = Settings(store, env, None)
    counts = {}
    with store.db() as db:
        for table in ("agent_inbox", "agent_job_links"):
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone()
            counts[table] = dict(db.execute(f"SELECT state, COUNT(*) FROM {table} GROUP BY state").fetchall()) if exists else {}
    return {"autonomous": enabled(env), "director": settings.director, "enabled": sorted(settings.enabled),
            "problem": settings.problem() if enabled(env) else None,
            "inbox": counts["agent_inbox"], "results": counts["agent_job_links"]}


class Runner(threading.Thread):
    def __init__(self, store, env, interval: float = 5.0):
        super().__init__(daemon=True, name="multi-agent-processor")
        self.store, self.env, self.interval = store, env, interval
        self.stop_event = threading.Event()

    def run(self):
        reported = None
        while not self.stop_event.wait(self.interval):
            try:
                outcome = process_once(self.store, self.env)
            except Exception as exc:  # keep the controller alive; details stay out of logs
                outcome = {"error": type(exc).__name__}
            if outcome != reported and ("skipped" in outcome or "error" in outcome):
                print("multi-agent processor idle:", outcome, file=sys.stderr, flush=True)
            reported = outcome

    def stop(self):
        self.stop_event.set()
        self.join(timeout=10)
