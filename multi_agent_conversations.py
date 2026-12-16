"""GitHub-backed conversation document primitives (no network or execution).

The dispatcher must authenticate authors and serialize GitHub writes separately.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re

from multi_agent_agents import DIRECTORS, IDENTITIES

AGENTS = frozenset(IDENTITIES | {"owner", "system"})
KINDS = frozenset({"message", "command", "result", "handoff", "quota", "decision"})
ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{7,99}$")
MISSION_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,99}$")
MARKER_RE = re.compile(r"<!-- forge-message:([a-zA-Z0-9._:-]+) -->")
MAX_TEXT = 12000  # agent responses / delegated commands
MAX_OWNER_TEXT = 100_000  # owner missions are retained verbatim, not truncated


class ConversationError(ValueError):
    pass


def daily_path(when: datetime) -> str:
    if when.tzinfo is None:
        raise ConversationError("timestamp must be timezone-aware")
    day = when.astimezone(timezone.utc)
    return f"conversations/{day:%Y/%m/%Y-%m-%d}.md"


def _check_message(item: dict) -> dict:
    if not isinstance(item, dict):
        raise ConversationError("message must be an object")
    required = {"id", "at", "author", "to", "mission_id", "kind", "text"}
    if set(item) != required:
        raise ConversationError("invalid message fields")
    if not isinstance(item["id"], str) or not ID_RE.fullmatch(item["id"]):
        raise ConversationError("invalid message id")
    if not isinstance(item["mission_id"], str) or not MISSION_RE.fullmatch(item["mission_id"]):
        raise ConversationError("invalid mission id")
    if item["author"] not in AGENTS or item["kind"] not in KINDS:
        raise ConversationError("invalid author or kind")
    if not isinstance(item["to"], list) or not item["to"] or len(set(item["to"])) != len(item["to"]) or any(a not in AGENTS for a in item["to"]):
        raise ConversationError("invalid recipients")
    if not isinstance(item["text"], str) or not item["text"].strip() or len(item["text"]) > (MAX_OWNER_TEXT if item["author"] == "owner" else MAX_TEXT):
        raise ConversationError("invalid text")
    if "forge-message:" in item["text"]:
        # A forged marker could block or spoof a later message with that ID.
        raise ConversationError("text must not contain message markers")
    try:
        at = datetime.fromisoformat(item["at"].replace("Z", "+00:00"))
    except (ValueError, AttributeError) as exc:
        raise ConversationError("invalid timestamp") from exc
    if at.tzinfo is None:
        raise ConversationError("timestamp must include timezone")
    clean = dict(item)
    clean["at"] = at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return clean


def append_message(document: str | None, message: dict) -> tuple[str, bool]:
    """Return updated daily Markdown and whether a message was appended.

    Caller must perform GitHub compare-and-swap using the current blob SHA.
    An existing ID with altered payload is rejected, not silently reprocessed.
    """
    msg = _check_message(message)
    marker = f"<!-- forge-message:{msg['id']} -->"
    if document is None:
        document = f"# Agent conversation — {msg['at'][:10]} (UTC)\n\n"
    if not isinstance(document, str):
        raise ConversationError("invalid document")
    if marker in document:
        match = re.search(re.escape(marker) + r"\n```json\n(.*?)\n```", document, re.S)
        if not match:
            raise ConversationError("existing message marker was edited")
        try:
            old = json.loads(match.group(1))
        except ValueError as exc:
            raise ConversationError("existing message was edited") from exc
        if old != msg:
            raise ConversationError("message id reused with different content")
        return document, False
    # Store canonical machine-readable data inside human-readable Markdown.
    # Do not interpret the Markdown as authority or executable instructions.
    payload = json.dumps(msg, ensure_ascii=False, sort_keys=True, indent=2)
    heading = f"### {msg['at']} · {msg['author']} → {', '.join(msg['to'])} · {msg['kind']}\n\n"
    entry = f"{marker}\n```json\n{payload}\n```\n\n{heading}{msg['text']}\n\n"
    return document.rstrip() + "\n\n" + entry, True


def director_change(current: dict, *, actor: str, new_director: str, expected_revision: int) -> dict:
    """Pure authorization boundary. The API must verify actor identity externally."""
    if actor != "owner":
        raise ConversationError("only owner may change director")
    if new_director not in DIRECTORS:
        raise ConversationError("invalid director")
    if type(expected_revision) is not int or type(current.get("revision")) is not int or current["revision"] != expected_revision:
        raise ConversationError("stale director revision")
    return {"director": new_director, "revision": expected_revision + 1}
