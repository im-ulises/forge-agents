#!/usr/bin/env python3
"""Regenerate config/agent_catalog.json from the real CLIs installed for this user.

    scripts/refresh_agent_catalog.py [--canary]

Identifiers come from the CLIs themselves (``claude --help``, ``codex debug models``,
``cursor-agent --list-models``), never from memory. ``--canary`` additionally asks every listed model
for one word and records the model the provider *reported* (Claude: API ``modelUsage``; Codex: the
client's rollout record; Cursor reports nothing), which spends a little subscription quota: run it
only with the owner's approval. No API keys are used; the CLIs use their subscription logins.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from agent_catalog import CATALOG_PATH  # noqa: E402

ENV = dict(os.environ, PATH=f"{Path.home()}/.local/bin:" + os.environ.get("PATH", ""))
# Suggested model per provider, never written to the owner's settings.
RECOMMENDED = {"claude": ("opus", "high"), "codex": (None, "high"), "grok": ("grok-4.7-high", None)}


def out(*argv, timeout=60) -> str:
    done = subprocess.run(argv, env=ENV, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    if done.returncode:
        raise SystemExit(f"{argv[0]} failed: {(done.stderr or done.stdout)[-300:]}")
    return done.stdout


def claude_models() -> dict:
    help_text = " ".join(out("claude", "--help").split())
    aliases = re.search(r"\(e\.g\. ((?:'[a-z]+'(?:, | or |, or )?)+)\)", help_text)
    efforts = re.search(r"--effort <level> Effort level for the current session \(([a-z, ]+)\)", help_text)
    if not aliases or not efforts:
        raise SystemExit("could not read the model aliases / effort levels from `claude --help`")
    levels = [e.strip() for e in efforts.group(1).split(",")]
    names = re.findall(r"'([a-z]+)'", aliases.group(1))
    return {"efforts": levels, "models": [{"id": n, "label": f"{n.capitalize()} (alias: último de la familia)",
                                           "efforts": levels, "source": "claude --help"} for n in names]}


def codex_models() -> dict:
    catalog = json.loads(out("codex", "debug", "models"))
    models = [m for m in catalog["models"] if m.get("visibility") == "list"]
    models.sort(key=lambda m: m.get("priority", 99))
    return {"efforts": sorted({l["effort"] for m in models for l in m.get("supported_reasoning_levels", [])}),
            "models": [{"id": m["slug"], "label": m.get("display_name") or m["slug"],
                        "efforts": [l["effort"] for l in m.get("supported_reasoning_levels", [])],
                        "default_effort": m.get("default_reasoning_level"), "source": "codex debug models"} for m in models]}


def grok_models() -> dict:
    listed = out("cursor-agent", "--list-models").replace("​", "")
    models = []
    for line in listed.splitlines():
        match = re.match(r"^((?:cursor-)?grok-[A-Za-z0-9.-]+) - (.+?)\s*$", line)
        if match:
            models.append({"id": match.group(1), "label": match.group(2), "efforts": [], "source": "cursor-agent --list-models"})
    return {"efforts": [], "models": models}


def versions() -> dict:
    return {"claude": out("claude", "--version").strip(), "codex": out("codex", "--version").strip(),
            "grok": "cursor-agent " + out("cursor-agent", "--version").strip()}


def canary(provider: str, model: str, effort: str | None) -> dict:
    """One-word call; records requested vs the model the provider reports."""
    workdir = tempfile.mkdtemp(prefix="canary-")
    prompt = "Reply with the single word OK"
    try:
        if provider == "claude":
            argv = ["claude", "-p", "--output-format", "json", "--no-session-persistence", "--tools", "", "--disable-slash-commands",
                    "--setting-sources", "", "--model", model, *(["--effort", effort] if effort else [])]
            done = subprocess.run(argv, input=prompt, env=ENV, cwd=workdir, capture_output=True, text=True, timeout=180)
            reply = json.loads(done.stdout)
            if reply.get("is_error"):  # e.g. model_requires_usage_credits: paid, so not available on the subscription
                return {"observed": [], "unavailable": str(reply.get("api_error") or reply.get("result"))[:160], "source": "claude API error"}
            return {"observed": sorted(reply.get("modelUsage") or {}), "source": "claude modelUsage (API response)"}
        if provider == "codex":
            argv = ["codex", "exec", "--json", "--sandbox", "read-only", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
                    "-m", model, *(["-c", f"model_reasoning_effort={effort}"] if effort else []), "-C", workdir, "-"]
            done = subprocess.run(argv, input=prompt, env=ENV, cwd=workdir, capture_output=True, text=True, timeout=240)
            if done.returncode:
                return {"observed": [], "unavailable": (done.stderr or done.stdout).strip()[-160:], "source": "codex error"}
            thread = next(json.loads(l)["thread_id"] for l in done.stdout.splitlines() if l.startswith('{"type":"thread.started"'))
            for path in (Path.home() / ".codex" / "sessions").rglob(f"rollout-*{thread}.jsonl"):
                for line in path.read_text(encoding="utf-8").splitlines():
                    row = json.loads(line)
                    if row.get("type") == "turn_context":
                        path.unlink()  # the canary's own session: leave no trace in the owner's history
                        return {"observed": [row["payload"]["model"]], "source": "codex rollout turn_context (client record)"}
            return {"observed": [], "source": "codex rollout not found"}
        argv = ["cursor-agent", "-p", "--trust", "--mode", "ask", "--output-format", "json", "--model", model, "--", prompt]
        done = subprocess.run(argv, env=ENV, cwd=workdir, capture_output=True, text=True, timeout=180)
        reply = json.loads(done.stdout)
        if done.returncode or reply.get("is_error"):
            return {"observed": [], "unavailable": str(reply.get("result"))[:160], "source": "cursor-agent error"}
        return {"observed": [], "source": "cursor-agent reports no model", "answered": bool(str(reply.get("result", "")).strip())}
    except (OSError, ValueError, StopIteration, subprocess.SubprocessError) as exc:
        return {"observed": [], "source": f"canary failed: {type(exc).__name__}"}


def main() -> int:
    providers = {"claude": claude_models(), "codex": codex_models(), "grok": grok_models()}
    for name, (model, effort) in RECOMMENDED.items():
        provider = providers[name]
        model = model or provider["models"][0]["id"]
        provider["recommended"] = {"model": model, "effort": effort}
        assert any(m["id"] == model for m in provider["models"]), f"recommended {name} model missing from the CLI"
    previous = json.loads(CATALOG_PATH.read_text()) if CATALOG_PATH.exists() else {"providers": {}}
    for name, provider in providers.items():
        known = {m["id"]: m.get("canary") for m in previous["providers"].get(name, {}).get("models", [])}
        for model in provider["models"]:
            old = known.get(model["id"])
            if old and (old.get("observed") or old.get("unavailable") or old.get("answered")):
                model["canary"] = old  # a conclusive result is kept; only inconclusive ones are re-run
    catalog = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "cli_versions": versions(), "providers": providers}
    if "--canary" in sys.argv:
        for name, provider in providers.items():
            for model in provider["models"]:
                if model.get("canary"):
                    continue
                if name == "grok" and model["id"] != provider["recommended"]["model"]:
                    continue  # one Grok canary: the list is large and Cursor reports no model anyway
                effort = "low" if "low" in model["efforts"] else (model["efforts"][0] if model["efforts"] else None)
                model["canary"] = dict(canary(name, model["id"], effort), effort=effort,
                                       at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
                print(name, model["id"], model["canary"], file=sys.stderr)
    CATALOG_PATH.write_text(json.dumps(catalog, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {CATALOG_PATH} ({sum(len(p['models']) for p in providers.values())} models)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
