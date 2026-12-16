"""Owner-only model/effort/skills configuration, and its freezing into dispatched jobs."""
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import agent_catalog
import agent_settings
from forge_link import Controller, Store, digest

PATH = "/api/multi-agent/agent-config"


class AgentConfigHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "db.sqlite")
        env = patch.dict(os.environ, {"FORGE_GITHUB_REPOSITORY": "example-org/forge-link", "FORGE_AGENT_REPOSITORIES": ""})
        env.start()
        self.addCleanup(env.stop)
        config = {"url": "", "admin_hash": digest("test-admin"), "reporter_hash": digest("reporter-token"),
                  "supervisor_hash": digest("supervisor-token"), "activity_hash": digest("activity-token")}
        self.server = Controller(("127.0.0.1", 0), self.store, config)
        self.url = "http://127.0.0.1:" + str(self.server.server_port)
        self.server.config["url"] = self.url
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, data=None, token="test-admin"):
        headers = {"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})}
        request = urllib.request.Request(self.url + PATH, json.dumps(data).encode() if data is not None else None, headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def test_only_the_owner_reads_or_changes_the_configuration(self):
        node = self.store.add_node({"name": "w", "kind": "vps", "grants": ["system.info"]})
        for token in (None, "wrong", "reporter-token", "supervisor-token", "activity-token", node["token"]):
            for body in (None, {"action": "model", "provider": "claude", "model": "opus", "effort": "high"}):
                self.assertEqual(self.call(body, token)[0], 401, (token, body))
        with self.store.db() as db:
            self.assertEqual(agent_settings.get_settings(db), {})

    def test_owner_selects_a_verified_model_and_sees_it_with_evidence_fields(self):
        status, view = self.call({"action": "model", "provider": "claude", "model": "opus", "effort": "high"})
        self.assertEqual(status, 200)
        self.assertEqual((view["settings"]["claude"]["model"], view["settings"]["claude"]["effort"]), ("opus", "high"))
        claude = view["providers"]["claude"]
        self.assertEqual(claude["recommended"], {"model": "opus", "effort": "high"})
        fable = next(m for m in claude["models"] if m["id"] == "fable")
        self.assertEqual(fable["unavailable"], "model_requires_usage_credits")  # paid: shown, never selectable
        self.assertTrue(next(m for m in claude["models"] if m["id"] == "opus")["verified"])
        self.assertIn("claude", view["cli_versions"])

    def test_invalid_selections_are_rejected_and_nothing_is_stored(self):
        for body in ({"action": "model", "provider": "claude", "model": "fable", "effort": "high"},
                     {"action": "model", "provider": "claude", "model": "gpt-6.2-sol"},
                     {"action": "model", "provider": "claude", "model": "opus", "effort": "ultra"},
                     {"action": "model", "provider": "grok", "model": "grok-4.7-high", "effort": "high"},
                     {"action": "model", "provider": "glm", "model": "x"},
                     {"action": "model", "provider": "claude", "model": "opus; rm -rf /"},
                     {"action": "reset-everything"}, {"provider": "claude"}):
            self.assertEqual(self.call(body)[0], 400, body)
        self.assertEqual(self.call()[1]["settings"], {})

    def test_clearing_returns_the_agent_to_the_cli_default(self):
        self.call({"action": "model", "provider": "codex", "model": "gpt-6.2-sol", "effort": "high"})
        status, view = self.call({"action": "model", "provider": "codex", "model": None, "effort": None})
        self.assertEqual((status, view["settings"]), (200, {}))

    def test_skill_grants_are_per_agent_and_repository_and_validated(self):
        ok = {"action": "skills", "provider": "claude", "repository": "example-org/forge-link", "skills": ["repo-check", "repo-check", "b"]}
        status, view = self.call(ok)
        self.assertEqual((status, view["grants"]), (200, {"claude": {"example-org/forge-link": ["b", "repo-check"]}}))
        for body in (dict(ok, skills=["../x"]), dict(ok, skills="all"), dict(ok, repository="another/valid"),
                     dict(ok, provider="grok"), dict(ok, provider="glm"),
                     dict(ok, skills=[f"s{i}" for i in range(33)])):
            self.assertEqual(self.call(body)[0], 400, body)
        self.assertEqual(self.call(dict(ok, skills=[]))[1]["grants"], {})  # revoking is just an empty list


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "db.sqlite")

    def test_directors_never_receive_skills_and_workers_only_their_own_repository_grants(self):
        with self.store.db() as db:
            agent_settings.set_grants(db, "claude", "o/r", ["a"])
            self.assertEqual(agent_settings.resolve(db, "claude", "o/r", "worker")["skills"], ["a"])
            self.assertEqual(agent_settings.resolve(db, "claude", "o/r", "director")["skills"], [])
            self.assertEqual(agent_settings.resolve(db, "claude", "o/other", "worker")["skills"], [])
            self.assertEqual(agent_settings.resolve(db, "codex", "o/r", "worker")["skills"], [])

    def test_dispatch_keeps_the_stored_model_for_runner_validation(self):
        with self.store.db() as db:
            agent_settings.set_settings(db, agent_catalog.load(), "claude", "opus", "high")
            self.assertEqual(agent_settings.resolve(db, "claude", None, "worker")["model"], "opus")


if __name__ == "__main__":
    unittest.main()
