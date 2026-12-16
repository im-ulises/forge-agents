"""The controller bounds a job by its UTF-8 size, so long owner briefs are not rejected for their accents."""
import tempfile
import unittest
from pathlib import Path

from forge_link import MAX_JOB_PAYLOAD, Fault, Store


class JobPayloadLimitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "db.sqlite")
        profile = "profile:agent.claude"
        self.node = self.store.add_node({"name": "agents", "kind": "vps", "grants": [profile]})
        self.store.heartbeat(self.node["id"], {"capabilities": [profile], "info": {}})

    def enqueue(self, instruction):
        return self.store.enqueue({"type": "profile:agent.claude", "target": self.node["id"],
                                   "payload": {"instruction": instruction}})

    def test_accented_and_emoji_text_is_measured_in_real_bytes(self):
        self.assertTrue(self.enqueue("ñ" * 200_000)["id"])  # 400 KB: previously 1.2 MB once escaped as ñ
        self.assertTrue(self.enqueue("🎬" * 200_000)["id"])  # 800 KB of UTF-8

    def test_oversized_job_is_rejected_explicitly(self):
        with self.assertRaises(Fault) as caught:
            self.enqueue("x" * (MAX_JOB_PAYLOAD + 1))
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("demasiado grande", caught.exception.message)


if __name__ == "__main__":
    unittest.main()
