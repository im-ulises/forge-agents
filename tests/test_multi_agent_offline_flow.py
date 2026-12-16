"""Offline fixture: Claude delegates, Codex receives, results are recorded.

No external models, network calls, credentials or real commands are used.
"""
import sqlite3
import unittest

from multi_agent_conversations import append_message
from multi_agent_dispatch import route
from multi_agent_inbox import create_schema, enqueue
from multi_agent_job_bridge import dispatch_one


class FakeForgeStore:
    def __init__(self):
        self.jobs = []

    def enqueue(self, data, job_id=None, *, inbox_claim=None):
        self.jobs.append(data)
        return {"id": job_id}


class OfflineAgentFlow(unittest.TestCase):
    def test_claude_to_codex_to_conversation(self):
        message = {
            "id": "fixture-command-001",
            "at": "2026-11-17T09:00:00Z",
            "author": "claude",
            "to": ["codex"],
            "mission_id": "fixture-1",
            "kind": "command",
            "text": "Run offline fixture.",
        }
        doc, added = append_message(None, message)
        self.assertTrue(added)
        tasks = route(
            message,
            director="claude",
            enabled={"claude", "codex"},
        )
        with sqlite3.connect(":memory:") as db:
            create_schema(db)
            self.assertEqual(enqueue(db, tasks), 1)
            store = FakeForgeStore()
            job_id = dispatch_one(
                db,
                agent="codex",
                store=store,
                profile="profile:agent.codex",
                target="fixture-worker",
            )
            self.assertEqual(len(job_id), 32)
            self.assertEqual(
                store.jobs[0]["payload"]["message_id"],
                message["id"],
            )
        response = {
            "id": "fixture-result-001",
            "at": "2026-11-17T09:01:00Z",
            "author": "codex",
            "to": ["claude"],
            "mission_id": "fixture-1",
            "kind": "result",
            "text": "Offline fixture passed.",
        }
        doc, added = append_message(doc, response)
        self.assertTrue(added)
        self.assertIn("Offline fixture passed.", doc)
        self.assertEqual(doc.count("<!-- forge-message:"), 2)


if __name__ == "__main__":
    unittest.main()
