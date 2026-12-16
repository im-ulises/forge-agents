"""Registry that separates what used to be one string: the agent's logical identity, the CLI provider that
executes it, the roles it may hold and the model it is pinned to.

* ``claude`` / ``codex`` / ``grok`` / ``glm`` are the *legacy* identities. They stay valid forever: persisted
  messages, signatures (one secret per identity), inbox rows, job ids and ``profile:agent.<provider>`` job
  types all use them. They may be director or worker and take their model from the owner's per-provider
  settings, so the global configuration is untouched.
* ``claude-worker`` is a distinct identity that runs on the *same* provider (Claude CLI) as ``claude`` but is
  worker-only and pinned to Sonnet. A ``claude`` director (Opus, from the owner's settings) may delegate to
  it. Delegation is refused whenever sender and recipient resolve to the same identity, whatever the spelling.

This module imports nothing from the other multi_agent modules, so any of them can use it.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AgentSpec:
    identity: str        # logical agent: the name in messages, signatures, inbox rows and job ids
    provider: str        # CLI that runs it (selects the worker profile and the model catalog)
    roles: frozenset     # {"director", "worker"} it may hold
    model: str | None    # pinned model alias, or None to use the owner's setting for the provider


_BOTH = frozenset({"director", "worker"})
_WORKER = frozenset({"worker"})

SPECS = {s.identity: s for s in (
    AgentSpec("claude", "claude", _BOTH, None),
    AgentSpec("codex", "codex", _BOTH, None),
    AgentSpec("grok", "grok", _BOTH, None),
    AgentSpec("glm", "glm", _BOTH, None),
    AgentSpec("claude-worker", "claude", _WORKER, "sonnet"),
)}

# Spellings that denote an existing identity. Only used where an agent *proposes* a recipient (the director's
# reply); stored messages must already carry the canonical identity.
ALIASES = {
    "claude-opus": "claude", "claude-director": "claude", "opus": "claude",
    "claude-sonnet": "claude-worker", "claude-executor": "claude-worker", "sonnet": "claude-worker",
}

IDENTITIES = frozenset(SPECS)
WORKERS = frozenset(i for i, s in SPECS.items() if "worker" in s.roles)
DIRECTORS = frozenset(i for i, s in SPECS.items() if "director" in s.roles)


def resolve(name) -> str | None:
    """Canonical identity for a name or alias (case and surrounding space ignored); None if unknown."""
    if not isinstance(name, str):
        return None
    key = name.strip().lower()
    key = ALIASES.get(key, key)
    return key if key in SPECS else None


def spec(identity: str) -> AgentSpec | None:
    return SPECS.get(identity)


def provider_of(identity: str) -> str | None:
    found = SPECS.get(identity)
    return found.provider if found else None


def env_key(identity: str) -> str:
    """Suffix of FORGE_AGENT_SECRET_* / FORGE_AGENT_TARGET_* for an identity."""
    return identity.upper().replace("-", "_")


def target_for(env, identity: str) -> str:
    """Pinned node (or ``auto``) for an identity. Identities that share a provider share its worker pool,
    so an identity without its own target uses its provider's. Secrets are never shared this way."""
    return env.get("FORGE_AGENT_TARGET_" + env_key(identity)) or env.get("FORGE_AGENT_TARGET_" + env_key(provider_of(identity) or identity), "")


def same_agent(a, b) -> bool:
    """True when both names denote the same logical agent (aliases included). Unknown names never match."""
    left, right = resolve(a), resolve(b)
    return left is not None and left == right
