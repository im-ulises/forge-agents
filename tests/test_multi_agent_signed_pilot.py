"""End-to-end offline pilot: signed Grok command to simulated Codex."""
import sqlite3
import unittest

from multi_agent_conversations import append_message
from multi_agent_identity import sign
from multi_agent_promotion import promote
from multi_agent_job_bridge import dispatch_one


class FixtureStore:
    def __init__(self):
        self.jobs = []

    def enqueue(self, data, job_id=None, *, inbox_claim=None):
        self.jobs.append(data)
        return {"id": job_id}


class SignedPilotTests(unittest.TestCase):
    def test_grok_directs_codex_and_records_result(self):
        command = {
            "id": "grok-fixture-command-001",
            "at": "2026-11-17T10:00:00Z",
            "author": "grok",
            "to": ["codex"],
            "mission_id": "pilot-001",
            "kind": "command",
            "text": "Review the test fixture.",
        }
        signature = sign(command, "grok-test-secret")
        doc, added = append_message(None, command)
        self.assertTrue(added)
        with sqlite3.connect(":memory:") as db:
            count = promote(
                db,
                message=command,
                signature=signature,
                agent_secrets={"grok": "grok-test-secret"},
                director="grok",
                enabled={"grok", "codex"},
            )
            self.assertEqual(count, 1)
            store = FixtureStore()
            job = dispatch_one(
                db,
                agent="codex",
                store=store,
                profile="profile:agent.codex",
                target="fixture-worker",
            )
            self.assertEqual(len(job), 32)
            self.assertEqual(
                store.jobs[0]["payload"]["instruction"],
                command["text"],
            )
        result = {
            "id": "codex-fixture-result-001",
            "at": "2026-11-17T10:01:00Z",
            "author": "codex",
            "to": ["grok"],
            "mission_id": "pilot-001",
            "kind": "result",
            "text": "Fixture reviewed successfully.",
        }
        self.assertTrue(
            sign(result, "codex-test-secret")
        )
        doc, added = append_message(doc, result)
        self.assertTrue(added)
        self.assertIn("Fixture reviewed successfully.", doc)


if __name__ == "__main__":
    unittest.main()
