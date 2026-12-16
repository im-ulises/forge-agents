#!/usr/bin/env python3
"""Local delivery gate. Trusted plans, untrusted agent output; never merges/pushes.

No provider calls on import. Standard library only. CLI contract in skill references.
"""
import argparse
import concurrent.futures
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path, PurePosixPath

MAX_ROUNDS = 3
RISK = {"low": 0, "medium": 1, "high": 2}
ID = re.compile(r"[a-z][a-z0-9-]{0,63}\Z")
WINDOWS = {"five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet"}


class Blocked(RuntimeError):
    pass


class CapacityBlocked(Blocked):
    def __init__(self, role, report, artifact):
        super().__init__("Provider rejected capacity; no automatic retry: " + artifact)
        self.observation = {"provider": role["provider"], "quotas": report["quotas"],
                            "artifact": artifact, "received_at": now()}


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def atomic(path, value):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w") as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def events(text):
    result = []
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(item, dict):
            result.append(item)
    return result


def provider_result(code, text):
    """Allowlist structured quota data. Never derive reset/observation from time/usage."""
    stream = events(text)
    quotas = []
    for sequence, event in enumerate(stream):
        if event.get("type") not in ("rate_limit_event", "rate_limit"):
            continue
        info = event.get("rate_limit_info")
        if not isinstance(info, dict) or info.get("status") not in ("allowed", "allowed_warning", "rejected"):
            continue
        windows = {}
        unified = info.get("unifiedWindows", {})
        if isinstance(unified, dict):
            for name, window in unified.items():
                if name in WINDOWS and isinstance(window, dict):
                    reset = window.get("resetsAt")
                    windows[name] = reset if type(reset) in (int, float) and 0 <= reset < 253402300800 else None
        name = info.get("rateLimitType")
        if isinstance(name, str) and name in WINDOWS and name not in windows:
            reset = info.get("resetsAt")
            windows[name] = reset if type(reset) in (int, float) and 0 <= reset < 253402300800 else None
        quotas.append({"status": info["status"], "windows": windows,
                       "observed_at": None, "sequence": sequence})
    denied = any(q["status"] == "rejected" for q in quotas)
    finals = [e for e in stream if e.get("type") == "result"]
    final = finals[-1] if finals else None
    failed = any(e.get("type") in ("turn.failed", "error") for e in stream)
    ok = code == 0 and not denied and not failed and (
        (final is not None and final.get("is_error") is False)
        or (final is None and any(e.get("type") == "turn.completed" for e in stream)))
    return {"ok": ok, "quota_rejected": denied, "quotas": quotas, "result": final}


def safe_path(value):
    return (isinstance(value, str) and bool(value) and
            not PurePosixPath(value).is_absolute() and
            all(p not in (".", "..", ".git") for p in value.split("/")))


def overlap(left, right):
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def ancestors(block, by_id):
    # Memoized: each dependency list is read once, so shared DAGs stay linear.
    memo, visiting = {}, set()
    def visit(key):
        if key in visiting:
            raise ValueError("Dependency cycle")
        if key not in by_id:
            raise ValueError("Unknown dependency: " + key)
        if key in memo:
            return memo[key]
        visiting.add(key)
        found = set()
        for dep in by_id[key].get("deps", []):
            found |= visit(dep)
            found.add(dep)
        visiting.discard(key)
        memo[key] = found
        return found
    return set(visit(block["id"]))


def validate_checks(block):
    checks = block.get("verifiers", [])
    ids = [c["id"] for c in checks]
    if not checks or len(ids) != len(set(ids)) or not all(ID.fullmatch(k) for k in ids):
        raise ValueError("Unique deterministic verifiers required")
    for check in checks:
        argv = check.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise ValueError("Verifier argv must be a nonempty string array")
        if type(check.get("timeout", 300)) is not int or not 1 <= check.get("timeout", 300) <= 1800:
            raise ValueError("Verifier timeout outside 1..1800")
    criteria = block.get("acceptance", [])
    keys = [c["id"] for c in criteria]
    if not keys or len(keys) != len(set(keys)):
        raise ValueError("Unique acceptance criteria required")
    for criterion in criteria:
        if not criterion.get("description") or not criterion.get("verifiers") or not set(criterion["verifiers"]) <= set(ids):
            raise ValueError("Every acceptance criterion needs a deterministic verifier")


def validate_role(role):
    for key in ("identity", "provider", "model", "effort"):
        if not isinstance(role.get(key), str) or not role[key]:
            raise ValueError("Role missing " + key)
    argv = role.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise ValueError("Role argv required")
    if not all(any("{" + key + "}" in arg for arg in argv) for key in ("model", "effort")):
        raise ValueError("Model and effort must be passed to the executable, not just documented")
    if type(role.get("timeout", 900)) is not int or not 1 <= role.get("timeout", 900) <= 3600:
        raise ValueError("Role timeout outside 1..3600")
    for mount in role.get("runtime_mounts", []):
        if type(mount.get("write", False)) is not bool:
            raise ValueError("Runtime mount write must be a boolean")
        target = mount["target"]
        if not target.startswith("/home/agent/") or ".." in target.split("/"):
            raise ValueError("Runtime mounts must be below isolated /home/agent")
        source = Path(mount["source"])
        if not source.is_absolute() or source.is_symlink() or not source.exists():
            raise ValueError("Runtime source must be existing absolute nonsymlink")
        if source.stat().st_uid != os.getuid() or source.stat().st_mode & 0o077:
            raise ValueError("Runtime state must be private and owned by the current user")


def validate(plan):
    if not ID.fullmatch(plan.get("id", "")):
        raise ValueError("Invalid plan id")
    if type(plan.get("max_workers", 1)) is not int or not 1 <= plan.get("max_workers", 1) <= 8:
        raise ValueError("max_workers outside 1..8 (local operational cap, not quota)")
    if not re.fullmatch(r"[0-9a-f]{40}", plan.get("base", "")):
        raise ValueError("Pin full base SHA")
    blocks = plan["blocks"]
    by_id = {b["id"]: b for b in blocks}
    if not blocks or len(by_id) != len(blocks):
        raise ValueError("Blocks must have unique ids")
    for block in blocks:
        if not ID.fullmatch(block["id"]) or block["id"] == "integration" or block.get("risk") not in RISK:
            raise ValueError("Invalid block id/risk")
        if not block.get("risk_reason") or not block.get("mission"):
            raise ValueError("Record risk reason and mission")
        if not block.get("paths") or not all(safe_path(p) for p in block["paths"]):
            raise ValueError("Explicit relative ownership paths required")
        ancestors(block, by_id)
        validate_checks(block)
        if "baseline_verifiers" in block:
            baseline = block["baseline_verifiers"]
            validate_checks({"verifiers": baseline, "acceptance": [{"id": "baseline", "description": "baseline health",
                             "verifiers": [c["id"] for c in baseline]}]})
        profiles = block["profiles"]
        if not profiles:
            raise ValueError("Risk profiles required")
        previous = -1
        for profile in profiles:
            level = RISK[profile["review_depth"]]
            if level < RISK[block["risk"]] or level < previous or not profile.get("reason") or not profile.get("evidence"):
                raise ValueError("Profile depth must cover risk, never decrease; reason/evidence required")
            previous = level
            validate_role(profile["developer"])
            validate_role(profile["reviewer"])
            if profile["developer"]["identity"] == profile["reviewer"]["identity"]:
                raise ValueError("Reviewer must have an independent identity/session")
    for left in blocks:
        for right in blocks:
            if left["id"] >= right["id"]:
                continue
            dependent = left["id"] in ancestors(right, by_id) or right["id"] in ancestors(left, by_id)
            if not dependent and any(overlap(a, b) for a in left["paths"] for b in right["paths"]):
                raise ValueError("Overlapping ownership requires an explicit dependency")
    validate_checks(plan["integration"])
    validate_role(plan["integration"]["reviewer"])
    maximum_risk = max(RISK[b["risk"]] for b in blocks)
    if RISK.get(plan["integration"].get("review_depth", "high"), -1) < maximum_risk:
        raise ValueError("Final review depth must cover the highest block risk")
    if any(plan["integration"]["reviewer"]["identity"] == p["developer"]["identity"]
           for b in blocks for p in b["profiles"]):
        raise ValueError("Final reviewer must be independent of developers")
    if not any(c.get("kind") == "integration" for c in plan["integration"]["verifiers"]):
        raise ValueError("Whole delivery requires an integration verifier")
    if any(b["risk"] == "high" for b in blocks) and not any(
            c.get("kind") == "security" for c in plan["integration"]["verifiers"]):
        raise ValueError("High risk requires an explicit security verifier")
    return by_id


def selected_profile(block, round_number):
    # Escalation follows observed rejected rounds; no model ranking by name.
    return block["profiles"][min(round_number - 1, len(block["profiles"]) - 1)]


def review_payload(text):
    try:
        direct = json.loads(text)
        if isinstance(direct, dict) and "verdict" in direct:
            return direct
    except ValueError:
        pass
    for item in reversed(events(text)):
        if isinstance(item.get("review"), dict):
            return item["review"]
        if item.get("type") == "result" and isinstance(item.get("result"), str):
            try:
                return json.loads(item["result"])
            except ValueError:
                pass
        if item.get("type") == "item.completed":
            agent = item.get("item", {})
            if agent.get("type") == "agent_message":
                try:
                    return json.loads(agent["text"])
                except (KeyError, ValueError):
                    pass
    raise Blocked("Reviewer supplied no structured verdict")


def approved(review, criteria):
    if not isinstance(review, dict) or review.get("verdict") not in ("approve", "changes_requested", "blocked"):
        raise Blocked("Malformed reviewer verdict")
    if not isinstance(review.get("findings"), list) or not all(isinstance(f, str) for f in review["findings"]):
        raise Blocked("Malformed findings")
    if review["verdict"] == "blocked":
        raise Blocked("Independent review blocked")
    covered = review.get("criteria", {})
    if not isinstance(covered, dict) or set(covered) != {c["id"] for c in criteria}:
        raise Blocked("Reviewer must report every criterion explicitly")
    if not all(v in ("pass", "fail") for v in covered.values()):
        raise Blocked("Invalid criterion verdict")
    return review["verdict"] == "approve" and not review["findings"] and all(v == "pass" for v in covered.values())


class Controller:
    def __init__(self, plan, run_dir, resume=False, probe_providers=(), authority=None):
        # Optional external authority (ForgeLink adapter). None keeps standalone behavior.
        self.authority = authority
        self.plan = plan
        self.by_id = validate(plan)
        if Path(run_dir).is_symlink():
            raise ValueError("Run directory cannot be a symlink")
        self.run = Path(run_dir).resolve()
        self.run.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.run.is_symlink() or self.run.stat().st_mode & 0o077:
            raise ValueError("Run directory must be private (0700)")
        self.lock = (self.run / "lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.lock.close()
            raise
        self.mutex = threading.RLock()
        self.runtime_lock = threading.Lock()
        self.runtime_busy = []
        self.cancelled = threading.Event()
        self.active_processes = set()
        self.probe_providers = set(probe_providers)
        self.source = Path(plan["source"]).resolve()
        if not self.source.is_dir() or overlap(str(self.source), str(self.run)):
            self.lock.close()
            raise ValueError("Run directory must be separate from source")
        path = self.run / "state.json"
        self.state = json.loads(path.read_text()) if path.exists() else {
            "plan_hash": digest(plan), "status": "running", "started_at": now(),
            "blocks": {k: {"round": 1, "phase": "prepare", "status": "pending"} for k in self.by_id},
            "integration": {"phase": "prepare", "status": "pending"}}
        if self.state["plan_hash"] != digest(plan):
            self.lock.close()
            raise ValueError("Plan changed; preserve state and use a new delivery id")
        if not resume and any(s["status"] in ("running", "blocked") for s in list(self.state["blocks"].values()) + [self.state["integration"]]):
            self.lock.close()
            raise Blocked("Inspect last attempts/workspaces; --resume continues the same phase/round")
        if resume:
            ensure_no_live_attempts(self.run)
            for capacity in self.state.get("provider_capacity", {}).values():
                if capacity.get("status") == "probe_running":
                    capacity.update(status="rejected", last_probe="interrupted; explicit probe still required")
        atomic(self.run / "plan.json", plan)
        self.persist()

    def persist(self):
        with self.mutex:
            self.state["updated_at"] = now()
            atomic(self.run / "state.json", self.state)

    def update(self, record, **fields):
        with self.mutex:
            record.update(fields)
            self.persist()

    def git(self, work, *args):
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(self.run), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                                 "-c", "user.name=Delivery Controller", "-c", "user.email=delivery@example.invalid", *args],
                                cwd=work, env=env, text=True, capture_output=True, timeout=90, check=False)
        if result.returncode:
            raise Blocked("Local Git operation failed: " + result.stderr[:300])
        return result.stdout.strip()

    @contextlib.contextmanager
    def runtime_lease(self, role):
        mounts = [(str(Path(m["source"]).resolve()), m.get("write", False)) for m in role.get("runtime_mounts", [])]
        # Shared readers may overlap; any writer excludes readers and writers.
        while True:
            with self.runtime_lock:
                if not any(overlap(a, b) and (aw or bw) for a, aw in mounts for b, bw in self.runtime_busy):
                    self.runtime_busy.extend(mounts)
                    break
            time.sleep(0.05)
        try:
            yield
        finally:
            with self.runtime_lock:
                for mount in mounts:
                    self.runtime_busy.remove(mount)

    def sandbox(self, workspace, writable, role=None):
        args = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc", "--unshare-uts"]
        # An empty root, rather than exposing all host files read-only.
        for path in ("/usr", "/bin", "/lib", "/lib64"):
            if Path(path).exists():
                args += ["--ro-bind", path, path]
        args += ["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--dir", "/home/agent"]
        for path in ("/etc/ssl", "/etc/resolv.conf", "/etc/hosts"):
            if Path(path).exists():
                args += ["--ro-bind", path, path]
        args += ["--bind" if writable else "--ro-bind", str(workspace), str(workspace)]
        if writable:
            args += ["--ro-bind", str(workspace / ".git"), str(workspace / ".git")]
        if role is None:
            args += ["--unshare-net"]
        else:
            for mount in role.get("runtime_mounts", []):
                args += ["--bind" if mount.get("write", False) else "--ro-bind", mount["source"], mount["target"]]
        return args + ["--chdir", str(workspace), "--"]

    def execute(self, block_id, name, workspace, argv, prompt=None, role=None, writable=False, timeout=300, probing=False):
        folder = self.run / "attempts" / block_id
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        number = 1
        while (folder / f"{name}-{number}.json").exists():
            number += 1
        stem = folder / f"{name}-{number}"
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home/agent", "LANG": "C.UTF-8",
               "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "NO_COLOR": "1",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        meta = {"argv": argv, "started_at": now(), "status": "starting", "session": f"{block_id}/{name}/{number}",
                "workspace": str(workspace), "role": {k: role[k] for k in ("identity", "provider", "model", "effort")} if role else None}
        atomic(stem.with_suffix(".json"), meta)
        if prompt:
            stem.with_suffix(".prompt.txt").write_text(prompt)
        with self.runtime_lease(role or {}):
            with stem.with_suffix(".stdout").open("w") as out, stem.with_suffix(".stderr").open("w") as err:
                with self.mutex:
                    if self.cancelled.is_set():
                        raise Blocked("Controller interrupted; resume the pending phase")
                    # Publish rejections and dispatch under the same lock.
                    if role:
                        capacity = self.state.get("provider_capacity", {}).get(role["provider"], {})
                        if capacity.get("status") == "rejected" or (capacity.get("status") == "probe_running" and not probing):
                            raise Blocked("Provider rejected while call waited; no process dispatched")
                    ticket = None
                    if self.authority is not None:
                        # External grant AFTER the runtime lease and the local gates, under
                        # the dispatch mutex, immediately before Popen. Refusal keeps phase/round.
                        try:
                            ticket = self.authority.before_dispatch(self, block_id, name, role, writable)
                        except Blocked:
                            meta.update(status="refused", ended_at=now())
                            atomic(stem.with_suffix(".json"), meta)
                            raise
                    process = subprocess.Popen(self.sandbox(workspace, writable, role) + argv, cwd=workspace, env=env,
                                               stdin=subprocess.PIPE if prompt else subprocess.DEVNULL,
                                               stdout=out, stderr=err, start_new_session=True)
                    self.active_processes.add(process)
                meta.update(status="running", pid=process.pid)
                atomic(stem.with_suffix(".json"), meta)
                try:
                    process.communicate(prompt.encode() if prompt else None, timeout=timeout)
                    code = process.returncode
                except (subprocess.TimeoutExpired, KeyboardInterrupt, OSError):
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                    meta.update(status="interrupted", ended_at=now(), exit_code=process.returncode)
                    atomic(stem.with_suffix(".json"), meta)
                    raise Blocked("Attempt interrupted/timed out; inspect before resume")
                finally:
                    with self.mutex:
                        self.active_processes.discard(process)
                if self.cancelled.is_set():
                    meta.update(status="interrupted", ended_at=now(), exit_code=code)
                    atomic(stem.with_suffix(".json"), meta)
                    raise Blocked("Controller interrupted; recheck the same phase")
            if role:
                report = provider_result(code, stem.with_suffix(".stdout").read_text())
                if self.authority is not None:
                    # Live structured quota, published before the runtime lease is released
                    # and before any other phase can be dispatched.
                    with self.mutex:
                        # The artifact name is the identity of any local rejection record.
                        self.authority.after_result(ticket, role, report, str(stem) + ".provider.json")
                if report["quota_rejected"]:
                    exc = CapacityBlocked(role, report, str(stem) + ".provider.json")
                    with self.mutex:
                        self.state.setdefault("provider_capacity", {})[role["provider"]] = dict(exc.observation, status="rejected")
                        self.persist()
        meta.update(status="finished", ended_at=now(), exit_code=code)
        atomic(stem.with_suffix(".json"), meta)
        stderr = stem.with_suffix(".stderr").read_text()
        if code == 125 or (code and stderr.startswith("bwrap:")):
            raise Blocked("Infrastructure prevented execution: " + str(stem))
        return code, stem.with_suffix(".stdout").read_text(), str(stem)

    def compose(self, key, dependencies):
        workspace = self.run / "workspaces" / key
        if workspace.exists():
            raise Blocked("Uncheckpointed prepare workspace exists; preserve/inspect it before retry")
        workspace.parent.mkdir(mode=0o700, exist_ok=True)
        self.git(self.run, "clone", "--no-hardlinks", "--no-checkout", str(self.source), str(workspace))
        self.git(workspace, "remote", "remove", "origin")
        self.git(workspace, "checkout", "--detach", self.plan["base"])
        # Topological order; each block checkpoint contains only its own delta.
        remaining = set(dependencies)
        while remaining:
            ready = sorted(k for k in remaining if not (set(self.by_id[k].get("deps", [])) & remaining))
            for dep in ready:
                dep_workspace = self.run / "workspaces" / dep
                sha = self.state["blocks"][dep]["delivery_commit"]
                self.git(workspace, "fetch", str(dep_workspace), sha)
                self.git(workspace, "cherry-pick", "FETCH_HEAD")
                remaining.remove(dep)
        return workspace

    def verify(self, key, block, workspace, label):
        result = {}
        for check in block["verifiers"]:
            code, _, artifact = self.execute(key, label + "-" + check["id"], workspace, check["argv"], timeout=check.get("timeout", 300))
            result[check["id"]] = {"exit_code": code, "artifact": artifact}
        return result

    def role_call(self, key, role, workspace, prompt, writable, name):
        provider = role["provider"]
        probing = False
        with self.mutex:
            capacity = self.state.setdefault("provider_capacity", {}).get(provider, {})
            if capacity.get("status") in ("rejected", "probe_running"):
                if capacity["status"] == "probe_running" or provider not in self.probe_providers:
                    raise Blocked("Provider capacity blocked; explicit --probe-provider required after inspection")
                resets = [r for q in capacity.get("quotas", []) if q["status"] == "rejected"
                          for r in q["windows"].values()]
                if any(r is not None and r > time.time() for r in resets):
                    raise Blocked("Provider-reported reset has not arrived; no probe dispatched")
                # A reset permits a probe, never an inference of free capacity.
                self.probe_providers.remove(provider)
                capacity["status"] = "probe_running"
                probing = True
                self.persist()
        try:
            return self.complete_role_call(key, role, workspace, prompt, writable, name, probing)
        finally:
            if probing:
                with self.mutex:
                    capacity = self.state["provider_capacity"][provider]
                    if capacity["status"] == "probe_running":
                        capacity.update(status="rejected", last_probe="failed or interrupted; explicit probe still required")
                        self.persist()

    def complete_role_call(self, key, role, workspace, prompt, writable, name, probing):
        provider = role["provider"]
        values = {"model": role["model"], "effort": role["effort"], "workspace": str(workspace)}
        argv = [re.sub(r"\{(model|effort|workspace)\}", lambda m: values[m[1]], a) for a in role["argv"]]
        code, text, artifact = self.execute(key, name, workspace, argv, prompt, role, writable, role.get("timeout", 900), probing)
        report = provider_result(code, text)
        atomic(Path(artifact + ".provider.json"), {k: report[k] for k in ("ok", "quota_rejected", "quotas")})
        if report["quota_rejected"]:
            exc = CapacityBlocked(role, report, artifact + ".provider.json")
            with self.mutex:
                self.state["provider_capacity"][provider] = dict(exc.observation, status="rejected")
                self.persist()
            raise exc
        if writable and not report["ok"]:
            raise Blocked("Developer did not complete successfully: " + artifact)
        structured = any(e.get("type") in ("result", "turn.completed", "turn.failed", "error") for e in events(text))
        if not writable and (code or (structured and not report["ok"])):
            raise Blocked("Reviewer process failed: " + artifact)
        if probing:
            with self.mutex:
                capacity = self.state["provider_capacity"][provider]
                if capacity["status"] == "probe_running":
                    capacity.update(status="last_attempt_succeeded", artifact=artifact, received_at=now())
                    self.persist()
        return text, artifact

    def checkpoint(self, block, workspace, base, round_number):
        # Include ignored files: a hidden side effect is still outside ownership.
        tracked = self.git(workspace, "diff", "--name-only", "--no-renames", "-z", base).split("\0")
        untracked = self.git(workspace, "ls-files", "--others", "-z").split("\0")
        changed = {p for p in tracked + untracked if p}
        if not changed:
            raise Blocked("No implementation delta")
        for path in changed:
            if not safe_path(path) or not any(path == p or path.startswith(p + "/") for p in block["paths"]):
                raise Blocked("Ownership exceeded: " + path)
            candidate = workspace / path
            if candidate.is_symlink() or (candidate.exists() and workspace not in candidate.resolve().parents):
                raise Blocked("Changed symlink/escaped path: " + path)
        self.git(workspace, "add", "--all")
        if self.git(workspace, "diff", "--cached", "--name-only"):
            self.git(workspace, "commit", "-m", f"checkpoint {block['id']} round {round_number}")
        return self.git(workspace, "rev-parse", "HEAD")

    def review(self, key, block, workspace, role, checks, base, depth="high"):
        sha = self.git(workspace, "rev-parse", "HEAD")
        evidence = {}
        for check_id, check in checks.items():
            stem = Path(check["artifact"])
            meta = json.loads(stem.with_suffix(".json").read_text())
            evidence[check_id] = {"exit_code": check["exit_code"], "argv": meta["argv"]}
            for suffix in ("stdout", "stderr"):
                content = stem.with_suffix("." + suffix).read_bytes()
                evidence[check_id][suffix + "_sha256"] = hashlib.sha256(content).hexdigest()
                evidence[check_id][suffix + "_tail"] = content[-4000:].decode(errors="replace")
        focus = ["correctness and scope"]
        if RISK[depth] >= RISK["medium"]:
            focus += ["negative cases and regression assertions", "interface contracts and real integration"]
        if depth == "high":
            focus += ["security boundaries and abuse cases", "restart, partial failure, concurrency and recovery"]
        prompt = json.dumps({"role": "independent reviewer; read-only; fresh session; do not delegate",
                             "mission": block.get("mission", "Review the complete composed delivery"),
                             "base": base, "checkpoint": sha, "acceptance": block["acceptance"],
                             "risk": block.get("risk", "highest risk of component blocks"), "review_depth": depth,
                             "review_focus": focus, "verification_evidence": evidence, "verifiers": block["verifiers"],
                             "instructions": "Read files, AGENTS.md if present and diff. Check real integration, security and missing cases. Return ONLY JSON: verdict approve|changes_requested|blocked, findings string[], criteria {criterion_id: pass|fail}. No external actions. A missing prerequisite means blocked."})
        text, artifact = self.role_call(key, role, workspace, prompt, False, "review")
        review = review_payload(text)
        passed = approved(review, block["acceptance"])
        atomic(self.run / f"{key}-review.json", {"checkpoint": sha, "checks": checks, "review": review, "artifact": artifact})
        return passed and all(c["exit_code"] == 0 for c in checks.values()), review

    def clean_checkpoint(self, workspace, sha):
        if (self.git(workspace, "rev-parse", "HEAD") != sha or
                self.git(workspace, "status", "--porcelain", "--untracked-files=all") or
                self.git(workspace, "ls-files", "--others")):
            raise Blocked("Workspace changed after checkpoint")

    def block(self, key):
        block = self.by_id[key]
        status = self.state["blocks"][key]
        workspace = self.run / "workspaces" / key
        try:
            self.update(status, status="running", error=None)
            if status["phase"] == "prepare":
                workspace = self.compose(key, ancestors(block, self.by_id))
                base = self.git(workspace, "rev-parse", "HEAD")
                self.update(status, phase="baseline", base=base)
            if status["phase"] == "baseline":
                baseline = self.verify(key, {"verifiers": block.get("baseline_verifiers", block["verifiers"])}, workspace, "baseline")
                if any(c["exit_code"] for c in baseline.values()):
                    raise Blocked("Baseline failed; repair infrastructure/contract, not a correction round")
                self.update(status, phase="develop", baseline=baseline)
            while status["round"] <= MAX_ROUNDS:
                r = status["round"]
                profile = selected_profile(block, r)
                if status["phase"] == "develop":
                    self.update(status, profile=profile, selection_evidence={"risk": block["risk"], "rejected_rounds": r - 1})
                    prompt = json.dumps({"mission": block["mission"], "acceptance": block["acceptance"],
                                         "allowed_paths": block["paths"], "round": r, "max_rounds": MAX_ROUNDS,
                                         "feedback": status.get("review"), "verifiers": block["verifiers"],
                                         "constraints": "Only authorized files. No git writes, delegates, services, installations, migrations, production/staging, purchases, alternate accounts or external mutations. Network only for provider inference. Save progress on disk. Continue autonomously within scope; report blockers honestly."})
                    self.role_call(key, profile["developer"], workspace, prompt, True, f"develop-r{r}")
                    self.update(status, phase="checkpoint")
                if status["phase"] == "checkpoint":
                    sha = self.checkpoint(block, workspace, status["base"], r)
                    self.update(status, phase="verify", checkpoint=sha)
                if status["phase"] == "verify":
                    self.clean_checkpoint(workspace, status["checkpoint"])
                    checks = self.verify(key, block, workspace, f"r{r}")
                    self.update(status, phase="review", checks=checks)
                if status["phase"] == "review":
                    self.clean_checkpoint(workspace, status["checkpoint"])
                    ok, review = self.review(key, block, workspace, profile["reviewer"], status["checks"], status["base"], profile["review_depth"])
                    if ok:
                        delivery_commit = self.git(workspace, "commit-tree", "HEAD^{tree}", "-p", status["base"],
                                                   "-m", f"accepted delta {key}, {r} rounds")
                        self.update(status, status="technical_approved", phase="done", review=review, technical_at=now(),
                                    delivery_commit=delivery_commit)
                        return
                    if r == MAX_ROUNDS:
                        self.update(status, status="max_rounds_reached", phase="done", review=review)
                        return
                    self.update(status, round=r + 1, phase="develop", review=review)
        except CapacityBlocked as exc:
            self.update(status, status="blocked", error=str(exc), capacity=exc.observation)
        except Exception as exc:  # noqa: BLE001 -- persist unexpected worker failures; never approve them
            self.update(status, status="blocked", error=str(exc))

    def integrate_candidate(self):
        status = self.state["integration"]
        block = self.plan["integration"]
        workspace = self.run / "workspaces/integration"
        try:
            self.update(status, status="running", error=None)
            if status["phase"] == "prepare":
                workspace = self.compose("integration", set(self.by_id))
                self.update(status, phase="verify", checkpoint=self.git(workspace, "rev-parse", "HEAD"))
            if status["phase"] == "verify":
                self.clean_checkpoint(workspace, status["checkpoint"])
                checks = self.verify("integration", block, workspace, "candidate")
                self.update(status, phase="review", checks=checks)
            if status["phase"] == "review":
                self.clean_checkpoint(workspace, status["checkpoint"])
                ok, review = self.review("integration", block, workspace, block["reviewer"], status["checks"], self.plan["base"], block.get("review_depth", "high"))
                if not ok:
                    raise Blocked("Composed delivery rejected; preserve exhausted rounds, obtain a revised human scope")
                self.update(status, status="technical_approved", phase="done", review=review)
            atomic(self.run / "acceptance-packet.json", {"plan_hash": digest(self.plan), "base": self.plan["base"],
                   "candidate": status["checkpoint"], "workspace": str(workspace), "human_approval": "pending",
                   "checks": status["checks"], "review": status["review"],
                   "limitations": "No merge, push, deployment or human acceptance executed. Review private logs before sharing."})
            self.state["status"] = "awaiting_human_approval"
            self.persist()
        except Exception as exc:  # noqa: BLE001 -- final gate fails closed and retains phase
            self.update(status, status="blocked", error=str(exc))
            self.state["status"] = "blocked"
            self.persist()

    def execute_plan(self):
        if self.state["status"] == "awaiting_human_approval":
            return self.state
        # No scheduler or retries. One dispatch per block per invocation.
        attempted = set()
        running = {}
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=self.plan.get("max_workers", 1))
        try:
            while True:
                ready = [k for k, b in self.by_id.items() if k not in attempted and
                         self.state["blocks"][k]["status"] not in ("technical_approved", "max_rounds_reached") and
                         all(self.state["blocks"][d]["status"] == "technical_approved" for d in b.get("deps", []))]
                for key in ready[:self.plan.get("max_workers", 1) - len(running)]:
                    attempted.add(key)
                    running[pool.submit(self.block, key)] = key
                if not running:
                    break
                done, _ = concurrent.futures.wait(running, return_when=concurrent.futures.FIRST_COMPLETED)
                for future in done:
                    future.result()
                    del running[future]
        except BaseException:
            self.cancelled.set()
            with self.mutex:
                for process in self.active_processes:
                    if process.poll() is None:
                        try:
                            os.killpg(process.pid, signal.SIGTERM)
                        except ProcessLookupError:
                            pass
            self.state["status"] = "interrupted"
            raise
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            self.persist()
        if all(s["status"] == "technical_approved" for s in self.state["blocks"].values()):
            self.integrate_candidate()
        else:
            self.state["status"] = "blocked"
            self.persist()
        return self.state


def ensure_no_live_attempts(run):
    for path in Path(run).glob("attempts/*/*.json"):
        meta = json.loads(path.read_text())
        if meta.get("status") == "running" and isinstance(meta.get("pid"), int):
            try:
                os.kill(meta["pid"], 0)
            except ProcessLookupError:
                continue
            raise Blocked("Previous PID still exists; inspect process identity before resume")


def cli(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delivery-plan", required=True)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--probe-provider", action="append", default=[], help="Explicit one-shot probe on resume; never assumes reset means available")
    args = parser.parse_args(argv)
    os.umask(0o077)
    plan = json.loads(Path(args.delivery_plan).read_text())
    validate(plan)
    if args.validate_only:
        print("Valid plan; no agents executed")
        return 0
    ensure_no_live_attempts(args.run_dir)
    if args.probe_provider and not args.resume:
        parser.error("--probe-provider requires --resume and inspection of previous attempts")
    controller = Controller(plan, args.run_dir, args.resume, args.probe_provider)
    def interrupt(_signum, _frame):
        raise KeyboardInterrupt
    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        state = controller.execute_plan()
        print(json.dumps({"status": state["status"], "run_dir": str(controller.run)}))
        return 0 if state["status"] == "awaiting_human_approval" else 2
    finally:
        signal.signal(signal.SIGTERM, previous)
        controller.lock.close()


if __name__ == "__main__":
    raise SystemExit(cli())
