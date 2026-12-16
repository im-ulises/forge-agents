import unittest

from multi_agent_dispatch import agent_of, profile_for, route
from multi_agent_conversations import ConversationError


def command(**changes):
    value = {
        "id": "message-1234",
        "at": "2026-11-17T10:00:00Z",
        "author": "claude",
        "to": ["codex"],
        "mission_id": "demo-1",
        "kind": "command",
        "text": "Run tests.",
    }
    value.update(changes)
    return value


class DispatchTests(unittest.TestCase):
    def test_director_delegates(self):
        tasks = route(
            command(),
            director="claude",
            enabled={"claude", "codex"},
        )
        self.assertEqual(tasks[0].agent, "codex")
        self.assertEqual(tasks[0].message_id, "message-1234")

    def test_controller_enforces_the_delegation_limit_but_preserves_full_owner_instructions(self):
        options = {"director": "claude", "enabled": {"claude", "codex"}}
        self.assertEqual(len(route(command(text="ñ" * 3000), **options)[0].instruction), 3000)
        with self.assertRaisesRegex(ConversationError, "3000"):
            route(command(text="ñ" * 3001), **options)
        self.assertEqual(len(route(command(author="owner", text="ñ" * 3001), **options)[0].instruction), 3001)

    def test_non_director_cannot_delegate(self):
        with self.assertRaises(ConversationError):
            route(
                command(author="grok"),
                director="claude",
                enabled={"grok", "codex"},
            )

    def test_disabled_provider_rejected(self):
        with self.assertRaises(ConversationError):
            route(command(), director="claude", enabled={"claude"})

    def test_non_command_ignored(self):
        self.assertEqual(
            route(
                command(kind="quota"),
                director="claude",
                enabled={"claude", "codex"},
            ),
            [],
        )

    def test_self_delegation_rejected(self):
        with self.assertRaises(ConversationError):
            route(
                command(to=["claude"]),
                director="claude",
                enabled={"claude"},
            )

    def test_owner_may_command_any_enabled_agent_including_director(self):
        tasks = route(
            command(author="owner", to=["claude", "codex"]),
            director="claude",
            enabled={"claude", "codex"},
        )
        self.assertEqual([t.agent for t in tasks], ["claude", "codex"])

    def test_owner_still_cannot_reach_disabled_or_non_worker(self):
        for to, enabled in ((["codex"], {"claude"}), (["system"], {"claude"})):
            with self.assertRaises(ConversationError):
                route(command(author="owner", to=to), director="claude", enabled=enabled)

    def test_profile_names_round_trip_and_reject_lookalikes(self):
        self.assertEqual(agent_of(profile_for("grok")), "grok")
        for other in ("agent.grok", "profile:agent.root", "profile:agent.", "python.run", None, 5):
            self.assertIsNone(agent_of(other))


if __name__ == "__main__":
    unittest.main()
