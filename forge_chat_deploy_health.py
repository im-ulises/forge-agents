"""Shared contract for the local Forge Chat deployment readiness check."""

import hmac
import re

PATH = "/api/chat/deploy-health"
PASSWORD_HASH = re.compile(r"scrypt\$[0-9a-f]{32}\$[0-9a-f]{64}")


def valid_password_hash(value):
    return isinstance(value, str) and PASSWORD_HASH.fullmatch(value) is not None


def health_token(admin_token, password_hash):
    # Bind the probe to the loaded password verifier without putting that
    # verifier, the owner password, or the controller credential on the wire.
    purpose = b"forge-chat/deploy-health/v1\0"
    return hmac.digest(admin_token.encode(), purpose + password_hash.encode(), "sha256").hex()
