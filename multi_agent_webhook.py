"""Verify GitHub webhook authenticity before any event processing."""
from __future__ import annotations

import hashlib
import hmac
import re

DELIVERY_ID = re.compile(r"^[0-9a-fA-F-]{16,80}$")
SIGNATURE = re.compile(r"^sha256=[0-9a-f]{64}$")


def verify_webhook(
    body: bytes,
    signature: str,
    secret: str,
    delivery_id: str,
) -> bool:
    """Fail closed on missing, malformed or unauthenticated headers."""
    if not isinstance(body, bytes):
        return False
    if not isinstance(secret, str) or not secret:
        return False
    if not isinstance(signature, str):
        return False
    if not isinstance(delivery_id, str):
        return False
    if not SIGNATURE.fullmatch(signature):
        return False
    if not DELIVERY_ID.fullmatch(delivery_id):
        return False
    digest = hmac.new(
        secret.encode(),
        body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(signature, "sha256=" + digest)
