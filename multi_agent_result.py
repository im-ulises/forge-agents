"""Build a signed agent result only from a finished Forge Link job."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re

from multi_agent_conversations import MAX_TEXT
from multi_agent_agents import same_agent
from multi_agent_dispatch import identity_of, profile_for
from multi_agent_identity import sign

TERMINAL = frozenset({"succeeded", "failed", "cancelled", "interrupted"})
SECRET_SHAPES = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}"
    r"|Bearer\s+[A-Za-z0-9._~+/=-]{20,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
)


def redact(text: str, secrets=()) -> str:
    """GitHub is a readable record: never let a token reach it."""
    for value in secrets:
        if isinstance(value, str) and len(value) >= 8:
            text = text.replace(value, "[redacted]")
    return SECRET_SHAPES.sub("[redacted]", text)


def render(job: dict) -> str:
    """Readable Markdown body: provider answer when present, else raw result."""
    result = job.get("result")
    data = result.get("data") if isinstance(result, dict) else None
    answer = data.get("text") if isinstance(data, dict) else None
    if not isinstance(answer, str) or not answer.strip():
        answer = "" if result is None else json.dumps(result, ensure_ascii=False)
    lines = [f"Job `{job['id']}` · {job['status']}"]
    if job.get("error"):
        lines.append(f"Error: {job['error']}")
    if isinstance(data, dict) and data.get("error"):
        lines.append(f"Provider error: {data['error']}")
    if isinstance(data, dict) and data.get("data_error"):
        lines.append(f"Worker could not report the provider answer: {data['data_error']}")
    if isinstance(data, dict) and isinstance(publication := data.get("github_publication"), dict):
        state = publication.get("pull_request_state")
        labels = {"open": "PR abierto", "closed": "PR cerrado · publicación bloqueada",
                  "merged": "PR fusionado · integración terminal",
                  "superseded": "PR abierto con otro SHA · publicación sustituida"}
        label = labels.get(state, "Publicación Forge") if isinstance(state, str) else "Publicación Forge"
        if publication.get("publication_state") == "reconciliation_required":
            label = "Rama publicada · PR pendiente de reconciliación"
        lines.append(f"{label} · `{publication.get('branch')}` · `{publication.get('sha')}`")
        if head_sha := publication.get("pull_request_head_sha"):
            lines.append(f"SHA del PR · `{head_sha}`")
        if publication.get("pull_request"):
            lines.append(publication["pull_request"])
    if answer.strip():
        lines += ["", answer.strip()]
    return "\n".join(lines)


def result_message_id(job_id: str, source_id: str) -> str:
    return "result-" + hashlib.sha256(f"{job_id}:{source_id}".encode()).hexdigest()[:24]


def result_envelope(
    job: dict,
    *,
    agent: str,
    director: str,
    secret: str,
    now: datetime | None = None,
    redact_secrets=(),
    text: str | None = None,
) -> tuple[dict, str]:
    """Return a signed message; caller must explicitly publish it.

    A worker's result goes to the director; the director's own result goes to
    the owner. A provider that reported quota exhaustion yields a ``quota``
    message so the director can reassign instead of treating it as an answer.
    ``text`` replaces the rendered body (used to show a director's summary).
    """
    if job.get("status") not in TERMINAL:
        raise ValueError("job is not finished")
    if job.get("type") != profile_for(agent) or identity_of(job) != agent:
        raise ValueError("wrong agent profile")
    payload = job.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("job payload unavailable")
    mission_id = payload.get("mission_id")
    source_id = payload.get("message_id")
    if not isinstance(mission_id, str):
        raise ValueError("mission missing")
    if not isinstance(source_id, str):
        raise ValueError("source message missing")
    if not isinstance(job.get("id"), str):
        raise ValueError("job id missing")
    at = now or datetime.now(timezone.utc)
    if at.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    result = job.get("result")
    data = result.get("data") if isinstance(result, dict) else None
    quota = isinstance(data, dict) and data.get("quota") is True
    body = redact(text if text is not None else render(job), redact_secrets)
    body = body.replace("forge-message:", "forge-message​:")
    if len(body) > MAX_TEXT:
        body = body[: MAX_TEXT - 20] + "\n…[truncated]"
    message = {
        "id": result_message_id(job["id"], source_id),
        "at": at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "author": agent,
        "to": ["owner" if same_agent(agent, director) else director],
        "mission_id": mission_id,
        "kind": "quota" if quota else "result",
        "text": body,
    }
    return message, sign(message, secret)
