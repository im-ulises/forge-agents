#!/usr/bin/env python3
"""Claude Code PreToolUse hook: default-deny allowlist for the Skill tool, with an audit trail.

    skill_gate.py --allow forge-allowed:a,forge-allowed:b --log /path/skill-events.jsonl

Claude passes the pending tool call as JSON on stdin. Every attempt is appended to the log, and any skill
that is not on the allowlist is refused, in every permission mode (including bypassPermissions). The log is
the evidence behind "Invocada": a skill counts as invoked only when this gate saw it and let it through.
"""
from __future__ import annotations

import argparse
import json
import sys
import time


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--allow", default="")
    parser.add_argument("--log", required=True)
    args = parser.parse_args()
    allowed = {name for name in args.allow.split(",") if name}
    try:
        event = json.load(sys.stdin)
        skill = str((event.get("tool_input") or {}).get("skill", ""))
    except (ValueError, AttributeError):
        skill = ""  # an unreadable call is never authorised
    permitted = skill in allowed
    try:
        with open(args.log, "a", encoding="utf-8") as log:
            log.write(json.dumps({"t": time.time(), "skill": skill[:96], "allowed": permitted}) + "\n")
    except OSError:
        print("Forge skill gate could not record the decision", file=sys.stderr)
        return 2
    if not permitted:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": f"Skill '{skill}' is not authorized for this job"}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
