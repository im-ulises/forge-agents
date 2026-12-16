"""Read-only, repository-scoped GitHub issue reader for mission roadmap evidence.

Only HTTP GET against a fixed https://api.github.com host. It never follows
redirects (a renamed or transferred repository must not widen the scope), never
retries or sleeps, bounds every response and the number of issues, and never puts
the credential into an error, log or return value. The credential is the caller's
read-only token (for example the Issues:read GitHub App token from
scripts/mission_github.py); this module neither mints nor stores one.

What it returns is untrusted data for multi_agent_roadmap.make_snapshot(), which
verifies repository identity again. Nothing here authorizes or schedules work.
"""
from __future__ import annotations

import http.client
import json
import math
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from multi_agent_projects import valid_repo
from multi_agent_roadmap import (DEFAULT_QUOTA_BACKOFF, MAX_ISSUES, RoadmapError, StaleObservationError,
                                 reconcile, record_snapshot, record_sync_attempt, reviewed_scope,
                                 roadmap_write_transaction, snapshot_binding_generation, sync_state)

API = "https://api.github.com"
PAGE_SIZE = 100
MAX_PAGES = 5
MAX_RESPONSE_BYTES = 1_000_000
TIMEOUT_SECONDS = 15
MAX_RETRY_AFTER = 86_400
TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{15,511}\Z")
MAX_GITHUB_ID = 2_147_483_647


class GitHubReadError(Exception):
    """kind: rate_limited | unavailable | denied | not_found | redirected | invalid | too_large."""

    def __init__(self, kind: str, message: str, retry_after: float | None = None):
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.retry_after = retry_after


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urllib_transport(token: str, *, timeout: float = TIMEOUT_SECONDS):
    """GET-only transport: url -> (status, lowercase headers, bounded body bytes)."""
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise GitHubReadError("denied", "a valid read-only GitHub token is required")
    opener = build_opener(_NoRedirect())

    def get(url: str):
        if not url.startswith(API + "/"):
            raise GitHubReadError("invalid", "request outside the GitHub API host")
        request = Request(url, method="GET", headers={
            "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "forge-link-roadmap-reader"})
        try:
            with opener.open(request, timeout=timeout) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1) if response.status == 200 else b""
                return response.status, _headers(response.headers), body
        except HTTPError as exc:  # Non-2xx, including an unfollowed redirect.
            try:
                return exc.code, _headers(exc.headers), b""
            finally:
                exc.close()
        except (URLError, TimeoutError, OSError, http.client.HTTPException):
            # Fixed text only: the exception chain could echo request details.
            raise GitHubReadError("unavailable", "GitHub could not be reached") from None
    return get


def _headers(raw) -> dict[str, str]:
    return {key.lower(): value for key, value in raw.items()}


def _retry_after(headers: dict[str, str], now: float) -> float | None:
    try:
        if "retry-after" in headers:
            wait = float(headers["retry-after"])
        elif "x-ratelimit-reset" in headers:
            wait = float(headers["x-ratelimit-reset"]) - now
        else:
            return None
    except ValueError:
        return None
    if math.isnan(wait):
        return None
    return min(max(wait, 1.0), MAX_RETRY_AFTER)


def _get_json(transport, path: str, now):
    status, headers, body = transport(API + path)
    if status in (301, 302, 303, 307, 308):
        raise GitHubReadError("redirected", "GitHub redirected the request; scope may have changed")
    rate_limited = (status == 429 or (status == 403 and (
        headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers)))
    if rate_limited:
        raise GitHubReadError("rate_limited", "GitHub rate limit reached", _retry_after(headers, now()))
    if status in (401, 403):
        raise GitHubReadError("denied", f"GitHub refused the read (HTTP {status})")
    if status == 404:
        raise GitHubReadError("not_found", "GitHub resource not found or not visible to this token")
    if status >= 500:
        raise GitHubReadError("unavailable", f"GitHub server error (HTTP {status})")
    if status != 200:
        raise GitHubReadError("invalid", f"unexpected GitHub response (HTTP {status})")
    if len(body) > MAX_RESPONSE_BYTES:
        raise GitHubReadError("too_large", "GitHub response exceeds the payload limit")
    try:
        return json.loads(body)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise GitHubReadError("invalid", "GitHub response is not valid JSON") from None


def valid_id(value) -> bool:
    return type(value) is int and 1 <= value <= MAX_GITHUB_ID


def fetch_issues(repository: str, *, transport, numbers: list[int] | None = None,
                 milestone: int | None = None, now=time.time) -> list[dict]:
    """Raw issue objects for one authorized repository, or a GitHubReadError.

    `numbers` reads exactly those issues. Otherwise every issue (open and closed) of
    the repository, or of `milestone`, is listed; pull requests that GitHub mixes into
    that listing are dropped. A backlog above MAX_ISSUES is an error, never silently
    truncated: a partial roadmap would look like removed requirements.
    """
    if not valid_repo(repository):
        raise GitHubReadError("invalid", "invalid repository")
    base = f"/repos/{repository}/issues"
    if numbers is not None:
        if isinstance(numbers, list):
            numbers = list(numbers)  # validate and read the same private copy
        if milestone is not None:
            raise GitHubReadError("invalid", "choose issue numbers or a milestone")
        if (not isinstance(numbers, list) or not 1 <= len(numbers) <= MAX_ISSUES
                or len(set(numbers)) != len(numbers)
                or not all(valid_id(n) for n in numbers)):
            raise GitHubReadError("invalid", f"numbers must be 1-{MAX_ISSUES} unique issue numbers")
        issues = []
        for number in numbers:
            item = _get_json(transport, f"{base}/{number}", now)
            if not isinstance(item, dict):
                raise GitHubReadError("invalid", "GitHub issue response is not an object")
            if not valid_id(item.get("number")) or item["number"] != number:
                raise GitHubReadError("invalid", "GitHub returned a different issue than requested")
            issues.append(item)
        return issues
    if milestone is not None and not valid_id(milestone):
        raise GitHubReadError("invalid", "invalid milestone")
    query = f"state=all&sort=created&direction=asc&per_page={PAGE_SIZE}"
    if milestone is not None:
        query += f"&milestone={milestone}"
    def collect():
        issues = []
        membership = []
        for page in range(1, MAX_PAGES + 1):
            items = _get_json(transport, f"{base}?{query}&page={page}", now)
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise GitHubReadError("invalid", "GitHub issue list is not a list of objects")
            issues.extend(item for item in items if item.get("pull_request") is None)
            membership.extend((item.get("number"), item.get("pull_request") is not None) for item in items)
            if len(issues) > MAX_ISSUES:
                raise GitHubReadError("too_large", f"the backlog has more than {MAX_ISSUES} issues; narrow the scope")
            if len(items) < PAGE_SIZE:
                return issues, membership, page
        raise GitHubReadError("too_large", f"the backlog needs more than {MAX_PAGES} pages; narrow the scope")

    issues, membership, page_count = collect()
    # Membership can shift across offset pages, including when only a pull request moves.
    if page_count > 1:
        verified, verified_membership, _ = collect()
        if membership != verified_membership:
            raise GitHubReadError("invalid", "GitHub issue listing changed while reading multiple pages")
        issues = verified
    return issues


def scope_key(numbers, milestone) -> str:
    """Canonical read scope: the same issue numbers in another order are the same scope."""
    if isinstance(numbers, list) and all(type(n) is int for n in numbers):
        numbers = sorted(numbers)
    return json.dumps({"numbers": numbers, "milestone": milestone}, sort_keys=True)


def sync_roadmap(db, mission_id: str, repository: str, *, transport, numbers: list[int] | None = None,
                 milestone: int | None = None, now=time.time) -> dict:
    """Read the bound repository's issues, store them as evidence and reconcile.

    The binding is checked before any request, so an unauthorized repository is never
    contacted, and a linked mission can only be re-read with the scope its owner reviewed (a
    narrower read would hide new issues). Reading only records evidence (possibly raising a hold
    in missions.py); it never authorizes, queues or dispatches. While a rate-limit window is
    open no request is made. Every failure is stored (status only, no payload or credential)
    and re-raised.
    """
    if db.in_transaction:
        raise RoadmapError("sync_roadmap needs its own transaction")
    if isinstance(numbers, list):
        # One private copy, taken once: the receipt scope and the fetch below must describe the same
        # issues even if the caller's list (or a transport holding it) is edited during the read.
        numbers = list(numbers)
    generation = snapshot_binding_generation(db, mission_id, repository)
    scope = scope_key(numbers, milestone)
    pinned = reviewed_scope(db, mission_id)
    if pinned is not None and pinned != scope:
        raise RoadmapError("the read scope differs from the scope the owner reviewed")
    started = now()
    previous = sync_state(db, mission_id)
    if previous and previous["retry_at"] and started < previous["retry_at"]:
        raise GitHubReadError("rate_limited", "waiting for the GitHub quota window to reset",
                              previous["retry_at"] - started)

    def verify_read_scope():
        try:
            current = snapshot_binding_generation(db, mission_id, repository)
        except RoadmapError:
            raise StaleObservationError("mission repository binding changed during the observation") from None
        if current != generation:
            raise StaleObservationError("mission repository binding changed during the observation")
        pinned = reviewed_scope(db, mission_id)
        if pinned is not None and pinned != scope:
            raise StaleObservationError("the read scope differs from the scope the owner reviewed")
        return pinned

    def record_failure(status, detail, retry_at=None):
        with roadmap_write_transaction(db):
            verify_read_scope()
            record_sync_attempt(db, mission_id, status, detail, at=started, retry_at=retry_at, scope=scope)

    try:
        issues = fetch_issues(repository, transport=transport, numbers=numbers, milestone=milestone, now=now)
        with roadmap_write_transaction(db):
            latest_attempt = sync_state(db, mission_id)
            pinned = verify_read_scope()
            if latest_attempt and latest_attempt["attempted_at"] > started:
                # Keep newer transport status. A linked, same-scope observation can still
                # reveal drift after a transient error if no newer successful read superseded it.
                latest_success = latest_attempt["succeeded_at"]
                if (pinned != scope or latest_attempt["status"] not in ("unavailable", "rate_limited")
                        or (latest_success is not None and latest_success >= started)):
                    raise StaleObservationError("a newer roadmap sync attempt is already stored")
            saved = record_snapshot(db, mission_id, repository, issues, observed_at=started,
                                    binding_generation=generation)
            if saved["observed_at"] == started:
                record_sync_attempt(db, mission_id, "ok", "snapshot recorded", at=started, scope=scope,
                                    snapshot_hash=saved["snapshot_hash"])
    except GitHubReadError as exc:
        wait = exc.retry_after or (DEFAULT_QUOTA_BACKOFF if exc.kind == "rate_limited" else None)
        record_failure(exc.kind, str(exc), retry_at=now() + wait if wait else None)
        raise
    except StaleObservationError:
        raise  # A newer read already won; this one is simply discarded.
    except RoadmapError as exc:
        record_failure("invalid", str(exc))
        raise
    except Exception:
        # Anything untyped (storage, decoding) must not leave a previous "ok" looking current.
        record_failure("error", "unexpected failure while reading the roadmap")
        raise
    return {**saved, "reconciliation": reconcile(db, mission_id)}
