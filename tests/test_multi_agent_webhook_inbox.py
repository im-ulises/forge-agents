import hashlib
import hmac
import json
import sqlite3
import unittest

from multi_agent_webhook_inbox import receive


class WebhookInboxTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.secret = "fixture-secret"
        self.delivery = "12345678-1234-1234-1234-123456789abc"
        self.payload = {
            "ref": "refs/heads/main",
            "repository": {"full_name": "example-org/forge-link"},
        }

    def tearDown(self):
        self.db.close()

    def submit(self, *, ref=None, delivery=None, secret=None):
        payload = dict(self.payload)
        if ref is not None:
            payload["ref"] = ref
        body = json.dumps(payload).encode()
        digest = hmac.new(
            self.secret.encode(), body, hashlib.sha256
        ).hexdigest()
        return receive(
            self.db,
            body=body,
            signature="sha256=" + digest,
            secret=self.secret if secret is None else secret,
            delivery_id=delivery or self.delivery,
            event_type="push",
            repository="example-org/forge-link",
            branch="main",
        )

    def test_quarantine_and_deduplicate(self):
        self.assertTrue(self.submit())
        self.assertFalse(self.submit())
        state = self.db.execute(
            "SELECT state FROM agent_webhook_events"
        ).fetchone()[0]
        self.assertEqual(state, "quarantined")

    def test_other_branch_ignored(self):
        self.assertFalse(self.submit(ref="refs/heads/other"))

    def test_bad_secret_rejected(self):
        with self.assertRaises(ValueError):
            self.submit(secret="wrong")

    def test_grok_cannot_gain_authority_from_push(self):
        self.payload["message"] = {
            "author": "grok",
            "kind": "command",
            "to": ["codex"],
        }
        self.assertTrue(self.submit())
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) FROM agent_webhook_events"
            ).fetchone()[0],
            1,
        )
        # No command is executed or placed in the agent inbox.
        self.assertEqual(
            self.db.execute(
                "SELECT name FROM sqlite_master WHERE name='agent_inbox'"
            ).fetchall(),
            [],
        )


if __name__ == "__main__":
    unittest.main()
