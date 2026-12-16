"""Authenticate agent envelopes independently of GitHub webhook signatures.

Each agent (Claude, Codex, Grok, GLM) uses its own shared secret.
A verified envelope is still subject to director and mission permissions.
"""
from __future__ import annotations

import hashlib
import hmac
import json

from multi_agent_agents import IDENTITIES
from multi_agent_conversations import _check_message

PROVIDERS = IDENTITIES  # legacy name: the set of identities that own a signing secret


def canonical(message: dict) -> bytes:
    return json.dumps(
        _check_message(message),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def sign(message: dict, secret: str) -> str:
    if not secret:
        raise ValueError("missing agent secret")
    return hmac.new(
        secret.encode("utf-8"),
        canonical(message),
        hashlib.sha256,
    ).hexdigest()


def verify(message: dict, signature: str, secrets: dict) -> bool:
    try:
        author = message["author"]
        if author not in PROVIDERS:
            return False
        secret = secrets.get(author)
        if not isinstance(secret, str) or not secret:
            return False
        if not isinstance(signature, str) or len(signature) != 64:
            return False
        expected = sign(message, secret)
        return hmac.compare_digest(expected, signature)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
