#!/usr/bin/env python3
"""Exercise the real Forge Chat gateway, controller and Claude/Codex worker processes.

The conversation ledger and director reply are local fixtures. The selected
CLI workers are real and run inside the configured Bubblewrap namespace.
Set FORGE_POOL_BROWSER=1 to submit the missions with Chromium via Playwright.
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from unittest.mock import patch

APP = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(APP))
import forge_chat  # noqa: E402
from forge_link import Controller, Store, digest  # noqa: E402
from github_conversation_store import GitHubStore  # noqa: E402
from multi_agent_processor import Runner  # noqa: E402
from scripts.register_worker_pool import register  # noqa: E402

REPOS = ("example-test/alpha", "example-test/beta")
CASES = {
    "alpha": (REPOS[0], "claude", 25),
    "beta": (REPOS[1], "claude", 25),
    "gamma": (REPOS[0], "claude", 0),
    "delta": (REPOS[1], "codex", 4),
}


def git(work, *argv):
    subprocess.run(["git", *argv], cwd=work, check=True, capture_output=True, text=True)


def seed_checkout(root, repo, mission):
    digest = hashlib.sha256((repo + "\0" + mission).encode()).hexdigest()[:16]
    work = root / "projects" / repo / digest
    work.mkdir(parents=True)
    git(work, "init", "-q", "-b", "agent-work/forge-" + digest)
    git(work, "config", "user.name", "Forge Link E2E")
    git(work, "config", "user.email", "e2e@example.invalid")
    git(work, "remote", "add", "origin", f"https://github.com/{repo}")
    (work / "README.md").write_text(f"# {repo}\n")
    git(work, "add", "README.md")
    git(work, "commit", "-q", "-m", "seed")
    return work


def launch_server(stack, server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    stack.callback(thread.join, 5)
    stack.callback(server.server_close)
    stack.callback(server.shutdown)
    return f"http://127.0.0.1:{server.server_port}"


def launch_worker(stack, path):
    process = subprocess.Popen([sys.executable, str(APP / "forge_link.py"), "worker", "--config", str(path)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop():
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    stack.callback(stop)


def fixture_director(stack, store):
    """Deterministic director to exercise the actual delegation and admission routes."""
    profile = "profile:agent.grok"
    node = store.add_node({"name": "e2e-director", "kind": "vps", "grants": [profile]})
    stop = threading.Event()

    def run():
        while not stop.is_set():
            store.heartbeat(node["id"], {"capabilities": [profile], "info": {}})
            job = store.claim(node["id"])["job"]
            if job:
                prompt = job["payload"]["instruction"]
                delegations = []
                if "UNTRUSTED RESULT BEGIN" not in prompt:
                    case = next(name for name in CASES if f"POOL_CASE_{name}" in prompt)
                    repo, agent, seconds = CASES[case]
                    instruction = (
                        f"Run exactly these commands in your current checkout for {repo}: "
                        f"date +%s > start.txt; sleep {seconds}; date +%s > end.txt; "
                        f"echo proof-{case} > proof.txt. Then reply with 'proof-{case}'."
                    )
                    delegations = [{"to": agent, "text": instruction}]
                store.complete(node["id"], job["id"], {"status": "succeeded", "lease": job["lease"],
                               "result": {"data": {"text": json.dumps({"status": "delegate" if delegations else "complete", "summary": "E2E", "delegations": delegations})}}})
            stop.wait(0.15)

    thread = threading.Thread(target=run, name="e2e-director", daemon=True)
    thread.start()
    stack.callback(thread.join, 5)
    stack.callback(stop.set)
    return node["id"]


def client(url, password):
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(path, data=None):
        req = urllib.request.Request(url + "/api/chat/" + path, headers={"Content-Type": "application/json"},
                                    data=json.dumps(data).encode() if data is not None else None)
        with opener.open(req, timeout=10) as response:
            return json.load(response)

    call("login", {"password": password})
    return call


def submit(url, password, call):
    if os.environ.get("FORGE_POOL_BROWSER") == "1":
        check = subprocess.run(["node", str(APP / "tests/e2e/pool_chat_submit.cjs")],
                               input=json.dumps({"url": url, "password": password,
                                                 "cases": {name: values[0] for name, values in CASES.items()}}),
                               text=True, capture_output=True, check=True, timeout=90)
        return json.loads(check.stdout)
    ids = {}
    for name, (repo, _, _) in CASES.items():
        reply = call("missions", {"text": f"POOL_CASE_{name}", "repository": repo, "client_id": "pool-e2e-" + name,
                                  "client_at": datetime.now(timezone.utc).isoformat()})
        ids[name] = reply["mission_id"]
    return ids


def collect(call, ids, paths):
    evidence = {"start_source": "browser" if os.environ.get("FORGE_POOL_BROWSER") == "1" else "Forge Chat HTTP",
                "workers": {}, "third_waited_for_capacity": False}
    deadline = time.monotonic() + 100
    terminal = {"succeeded", "failed", "cancelled", "interrupted"}
    while time.monotonic() < deadline:
        for name, mission in ids.items():
            detail = call("missions/" + mission)
            job = next((item for item in detail["jobs"] if item["role"] == "worker"), None)
            if job:
                evidence["workers"][name] = job
            if name == "gamma" and job and job.get("wait_reason") == "capacity":
                evidence["third_waited_for_capacity"] = True
        if len(evidence["workers"]) == len(ids) and all(job["status"] in terminal for job in evidence["workers"].values()):
            break
        time.sleep(0.5)
    evidence["cli_intervals"] = {}
    for name, path in paths.items():
        if (path / "end.txt").exists() and (path / "proof.txt").exists():
            evidence["cli_intervals"][name] = {"start": int((path / "start.txt").read_text()),
                                                "end": int((path / "end.txt").read_text()),
                                                "proof": (path / "proof.txt").read_text().strip()}
    a, b = [evidence["cli_intervals"].get(name) for name in ("alpha", "beta")]
    evidence["claude_overlap_seconds"] = min(a["end"], b["end"]) - max(a["start"], b["start"]) if a and b else None
    return evidence


def main():
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="forge-chat-pool-")))
        (root / "data").mkdir()
        (root / "app").symlink_to(APP)
        admin, password = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        stack.enter_context(patch.dict(os.environ, {
            "FORGE_GITHUB_REPOSITORY": "example-test/audit", "FORGE_GITHUB_BRANCH": "e2e",
            "FORGE_GITHUB_TOKEN": "fixture-only", "FORGE_AGENT_REPOSITORIES": ",".join(REPOS),
            "FORGE_AGENT_DIRECTOR": "grok", "FORGE_AGENT_AUTONOMOUS": "1", "FORGE_AGENT_ACCESS": "full",
            "FORGE_AGENT_TARGET_CLAUDE": "auto", "FORGE_AGENT_TARGET_CODEX": "auto", "FORGE_PROVIDER_LIMITS": "claude=2,codex=1",
            "FORGE_AGENT_SECRET_GROK": "fixture-grok-secret", "FORGE_AGENT_SECRET_CLAUDE": "fixture-claude-secret",
            "FORGE_AGENT_SECRET_CODEX": "fixture-codex-secret",
        }))
        stack.enter_context(patch.object(GitHubStore, "append", return_value=True))
        stack.enter_context(patch("multi_agent_views.verify_artifacts", side_effect=lambda artifacts, *_: artifacts))
        store = Store(root / "data" / "forge.sqlite3")
        controller = Controller(("127.0.0.1", 0), store, {"url": "", "admin_hash": digest(admin)})
        controller_url = launch_server(stack, controller)
        controller.config["url"] = controller_url
        os.environ["FORGE_AGENT_TARGET_GROK"] = fixture_director(stack, store)
        for name in register(root, str(controller.server_port), {"claude": 2, "codex": 1}, ",".join(REPOS), ""):
            launch_worker(stack, root / "workers" / f"{name}.json")

        gateway = forge_chat.Gateway(("127.0.0.1", 0), forge_chat.Controller(controller_url, admin),
                                     forge_chat.hash_password(password), forge_chat.Sessions(root / "sessions.json"))
        url = launch_server(stack, gateway)
        call = client(url, password)
        ids = submit(url, password, call)
        paths = {name: seed_checkout(root, CASES[name][0], mission) for name, mission in ids.items()}
        processor = Runner(store, os.environ, interval=0.4)
        processor.start()
        stack.callback(processor.join, 5)
        stack.callback(processor.stop_event.set)
        evidence = collect(call, ids, paths)
        with store.db() as db:
            for name, job in evidence["workers"].items():
                row = db.execute("SELECT assigned,result FROM jobs WHERE id=?", (job["id"],)).fetchone()
                job["node"] = row["assigned"]
                data = (json.loads(row["result"] or "{}") or {}).get("data") or {}
                job["quota"] = data.get("quota") is True
                if data.get("error"):
                    job["provider_error"] = data["error"][:180]
        jobs = evidence["workers"]
        evidence["pass"] = (
            len(jobs) == len(CASES) and all(job["status"] == "succeeded" for job in jobs.values())
            and all(evidence["cli_intervals"].get(name, {}).get("proof") == f"proof-{name}" for name in CASES)
            and jobs["alpha"]["node"] != jobs["beta"]["node"] and (evidence["claude_overlap_seconds"] or 0) > 5
            and evidence["third_waited_for_capacity"]
            and jobs["gamma"]["started"] >= min(jobs["alpha"]["finished"], jobs["beta"]["finished"])
        )
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return 0 if evidence["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
