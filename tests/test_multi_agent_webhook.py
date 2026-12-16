import hashlib
import hmac
import unittest

from multi_agent_webhook import verify_webhook


class WebhookTests(unittest.TestCase):
    def setUp(self):
        self.body = b'{"ref":"refs/heads/main"}'
        self.secret = "fixture-secret"
        digest = hmac.new(
            self.secret.encode(),
            self.body,
            hashlib.sha256,
        ).hexdigest()
        self.signature = "sha256=" + digest
        self.delivery = "12345678-1234-1234-1234-123456789abc"

    def test_valid_signature(self):
        self.assertTrue(
            verify_webhook(
                self.body,
                self.signature,
                self.secret,
                self.delivery,
            )
        )

    def test_tampered_body(self):
        self.assertFalse(
            verify_webhook(
                b"changed",
                self.signature,
                self.secret,
                self.delivery,
            )
        )

    def test_invalid_headers(self):
        for signature in ("", "sha1=bad", "sha256=bad"):
            self.assertFalse(
                verify_webhook(
                    self.body,
                    signature,
                    self.secret,
                    self.delivery,
                )
            )
        self.assertFalse(
            verify_webhook(
                self.body,
                self.signature,
                self.secret,
                "",
            )
        )


if __name__ == "__main__":
    unittest.main()
