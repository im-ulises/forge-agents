"""Audit regressions for the Claude Opus -> Sonnet split: manual dispatch keeps the logical identity, and the
Equipo panel binds evidence to the selected identity. No real Claude session is ever started."""
import json
import os
import unittest
from unittest.mock import patch

import agent_catalog
import agent_settings
from forge_link import Store
from github_conversation_store import GitHubStore
from multi_agent_dispatch import identity_of
from multi_agent_identity import verify
from multi_agent_views import agent_config_view
import test_multi_agent_http as base

owner_message = base.owner_message

MANUAL = {"FORGE_AGENT_MANUAL_DISPATCH": "1", "FORGE_AGENT_SECRET_CLAUDE_WORKER": "worker-secret-0002"}


class ManualDispatchIdentityTests(base.HttpTests):
    def setUp(self):
        super().setUp()
        self.node = self.store.add_node({"name": "w", "kind": "vps", "grants": ["profile:agent.claude"]})

    def queue_and_dispatch(self, agent="claude-worker", mission="chat-sonnet", extra=None):
        status, _ = self.call("/api/multi-agent/owner-command", {"message": owner_message(
            id="owner-cmd-" + mission, to=[agent], mission_id=mission)})
        self.assertEqual(status, 202)
        status, body = self.call("/api/multi-agent/dispatch", {"agent": agent, "target": self.node["id"]})
        self.assertEqual(status, 202, body)
        return body["job_id"]

    def claim(self):
        self.store.heartbeat(self.node["id"], {"capabilities": ["profile:agent.claude"], "info": {}})
        return self.store.claim(self.node["id"])["job"]

    def payload(self, job_id):
        with self.store.db() as db:
            return json.loads(db.execute("SELECT payload FROM jobs WHERE id = ?", (job_id,)).fetchone()[0])

    def finish(self, job_id, text="Done."):
        job = self.claim()
        self.assertEqual(job["id"], job_id)
        self.store.complete(self.node["id"], job_id, {"lease": job["lease"], "status": "succeeded", "output": "",
                                                      "result": {"exit_code": 0, "data": {"text": text}}})

    def test_manual_dispatch_persists_the_logical_identity_and_pins_sonnet(self):
        with patch.dict(os.environ, MANUAL):
            job_id = self.queue_and_dispatch()
        payload = self.payload(job_id)
        self.assertEqual((payload["agent"], payload["provider"]), ("claude-worker", "claude"))
        self.assertEqual(payload["agent_config"]["model"], "sonnet")
        self.assertEqual(payload["mission_id"], "chat-sonnet")
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT type FROM jobs WHERE id = ?", (job_id,)).fetchone()[0], "profile:agent.claude")
        self.assertEqual(identity_of({"type": "profile:agent.claude", "payload": payload}), "claude-worker")

    def test_manual_publish_signs_with_the_worker_secret_and_keeps_authorship(self):
        with patch.dict(os.environ, MANUAL):
            self.finish(self.queue_and_dispatch())
            self.appended.clear()
            status, body = self.call("/api/multi-agent/publish-result", {"job_id": self.last_job()})
        self.assertEqual(status, 200, body)
        message = self.appended[-1]
        self.assertEqual((message["author"], message["to"]), ("claude-worker", ["claude"]))
        self.assertTrue(verify(message, self.signature(message), {"claude-worker": MANUAL["FORGE_AGENT_SECRET_CLAUDE_WORKER"]}))

    def signature(self, message):
        from multi_agent_identity import sign
        return sign(message, MANUAL["FORGE_AGENT_SECRET_CLAUDE_WORKER"])

    def last_job(self):
        with self.store.db() as db:
            return db.execute("SELECT id FROM jobs ORDER BY created DESC, rowid DESC").fetchone()[0]

    def test_missing_worker_secret_is_a_409_and_never_falls_back_to_the_directors_secret(self):
        with patch.dict(os.environ, MANUAL):
            self.finish(self.queue_and_dispatch())
            job_id = self.last_job()
        self.appended.clear()
        env = {"FORGE_AGENT_MANUAL_DISPATCH": "1"}
        with patch.dict(os.environ, env), patch.dict(os.environ):
            os.environ.pop("FORGE_AGENT_SECRET_CLAUDE_WORKER", None)
            status, body = self.call("/api/multi-agent/publish-result", {"job_id": job_id})
        self.assertEqual((status, body["error"]), (409, "Agente sin credencial"))
        self.assertEqual(self.appended, [])  # nothing signed with FORGE_AGENT_SECRET_CLAUDE

    def test_legacy_job_without_payload_agent_still_publishes_as_the_provider_identity(self):
        job_id = self.store.enqueue({"type": "profile:agent.claude", "payload": {
            "instruction": "x", "mission_id": "chat-old", "message_id": "message-old-1"}})["id"]
        job = self.claim()
        self.store.complete(self.node["id"], job_id, {"lease": job["lease"], "status": "succeeded", "output": "",
                                                      "result": {"exit_code": 0, "data": {"text": "Old."}}})
        with patch.dict(os.environ, MANUAL):
            status, body = self.call("/api/multi-agent/publish-result", {"job_id": job_id})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.appended[-1]["author"], "claude")

    def test_job_queued_without_identity_but_linked_to_the_worker_is_recovered(self):
        """A job a previous build dispatched manually (no payload.agent) is still attributed through its link."""
        with patch.dict(os.environ, MANUAL):
            job_id = self.queue_and_dispatch()
            with self.store.db() as db:  # what the first split commit stored
                db.execute("UPDATE jobs SET payload = json_remove(payload, '$.agent', '$.provider')")
            self.finish(job_id)
            status, body = self.call("/api/multi-agent/publish-result", {"job_id": job_id})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.appended[-1]["author"], "claude-worker")

    def test_a_link_never_moves_a_job_to_another_provider(self):
        from multi_agent_job_bridge import create_schema, linked_identity
        with self.store.db() as db:
            create_schema(db)
            db.execute("INSERT INTO agent_job_links (message_id, agent, job_id) VALUES ('m', 'codex', 'j1')")
            self.assertEqual(linked_identity(db, {"id": "j1"}, "claude"), "claude")
            self.assertEqual(linked_identity(db, {"id": "unknown"}, "claude"), "claude")

    def test_legacy_manual_dispatch_keeps_the_director_identity_and_no_pin(self):
        with patch.dict(os.environ, MANUAL):
            job_id = self.queue_and_dispatch(agent="claude", mission="chat-opus")
        payload = self.payload(job_id)
        self.assertEqual(payload["agent"], "claude")
        self.assertNotIn("agent_config", payload)  # unchanged: manual legacy dispatch never froze a model

    def test_invalid_manual_targets_are_still_rejected(self):
        with patch.dict(os.environ, MANUAL):
            for agent in ("claude-sonnet", "owner", "../claude", None):
                self.assertEqual(self.call("/api/multi-agent/dispatch", {"agent": agent, "target": self.node["id"]})[0], 400)

    def test_autonomous_mode_still_refuses_manual_dispatch_and_publication_with_409(self):
        env = {**MANUAL, "FORGE_AGENT_AUTONOMOUS": "1"}
        with patch.dict(os.environ, env):
            self.assertEqual(self.call("/api/multi-agent/dispatch", {"agent": "claude-worker", "target": self.node["id"]})[0], 409)
            self.assertEqual(self.call("/api/multi-agent/publish-result", {"job_id": "x"})[0], 409)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)


class EvidenceByIdentityTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "db.sqlite")
        self.node = self.store.add_node({"name": "w", "kind": "vps", "grants": ["profile:agent.claude"]})
        self.catalog = agent_catalog.load()

    def job(self, agent, model, repo="o/r", name=None):
        payload = {"instruction": "x", "repository": repo, **({"agent": agent} if agent else {})}
        job_id = self.store.enqueue({"type": "profile:agent.claude", "payload": payload})["id"]
        self.store.heartbeat(self.node["id"], {"capabilities": ["profile:agent.claude"], "info": {}})
        job = self.store.claim(self.node["id"])["job"]
        data = {"meta": {"model": {"requested": model, "status": "verified", "observed": [model]},
                         "skills": {"enabled": [name or agent or "legacy"]}}}
        self.store.complete(self.node["id"], job_id, {"lease": job["lease"], "status": "succeeded", "output": "",
                                                      "result": {"exit_code": 0, "data": data}})
        return job_id

    def view(self):
        with self.store.db() as db:
            return agent_config_view(db, self.catalog)

    def test_a_sonnet_job_is_not_evidence_for_the_opus_director(self):
        sonnet = self.job("claude-worker", "sonnet")
        view = self.view()
        self.assertEqual(view["latest"]["claude-worker"]["job"], sonnet)
        self.assertNotIn("claude", view["latest"])
        self.assertNotIn("claude", view["repositories"])
        self.assertEqual(view["repositories"]["claude-worker"]["o/r"]["enabled"], ["claude-worker"])

    def test_each_identity_keeps_its_own_latest_job_and_legacy_jobs_stay_with_the_director(self):
        self.job(None, "opus")
        explicit = self.job("claude", "opus", repo="o/other")
        sonnet = self.job("claude-worker", "sonnet")
        view = self.view()
        self.assertEqual(view["latest"]["claude"]["job"], explicit)  # most recent director job
        self.assertEqual(view["latest"]["claude-worker"]["job"], sonnet)
        self.assertEqual(view["repositories"]["claude"]["o/r"]["enabled"], ["legacy"])

    def test_providers_list_their_identities_with_roles_and_pinned_model(self):
        identities = {i["id"]: i for i in self.view()["providers"]["claude"]["identities"]}
        self.assertEqual(identities["claude"]["pinned_model"], None)
        self.assertEqual(identities["claude-worker"], {"id": "claude-worker", "roles": ["worker"], "pinned_model": "sonnet"})
        self.assertEqual([i["id"] for i in self.view()["providers"]["codex"]["identities"]], ["codex"])

    def test_grants_stay_per_repository_and_provider(self):
        with self.store.db() as db:
            agent_settings.set_grants(db, "claude", "o/r", ["review"])
        self.assertEqual(self.view()["grants"], {"claude": {"o/r": ["review"]}})


if __name__ == "__main__":
    unittest.main()
