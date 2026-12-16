"""Mint and verify single-repository GitHub App tokens for a worker or the publisher."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


PERMISSIONS = {"contents": "read", "issues": "read", "pull_requests": "read"}
WRITE_PERMISSIONS = {"contents": "write", "pull_requests": "write"}
# What the controller reads to tell whether a pull request commit passed CI. Never enters a sandbox.
CI_PERMISSIONS = {"checks": "read", "statuses": "read", "pull_requests": "read"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def private_file(path):
    """Open a private file without following a symbolic link."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stream = os.fdopen(fd, "rb")
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        stream.close()
        raise ValueError("GitHub App configuration and key must be private files owned by the worker account")
    return stream


def jwt(client_id, private_key):
    now = int(time.time())

    def b64(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    signing_input = (b64(b'{"alg":"RS256","typ":"JWT"}') + b"." +
                     b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": client_id}).encode()))
    with private_file(private_key) as key:
        fd = key.fileno()
        signature = subprocess.run(
            ["/usr/bin/openssl", "dgst", "-sha256", "-sign", f"/proc/self/fd/{fd}"],
            input=signing_input, capture_output=True, pass_fds=(fd,), timeout=10, check=True,
        ).stdout
    return (signing_input + b"." + b64(signature)).decode("ascii")


def _api_request(path, token, *, data=None, method="GET"):
    return Request(
        "https://api.github.com" + path, data=data, method=method,
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28",
                 "User-Agent": "forge-link-worker"},
    )


def _response_json(opener, request, error, *, limit=65_536):
    try:
        with opener.open(request, timeout=15) as response:
            payload = response.read(limit + 1)
            if len(payload) > limit:
                raise ValueError("response too large")
            return json.loads(payload)
    except (OSError, ValueError, HTTPException):
        raise ValueError(error) from None


def revoke_token(token, *, opener=None):
    if opener is None:
        opener = build_opener(NoRedirect())
    request = _api_request("/installation/token", token, method="DELETE")
    try:
        with opener.open(request, timeout=5):
            return
    except HTTPError as exc:
        if exc.code == 401:
            return  # The credential is already unusable.
    except (OSError, HTTPException):
        pass
    print("GitHub App token revocation could not be confirmed; token expires automatically", file=sys.stderr)


def read_env(config_path, repository, *, exposed=()):
    """Credentials that may enter an agent sandbox."""
    return _installation_env(config_path, repository, PERMISSIONS, exposed)


def publication_env(config_path, repository):
    """Credentials for the controller-owned Git transport."""
    return _installation_env(config_path, repository, WRITE_PERMISSIONS, (), helper="/usr/bin/gh")


def ci_env(config_path, repository):
    """Read-only credentials for the controller's CI observation of a pull request commit."""
    return _installation_env(config_path, repository, CI_PERMISSIONS, ())


def repository_api(token, path, body=None):
    request = _api_request(path, token, data=json.dumps(body).encode() if body is not None else None,
                           method="GET" if body is None else "POST")
    return _response_json(build_opener(NoRedirect()), request, "GitHub no confirmó la operación del repositorio",
                          limit=4_000_000 if "/pulls" in path else 65_536)


def _installation_env(config_path, repository, permissions, exposed, *, helper="gh"):
    exposed_roots = [path.resolve() for path in exposed]
    if any(Path(config_path).resolve().is_relative_to(root) for root in exposed_roots):
        raise ValueError("GitHub App configuration must be outside the sandbox mounts")
    with private_file(config_path) as stream:
        try:
            config = json.loads(stream.read(65536))
        except ValueError:
            raise ValueError("GitHub App configuration must be valid JSON") from None
    if not isinstance(config, dict) or not isinstance(config.get("repositories"), dict):
        raise ValueError("invalid GitHub App configuration")
    if repository not in config["repositories"]:
        return {}
    binding = config["repositories"][repository]
    client_id, private_key = config.get("client_id"), config.get("private_key")
    if not isinstance(client_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", client_id):
        raise ValueError("invalid GitHub App identity")
    if not isinstance(private_key, str) or not Path(private_key).is_absolute():
        raise ValueError("GitHub App key path must be absolute")
    if any(Path(private_key).resolve().is_relative_to(root) for root in exposed_roots):
        raise ValueError("GitHub App key must be outside the sandbox mounts")
    if not isinstance(binding, dict):
        raise ValueError("invalid GitHub App repository binding")
    installation_id, repository_id = binding.get("installation_id"), binding.get("repository_id")
    if any(type(value) is not int or value <= 0 for value in (installation_id, repository_id)):
        raise ValueError("invalid GitHub App installation or repository ID")
    request = _api_request(
        f"/app/installations/{installation_id}/access_tokens", jwt(client_id, private_key),
        data=json.dumps({"repository_ids": [repository_id], "permissions": permissions}).encode(),
        method="POST",
    )
    opener = build_opener(NoRedirect())
    grant = _response_json(opener, request, "GitHub App could not issue the scoped repository token")
    token = grant.get("token") if isinstance(grant, dict) else None
    if not isinstance(token, str) or not re.fullmatch(r"ghs_[A-Za-z0-9_.-]{16,8192}", token):
        raise ValueError("GitHub App returned an invalid installation token")
    try:
        _verify_grant(opener, grant, token, permissions, repository, repository_id)
    except BaseException:
        revoke_token(token, opener=opener)
        raise
    return {
        "GH_TOKEN": token, "GH_HOST": "github.com", "GH_REPO": "github.com/" + repository, "GH_PROMPT_DISABLED": "1",
        "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": "credential.https://github.com.helper", "GIT_CONFIG_VALUE_1": f"!{helper} auth git-credential",
    }


def _verify_grant(opener, grant, token, permissions, repository, repository_id):
    granted = grant.get("permissions")
    if granted not in (permissions, permissions | {"metadata": "read"}):
        raise ValueError("GitHub App returned unexpected token permissions")
    try:
        expires = datetime.fromisoformat(grant["expires_at"])
        lifetime = (expires - datetime.now(timezone.utc)).total_seconds()
    except (KeyError, TypeError, ValueError):
        raise ValueError("GitHub App returned an invalid token expiration") from None
    if not 0 < lifetime <= 3660:
        raise ValueError("GitHub App returned a token outside the expected one-hour lifetime")
    scope_error = "GitHub App token scope could not be verified"
    scope = _api_request("/installation/repositories?per_page=2", token)
    scope_data = _response_json(opener, scope, scope_error)
    repositories = scope_data.get("repositories") if isinstance(scope_data, dict) else None
    if (not isinstance(repositories, list) or len(repositories) != 1 or scope_data.get("total_count") != 1
            or not isinstance(repositories[0], dict) or repositories[0].get("id") != repository_id
            or str(repositories[0].get("full_name", "")).casefold() != repository.casefold()):
        raise ValueError(scope_error)
