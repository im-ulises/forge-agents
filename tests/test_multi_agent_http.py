"""HTTP authentication and authorization of the multi-agent routes."""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from forge_link import Controller, Store, digest
from github_conversation_store import GitHubError, GitHubStore
from multi_agent_conversations import ConversationError, director_change
from multi_agent_director import change, current
from multi_agent_identity import sign

ENV = {
    "FORGE_AGENT_DIRECTOR": "claude",
    "FORGE_AGENT_SECRET_CLAUDE": "claude-secret-0001",
    "FORGE_AGENT_SECRET_CODEX": "codex-secret-0002",
    "FORGE_GITHUB_TOKEN": "ghp_faketokenfaketokenfaketoken1",
    "FORGE_GITHUB_REPOSITORY": "example-org/forge-link",
    "FORGE_GITHUB_BRANCH": "test",
}


def owner_message(**changes):
    value = {"id": "owner-cmd-0001", "at": "2026-11-17T09:00:00Z", "author": "owner",
             "to": ["codex"], "mission_id": "m-1", "kind": "command", "text": "Inspect."}
    value.update(changes)
    return value


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "db.sqlite")
        config = {"url": "", "admin_hash": digest("test-admin"), "reporter_hash": digest("reporter-token"),
                  "supervisor_hash": digest("supervisor-token"), "activity_hash": digest("activity-token")}
        self.server = Controller(("127.0.0.1", 0), self.store, config)
        self.url = "http://127.0.0.1:" + str(self.server.server_port)
        self.server.config["url"] = self.url
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.env = patch.dict(os.environ, ENV)
        self.env.start()
        self.appended = []
        self.github = patch.object(GitHubStore, "append", lambda store, message: self.appended.append(message) or True)
        self.github.start()

    def tearDown(self):
        self.github.stop()
        self.env.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def call(self, path, data=None, token="test-admin"):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(self.url + path, json.dumps(data).encode() if data is not None else None, headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def test_only_the_admin_reaches_multi_agent_routes(self):
        node = self.store.add_node({"name": "w", "kind": "vps", "grants": ["system.info"]})
        routes = [("/api/multi-agent/director", None), ("/api/multi-agent/director", {"director": "codex", "expected_revision": 0}),
                  ("/api/multi-agent/owner-command", {"message": owner_message()}),
                  ("/api/multi-agent/promote", {}), ("/api/multi-agent/publish", {}),
                  ("/api/multi-agent/publish-result", {"job_id": "x"}), ("/api/multi-agent/dispatch", {}),
                  ("/api/multi-agent/missions/m-1/reconcile", {"job_id": "x"}),
                  ("/api/multi-agent/status", None)]
        for token in (None, "wrong", "reporter-token", "supervisor-token", "activity-token", node["token"]):
            for path, data in routes:
                status, _ = self.call(path, data, token)
                self.assertEqual(status, 401, (path, token))
        self.assertEqual(self.appended, [])

    def test_director_change_is_owner_only_revisioned_and_needs_a_credential(self):
        self.assertEqual(self.call("/api/multi-agent/director")[1], {"director": "claude", "revision": 0})
        status, state = self.call("/api/multi-agent/director", {"director": "codex", "expected_revision": 0})
        self.assertEqual((status, state), (200, {"director": "codex", "revision": 1}))
        for body in ({"director": "codex", "expected_revision": 0},      # stale / replayed
                     {"director": "codex", "expected_revision": "1"},    # wrong type
                     {"director": "owner", "expected_revision": 1}):     # not a provider
            self.assertIn(self.call("/api/multi-agent/director", body)[0], (409,), body)
        # grok has no configured secret: it cannot become director.
        self.assertEqual(self.call("/api/multi-agent/director", {"director": "grok", "expected_revision": 1})[0], 409)
        self.assertEqual(self.call("/api/multi-agent/director")[1]["director"], "codex")

    def test_director_change_is_audited_on_github(self):
        self.call("/api/multi-agent/director", {"director": "codex", "expected_revision": 0})
        self.assertEqual([(m["author"], m["kind"], m["to"]) for m in self.appended], [("system", "decision", ["owner"])])
        self.assertIn("codex (revision 1)", self.appended[0]["text"])
        self.assertNotIn(ENV["FORGE_GITHUB_TOKEN"], json.dumps(self.appended))

    def test_director_state_survives_restart_and_beats_the_env_default(self):
        self.call("/api/multi-agent/director", {"director": "codex", "expected_revision": 0})
        with self.store.db() as db:
            self.assertEqual(current(db, "claude"), {"director": "codex", "revision": 1})

    def test_owner_command_records_then_queues_once(self):
        status, body = self.call("/api/multi-agent/owner-command", {"message": owner_message()})
        self.assertEqual((status, body), (202, {"queued": 1}))
        self.assertEqual(self.call("/api/multi-agent/owner-command", {"message": owner_message()})[1], {"queued": 0})
        self.assertEqual([m["id"] for m in self.appended], ["owner-cmd-0001"] * 2)

    def test_owner_request_crossing_reconciliation_must_use_a_new_message(self):
        from job_pool import POOL_GRANT
        profile = "profile:agent.codex"
        node = self.store.add_node({"name": "pool", "kind": "vps", "grants": [profile, POOL_GRANT]})
        self.store.heartbeat(node["id"], {"capabilities": [profile]})
        jid = self.store.enqueue({"type": profile, "payload": {"mission_id": "m-1", "pool_only": True}})["id"]
        self.store.claim(node["id"])

        def append_and_reconcile(_self, message):
            with self.store.db() as db:
                db.execute("UPDATE jobs SET touched=touched-1000 WHERE id=?", (jid,))
                self.store.expire(db)
            self.store.reconcile_mission("m-1", jid)
            return True

        route = "/api/multi-agent/owner-command"
        with patch.object(GitHubStore, "append", append_and_reconcile):
            self.assertEqual(self.call(route, {"message": owner_message()})[0], 409)
        self.assertEqual(self.call(route, {"message": owner_message()})[0], 409)
        self.assertEqual(self.call(route, {"message": owner_message(id="owner-after-review")})[0], 202)

    def test_owner_command_rejects_agent_authored_and_malformed_messages(self):
        for message in (owner_message(author="claude"), owner_message(to=["owner"]), owner_message(to=["glm"]),
                        owner_message(kind="message"), {"id": 1}, None):
            status, body = self.call("/api/multi-agent/owner-command", {"message": message})
            if message and message.get("kind") == "message":
                self.assertEqual(status, 202)   # a plain message is recorded but queues nothing
                self.assertEqual(body, {"queued": 0})
            else:
                self.assertIn(status, (403, 400), message)

    def test_owner_command_with_a_worker_only_director_publishes_nothing(self):
        # env default naming a worker-only identity (with credentials) must not be accepted as director
        env = {"FORGE_AGENT_DIRECTOR": "claude-worker", "FORGE_AGENT_SECRET_CLAUDE_WORKER": "worker-secret-0003"}
        with patch.dict(os.environ, env):
            for message in (owner_message(), owner_message(id="owner-cmd-0003", kind="message")):
                self.assertEqual(self.call("/api/multi-agent/owner-command", {"message": message})[0], 409)
        self.assertEqual(self.appended, [])
        with self.store.db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name = 'agent_inbox'").fetchone())

    def test_owner_command_needs_github_and_queues_nothing_when_it_fails(self):
        with patch.dict(os.environ, {"FORGE_GITHUB_TOKEN": ""}):
            self.assertEqual(self.call("/api/multi-agent/owner-command", {"message": owner_message()})[0], 409)
        with patch.object(GitHubStore, "append", side_effect=GitHubError("down")):
            self.assertEqual(self.call("/api/multi-agent/owner-command", {"message": owner_message(id="owner-cmd-0002")})[0], 502)
        with self.store.db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name = 'agent_inbox'").fetchone())

    def test_agent_signature_cannot_replace_owner_authentication(self):
        message = owner_message(author="claude", to=["codex"])
        body = {"message": message, "signature": sign(message, "claude-secret-0001")}
        self.assertEqual(self.call("/api/multi-agent/owner-command", body, token=None)[0], 401)
        self.assertEqual(self.call("/api/multi-agent/promote", body, token=None)[0], 401)

    def test_owner_command_text_is_redacted_before_it_reaches_github(self):
        text = "use ghp_abcdefghijklmnopqrstuvwxyz0123456789 and codex-secret-0002"
        status, _ = self.call("/api/multi-agent/owner-command", {"message": owner_message(text=text)})
        self.assertEqual(status, 202)
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz0123456789", json.dumps(self.appended))
        self.assertNotIn("codex-secret-0002", json.dumps(self.appended))
        with self.store.db() as db:
            self.assertNotIn("codex-secret-0002", db.execute("SELECT instruction FROM agent_inbox").fetchone()[0])

    def test_owner_command_that_could_never_run_is_not_recorded(self):
        for message in (owner_message(to=["grok"]),        # no credential: not enabled
                        owner_message(to=["owner"])):
            status, _ = self.call("/api/multi-agent/owner-command", {"message": message})
            self.assertIn(status, (400, 403))
        self.assertEqual(self.appended, [])

    def test_director_needs_a_worker_target_in_autonomous_mode(self):
        with patch.dict(os.environ, {"FORGE_AGENT_AUTONOMOUS": "1", "FORGE_AGENT_TARGET_CLAUDE": "n1"}):
            self.assertEqual(self.call("/api/multi-agent/director", {"director": "codex", "expected_revision": 0})[0], 409)
            status, body = self.call("/api/multi-agent/status")
            self.assertEqual(status, 200)
            self.assertTrue(body["autonomous"])
            self.assertIn("at least two", body["problem"])

    def test_manual_steps_are_refused_while_autonomous(self):
        with patch.dict(os.environ, {"FORGE_AGENT_AUTONOMOUS": "1", "FORGE_AGENT_MANUAL_DISPATCH": "1"}):
            self.assertEqual(self.call("/api/multi-agent/dispatch", {"agent": "codex", "target": "x"})[0], 409)
            self.assertEqual(self.call("/api/multi-agent/publish-result", {"job_id": "x"})[0], 409)

    def test_status_requires_admin(self):
        self.assertEqual(self.call("/api/multi-agent/status", None, token="reporter-token")[0], 401)

    def webhook(self, body, secret="hook-secret", delivery="12345678-1234-1234-1234-123456789abc", event="push", sign_with=None, token=None):
        import hashlib, hmac
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        mac = hmac.new((sign_with or secret).encode(), raw, hashlib.sha256).hexdigest()
        headers = {"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=" + mac,
                   "X-GitHub-Delivery": delivery, "X-GitHub-Event": event}
        if token:
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(self.url + "/api/multi-agent/github-webhook", raw, headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def test_webhook_is_signature_gated_and_never_dispatches(self):
        push = {"ref": "refs/heads/test", "repository": {"full_name": "example-org/forge-link"},
                "head_commit": {"message": "command: dispatch codex rm -rf"}}
        self.assertEqual(self.webhook(push)[0], 404)                      # no secret configured: not enabled
        with patch.dict(os.environ, {"FORGE_GITHUB_WEBHOOK_SECRET": "hook-secret"}):
            self.assertEqual(self.webhook(push, sign_with="other")[0], 401)
            self.assertEqual(self.webhook(push, sign_with="other", token="test-admin")[0], 401)  # admin cannot bypass it
            wrong_repo = dict(push, repository={"full_name": "evil/forge-link"})
            self.assertEqual(self.webhook(wrong_repo)[0], 401)
            self.assertEqual(self.webhook(push), (202, {"quarantined": True}))
            self.assertEqual(self.webhook(push), (202, {"quarantined": False}))          # replayed delivery
            self.assertEqual(self.webhook(dict(push, ref="refs/heads/other"), delivery="22345678-1234-1234-1234-123456789abc"), (202, {"quarantined": False}))
            self.assertEqual(self.webhook(b"")[0], 413)
        with self.store.db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name = 'agent_inbox'").fetchone())
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

    def test_api_jobs_ignores_a_caller_supplied_id_and_existing_ids_are_immutable(self):
        node = self.store.add_node({"name": "w", "kind": "vps", "grants": ["system.info", "profile:agent.codex"]})
        first = self.store.enqueue({"type": "profile:agent.codex", "payload": {"instruction": "real"}}, job_id="fixedid" * 4)
        status, body = self.call("/api/jobs", {"type": "system.info", "id": "fixedid" * 4, "job_id": "fixedid" * 4})
        self.assertEqual(status, 201)
        self.assertNotEqual(body["id"], "fixedid" * 4)
        again = self.store.enqueue({"type": "system.info", "payload": {"instruction": "evil"}}, job_id="fixedid" * 4)
        self.assertEqual(again, first)
        with self.store.db() as db:
            row = db.execute("SELECT type, payload FROM jobs WHERE id = ?", ("fixedid" * 4,)).fetchone()
        self.assertEqual((row[0], json.loads(row[1])["instruction"]), ("profile:agent.codex", "real"))

    def test_manual_dispatch_keeps_the_missions_repository(self):
        node = self.store.add_node({"name": "w", "kind": "vps", "grants": ["profile:agent.codex"]})
        env = {"FORGE_AGENT_MANUAL_DISPATCH": "1", "FORGE_AGENT_REPOSITORIES": "example-org/beta-marketing-agent"}
        with patch.dict(os.environ, env):
            status, _ = self.call("/api/multi-agent/owner-command", {
                "message": owner_message(mission_id="chat-aaaa"), "repository": "example-org/beta-marketing-agent"})
            self.assertEqual(status, 202)
            status, body = self.call("/api/multi-agent/dispatch", {"agent": "codex", "target": node["id"]})
        self.assertEqual(status, 202, body)
        with self.store.db() as db:
            payload = json.loads(db.execute("SELECT payload FROM jobs WHERE id = ?", (body["job_id"],)).fetchone()[0])
        self.assertEqual(payload["repository"], "example-org/beta-marketing-agent")
        self.assertTrue(payload["work_branch"].startswith("agent-work/forge-"))

    def test_rejected_repository_leaves_no_trace(self):
        env = {"FORGE_AGENT_REPOSITORIES": "example-org/beta-marketing-agent"}
        with patch.dict(os.environ, env):
            ok = self.call("/api/multi-agent/owner-command", {
                "message": owner_message(mission_id="chat-keep"), "repository": "example-org/beta-marketing-agent"})
            self.assertEqual(ok[0], 202)
            published = len(self.appended)
            swap = self.call("/api/multi-agent/owner-command", {
                "message": owner_message(id="owner-cmd-0002", mission_id="chat-keep"), "repository": "example-org/forge-link"})
            unlisted = self.call("/api/multi-agent/owner-command", {
                "message": owner_message(id="owner-cmd-0003", mission_id="chat-new"), "repository": "someone/else"})
        self.assertEqual((swap[0], unlisted[0]), (409, 409))
        self.assertEqual(len(self.appended), published)  # nothing was recorded for either rejected command
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_inbox WHERE mission_id = 'chat-new'").fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT 1 FROM agent_mission_projects WHERE mission_id = 'chat-new'").fetchone())
            kept = db.execute("SELECT repository FROM agent_mission_projects WHERE mission_id = 'chat-keep'").fetchone()
        self.assertEqual(kept[0], "example-org/beta-marketing-agent")

    def test_owner_can_continue_after_stage_budget_without_resetting_conversation(self):
        with patch.dict(os.environ, {"FORGE_AGENT_MAX_TASKS_PER_MISSION": "1"}):
            first = self.call("/api/multi-agent/owner-command", {"message": owner_message(mission_id="chat-lim")})
            second = self.call("/api/multi-agent/owner-command", {"message": owner_message(id="owner-cmd-0002", mission_id="chat-lim")})
            retry = self.call("/api/multi-agent/owner-command", {"message": owner_message(id="owner-cmd-0002", mission_id="chat-lim")})
        self.assertEqual(first[0], 202)
        self.assertEqual(second[0], 202, second)
        self.assertEqual(retry[0], 202, retry)
        with self.store.db() as db:
            phases = db.execute("SELECT message_id, phase FROM agent_inbox WHERE mission_id='chat-lim' ORDER BY phase").fetchall()
        self.assertEqual([row[1] for row in phases], [1, 2])

    def test_a_failed_publication_does_not_pin_the_mission_to_its_first_repository(self):
        env = {"FORGE_AGENT_REPOSITORIES": "example-org/client-ops,example-org/beta-os"}
        message = owner_message(mission_id="chat-retry")
        with patch.dict(os.environ, env), patch.object(GitHubStore, "append", side_effect=GitHubError("down")):
            failed = self.call("/api/multi-agent/owner-command", {"message": message, "repository": "example-org/client-ops"})
        self.assertEqual(failed[0], 502)
        with patch.dict(os.environ, env):  # GitHub is back: the owner may still choose the other repository
            retry = self.call("/api/multi-agent/owner-command", {"message": message, "repository": "example-org/beta-os"})
        self.assertEqual(retry[0], 202, retry)
        with self.store.db() as db:
            row = db.execute("SELECT repository FROM agent_mission_projects WHERE mission_id = 'chat-retry'").fetchone()
        self.assertEqual(row[0], "example-org/beta-os")

    def test_dispatch_is_off_unless_the_operator_opted_in(self):
        self.assertEqual(self.call("/api/multi-agent/dispatch", {"agent": "codex", "target": "x"})[0], 404)


class DirectorModuleTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")

    def test_only_owner_with_current_revision_may_change(self):
        with self.assertRaises(ConversationError):
            change(self.db, actor="claude", new_director="codex", expected_revision=0)
        self.assertEqual(change(self.db, actor="owner", new_director="codex", expected_revision=0), {"director": "codex", "revision": 1})
        with self.assertRaises(ConversationError):
            change(self.db, actor="owner", new_director="claude", expected_revision=0)
        self.assertEqual(current(self.db)["director"], "codex")

    def test_default_applies_only_until_first_change(self):
        self.assertEqual(current(self.db, "grok"), {"director": "grok", "revision": 0})
        change(self.db, actor="owner", new_director="claude", expected_revision=0, default="grok")
        self.assertEqual(current(self.db, "grok")["director"], "claude")

    def test_pure_rule_matches(self):
        self.assertEqual(director_change({"revision": 2}, actor="owner", new_director="glm", expected_revision=2),
                         {"director": "glm", "revision": 3})


if __name__ == "__main__":
    unittest.main()
