"""Pure authorization and routing for multi-agent commands.

This module returns dispatch decisions, never launches a process.
"""
from __future__ import annotations

from dataclasses import dataclass

from multi_agent_agents import DIRECTORS, WORKERS, provider_of, resolve, same_agent
from multi_agent_conversations import ConversationError, _check_message

ACTIONABLE = frozenset({"command", "handoff"})
PROFILE_PREFIX = "profile:agent."
MAX_TASK = 3000


def profile_for(agent: str) -> str:
    """Worker profile (job type) of the CLI provider that runs this identity.

    ``claude`` and ``claude-worker`` are different identities on the same provider, so they share
    ``profile:agent.claude`` and the same worker pool; the identity travels in the job payload."""
    provider = provider_of(agent)
    if provider is None:
        raise ConversationError("unknown agent")
    return PROFILE_PREFIX + provider


def agent_of(job_type: str) -> str | None:
    """Provider behind a job type (the legacy identity of that provider); see ``identity_of`` for the job."""
    if not isinstance(job_type, str) or not job_type.startswith(PROFILE_PREFIX):
        return None
    name = job_type[len(PROFILE_PREFIX):]
    return name if name in WORKERS else None


def identity_of(job: dict) -> str | None:
    """Logical agent that a job belongs to. Jobs queued before identities were split carry no ``agent``
    in the payload: they belong to the legacy identity named by their profile."""
    provider = agent_of(job.get("type"))
    if provider is None:
        return None
    payload = job.get("payload")
    named = payload.get("agent") if isinstance(payload, dict) else None
    if named is None:
        return provider
    return named if isinstance(named, str) and provider_of(named) == provider and named in WORKERS else None


@dataclass(frozen=True)
class Dispatch:
    mission_id: str
    message_id: str
    agent: str
    instruction: str
    worker_only: bool = False


def route(message: dict, *, director: str, enabled: set[str]) -> list[Dispatch]:
    """Accept commands only from the authenticated owner or active director.

    The caller must verify the message's trusted origin separately: an owner
    message must come from an authenticated owner session, a director message
    from a verified signature. Never pass raw GitHub Markdown as authority.
    """
    item = _check_message(message)
    if item["kind"] not in ACTIONABLE:
        return []
    director = resolve(director)
    if director not in DIRECTORS:
        raise ConversationError("invalid active director")
    if item["author"] not in (director, "owner"):
        raise ConversationError("only the owner or active director can delegate")
    if item["author"] != "owner" and len(item["text"]) > MAX_TASK:
        raise ConversationError(f"delegation text exceeds {MAX_TASK} characters")
    recipients = item["to"]
    if any(agent not in WORKERS for agent in recipients):
        raise ConversationError("invalid command recipient")
    if item["author"] != "owner" and any(same_agent(item["author"], agent) for agent in recipients):
        raise ConversationError("director cannot delegate to itself")
    if any(agent not in enabled for agent in recipients):
        raise ConversationError("recipient is not enabled")
    return [
        Dispatch(
            mission_id=item["mission_id"],
            message_id=item["id"],
            agent=agent,
            instruction=item["text"],
            worker_only=item["author"] != "owner",
        )
        for agent in recipients
    ]
