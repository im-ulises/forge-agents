"""HTTP integration tests for agent telemetry; no Claude/Codex credentials required."""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from forge_link import Controller, Store, digest


class AgentEventsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.directory.name) / "forge.sqlite3")
        self.server = Controller(("127.0.0.1", 0), self.store, {
            "url": "", "admin_hash": digest("admin-test"),
            "reporter_hash": digest("reporter-test"),
        })
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.server.config["url"] = self.url
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.directory.cleanup()

    def request(self, path, payload=None, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.url + path, body, headers)
        with urllib.request.urlopen(req, timeout=5) as response:
            return json.load(response)

    def event(self, **fields):
        event = {"id": "run-001-event-001", "mission_id": "run-001",
                 "project": "client", "agent": "claude",
                 "kind": "mission.started", "message": "Se inició la tarea.",
                 "occurred_at": int(time.time())}
        event.update(fields)
        return event

    def test_restricted_reporter_and_admin_views(self):
        event = self.event()
        for token in (None, "admin-test", "wrong"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.request("/api/agent-events", event, token)
            self.assertEqual(caught.exception.code, 401)
        self.assertFalse(self.request("/api/state", token="admin-test")["missions"])
        result = self.request("/api/agent-events", event, "reporter-test")
        self.assertEqual(result["id"], event["id"])
        state = self.request("/api/state", token="admin-test")
        self.assertEqual(state["missions"][0]["mission_id"], "run-001")
        self.assertEqual(state["missions"][0]["status"], "working")
        self.assertNotIn("reporter_hash", json.dumps(state))
        with self.assertRaises(urllib.error.HTTPError):
            self.request("/api/state", token="reporter-test")

    def test_idempotency_and_conflicts(self):
        item = self.event()
        self.assertFalse(self.request("/api/agent-events", item, "reporter-test")["duplicate"])
        self.assertTrue(self.request("/api/agent-events", item, "reporter-test")["duplicate"])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.request("/api/agent-events", {**item, "message": "changed"}, "reporter-test")
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual(len(self.request("/api/state", token="admin-test")["agent_events"]), 1)

    def test_rate_limit_and_newer_completion(self):
        t = int(time.time())
        first = self.event(kind="agent.rate_limited", retry_at=t+3600)
        self.request("/api/agent-events", first, "reporter-test")
        state = self.request("/api/state", token="admin-test")
        self.assertEqual(state["missions"][0]["status"], "waiting_quota")
        self.assertEqual(state["missions"][0]["retry_at"], t+3600)
        second = self.event(id="run-001-event-002", kind="mission.completed")
        self.request("/api/agent-events", second, "reporter-test")
        state = self.request("/api/state", token="admin-test")
        self.assertEqual(state["missions"][0]["status"], "completed")
        self.assertEqual(len(state["agent_events"]), 2)

    def test_reject_untrusted_fields_and_spoofing(self):
        invalid = (
            {"extra": {"command": "rm -rf"}},
            {"agent": "unknown"},
            {"kind": "shell.exec"},
            {"message": "X"*401},
            {"project": "../bad"},
            {"retry_at": time.time()+600},
            {"review_round": 20},
        )
        for fields in invalid:
            with self.subTest(fields=fields):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    self.request("/api/agent-events", self.event(**fields), "reporter-test")
                self.assertEqual(caught.exception.code, 400)
        self.assertEqual(self.request("/api/state", token="admin-test")["agent_events"], [])


if __name__ == "__main__":
    unittest.main()
