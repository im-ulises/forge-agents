"""Offline routing contract for Claude, Codex, Grok and GLM."""
import unittest

from multi_agent_conversations import ConversationError
from multi_agent_dispatch import route


class MultiProviderTests(unittest.TestCase):
    def message(self, author, to):
        return {
            "id": "provider-command-001",
            "at": "2026-11-17T10:00:00Z",
            "author": author,
            "to": to,
            "mission_id": "fixture-1",
            "kind": "command",
            "text": "Review the mission.",
        }

    def test_claude_delegates_to_grok_and_codex(self):
        tasks = route(
            self.message("claude", ["grok", "codex"]),
            director="claude",
            enabled={"claude", "grok", "codex"},
        )
        self.assertEqual([t.agent for t in tasks], ["grok", "codex"])

    def test_grok_director_delegates_to_claude(self):
        tasks = route(
            self.message("grok", ["claude"]),
            director="grok",
            enabled={"grok", "claude"},
        )
        self.assertEqual(tasks[0].agent, "claude")

    def test_grok_cannot_override_claude_director(self):
        with self.assertRaises(ConversationError):
            route(
                self.message("grok", ["codex"]),
                director="claude",
                enabled={"grok", "claude", "codex"},
            )

    def test_glm_can_be_director(self):
        tasks = route(
            self.message("glm", ["grok"]),
            director="glm",
            enabled={"glm", "grok"},
        )
        self.assertEqual(tasks[0].agent, "grok")


if __name__ == "__main__":
    unittest.main()
