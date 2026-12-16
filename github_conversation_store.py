"""GitHub conversation storage with optimistic concurrency.

This module never executes commands found in Markdown. Authentication and
dispatch authorization belong to the controller.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import base64
import json
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from multi_agent_conversations import _check_message, append_message, daily_path


class GitHubError(RuntimeError):
    pass


class Conflict(GitHubError):
    pass


@dataclass(frozen=True)
class Snapshot:
    content: str
    sha: str


class GitHubStore:
    def __init__(self, repo: str, branch: str, token: str):
        if not repo or "/" not in repo or not branch or not token:
            raise ValueError("repo, branch and token are required")
        self.repo = repo
        self.branch = branch
        self.token = token

    def _request(self, path: str, method: str, payload=None):
        url = (
            "https://api.github.com/repos/"
            + quote(self.repo, safe="/")
            + "/contents/"
            + quote(path, safe="/")
        )
        if method == "GET":
            url += "?ref=" + quote(self.branch, safe="")
        data = None if payload is None else json.dumps(payload).encode()
        req = Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "User-Agent": "forge-link-multi-agent",
            },
        )
        try:
            with urlopen(req, timeout=15) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code == 404 and method == "GET":
                return None
            if exc.code in (409, 422):
                raise Conflict("GitHub content changed") from exc
            raise GitHubError(f"GitHub HTTP {exc.code}") from exc
        except (URLError, TimeoutError, ValueError) as exc:
            raise GitHubError("GitHub unreachable or invalid reply") from exc

    def read(self, path: str) -> Snapshot | None:
        result = self._request(path, "GET")
        if result is None:
            return None
        if result.get("type") != "file":
            raise GitHubError("expected a file")
        if not isinstance(result.get("content"), str) or not result["content"]:
            # The contents API omits files over 1 MB; never overwrite blindly.
            raise GitHubError("conversation file unreadable or too large")
        encoded = result["content"].replace("\n", "")
        content = base64.b64decode(encoded, validate=True).decode()
        return Snapshot(content, result["sha"])

    def write(self, path: str, content: str, sha: str | None):
        payload = {
            "message": f"chore(agents): append conversation {path}",
            "branch": self.branch,
            "content": base64.b64encode(content.encode()).decode(),
        }
        if sha:
            payload["sha"] = sha
        return self._request(path, "PUT", payload)

    def append(self, message: dict, retries: int = 4) -> bool:
        message = _check_message(message)
        at = datetime.fromisoformat(message["at"].replace("Z", "+00:00"))
        path = daily_path(at)
        for attempt in range(retries):
            snapshot = self.read(path)
            document, added = append_message(
                snapshot.content if snapshot else None,
                message,
            )
            if not added:
                return False
            try:
                self.write(path, document, snapshot.sha if snapshot else None)
                return True
            except Conflict:
                if attempt == retries - 1:
                    raise
        raise GitHubError("retry limit exceeded")
