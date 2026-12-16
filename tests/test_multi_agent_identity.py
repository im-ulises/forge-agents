import unittest

from multi_agent_identity import sign, verify


class IdentityTests(unittest.TestCase):
    def message(self, author="grok"):
        return {
            "id": "signed-message-001",
            "at": "2026-11-17T10:00:00Z",
            "author": author,
            "to": ["codex"],
            "mission_id": "fixture-1",
            "kind": "command",
            "text": "Review fixture.",
        }

    def test_grok_identity(self):
        msg = self.message()
        signature = sign(msg, "grok-secret")
        self.assertTrue(
            verify(msg, signature, {"grok": "grok-secret"})
        )

    def test_other_agent_cannot_impersonate_grok(self):
        msg = self.message()
        signature = sign(msg, "claude-secret")
        self.assertFalse(
            verify(
                msg,
                signature,
                {"grok": "grok-secret", "claude": "claude-secret"},
            )
        )

    def test_modified_instruction_is_rejected(self):
        msg = self.message()
        signature = sign(msg, "grok-secret")
        msg["text"] = "Run another instruction."
        self.assertFalse(
            verify(msg, signature, {"grok": "grok-secret"})
        )

    def test_all_four_providers(self):
        secrets = {a: a + "-secret" for a in (
            "claude", "codex", "grok", "glm"
        )}
        for author in secrets:
            msg = self.message(author)
            self.assertTrue(
                verify(msg, sign(msg, secrets[author]), secrets)
            )

    def test_owner_cannot_be_spoofed(self):
        msg = self.message("owner")
        self.assertFalse(verify(msg, "0" * 64, {"owner": "secret"}))


if __name__ == "__main__":
    unittest.main()
