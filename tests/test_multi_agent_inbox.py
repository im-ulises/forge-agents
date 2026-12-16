import sqlite3
import unittest

from multi_agent_dispatch import Dispatch
from multi_agent_inbox import (
    MAX_ATTEMPTS, MissionLimit, claim, complete, create_schema, enqueue,
    enqueue_owner, exhausted, mark_failed,
)


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        create_schema(self.db)
        self.task = Dispatch("mission-1", "message-1234", "codex", "Test.")

    def tearDown(self):
        self.db.close()

    def test_idempotent_enqueue(self):
        self.assertEqual(enqueue(self.db, [self.task]), 1)
        self.assertEqual(enqueue(self.db, [self.task]), 0)

    def test_claim_and_complete(self):
        enqueue(self.db, [self.task])
        first = claim(self.db, "codex", now=100)
        self.assertEqual(first["attempt"], 1)
        self.assertIsNone(claim(self.db, "codex", now=101))
        self.assertTrue(complete(self.db, "message-1234", "codex", 1))
        self.assertIsNone(claim(self.db, "codex", now=200))

    def test_expired_lease_and_stale_completion(self):
        enqueue(self.db, [self.task])
        claim(self.db, "codex", now=100, lease_seconds=10)
        second = claim(self.db, "codex", now=111)
        self.assertEqual(second["attempt"], 2)
        self.assertFalse(complete(self.db, "message-1234", "codex", 1))
        self.assertTrue(complete(self.db, "message-1234", "codex", 2))

    def test_agent_isolation(self):
        enqueue(self.db, [self.task])
        self.assertIsNone(claim(self.db, "claude", now=100))

    def test_mission_limit_bounds_delegation_loops(self):
        tasks = [
            Dispatch("loop-1", f"message-{n:04d}", "codex", "Again.")
            for n in range(3)
        ]
        enqueue(self.db, tasks[:2], max_per_mission=2)
        with self.assertRaises(MissionLimit):
            enqueue(self.db, tasks[2:], max_per_mission=2)
        # Replaying a known task never counts against the limit.
        self.assertEqual(enqueue(self.db, tasks[:1], max_per_mission=2), 0)

    def test_owner_enqueue_joins_an_open_immediate_transaction(self):
        owner = Dispatch("chat-m", "owner-joined", "claude", "Start.")
        create_schema(self.db)
        self.db.commit()
        self.db.execute("BEGIN IMMEDIATE")
        self.assertEqual(enqueue_owner(self.db, [owner], owner_message_id="owner-joined", max_per_mission=2), 1)
        self.db.rollback()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM agent_inbox").fetchone()[0], 0)

    def test_owner_turns_have_bounded_independent_budgets(self):
        owner1 = Dispatch("chat-m", "owner-first", "claude", "Start.")
        owner2 = Dispatch("chat-m", "owner-second", "claude", "Continue.")
        self.assertEqual(enqueue_owner(self.db, [owner1], owner_message_id="owner-first", max_per_mission=2), 1)
        self.assertEqual(enqueue(self.db, [Dispatch("chat-m", "cmd-first", "codex", "Work.")], phase=1, max_per_mission=2), 1)
        with self.assertRaises(MissionLimit):
            enqueue(self.db, [Dispatch("chat-m", "cmd-late", "claude", "Loop.")], phase=1, max_per_mission=2)
        self.assertEqual(enqueue_owner(self.db, [owner2], owner_message_id="owner-second", max_per_mission=2), 1)
        self.assertEqual(enqueue_owner(self.db, [owner2], owner_message_id="owner-second", max_per_mission=2), 0)
        # A late result from phase 1 must not use the fresh phase-2 budget.
        with self.assertRaises(MissionLimit):
            enqueue(self.db, [Dispatch("chat-m", "cmd-late", "claude", "Loop.")], phase=1, max_per_mission=2)
        self.assertEqual(enqueue(self.db, [Dispatch("chat-m", "cmd-second", "codex", "Next.")], phase=2, max_per_mission=2), 1)
        self.assertEqual(self.db.execute("SELECT phase FROM agent_inbox WHERE message_id = 'owner-second'").fetchone()[0], 2)

    def test_history_of_late_result_uses_original_owner_stage(self):
        from multi_agent_views import create_schema as views_schema
        from multi_agent_processor import _history
        views_schema(self.db)
        first = Dispatch("chat-history", "owner-stage-one", "claude", "First brief with all requirements.")
        second = Dispatch("chat-history", "owner-stage-two", "claude", "Different follow-up.")
        enqueue_owner(self.db, [first], owner_message_id=first.message_id, max_per_mission=2)
        enqueue_owner(self.db, [second], owner_message_id=second.message_id, max_per_mission=2)
        for n, (msg_id, text) in enumerate(((first.message_id, first.instruction), (second.message_id, second.instruction))):
            self.db.execute(
                "INSERT INTO agent_messages (id, mission_id, at, author, recipients, kind, text) VALUES (?, ?, ?, 'owner', '[\"claude\"]', 'command', ?)",
                (msg_id, "chat-history", f"2026-11-18T00:00:0{n}Z", text),
            )
        self.assertIn(first.instruction, _history(self.db, "chat-history", phase=1)[0])
        self.assertNotIn(second.instruction, _history(self.db, "chat-history", phase=1)[0])
        self.assertIn(second.instruction, _history(self.db, "chat-history", phase=2)[0])

    def test_existing_schema_migrates_without_erasing_work(self):
        db = sqlite3.connect(":memory:")
        try:
            db.execute("CREATE TABLE agent_inbox (message_id TEXT NOT NULL, agent TEXT NOT NULL, mission_id TEXT NOT NULL, instruction TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', lease_until REAL, attempts INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (message_id, agent))")
            db.execute("INSERT INTO agent_inbox (message_id, agent, mission_id, instruction) VALUES ('legacy-id', 'codex', 'chat-old', 'do it')")
            create_schema(db)
            self.assertEqual(db.execute("SELECT phase, instruction FROM agent_inbox WHERE message_id='legacy-id'").fetchone(), (0, "do it"))
        finally:
            db.close()

    def test_exhausted_task_is_abandoned_not_retried_forever(self):
        enqueue(self.db, [self.task])
        for n in range(MAX_ATTEMPTS):
            self.assertIsNotNone(
                claim(self.db, "codex", now=n * 100, lease_seconds=10)
            )
        self.assertIsNone(claim(self.db, "codex", now=10_000))
        self.assertEqual(exhausted(self.db), [("message-1234", "codex", "mission-1")])
        mark_failed(self.db, "message-1234", "codex")
        self.assertEqual(exhausted(self.db), [])

    def test_two_connections_cannot_claim_the_same_task(self):
        import tempfile, threading
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "inbox.sqlite"
            setup = sqlite3.connect(path)
            create_schema(setup)
            enqueue(setup, [self.task])
            setup.close()
            wins, barrier = [], threading.Barrier(8)

            def racer():
                db = sqlite3.connect(path, timeout=20)
                barrier.wait()
                got = claim(db, "codex")
                db.close()
                if got:
                    wins.append(got)
            threads = [threading.Thread(target=racer) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(len(wins), 1)


if __name__ == "__main__":
    unittest.main()
