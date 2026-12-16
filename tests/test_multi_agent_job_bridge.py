import sqlite3
import unittest

from multi_agent_dispatch import Dispatch
from multi_agent_inbox import create_schema, enqueue
from multi_agent_job_bridge import dispatch_one, job_id_for, submitted


class FakeStore:
    def __init__(self):
        self.calls = []

    def enqueue(self, data, job_id=None, *, inbox_claim=None):
        self.calls.append(data)
        return {"id": job_id}


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        create_schema(self.db)
        self.store = FakeStore()
        enqueue(
            self.db,
            [Dispatch("mission-1", "message-1234", "codex", "Test.")],
        )

    def tearDown(self):
        self.db.close()

    def test_dispatch_uses_explicit_profile(self):
        job = dispatch_one(
            self.db,
            agent="codex",
            store=self.store,
            profile="profile:agent.codex",
            target="worker-1",
        )
        self.assertEqual(job, job_id_for("message-1234", "codex"))
        self.assertEqual(self.store.calls[0]["type"], "profile:agent.codex")
        self.assertEqual(
            self.store.calls[0]["payload"]["instruction"],
            "Test.",
        )

    def test_does_not_dispatch_twice(self):
        options = {
            "agent": "codex",
            "store": self.store,
            "profile": "profile:agent.codex",
            "target": "worker-1",
        }
        dispatch_one(self.db, **options)
        self.assertIsNone(dispatch_one(self.db, **options))
        self.assertEqual(len(self.store.calls), 1)

    def test_failed_submission_is_retried_with_the_same_job_id(self):
        class FlakyStore:
            def __init__(self):
                self.ids = []

            def enqueue(self, data, job_id=None, *, inbox_claim=None):
                self.ids.append(job_id)
                if len(self.ids) == 1:
                    raise RuntimeError("connection lost after submission")
                return {"id": job_id}

        flaky = FlakyStore()
        args = {
            "agent": "codex",
            "store": flaky,
            "profile": "profile:agent.codex",
            "target": "worker-1",
        }
        with self.assertRaises(RuntimeError):
            dispatch_one(self.db, **args)
        self.assertEqual(submitted(self.db), [])
        # The lease must expire before the task can be claimed again.
        self.db.execute("UPDATE agent_inbox SET lease_until = 0")
        self.db.commit()
        job = dispatch_one(self.db, **args)
        self.assertEqual(flaky.ids, [job, job])
        self.assertEqual(
            submitted(self.db), [("message-1234", "codex", job)]
        )

    def test_missing_configuration_rejected(self):
        with self.assertRaises(ValueError):
            dispatch_one(
                self.db,
                agent="codex",
                store=self.store,
                profile="",
                target="worker-1",
            )


if __name__ == "__main__":
    unittest.main()
