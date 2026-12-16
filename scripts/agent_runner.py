#!/usr/bin/env python3
"""Worker profile that runs one provider CLI non-interactively.

Access: ``--access read`` (default) gives the provider read-only tools; ``--access full``
lets worker-role jobs run commands and edit files in ``--workdir`` with the VPS user's
own permissions and credentials (for an experimental, recoverable machine only).
A director-role job is always read-only: it only plans and answers with JSON.

Configure it as a Forge Link worker profile, for example::

    "profiles": {"agent.codex": {"argv": [
        "python3", "/path/scripts/agent_runner.py", "codex",
        "--workdir", "/path/read-only-checkout"]}}

It reads the job payload (FORGE_PAYLOAD_PATH), runs the provider with the
subscription login already present in HOME, and writes ``result.json`` into
FORGE_JOB_DIR for the worker to report. API keys and Forge Link credentials are
never passed to the provider, which only gets read-only tools.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import fcntl
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import agent_capabilities as caps  # noqa: E402
import agent_catalog  # noqa: E402

MAX_ARGV_PROMPT = 120_000
MAX_BYTES = 22000  # result.json must stay under the worker's 30000-byte limit
MAX_RESULT_BYTES = 30_000
KEEP_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "LOGNAME")
QUOTA = re.compile(r"usage limit|rate.?limit|hit your (?:session )?limit|quota|limit reached", re.I)
CLAUDE_QUOTA_ERRORS = {"usage_limit_reached", "rate_limit_error"}
SYSTEM = "You are a careful engineering agent. Follow the task exactly and answer concisely."


class RunnerError(RuntimeError):
    def __init__(self, message, *, quota=None, interrupted=False):
        super().__init__(message)
        self.quota = quota
        self.interrupted = interrupted


class RunnerTerminated(SystemExit):
    pass


PASS_ENV: tuple = ()  # extra variable names the operator chose to hand to the provider
SANDBOX: dict | None = None
GITHUB_SCOPED_ENV: dict[str, str] = {}
EGRESS_PROXY = None


def clean_env() -> dict:
    return {k: os.environ[k] for k in (*KEEP_ENV, *PASS_ENV) if k in os.environ}


def redact_github(text: str) -> str:
    token = GITHUB_SCOPED_ENV.get("GH_TOKEN")
    if not token:
        return text
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return text.replace(token, "[redacted]").replace(basic, "[redacted]")


def _ensure_egress() -> None:
    """Open the allowlisted proxy before the provider starts. Never fall open to the host network."""
    global EGRESS_PROXY
    if SANDBOX is None or SANDBOX.get("egress_socket"):
        return
    from egress_policy import allowlist
    from egress_proxy import EgressProxy
    EGRESS_PROXY = EgressProxy(allowlist(SANDBOX["provider"], github=bool(GITHUB_SCOPED_ENV)))
    SANDBOX["egress_socket"] = EGRESS_PROXY.start()


def stop_egress() -> None:
    global EGRESS_PROXY
    proxy, EGRESS_PROXY = EGRESS_PROXY, None
    if proxy is not None:
        proxy.stop()


def cleanup_artifacts(cleanup):
    try:
        cleanup()
    except OSError:
        print("Sandbox artifacts could not be cleaned up", file=sys.stderr)


def terminate(signum, _frame):
    signal.signal(signum, signal.SIG_IGN)
    raise RunnerTerminated(128 + signum)


def run(argv, *, cwd, stdin=None, timeout):
    # Without a prompt on stdin the provider must not wait for a terminal.
    feed = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    env = clean_env() | GITHUB_SCOPED_ENV
    if SANDBOX is not None:
        if os.environ.get("FORGE_JOB_GITHUB_PUBLISH") == "1":
            env["FORGE_PUBLICATION_REQUEST"] = str(SANDBOX["job_dir"] / "forge-publication.json")
        from agent_sandbox import command
        try:
            _ensure_egress()
            argv = command(argv, workdir=Path(cwd), **SANDBOX)
        except ValueError as exc:
            raise RunnerError(str(exc)) from None
    try:
        done = subprocess.run(
            argv, cwd=cwd, env=env, text=True,
            capture_output=True, timeout=timeout, check=False, **feed,
        )
        done.stdout = redact_github(done.stdout)
        done.stderr = redact_github(done.stderr)
        return done
    except subprocess.TimeoutExpired:
        raise RunnerError("provider timed out", interrupted=True) from None
    except OSError as exc:
        raise RunnerError(f"cannot start provider: {type(exc).__name__}") from None


def discard(path: Path) -> None:
    """Remove a leftover staging path; a symlink is unlinked, never followed."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    else:
        shutil.rmtree(path, ignore_errors=True)


def read_provider_text(path: Path) -> str:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("provider output is not a regular file")
        return redact_github(stream.read(MAX_BYTES * 2).decode("utf-8", "ignore"))


def write_result(path: Path, serialized: str) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(serialized)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def lock_within(lock, seconds: float) -> None:
    """Take an exclusive lock, giving up after `seconds` instead of blocking until the worker kills us."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise RunnerError("another agent is still working in this mission's checkout; retry later") from None
            time.sleep(0.5)


def project_workdir(root: Path, payload: dict, allowed: set[str]) -> Path:
    """Prepare one checkout per mission; never let one mission touch another checkout.

    Clone once, then preserve the branch and working tree across agent handoffs.
    Use an OS lock so two agents cannot clone/checkout the same mission at once.
    """
    repo = payload.get("repository")
    mission = payload.get("mission_id")
    branch = payload.get("work_branch")
    if not allowed:
        raise RunnerError("this worker has no repository allowlist configured (rerun the installer); mission repository not allowed")
    if not isinstance(repo, str) or repo not in allowed or not re.fullmatch(
            r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise RunnerError("mission repository not allowed by worker")
    if not isinstance(mission, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}", mission):
        raise RunnerError("invalid mission identifier")
    digest = hashlib.sha256((repo + "\0" + mission).encode()).hexdigest()[:16]
    expected_branch = "agent-work/forge-" + digest
    if branch != expected_branch:
        raise RunnerError("unexpected mission branch")
    owner, name = repo.split("/")
    root = root.resolve()
    parent = root / owner / name
    if owner.startswith(".") or name.startswith(".") or parent.parent.is_symlink() or parent.is_symlink():
        raise RunnerError("unsafe checkout parent")
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    workdir = parent / digest
    if workdir.is_symlink():
        raise RunnerError("unsafe checkout path")
    git_env = clean_env()
    if GITHUB_SCOPED_ENV:
        git_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")
    lock_path = parent / (digest + ".lock")
    with lock_path.open("a+") as lock:
        lock_within(lock, 200)  # a clone may legitimately take a while, but never block until the worker kills us
        if not workdir.exists():
            # Build the checkout aside and move it into place only when complete: a
            # worker killed mid-clone must not leave a half-made mission workspace.
            staging = parent / (digest + ".staging")
            discard(staging)
            binary = shutil.which("gh", path=clean_env().get("PATH"))
            cmd = ([binary, "repo", "clone", repo, str(staging), "--", "--quiet"]
                   if binary and not GITHUB_SCOPED_ENV else
                   ["git", "clone", "--quiet", "https://github.com/" + repo + ".git", str(staging)])
            try:
                done = subprocess.run(cmd, env=dict(git_env | GITHUB_SCOPED_ENV, GH_PROMPT_DISABLED="1"),
                                      capture_output=True, text=True, timeout=180, check=False)
            except (OSError, subprocess.TimeoutExpired):
                discard(staging)
                raise RunnerError("cannot clone mission repository") from None
            if done.returncode:
                discard(staging)
                raise RunnerError("cannot clone mission repository (check GitHub access): " + redact_github(done.stderr).strip()[-300:])
            done = subprocess.run(["git", "-C", str(staging), "switch", "-c", branch],
                                  env=git_env, capture_output=True, text=True, timeout=30, check=False)
            if done.returncode:
                discard(staging)
                raise RunnerError("cannot create mission branch")
            # Same author the legacy workspace uses: agent commits must not pass as the owner's.
            for key, value in (("user.name", "Forge Link Agents"), ("user.email", "agents@users.noreply.github.com")):
                done = subprocess.run(["git", "-C", str(staging), "config", key, value],
                                      env=git_env, capture_output=True, text=True, timeout=30, check=False)
                if done.returncode:
                    discard(staging)
                    raise RunnerError("cannot set the agent identity in the mission checkout")
            staging.rename(workdir)
        git_dir = workdir / ".git"
        if git_dir.is_symlink() or not git_dir.is_dir() or (git_dir / "config").is_symlink():
            raise RunnerError("mission checkout is incomplete or unsafe")
        config = subprocess.run(["git", "-C", str(workdir), "config", "--file", ".git/config",
                                 "--no-includes", "--get", "remote.origin.url"],
                                env=git_env, capture_output=True, text=True, timeout=20, check=False)
        if config.returncode:
            raise RunnerError("mission git checkout check failed")
        remote = config.stdout.strip()
        normalized = remote.replace("git@github.com:", "https://github.com/").rstrip("/")
        if normalized.endswith(".git"):
            normalized = normalized[:-4]
        if normalized.lower() != ("https://github.com/" + repo).lower():
            raise RunnerError("mission checkout points to the wrong repository")
    return workdir


# A director of a repository-bound mission may look, never touch: files and GitHub/git queries only.
INSPECT_RULES = ("Read", "Grep", "Glob",
                 "Bash(gh issue list:*)", "Bash(gh issue view:*)", "Bash(gh pr list:*)", "Bash(gh pr view:*)",
                 "Bash(gh pr diff:*)", "Bash(git status:*)", "Bash(git remote get-url:*)",
                 "Bash(git branch --show-current)", "Bash(git rev-parse:*)")
# Deliberately absent: git diff/show/log (accept --output=<file>) and any branch-changing command.


def review_head(workdir: Path, payload: dict) -> str:
    """The reviewed checkout must be at the exact commit the controller confirmed on the pull request."""
    expected = (payload.get("review") or {}).get("head") if isinstance(payload.get("review"), dict) else None
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{40}", expected):
        raise RunnerError("the review names no exact commit")
    done = subprocess.run(["git", "-C", str(workdir), "rev-parse", "--verify", "HEAD^{commit}"], env=clean_env(),
                          capture_output=True, text=True, timeout=20, check=False)
    head = done.stdout.strip()
    if done.returncode or head != expected:
        raise RunnerError("the mission checkout is not at the commit under review")
    return head


def cli_version(binary) -> str | None:
    try:
        done = subprocess.run([binary, "--version"], env=clean_env(), capture_output=True, text=True, timeout=20,
                              stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    first = ((done.stdout or done.stderr).strip().splitlines() or [None])[0]
    return first[:80] if first else None


def home_dir() -> Path:
    return Path(clean_env().get("HOME") or Path.home())


def claude(prompt, *, binary, workdir, model, job_dir, timeout, full, inspect=False, config=None):
    config = config or {}
    model, effort = config.get("model") or model, config.get("effort")
    empty = Path(job_dir) / "no-mcp.json"
    empty.write_text('{"mcpServers":{}}', encoding="utf-8")
    plugin, allowed, missing = (None, [], [])
    if full and config.get("skills"):
        try:
            plugin, allowed, missing = caps.claude_plugin(Path(job_dir), Path(workdir), list(config["skills"]))
        except ValueError as exc:  # a link or oversized skill: refuse the job rather than run without its guardrails
            raise RunnerError(str(exc)) from None
    gate_log = Path(job_dir) / "skill-events.jsonl"
    # No MCP servers or settings: without this the account's connectors add hundreds of thousands of
    # tokens to every call. Skills stay off unless the owner allowed some; then only those are usable.
    argv = [binary, "-p", "--output-format", *(["stream-json", "--verbose"] if plugin else ["json"]),
            "--no-session-persistence", *([] if plugin else ["--disable-slash-commands"]),
            "--setting-sources", "", "--strict-mcp-config", "--mcp-config", str(empty),
            "--system-prompt", SYSTEM]
    if plugin:
        gate = Path(__file__).with_name("skill_gate.py")
        argv += ["--plugin-dir", str(plugin), "--settings", caps.claude_settings(gate, sys.executable, allowed, gate_log)]
        if SANDBOX is not None:
            SANDBOX["readonly"].append((gate.resolve(), gate.resolve()))
    if full:
        argv += ["--permission-mode", "bypassPermissions"]
    elif inspect:
        argv += ["--tools", "Read,Grep,Glob,Bash", "--allowedTools", *INSPECT_RULES]
    else:
        argv += ["--tools", ""]
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]  # never --fallback-model: a different model must not answer silently
    done = run(argv, cwd=workdir if full or inspect else job_dir, stdin=prompt, timeout=timeout)
    streamed = caps.parse_claude_stream(done.stdout) if plugin else None
    try:
        reply = streamed["result"] if plugin else json.loads(done.stdout)
        if reply is None:
            raise ValueError
    except ValueError:
        raise RunnerError(done.stderr.strip() or "provider returned no JSON") from None
    text = reply.get("result") or ""
    if done.returncode != 0 or reply.get("is_error"):
        error_code = reply.get("api_error")
        quota = True if error_code in CLAUDE_QUOTA_ERRORS else None  # unknown codes defer to the message text, never to "no quota"
        raise RunnerError(text or done.stderr.strip() or "provider failed", quota=quota)
    observed = sorted(reply.get("modelUsage") or {})
    gate = caps.read_gate_log(gate_log)
    meta = {"model": {"requested": model, "effort": effort, "observed": observed, "source": "claude modelUsage (API response)",
                      "status": caps.model_status("claude", model, observed)},
            "skills": {"invoked": [{"name": r["skill"], "evidence": "Skill call let through by the gate"} for r in gate if r["allowed"]][:caps.MAX_LISTED],
                       "denied": sorted({r["skill"] for r in gate if not r["allowed"]})[:caps.MAX_LISTED], "missing": missing,
                       "builtin": [x for x in (streamed["init_skills"] if streamed else []) if not x.startswith(caps.PLUGIN + ":")][:caps.MAX_LISTED]}}
    return text, meta


def codex(prompt, *, binary, workdir, model, job_dir, timeout, full, inspect=False, config=None):
    config = config or {}
    model, effort = config.get("model") or model, config.get("effort")
    out = Path(job_dir) / "codex-last-message.txt"
    flags, enabled, missing, disabled = caps.codex_skill_args(Path(workdir), home_dir(), list(config.get("skills") or []) if full else [],
                                                              pinned=config.get("pinned"))
    # An isolated director's checkout is already mounted read-only at the OS level.
    sandbox_mode = "danger-full-access" if full or SANDBOX is not None else "read-only"
    argv = [binary, "exec", "--json", "--sandbox", sandbox_mode, "--skip-git-repo-check",
            "--ignore-user-config", "--ignore-rules", *flags, "-C", str(workdir), "-o", str(out)]
    if model:
        argv += ["-m", model]
    if effort:
        argv += ["-c", f"model_reasoning_effort={json.dumps(effort)}"]
    rollout = None
    if GITHUB_SCOPED_ENV:
        # Keep the scoped token in tool calls even when Codex filters token-named variables by default.
        argv += ["-c", "shell_environment_policy.ignore_default_excludes=true"]
    if SANDBOX is None:
        done = run(argv + ["--ephemeral", "-"], cwd=workdir, stdin=prompt, timeout=timeout)
        events = caps.parse_codex_events(done.stdout)
    else:
        with tempfile.TemporaryDirectory(prefix="codex-sessions-", dir=job_dir) as directory:
            sessions = Path(directory)
            SANDBOX["codex_sessions"] = sessions
            try:
                done = run(argv + ["-"], cwd=workdir, stdin=prompt, timeout=timeout)
                events = caps.parse_codex_events(done.stdout)
                rollout = caps.codex_rollout(sessions, events["thread"])
            finally:
                SANDBOX.pop("codex_sessions", None)
    if done.returncode != 0:
        raise RunnerError((events["errors"][-1] if events["errors"] else done.stderr or done.stdout).strip()[-1500:] or "provider failed")
    try:
        text = read_provider_text(out)
    except OSError:
        raise RunnerError("provider produced no final message") from None
    observed = [rollout["model"]] if rollout and rollout.get("model") else []
    used, unauthorised = caps.codex_invocations(events["commands"], enabled, disabled)
    pinned = {n: p for n, p in (config.get("pinned") or {}).items()
              if caps.opened_exactly(events["commands"], p, home_dir())}
    used = [u for u in used if u["name"] not in (config.get("pinned") or {})] + [
        {"name": n, "evidence": f"opened {p}"} for n, p in pinned.items()]
    meta = {"model": {"requested": model, "effort": effort, "observed": observed,
                      "observed_effort": rollout.get("effort") if rollout else None,
                      "source": "codex rollout turn_context (client record, not a server confirmation)",
                      "status": caps.model_status("codex", model, observed)},
            "skills": {"invoked": used, "denied": [], "outside_profile": unauthorised, "missing": missing, "builtin": []}}
    return text, meta


def grok(prompt, *, binary, workdir, model, job_dir, timeout, full, inspect=False, config=None):
    # Cursor Agent exposes Grok through the user's Cursor login; "ask" is read-only.
    # It takes the prompt as one argv element, which Linux caps at 128 KiB (MAX_ARG_STRLEN).
    if len(prompt.encode("utf-8")) > MAX_ARGV_PROMPT:
        raise RunnerError("this task is larger than the 120 KB Cursor Agent (Grok) accepts as a command-line prompt; "
                          "send it to Claude or Codex, or split it")
    model = (config or {}).get("model") or model or "grok-4.7-low-fast"
    argv = [binary, "-p", "--trust", *(["--force"] if full else ["--mode", "ask"]), "--output-format", "json",
            "--model", model, "--", prompt]
    done = run(argv, cwd=workdir, timeout=timeout)
    try:
        reply = json.loads(done.stdout)
    except ValueError:
        raise RunnerError((done.stderr or done.stdout).strip()[-1500:] or "provider returned no JSON") from None
    text = reply.get("result") or ""
    if done.returncode != 0 or reply.get("is_error"):
        raise RunnerError(text or done.stderr.strip() or "provider failed")
    # Cursor Agent does not report which model answered: say so instead of implying it was verified.
    meta = {"model": {"requested": model, "effort": None, "observed": [], "source": "cursor-agent reports no model",
                      "status": "unverified"}, "skills": {"invoked": [], "denied": [], "missing": [], "builtin": []}}
    return text, meta


def agent_config(payload: dict, provider: str) -> dict:
    """The owner's model/effort/skills frozen into this job at dispatch, re-checked against the verified catalog.
    Anything the catalog does not know is refused: the runner never substitutes another model."""
    raw = payload.get("agent_config")
    if raw is None:
        return {}
    if not isinstance(raw, dict) or set(raw) - {"model", "effort", "skills"}:
        raise RunnerError("job carries an invalid agent configuration")
    skills = raw.get("skills") or []
    if not isinstance(skills, list) or any(not isinstance(n, str) or not caps.NAME.fullmatch(n) for n in skills):
        raise RunnerError("job carries an invalid skill list")
    try:
        model, effort = agent_catalog.validate(agent_catalog.load(), provider, raw.get("model"), raw.get("effort"))
    except (ValueError, OSError, KeyError) as exc:
        raise RunnerError(f"agent configuration rejected: {exc}") from None
    return {"model": model, "effort": effort, "skills": skills}


def describe(meta: dict, *, provider: str, version: str | None, workdir: Path, config: dict, full: bool) -> dict:
    """Add what the provider cannot tell: CLI version, and the available / allowed skill inventory."""
    meta["model"]["cli_version"] = version
    project = caps.project_skills(provider, workdir)
    glob = caps.global_dir(provider, home_dir())
    skills = meta["skills"]
    skills["available"] = {"project": caps.names(project), "global": caps.names(caps.list_skills(glob)) if glob else []}
    skills["allowed"] = [n for n in (config.get("skills") or []) if full]
    skills["enabled"] = [n for n in skills["allowed"] if n in project and n not in skills.get("missing", [])]
    return meta


def warn_if_unverified(text: str, meta: dict) -> str:
    """A different model than requested must be visible in the answer itself, never silent."""
    model = meta["model"]
    if model["status"] == "mismatch":
        return (f"⚠ Modelo solicitado: {model['requested']}; modelo observado: {', '.join(model['observed'])}. "
                "No se aplicó ninguna sustitución autorizada por el propietario.\n\n" + text)
    return text


def result_json(result: dict) -> str:
    serialized = redact_github(json.dumps(result, ensure_ascii=False))
    if len(serialized.encode("utf-8")) <= MAX_RESULT_BYTES:
        return serialized
    text = result.get("text", "")
    tail = "\n…[truncated]"
    base = len(redact_github(json.dumps({**result, "text": tail}, ensure_ascii=False)).encode("utf-8"))
    if base > MAX_RESULT_BYTES:
        raise RunnerError("provider evidence exceeds the worker result limit")
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        encoded = len(json.dumps(text[:middle], ensure_ascii=False).encode("utf-8")) - 2
        if base + encoded <= MAX_RESULT_BYTES:
            low = middle
        else:
            high = middle - 1
    return redact_github(json.dumps({**result, "text": text[:low] + tail}, ensure_ascii=False))


def glm(*_args, **_kwargs):
    raise RunnerError("GLM has no verified CLI or subscription execution method here")


PROVIDERS = {
    "claude": (claude, "claude"),
    "codex": (codex, "codex"),
    "grok": (grok, "cursor-agent"),
    "glm": (glm, "glm"),
}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=sorted(PROVIDERS))
    parser.add_argument("--workdir", help="Legacy single-repo working directory")
    parser.add_argument("--projects-root", help="Separate persistent workspaces for repository-bound missions")
    parser.add_argument("--allowed-repos", default="", help="Comma-separated allowlist; required for bound missions")
    parser.add_argument("--model")
    parser.add_argument("--bin", dest="binary")
    parser.add_argument("--timeout", type=int, default=540)
    parser.add_argument("--access", choices=("read", "full"), default="read")
    parser.add_argument("--pass-env", default="", help="Comma-separated variable names to hand to the provider")
    parser.add_argument("--isolate", action="store_true", help="Run the provider in a mission-scoped Linux namespace")
    parser.add_argument("--github-read-config", type=Path, help="Private GitHub App configuration for scoped repository reads")
    args = parser.parse_args(argv)
    previous = signal.signal(signal.SIGTERM, terminate)
    with ExitStack() as cleanup:
        cleanup.callback(signal.signal, signal.SIGTERM, previous)
        cleanup.callback(cleanup_artifacts, stop_egress)
        try:
            return execute_job(args, cleanup)
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            token = GITHUB_SCOPED_ENV.get("GH_TOKEN")
            GITHUB_SCOPED_ENV.clear()
            if token:
                from mission_github import revoke_token
                revoke_token(token)


def prepare_publication(provider_dir, job_dir, workdir, payload):
    from github_publication import BRANCH, SHA, copy_bundle

    try:
        raw = read_provider_text(provider_dir / "forge-publication.json")
    except FileNotFoundError:
        return None
    try:
        request = json.loads(raw)
    except ValueError:
        raise RunnerError("invalid GitHub publication request") from None
    if (not isinstance(request, dict) or set(request) != {"commit", "operation"}
            or not isinstance(request["commit"], str) or not SHA.fullmatch(request["commit"])
            or request["operation"] not in ("publish", "pull_request")):
        raise RunnerError("invalid GitHub publication request")
    branch = payload["work_branch"]
    if not BRANCH.fullmatch(branch):
        raise RunnerError("invalid mission branch for publication")
    bundle = provider_dir / "forge-publication.bundle"
    discard(bundle)
    # The checkout and its Git configuration belong to the agent. Read them inside its namespace.
    done = run(["/usr/bin/git", "bundle", "create", str(bundle), f"refs/heads/{branch}"],
               cwd=workdir, timeout=45)
    if done.returncode:
        raise RunnerError("could not bundle the mission branch for publication")
    try:
        copy_bundle(bundle, job_dir / "publication.bundle")
    except (OSError, ValueError):
        raise RunnerError("could not stage the GitHub bundle") from None
    return request


def execute_job(args, cleanup):
    job_dir = Path(os.environ["FORGE_JOB_DIR"])
    global PASS_ENV, SANDBOX, GITHUB_SCOPED_ENV
    PASS_ENV = tuple(n for n in args.pass_env.split(",") if n)
    SANDBOX = None
    GITHUB_SCOPED_ENV = {}
    stop_egress()
    function, default_binary = PROVIDERS[args.provider]
    result = {"provider": args.provider}
    status = 0
    try:
        try:
            payload = json.loads(Path(os.environ["FORGE_PAYLOAD_PATH"]).read_text(encoding="utf-8"))
            instruction = payload["instruction"]
        except (OSError, ValueError, KeyError, TypeError):
            raise RunnerError("job payload is missing or has no instruction") from None
        # Only workers act; directors and independent reviewers always inspect read-only.
        role = payload.get("role")
        full = args.access == "full" and role not in ("director", "reviewer")
        if args.isolate:
            if args.provider not in ("claude", "codex", "grok") or PASS_ENV:
                raise RunnerError("unsupported provider or environment for a pool worker")
            SANDBOX = {"provider": args.provider, "home": Path.home(), "job_dir": job_dir.resolve(), "writable": full}
        result["access"] = "full" if full else "read"
        inspect = not full and "repository" in payload
        binary = args.binary or shutil.which(default_binary, path=clean_env().get("PATH"))
        if not binary:
            raise RunnerError(f"{default_binary} is not installed for this worker")
        config = agent_config(payload, args.provider)
        review_skill = payload.get("review_skill")
        if review_skill is not None:
            # Frozen by the controller at dispatch; only an independent Codex reviewer may carry it.
            if review_skill != caps.REVIEW_SKILL or role != "reviewer" or args.provider != "codex":
                raise RunnerError("only an independent Codex reviewer can apply the pinned review skill")
            if not args.isolate:
                raise RunnerError("the pinned review skill requires an isolated worker pool")
        if config.get("skills") and full and "repository" in payload and not args.isolate:
            raise RunnerError("managed skills require an isolated worker pool")
        version = cli_version(binary)  # before the run: the version probe must not be the last thing the CLI does
        requested = config.get("model") or args.model or ("grok-4.7-low-fast" if args.provider == "grok" else None)
        result["meta"] = {"model": {"requested": requested, "effort": config.get("effort"),
                                    "observed": [], "status": "unverified", "cli_version": version}}
        started = time.monotonic()  # clone and lock waits count against the same budget as the provider run
        publication_enabled = (args.isolate and args.provider in ("codex", "claude") and role == "worker" and full
                               and os.environ.get("FORGE_JOB_GITHUB_PUBLISH") == "1")
        if publication_enabled and not args.github_read_config:
            raise RunnerError("authorized publication requires the isolated GitHub read configuration")
        if "repository" in payload or "work_branch" in payload:
            if not args.projects_root:
                raise RunnerError("multi-repo workspace is not configured on this worker")
            allowlist = {name.strip() for name in args.allowed_repos.split(",") if name.strip()}
            if args.github_read_config and not args.isolate:
                raise RunnerError("--github-read-config only works with --isolate; refusing to ignore it")
            repository = payload.get("repository")
            if args.github_read_config and isinstance(repository, str) and repository in allowlist:
                from agent_sandbox import host_mounts
                from mission_github import read_env
                try:
                    GITHUB_SCOPED_ENV = read_env(
                        args.github_read_config, repository,
                        exposed=(Path(args.projects_root), job_dir, *host_mounts(args.provider, Path.home(), binary)),
                    )
                except ValueError as exc:
                    raise RunnerError(str(exc)) from None
                except (OSError, subprocess.SubprocessError):
                    raise RunnerError("GitHub App configuration, private key or signing could not be read") from None
                if not GITHUB_SCOPED_ENV:
                    raise RunnerError("no scoped GitHub token is configured for this repository; refusing to use the worker's own login")
            workdir = project_workdir(Path(args.projects_root), payload, allowlist)
        else:
            workdir = Path(args.workdir).resolve() if args.workdir and not args.isolate else job_dir
        if not workdir.is_dir():
            raise RunnerError("workdir does not exist")
        if review_skill is not None:
            result["review_head"] = review_head(workdir, payload)
        provider_job_dir = job_dir
        if GITHUB_SCOPED_ENV:
            # Keep the worker's result.json and payload outside the provider's writable mounts.
            provider_workspace = tempfile.TemporaryDirectory(prefix="provider-", dir=job_dir)
            cleanup.callback(cleanup_artifacts, provider_workspace.cleanup)
            provider_job_dir = Path(provider_workspace.name).resolve()
            SANDBOX["job_dir"] = provider_job_dir
        if SANDBOX is not None:
            try:
                SANDBOX["readonly"] = caps.sandbox_mounts(args.provider, workdir, provider_job_dir / "skill-profile",
                                                          config.get("skills", []) if full else [])
            except ValueError as exc:
                raise RunnerError(str(exc)) from None
            if review_skill is not None:
                try:
                    copy, target, digest = caps.pinned_review_skill(home_dir(), provider_job_dir / "review-skill")
                except (ValueError, OSError) as exc:
                    raise RunnerError(f"review skill unavailable: {exc}") from None
                SANDBOX["readonly"].append((copy, target))
                config = dict(config, pinned={caps.REVIEW_SKILL: target / "SKILL.md"})
                result["review_skill"] = {"name": caps.REVIEW_SKILL, "sha256": digest, "status": "pending"}
        if "repository" in payload:
            # Concurrent delegations share a mission branch: never write to it at once.
            lock_file = workdir.parent / (workdir.name + ".execution.lock")
            if lock_file.is_symlink():
                raise RunnerError("unsafe mission execution lock")
            with lock_file.open("a+") as lock:
                lock_within(lock, args.timeout / 2)
                if publication_enabled:
                    instruction += (
                        "\n\nTo request publication when the commit is ready, write JSON to the path in "
                        "FORGE_PUBLICATION_REQUEST with the fields commit (the exact SHA on your mission branch) "
                        "and operation (publish or pull_request)."
                    )
                text, meta = function(instruction, binary=binary, workdir=workdir, model=args.model,
                                      job_dir=provider_job_dir, timeout=max(30, args.timeout - (time.monotonic() - started)), full=full,
                                      inspect=inspect, config=config)
                if publication_enabled and (request := prepare_publication(provider_job_dir, job_dir, workdir, payload)):
                    result["github_request"] = request
        else:
            text, meta = function(instruction, binary=binary, workdir=workdir, model=args.model,
                                  job_dir=job_dir, timeout=args.timeout, full=full, config=config)
        meta = describe(meta, provider=args.provider, version=version, workdir=workdir, config=config, full=full)
        result["meta"] = meta
        if review_skill is not None:
            # A prompt or a model's claim is not evidence: only a read of the pinned SKILL.md counts.
            applied = any(u["name"] == caps.REVIEW_SKILL for u in meta["skills"]["invoked"])
            result["review_skill"]["status"] = "applied" if applied else "insufficient_evidence"
            if not applied:
                raise RunnerError("the reviewer left no evidence of applying the pinned review-pr skill")
        text = redact_github(warn_if_unverified(text, meta))
        raw = text.encode("utf-8")
        result["text"] = raw[:MAX_BYTES].decode("utf-8", "ignore") + ("\n…[truncated]" if len(raw) > MAX_BYTES else "")
        if not text.strip():
            raise RunnerError("provider returned an empty answer")
    except (RunnerError, OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError, KeyError) as exc:
        # I/O and git failures while preparing the checkout must still produce a readable result.json
        message = (str(exc) if isinstance(exc, RunnerError) else f"mission workspace failure: {type(exc).__name__}"
                   if isinstance(exc, (OSError, subprocess.SubprocessError)) else f"provider output could not be processed: {type(exc).__name__}")
        message = redact_github(message)
        quota = exc.quota if isinstance(exc, RunnerError) else False
        result.update(error=message[:1500], quota=bool(QUOTA.search(message)) if quota is None else quota)
        if (isinstance(exc, RunnerError) and exc.interrupted) or (
                result.get("access") == "full" and not isinstance(exc, (RunnerError, OSError, subprocess.SubprocessError))):
            result["interrupted"] = True  # work may have happened: the owner reconciles instead of the mission continuing blindly
        # The detail stays in result.json (redacted before it reaches GitHub), not in the journal.
        print(f"{args.provider} failed", file=sys.stderr)
        status = 1
    try:
        serialized = result_json(result)
    except RunnerError as exc:
        serialized = json.dumps({"provider": args.provider, "error": str(exc)})
        status = 1
    except ValueError:
        serialized = json.dumps({"provider": args.provider, "error": "provider evidence could not be serialized"})
        status = 1
    write_result(job_dir / "result.json", serialized)
    return status


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RunnerTerminated:
        # Preserve the signal exit status used by the worker to classify interruptions.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.raise_signal(signal.SIGTERM)
