"""Scheduling rules for a pool of independent workers.

Each worker process is its own node (token, work directory, heartbeat, lease, cancellation)
and runs one job at a time. This module only decides *which queued job a free node may take*:

* different missions run in parallel, jobs of the same mission run one after another
  (they share one checkout, so they must never write to it at once);
* an optional per-provider limit caps how many jobs of one profile run at the same time,
  however many workers are registered (subscriptions have quotas);
* a provider whose job hit a usage limit is paused for a while instead of being hammered.
"""
from __future__ import annotations

import json
import os
import re
import time

PROFILE_PREFIX = "profile:agent."
POOL_GRANT = "forge.pool.agent"
DEFAULT_QUOTA_PAUSE = 900  # seconds a provider rests after a usage-limit failure
MAX_QUOTA_PAUSE = 6 * 3600
ZERO_ENTRY = re.compile(r"^[a-z][a-z0-9_-]{0,30}=0+$")
LIMIT_ENTRY = re.compile(r"^([a-z][a-z0-9_-]{0,30})=([1-9][0-9]*)$")


def parse_limits(text: str | None) -> dict[str, int]:
    """``claude=2,codex=2,grok=1`` -> {"profile:agent.claude": 2, ...}. Bad input is an error, not a guess."""
    limits: dict[str, int] = {}
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        if ZERO_ENTRY.match(part):
            raise ValueError(
                f"invalid FORGE_PROVIDER_LIMITS entry: {part!r}: 0 is not accepted; to stop a provider, "
                "pause it or disable its workers (--workers provider=0 in the registrar), or omit it here for no limit")
        match = LIMIT_ENTRY.match(part)
        if not match or PROFILE_PREFIX + match.group(1) in limits:
            raise ValueError(f"invalid FORGE_PROVIDER_LIMITS entry: {part!r}")
        try:
            limits[PROFILE_PREFIX + match.group(1)] = int(match.group(2))
        except ValueError:  # absurdly long digit string, not a business cap
            raise ValueError(f"invalid FORGE_PROVIDER_LIMITS entry: {part!r}") from None
    return limits


def quota_pause_seconds(env=None) -> int:
    raw = (env if env is not None else os.environ).get("FORGE_QUOTA_PAUSE_SECONDS", "")
    if not raw:
        return DEFAULT_QUOTA_PAUSE
    try:
        seconds = int(raw)
    except ValueError:
        raise ValueError("FORGE_QUOTA_PAUSE_SECONDS must be a whole number of seconds") from None
    if not 0 <= seconds <= MAX_QUOTA_PAUSE:
        raise ValueError(f"FORGE_QUOTA_PAUSE_SECONDS must be between 0 and {MAX_QUOTA_PAUSE}")
    return seconds


def mission_of(payload_json: str) -> str | None:
    try:
        mission = json.loads(payload_json).get("mission_id")
    except (ValueError, AttributeError):
        return None
    return mission if isinstance(mission, str) and mission else None


def pool_only(payload_json: str) -> bool:
    payload = json.loads(payload_json)
    return isinstance(payload, dict) and payload.get("pool_only") is True


def create_schema(db) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS provider_pauses ("
               "type TEXT PRIMARY KEY, until REAL NOT NULL, reason TEXT NOT NULL)")


def active_pauses(db, now: float) -> dict[str, float]:
    return {t: u for t, u in db.execute("SELECT type, until FROM provider_pauses WHERE until > ?", (now,))}


def pause_provider(db, job_type: str, seconds: int, reason: str, now: float | None = None) -> None:
    if seconds <= 0 or not job_type.startswith(PROFILE_PREFIX):
        return
    now = time.time() if now is None else now
    db.execute("INSERT INTO provider_pauses (type, until, reason) VALUES (?, ?, ?) "
               "ON CONFLICT(type) DO UPDATE SET until = excluded.until, reason = excluded.reason",
               (job_type, now + seconds, reason[:200]))


def recovery_holds(db) -> dict[str, str]:
    """Most recent unresolved interruption of an isolated job by mission."""
    holds = {}
    rows = db.execute("SELECT id,payload FROM jobs WHERE status='interrupted' AND reconciled_at IS NULL "
                      "AND type LIKE 'profile:agent.%' AND json_extract(payload, '$.pool_only')=1 "
                      "ORDER BY finished,rowid")
    for row in rows:
        if mission := mission_of(row["payload"]):
            holds[mission] = row["id"]
    return holds


def recovery_epoch(db, mission: str) -> float:
    return db.execute("SELECT COALESCE(MAX(reconciled_at),0) FROM jobs "
                      "WHERE json_extract(payload, '$.mission_id')=?", (mission,)).fetchone()[0]


def wait_reason(row, *, running, limits, pauses, blocked=()) -> str | None:
    """Scheduling constraints, in the same order for claims and for the chat."""
    mission = mission_of(row["payload"])
    if mission in blocked and row["type"].startswith(PROFILE_PREFIX):
        return "reconciliation"
    if row["type"] in pauses:
        return "quota"
    if mission is not None and any(mission_of(r["payload"]) == mission for r in running):
        return "mission_lock"
    limit = limits.get(row["type"])
    if limit is not None and sum(1 for r in running if r["type"] == row["type"]) >= limit:
        return "capacity"
    return None


def capacity(db, limits: dict[str, int], online_seconds: float, now: float | None = None, *, pool_only=False) -> dict[str, dict]:
    """Per profile: workers online, jobs running and queued, the configured limit and any quota pause."""
    now = time.time() if now is None else now
    pauses = active_pauses(db, now)
    out: dict[str, dict] = {}

    def entry(job_type):
        return out.setdefault(job_type, {"workers": 0, "running": 0, "queued": 0,
                                         "limit": limits.get(job_type), "paused_until": pauses.get(job_type)})
    for node in db.execute("SELECT capabilities, grants, paused, last_seen, revoked_at FROM nodes"):
        if node["revoked_at"] or node["paused"] or now - (node["last_seen"] or 0) >= online_seconds:
            continue
        if pool_only and POOL_GRANT not in json.loads(node["grants"]):
            continue
        for cap in json.loads(node["capabilities"]):
            if cap.startswith("profile:"):
                entry(cap)["workers"] += 1
    for job_type, status, count in db.execute(
            "SELECT type, status, COUNT(*) FROM jobs WHERE status IN ('queued', 'running') GROUP BY type, status"):
        if job_type.startswith("profile:"):
            entry(job_type)[status] = count
    for job_type in (*limits, *pauses):
        entry(job_type)
    return out
