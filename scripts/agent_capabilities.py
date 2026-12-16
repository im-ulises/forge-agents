"""Per-job capabilities for agent_runner: which skills a job may use, and the evidence of what it did.

Three different things are tracked and never confused:

* available - skills that exist (project directories of the mission checkout, and the user's global ones)
* allowed   - the subset the owner granted for this agent and repository (project skills only)
* invoked   - skills the provider really used, taken from execution evidence, not from the file system

Claude: allowed project skills are copied into a one-off plugin directory; every other skill, bundled or
global, is refused by the PreToolUse gate (skill_gate.py). Codex: plugins, apps and bundled skills are
switched off and every discovered skill that is not allowed is disabled by path.
With ``--access full`` the agent runs with the VPS user's own permissions, so this is capability hygiene
and an audit trail, not a sandbox: the security boundary remains the dedicated, recoverable user account.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
from pathlib import Path

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_SKILL_BYTES = 200_000
MAX_SKILL_FILES = 50
PLUGIN = "forge-allowed"
MAX_LISTED = 40  # names reported per list, so result.json stays small
# The independent reviewer applies exactly the installed review-pr definition recovered and read in #47.
REVIEW_SKILL = "review-pr"
REVIEW_SKILL_SHA256 = "f856960621f5d7370c90210bf15c9be77cd603be8c5c177b2ea9440ac5ed88f4"


def list_skills(root: Path) -> dict[str, Path]:
    """name -> directory for every ``<root>/<name>/SKILL.md`` (symlinks and odd names are ignored)."""
    found: dict[str, Path] = {}
    if root.is_symlink() or root.parent.is_symlink() or not root.is_dir():
        return found
    for child in sorted(root.iterdir()):
        if NAME.fullmatch(child.name) and child.is_dir() and not child.is_symlink() \
                and (child / "SKILL.md").is_file() and not (child / "SKILL.md").is_symlink():
            found[child.name] = child
    return found


def project_dirs(provider: str, workdir: Path) -> list[Path]:
    if provider == "claude":
        return [workdir / ".claude" / "skills"]
    if provider == "codex":
        return [workdir / ".agents" / "skills", workdir / ".codex" / "skills"]
    return []


def global_dir(provider: str, home: Path) -> Path | None:
    return {"claude": home / ".claude" / "skills", "codex": home / ".codex" / "skills"}.get(provider)


def project_skills(provider: str, workdir: Path) -> dict[str, Path]:
    merged: dict[str, Path] = {}
    for root in project_dirs(provider, workdir):
        for name, path in list_skills(root).items():
            merged.setdefault(name, path)
    return merged


def sandbox_mounts(provider: str, workdir: Path, root: Path, granted: list[str]) -> list[tuple[Path, Path]]:
    """Expose only vetted skills in Codex's native discovery directories."""
    roots = [*project_dirs("claude", workdir), *project_dirs("codex", workdir)]
    selected = project_skills(provider, workdir) if provider == "codex" else {}
    mounts = []
    for index, directory in enumerate(roots):
        if directory.is_symlink() or directory.parent.is_symlink():
            raise ValueError("a project skill directory is a link")
        if not directory.exists():
            continue
        if not directory.is_dir():
            raise ValueError("a project skill root is not a directory")
        filtered = root / str(index)
        filtered.mkdir(parents=True)
        for name in granted:
            source = selected.get(name)
            if source is not None and source.parent == directory:
                vet_copy(source, filtered / name)
        mounts.append((filtered, directory))
    project_config = workdir / ".codex" / "config.toml"
    if project_config.is_file():
        if project_config.is_symlink():
            raise ValueError("the project Codex configuration is a link")
        empty = root / "empty-config.toml"
        empty.parent.mkdir(parents=True, exist_ok=True)
        empty.touch()
        mounts.append((empty, project_config))
    return mounts


def vet_copy(source: Path, target: Path) -> None:
    """Copy one skill directory, refusing links, special files and oversized skills."""
    total, count = 0, 0
    for path in source.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"skill {source.name} contains a link or special file")
        if path.is_file():
            total += path.stat().st_size
            count += 1
    if total > MAX_SKILL_BYTES or count > MAX_SKILL_FILES:
        raise ValueError(f"skill {source.name} is larger than the allowed limits")
    shutil.copytree(source, target, symlinks=False)


def pinned_review_skill(home: Path, profile: Path) -> tuple[Path, Path, str]:
    """Vet and copy the worker's installed review-pr skill; accept it only at the pinned version.

    The digest is taken from the copy that the sandbox mounts read-only, so what the reviewer reads is
    what was checked. Returns (vetted copy, path the reviewer sees, digest of its SKILL.md)."""
    target = home / ".agents" / "skills" / REVIEW_SKILL
    source = list_skills(target.parent).get(REVIEW_SKILL)
    if source is None:
        raise ValueError("review-pr is not installed for the reviewer on this worker")
    copy = profile / REVIEW_SKILL
    vet_copy(source, copy)
    digest = hashlib.sha256((copy / "SKILL.md").read_bytes()).hexdigest()
    if digest != REVIEW_SKILL_SHA256:
        raise ValueError("review-pr on this worker is not the pinned version")
    return copy, target, digest


def names(mapping, limit: int = MAX_LISTED) -> list[str]:
    return sorted(mapping)[:limit]


# ---- Claude ----------------------------------------------------------------------------------

def claude_plugin(job_dir: Path, workdir: Path, granted: list[str]) -> tuple[Path | None, list[str], list[str]]:
    """Build the plugin holding only the allowed project skills. Returns (dir, invocable names, missing)."""
    available = project_skills("claude", workdir)
    root = job_dir / "forge-allowed-plugin"
    chosen, missing = [], []
    for name in granted:
        (chosen if name in available else missing).append(name)
    if not chosen:
        return None, [], missing
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps(
        {"name": PLUGIN, "version": "0.0.1", "description": "Skills the owner authorized for this job"}), encoding="utf-8")
    (root / "skills").mkdir()
    for name in chosen:
        vet_copy(available[name], root / "skills" / name)
    return root, [f"{PLUGIN}:{n}" for n in chosen], missing


def claude_settings(gate: Path, python: str, allowed: list[str], log: Path) -> str:
    command = " ".join(shlex.quote(part) for part in (python, str(gate), "--allow", ",".join(allowed), "--log", str(log)))
    return json.dumps({"hooks": {"PreToolUse": [{"matcher": "Skill", "hooks": [{"type": "command", "command": command}]}]}})


def parse_claude_stream(text: str) -> dict:
    """Digest ``--output-format stream-json --verbose``: init (skills/model), Skill calls and the final result."""
    out = {"init_skills": [], "init_model": None, "calls": [], "result": None}
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            out["init_skills"] = [s for s in event.get("skills", []) if isinstance(s, str)]
            out["init_model"] = event.get("model")
        elif kind == "assistant":
            for block in (event.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Skill":
                    out["calls"].append(str((block.get("input") or {}).get("skill", "")))
        elif kind == "result":
            out["result"] = event
    return out


def read_gate_log(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


# ---- Codex -----------------------------------------------------------------------------------

def codex_skill_args(workdir: Path, home: Path, granted: list[str],
                     pinned: dict[str, Path] | None = None) -> tuple[list[str], dict[str, Path], list[str], dict[str, Path]]:
    """CLI flags that leave only the allowed project skills, and any pinned skill, enabled.

    ``pinned`` maps a name to the exact SKILL.md the sandbox exposes for it (the reviewer's review-pr).
    Returns (flags, enabled name -> SKILL.md, missing grants, disabled name -> SKILL.md)."""
    project = project_skills("codex", workdir)
    enabled = {n: project[n] / "SKILL.md" for n in granted if n in project}
    enabled.update(pinned or {})
    missing = [n for n in granted if n not in project]
    disabled: dict[str, Path] = {}
    ancestor_roots = [path / ".agents" / "skills" for path in workdir.parents]
    for root in (*project_dirs("codex", workdir), *ancestor_roots, home / ".agents" / "skills", global_dir("codex", home)):
        for name, path in list_skills(root).items() if root else []:
            skill_md = path / "SKILL.md"
            if skill_md not in enabled.values():
                disabled[str(skill_md)] = skill_md
    flags = ["--disable", "plugins", "--disable", "apps", "-c", "skills.bundled.enabled=false"]
    if disabled:
        entries = ",".join("{path=" + json.dumps(str(p)) + ",enabled=false}" for p in disabled.values())
        flags += ["-c", f"skills.config=[{entries}]"]
    return flags, enabled, missing, disabled


def parse_codex_events(text: str) -> dict:
    """Digest ``codex exec --json``: the thread id and the commands that were run."""
    out = {"thread": None, "commands": [], "errors": []}
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "thread.started":
            out["thread"] = event.get("thread_id")
        elif event.get("type") == "error" and isinstance(event.get("message"), str):
            out["errors"].append(event["message"])
        elif event.get("type") == "turn.failed" and isinstance((event.get("error") or {}).get("message"), str):
            out["errors"].append(event["error"]["message"])
        item = event.get("item") or {}
        if event.get("type") == "item.completed" and item.get("type") == "command_execution" and item.get("exit_code") == 0:
            out["commands"].append(str(item.get("command", "")))
    return out


def opened(commands: list[str], name: str) -> bool:
    """Recognize explicit, successful reads in the CLI command trace."""
    for command in commands:
        try:
            args = shlex.split(command)
            if len(args) == 3 and Path(args[0]).name in {"bash", "sh", "zsh"} and args[1] in {"-c", "-lc"}:
                args = shlex.split(args[2])
        except ValueError:
            continue
        if args and Path(args[0]).name in {"cat", "head", "tail", "sed", "nl"}:
            if any(Path(arg).parts[-2:] == (name, "SKILL.md") for arg in args[1:]):
                return True
    return False


def opened_exactly(commands: list[str], skill_md: Path, home: Path) -> bool:
    """Like ``opened``, but only a successful read of this exact SKILL.md counts as evidence."""
    for command in commands:
        try:
            args = shlex.split(command)
            if len(args) == 3 and Path(args[0]).name in {"bash", "sh", "zsh"} and args[1] in {"-c", "-lc"}:
                args = shlex.split(args[2])
        except ValueError:
            continue
        if args and Path(args[0]).name in {"cat", "head", "tail", "sed", "nl"}:
            for arg in args[1:]:
                for prefix in ("~/", "$HOME/", "${HOME}/"):
                    if arg.startswith(prefix):
                        arg = str(home / arg[len(prefix):])
                if Path(arg) == skill_md:
                    return True
    return False


def codex_invocations(commands: list[str], enabled: dict[str, Path], disabled: dict[str, Path]) -> tuple[list[dict], list[str]]:
    """A skill counts as invoked when the agent opened its SKILL.md; the command line is the evidence.
    Opening a skill that was NOT allowed cannot be prevented under full access, so it is reported as denied."""
    used = [{"name": n, "evidence": f"opened .../{n}/SKILL.md"} for n in enabled if opened(commands, n)]
    blocked_names = {path.parent.name for path in disabled.values()} - enabled.keys()
    return used, sorted(n for n in blocked_names if opened(commands, n))[:MAX_LISTED]


def codex_rollout(sessions: Path, thread: str | None) -> dict | None:
    """Model and effort that the client recorded in this job's private sessions."""
    if not thread or not re.fullmatch(r"[0-9a-f-]{20,64}", thread):
        return None
    for path in sessions.rglob(f"rollout-*{thread}.jsonl"):
        found = {}
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
                payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
                if row.get("type") == "session_meta":
                    found["cli_version"] = payload.get("cli_version")
                elif row.get("type") == "turn_context" and "model" not in found:
                    found.update(model=payload.get("model"), effort=payload.get("effort"))
        except (OSError, ValueError):
            return None
        finally:
            try:
                path.unlink()
            except OSError:
                pass
        return found or None
    return None


# ---- model verification -----------------------------------------------------------------------

def model_status(provider: str, requested: str | None, observed: list[str]) -> str:
    """confirmed (provider response) | client_reported (client log only) | unverified | mismatch | unpinned."""
    if not observed:
        return "unverified"
    if requested is None:
        return "unpinned_confirmed" if provider == "claude" else "unpinned_client_reported"
    selection = requested.casefold()
    pattern = re.compile(r"claude-" + re.escape(selection) + r"-[0-9][a-z0-9.-]*")
    alias = provider == "claude" and selection in {"opus", "sonnet", "haiku", "fable"}
    matches = all(o.casefold() == selection or (alias and pattern.fullmatch(o.casefold())) for o in observed)
    if not matches:
        return "mismatch"
    return "confirmed" if provider == "claude" else "client_reported"
