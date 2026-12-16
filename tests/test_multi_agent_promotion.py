import sqlite3
import unittest

from multi_agent_identity import sign
from multi_agent_promotion import UnauthorizedAgent, promote, promote_owner
from multi_agent_conversations import ConversationError


class PromotionTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.message = {
            "id": "signed-command-001",
            "at": "2026-11-17T10:00:00Z",
            "author": "grok",
            "to": ["codex"],
            "mission_id": "fixture-1",
            "kind": "command",
            "text": "Review code.",
        }
        self.options = {
            "message": self.message,
            "agent_secrets": {"grok": "grok-secret"},
            "director": "grok",
            "enabled": {"grok", "codex"},
        }

    def tearDown(self):
        self.db.close()

    def test_signed_grok_director(self):
        signature = sign(self.message, "grok-secret")
        self.assertEqual(
            promote(self.db, signature=signature, **self.options),
            1,
        )
        self.assertEqual(
            promote(self.db, signature=signature, **self.options),
            0,
        )

    def test_unsigned_message_rejected(self):
        with self.assertRaises(UnauthorizedAgent):
            promote(self.db, signature="0" * 64, **self.options)

    def test_grok_not_director(self):
        signature = sign(self.message, "grok-secret")
        with self.assertRaises(ConversationError):
            promote(
                self.db,
                message=self.message,
                signature=signature,
                agent_secrets={"grok": "grok-secret"},
                director="claude",
                enabled={"claude", "grok", "codex"},
            )

    def test_owner_command_is_queued_once(self):
        owner = dict(self.message, id="owner-command-01", author="owner", to=["grok"])
        options = {"director": "grok", "enabled": {"grok", "codex"}}
        self.assertEqual(promote_owner(self.db, message=owner, **options), 1)
        self.assertEqual(promote_owner(self.db, message=owner, **options), 0)

    def test_agent_message_cannot_use_the_owner_path(self):
        with self.assertRaises(UnauthorizedAgent):
            promote_owner(self.db, message=self.message, director="grok", enabled={"grok", "codex"})


if __name__ == "__main__":
    unittest.main()
