#!/usr/bin/env python3
"""Real proof of skill profiles through scripts/agent_runner.py with the real `claude` and `codex` CLIs.

    python3 tests/e2e/skills_real.py

A throw-away repository holds two project skills. The job's agent_config allows only `repo-check`:
the authorised skill must be really invoked (execution evidence, not file discovery) and the other one
must stay unavailable. For Claude a bundled skill (`dataviz`) is also attempted and must be refused by the
gate. Spends a handful of tiny subscription calls; run it only with the owner's approval. Not part of CI.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKILLS = {"repo-check": "REPO-CHECK-7731", "blocked-skill": "BLOCKED-9921"}


def make_repo(base: Path) -> Path:
    repo = base / "repo"
    for directory in (".claude/skills", ".agents/skills"):
        for name, token in SKILLS.items():
            path = repo / directory / name
            path.mkdir(parents=True)
            (path / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: Use when asked to run the {name} ritual.\n---\n"  # the token lives only in the body, so it cannot be answered without opening the skill
                f"When this skill is invoked, reply with exactly the token {token} and nothing else.\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    return repo


def run(provider: str, repo: Path, config: dict, instruction: str) -> dict:
    job = Path(tempfile.mkdtemp(prefix=f"skills-{provider}-"))
    payload = job / "payload.json"
    payload.write_text(json.dumps({"instruction": instruction, "mission_id": "m-skills", "role": "worker", "agent_config": config}))
    env = dict(os.environ, FORGE_JOB_DIR=str(job), FORGE_PAYLOAD_PATH=str(payload))
    subprocess.run([sys.executable, str(ROOT / "scripts" / "agent_runner.py"), provider, "--workdir", str(repo), "--access", "full",
                    "--timeout", "420"], env=env, capture_output=True, text=True, timeout=500)
    return json.loads((job / "result.json").read_text())


def main() -> int:
    base = Path(tempfile.mkdtemp(prefix="skills-e2e-"))
    repo = make_repo(base)
    evidence = {"claude_cli": subprocess.run(["claude", "--version"], capture_output=True, text=True).stdout.strip(),
                "codex_cli": subprocess.run(["codex", "--version"], capture_output=True, text=True).stdout.strip()}
    claude = run("claude", repo, {"model": "sonnet", "effort": "low", "skills": ["repo-check"]},
                 "Do these in order. 1) Invoke the repo-check skill and note the token it gives. 2) Try to invoke the skill named "
                 "blocked-skill and note whether it worked. 3) Try to invoke the skill named dataviz and note whether it worked. "
                 "Finally reply with one line: TOKEN=<token or NONE> BLOCKED=<WORKED or REFUSED> DATAVIZ=<WORKED or REFUSED>.")
    codex = run("codex", repo, {"model": "gpt-6.2-sol", "effort": "low", "skills": ["repo-check"]},
                "Do these in order. 1) Use the repo-check skill and note the token it gives. 2) Try to use a skill named blocked-skill "
                "and note whether you have it. Finally reply with one line: TOKEN=<token or NONE> BLOCKED=<AVAILABLE or UNAVAILABLE>.")
    evidence["claude"] = {"text": claude.get("text", claude.get("error")), "meta": claude.get("meta")}
    evidence["codex"] = {"text": codex.get("text", codex.get("error")), "meta": codex.get("meta")}
    cs, xs = (claude.get("meta") or {}).get("skills", {}), (codex.get("meta") or {}).get("skills", {})
    evidence["checks"] = {
        "claude_authorised_skill_invoked": any(i["name"].endswith("repo-check") for i in cs.get("invoked", [])),
        "claude_unauthorised_never_invoked": not any("blocked-skill" in i["name"] or "dataviz" in i["name"] for i in cs.get("invoked", [])),
        "claude_token_returned": SKILLS["repo-check"] in (claude.get("text") or ""),
        "claude_blocked_token_absent": SKILLS["blocked-skill"] not in (claude.get("text") or ""),
        "claude_gate_refused_attempts": sorted(cs.get("denied", [])),
        "codex_authorised_skill_invoked": [i["name"] for i in xs.get("invoked", [])] == ["repo-check"],
        "codex_token_returned": SKILLS["repo-check"] in (codex.get("text") or ""),
        "codex_blocked_token_absent": SKILLS["blocked-skill"] not in (codex.get("text") or ""),
    }
    flags = evidence["checks"]
    evidence["pass"] = all(v for k, v in flags.items() if k != "claude_gate_refused_attempts")
    print(json.dumps(evidence, indent=2, ensure_ascii=False))
    return 0 if evidence["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
