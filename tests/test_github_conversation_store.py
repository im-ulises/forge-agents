"""Unit tests for GitHub-backed conversation storage; no network calls."""
import unittest
from unittest.mock import patch

from urllib.error import URLError

from github_conversation_store import (
    Conflict, GitHubError, GitHubStore, Snapshot,
)


def msg():
    return {
        "id": "message-1234",
        "at": "2026-11-17T09:00:00Z",
        "author": "claude",
        "to": ["codex"],
        "mission_id": "demo-1",
        "kind": "command",
        "text": "Run the fixture tests.",
    }


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.store = GitHubStore("example-org/forge-link", "test", "fake-token")

    def test_network_failure_is_a_github_error(self):
        with patch(
            "github_conversation_store.urlopen", side_effect=URLError("down")
        ):
            with self.assertRaises(GitHubError):
                self.store.read("conversations/x.md")

    def test_file_without_content_fails_closed(self):
        with patch.object(
            self.store, "_request", return_value={"type": "file", "sha": "s"}
        ):
            with self.assertRaises(GitHubError):
                self.store.read("conversations/x.md")

    def test_malformed_message_is_rejected_before_any_request(self):
        with patch.object(self.store, "read") as read:
            with self.assertRaises(ValueError):
                self.store.append({"at": 5})
            read.assert_not_called()

    def test_create(self):
        with (
            patch.object(self.store, "read", return_value=None),
            patch.object(self.store, "write") as write,
        ):
            self.assertTrue(self.store.append(msg()))
            self.assertIn("message-1234", write.call_args.args[1])
            self.assertIsNone(write.call_args.args[2])

    def test_duplicate_does_not_write(self):
        from multi_agent_conversations import append_message
        document, _ = append_message(None, msg())
        with (
            patch.object(
                self.store,
                "read",
                return_value=Snapshot(document, "sha1"),
            ),
            patch.object(self.store, "write") as write,
        ):
            self.assertFalse(self.store.append(msg()))
            write.assert_not_called()

    def test_retry_after_conflict(self):
        from multi_agent_conversations import append_message
        other = dict(msg(), id="message-9999", text="Prior message")
        prior, _ = append_message(None, other)
        with (
            patch.object(
                self.store,
                "read",
                side_effect=[None, Snapshot(prior, "sha2")],
            ),
            patch.object(
                self.store,
                "write",
                side_effect=[Conflict("collision"), None],
            ) as write,
        ):
            self.assertTrue(self.store.append(msg()))
            self.assertEqual(write.call_count, 2)
            self.assertIn("message-9999", write.call_args.args[1])
            self.assertIn("message-1234", write.call_args.args[1])

    def test_conflict_exhausted(self):
        with (
            patch.object(self.store, "read", return_value=None),
            patch.object(
                self.store,
                "write",
                side_effect=Conflict("collision"),
            ),
        ):
            with self.assertRaises(Conflict):
                self.store.append(msg(), retries=2)


if __name__ == "__main__":
    unittest.main()
