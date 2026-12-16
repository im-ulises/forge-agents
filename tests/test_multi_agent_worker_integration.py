"""Controller + real Worker + real agent_runner + processor, with fake provider CLIs.

Everything between the owner's command and the GitHub document is real code;
only the three provider binaries and GitHub's transport are stand-ins.
"""
import json
import os
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from forge_link import Controller, Store, Worker, digest
from multi_agent_conversations import append_message
from multi_agent_processor import process_once

RUNNER = Path(__file__).resolve().parent.parent / "scripts" / "agent_runner.py"
ENV = {
    "FORGE_AGENT_AUTONOMOUS": "1",
    "FORGE_AGENT_DIRECTOR": "claude",
    "FORGE_AGENT_SECRET_CLAUDE": "claude-secret-0001",
    "FORGE_AGENT_SECRET_CODEX": "codex-secret-0002",
}


class FakeGitHub:
    token = "ghp_faketokenfaketokenfaketoken1"
    document = None

    def append(self, message):
        self.document, added = append_message(self.document, message)
        return added


class WorkerIntegration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "db.sqlite")
        self.server = Controller(("127.0.0.1", 0), self.store, {"url": "", "admin_hash": digest("test-admin")})
        self.url = "http://127.0.0.1:" + str(self.server.server_port)
        self.server.config["url"] = self.url
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.worker.stop.set()
        self.thread.join(timeout=20)
        self.server.shutdown()
        self.server.server_close()
        self.temp.cleanup()

    def fake_cli(self, name, source):
        path = self.root / name
        path.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(source))
        path.chmod(0o755)
        return str(path)

    def test_claude_director_to_codex_executor(self):
        self.round_trip("codex", "Codex")

    def test_claude_director_to_sonnet_executor(self):
        self.round_trip("claude-worker", "Sonnet")

    def round_trip(self, recipient, label):
        claude = self.fake_cli("claude", f"""
            import json, sys
            prompt = sys.stdin.read()
            if "You are 'claude-worker', working for director" in prompt:
                assert sys.argv[sys.argv.index("--model") + 1] == "sonnet"
                assert prompt.endswith("DELEGATED TASK:\\nCount the tests.")
                answer = "There are 42 tests."
            elif "UNTRUSTED RESULT" in prompt:
                answer = json.dumps(dict(status="complete", summary="{label} confirms: " + ("42 tests" if "42 tests" in prompt else "?"), delegations=[]))
            else:
                answer = json.dumps(dict(status="delegate", summary="Proposing a task", delegations=[dict(to="{recipient}", text="Count the tests.")]))
            print(json.dumps(dict(result=answer, is_error=False)))
        """)
        codex = self.fake_cli("codex", """
            import sys
            open(sys.argv[sys.argv.index("-o") + 1], "w").write("There are 42 tests.")
        """)
        profiles = [f"profile:agent.{n}" for n in ("claude", "codex")]
        node = self.store.add_node({"name": "agents", "kind": "vps", "grants": profiles})
        argv = lambda provider, binary: [sys.executable, str(RUNNER), provider, "--bin", binary, "--workdir", str(self.root)]
        self.worker = Worker({"url": self.url, "node_id": node["id"], "token": node["token"], "name": "agents",
                              "work_dir": "work", "profiles": {
                                  "agent.claude": {"argv": argv("claude", claude)},
                                  "agent.codex": {"argv": argv("codex", codex)}}}, self.root)
        self.assertEqual(sorted(c for c in self.worker.capabilities if c.startswith("profile:")), profiles)
        self.thread = threading.Thread(target=self.worker.run, daemon=True)
        self.thread.start()

        env = dict(ENV, FORGE_AGENT_TARGET_CLAUDE=node["id"], FORGE_AGENT_TARGET_CODEX=node["id"],
                   FORGE_AGENT_SECRET_CLAUDE_WORKER="sonnet-secret-0003", FORGE_AGENT_TARGET_CLAUDE_WORKER=node["id"])
        github = FakeGitHub()
        message = {"id": "owner-cmd-0001", "at": "2026-11-17T09:00:00Z", "author": "owner", "to": ["claude"],
                   "mission_id": "m-int", "kind": "command", "text": f"Have {label} count the tests."}
        request = urllib.request.Request(self.url + "/api/multi-agent/owner-command", json.dumps({"message": message}).encode(),
                                         {"Content-Type": "application/json", "Authorization": "Bearer test-admin"})
        with patch.dict(os.environ, dict(env, FORGE_GITHUB_TOKEN="x", FORGE_GITHUB_REPOSITORY="a/b", FORGE_GITHUB_BRANCH="t")), \
                patch("github_conversation_store.GitHubStore.append", lambda s, m: github.append(m)):
            with urllib.request.urlopen(request, timeout=5) as response:
                self.assertEqual(json.load(response), {"queued": 1})

        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and f"{label} confirms" not in (github.document or ""):
            process_once(self.store, env, github, log=lambda text: None)
            time.sleep(0.5)
        self.assertIn("There are 42 tests.", github.document)
        self.assertIn(f"{label} confirms: 42 tests", github.document)
        with self.store.db() as db:
            jobs = db.execute("SELECT type, status, json_extract(payload, '$.agent') AS agent FROM jobs ORDER BY created").fetchall()
        executor_profile = "profile:agent.claude" if recipient == "claude-worker" else "profile:agent.codex"
        self.assertEqual([(j["type"], j["status"], j["agent"]) for j in jobs],
                         [("profile:agent.claude", "succeeded", "claude"), (executor_profile, "succeeded", recipient),
                          ("profile:agent.claude", "succeeded", "claude")])
        # Further passes change nothing: no duplicate jobs or messages.
        before = github.document
        for _ in range(3):
            process_once(self.store, env, github, log=lambda text: None)
        self.assertEqual(github.document, before)


if __name__ == "__main__":
    unittest.main()
