"""Allowlist for the pool-job egress proxy.

Exact hostnames only, port 443 only. A suffix such as ``notapi.anthropic.com``
or ``api.anthropic.com.evil`` does not match. IP literals are rejected so the
job cannot aim the proxy at the host's loopback or a private address.

Codex names come from the client's recorded endpoints and are covered by unit
tests with a fake dialer. They are not checked by launching Codex. The Grok
names are the usual Cursor API hosts and are not confirmed against a live login.
"""
from __future__ import annotations

import ipaddress

PROVIDER_HOSTS = {
    "claude": frozenset({"api.anthropic.com"}),
    "codex": frozenset({
        "api.openai.com",
        "auth.openai.com",
        "auth.api.openai.org",
        "chatgpt.com",
        "chat.openai.com",
        "ab.chatgpt.com",
        "codex-cloud-backend.chatgpt.com",
        "codex-portals.api.openai.com",
    }),
    "grok": frozenset({"api2.cursor.sh", "api.cursor.com"}),
}
GITHUB_HOSTS = frozenset({"github.com", "api.github.com"})


def allowlist(provider: str, *, github: bool = False) -> frozenset[str]:
    hosts = PROVIDER_HOSTS.get(provider, frozenset())
    if github:
        hosts = hosts | GITHUB_HOSTS
    return hosts


def destination(host: str, port: int, allowed: frozenset[str]) -> str | None:
    """Return the canonical hostname when the target is on the allowlist."""
    if port != 443 or not isinstance(host, str):
        return None
    name = host.strip().lower().rstrip(".")
    if not name or len(name) > 253 or name.startswith("["):
        return None
    if any(character in name for character in " /\\@#?%:\x00"):
        return None
    try:
        ipaddress.ip_address(name)
        return None
    except ValueError:
        pass
    labels = name.split(".")
    if len(labels) < 2 or any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-") for label in labels):
        return None
    if name not in allowed:
        return None
    return name


def public_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return bool(address.is_global)
