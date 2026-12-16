#!/usr/bin/env python3
"""Owner-operated CLI for the multi-agent controller routes.

Uses FORGE_URL and FORGE_ADMIN_TOKEN (the owner's credential). Signing actions
also need FORGE_AGENT_SECRET_<NAME>. Automatic execution is a separate opt-in
(FORGE_AGENT_AUTONOMOUS=1 on the controller).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from urllib.request import Request, urlopen

from multi_agent_agents import DIRECTORS, IDENTITIES, SPECS, env_key
from multi_agent_identity import sign

AGENTS = tuple(SPECS)  # every identity, registry order
DIRECTOR_CHOICES = tuple(i for i in SPECS if i in DIRECTORS)


def call(base: str, token: str, action: str, data: dict | None = None) -> dict:
    request = Request(
        base.rstrip("/") + "/api/multi-agent/" + action,
        data=None if data is None else json.dumps(data).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
        method="GET" if data is None else "POST",
    )
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def signing_secret(message: dict, env=os.environ) -> str:
    """Secret of the identity that authored the message ("" for an unknown author: signing then fails)."""
    author = message.get("author")
    return env.get("FORGE_AGENT_SECRET_" + env_key(author), "") if isinstance(author, str) and author in IDENTITIES else ""


def owner_message(args, parser) -> dict:
    """Load --message, or build one. A built message is printed to stderr so a
    retry can resend the identical file (same ID and time) and stay idempotent."""
    if args.message:
        with open(args.message, encoding="utf-8") as file:
            return json.load(file)
    if not (args.to and args.mission and args.text):
        parser.error("owner-command needs --message, or --to, --mission and --text")
    message = {
        "id": "owner-" + uuid.uuid4().hex[:24],
        "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "author": "owner",
        "to": args.to,
        "mission_id": args.mission,
        "kind": "command",
        "text": args.text,
    }
    print(json.dumps(message, ensure_ascii=False), file=sys.stderr)
    return message


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("publish", "promote", "dispatch", "owner-command", "director"))
    parser.add_argument("--message", help="JSON file for a message")
    parser.add_argument("--agent", choices=AGENTS)
    parser.add_argument("--target", help="Registered Forge Link worker ID")
    parser.add_argument("--to", nargs="+", choices=AGENTS, help="owner-command recipients")
    parser.add_argument("--mission", help="owner-command mission ID")
    parser.add_argument("--text", help="owner-command instruction")
    parser.add_argument("--set", dest="new_director", choices=DIRECTOR_CHOICES, help="director: change it")
    parser.add_argument("--expected-revision", type=int, help="director: revision being replaced")
    args = parser.parse_args()
    base = os.environ["FORGE_URL"]
    token = os.environ["FORGE_ADMIN_TOKEN"]
    if args.action == "director":
        data = None
        if args.new_director:
            if args.expected_revision is None:
                parser.error("--set requires --expected-revision")
            data = {"director": args.new_director, "expected_revision": args.expected_revision}
    elif args.action == "dispatch":
        if not args.agent or not args.target:
            parser.error("dispatch requires --agent and --target")
        data = {"agent": args.agent, "target": args.target}
    elif args.action == "owner-command":
        data = {"message": owner_message(args, parser)}
    else:
        if not args.message:
            parser.error("publish/promote require --message")
        with open(args.message, encoding="utf-8") as file:
            message = json.load(file)
        data = {"message": message, "signature": sign(message, signing_secret(message))}
    print(json.dumps(call(base, token, "director" if args.action == "director" else args.action, data), indent=2))


if __name__ == "__main__":
    main()
