"""The owner's pilot CLI knows every registered identity, including the worker-only ones."""
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from unittest.mock import patch

import multi_agent_pilot_cli as cli
from multi_agent_identity import sign, verify

MESSAGE = {"id": "result-12345678", "at": "2026-11-20T10:00:00Z", "author": "claude-worker", "to": ["claude"],
           "mission_id": "demo-1", "kind": "result", "text": "done"}
ENV = {"FORGE_URL": "http://controller.invalid", "FORGE_ADMIN_TOKEN": "t",
       "FORGE_AGENT_SECRET_CLAUDE": "claude-secret-0001", "FORGE_AGENT_SECRET_CLAUDE_WORKER": "worker-secret-0002"}


class PilotCliTests(unittest.TestCase):
    def run_cli(self, *argv):
        calls = []
        with patch.dict(os.environ, ENV), patch("sys.argv", ["pilot", *argv]), \
                patch.object(cli, "call", lambda base, token, action, data=None: calls.append((action, data)) or {}), \
                redirect_stderr(StringIO()), patch("sys.stdout", StringIO()):
            cli.main()
        return calls

    def test_the_secret_comes_from_the_identity_env_key(self):
        self.assertEqual(cli.signing_secret(MESSAGE, ENV), "worker-secret-0002")
        self.assertEqual(cli.signing_secret(dict(MESSAGE, author="claude"), ENV), "claude-secret-0001")
        for author in ("CLAUDE-WORKER", "claude-sonnet", "nobody", None, ["claude"]):
            self.assertEqual(cli.signing_secret(dict(MESSAGE, author=author), ENV), "", repr(author))

    def test_publish_signs_a_worker_identity_message_with_its_own_secret(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as file:
            json.dump(MESSAGE, file)
        self.addCleanup(os.unlink, file.name)
        (action, data), = self.run_cli("publish", "--message", file.name)
        self.assertEqual(action, "publish")
        secrets = {"claude": ENV["FORGE_AGENT_SECRET_CLAUDE"], "claude-worker": ENV["FORGE_AGENT_SECRET_CLAUDE_WORKER"]}
        self.assertTrue(verify(MESSAGE, data["signature"], secrets))
        self.assertNotEqual(data["signature"], sign(MESSAGE, secrets["claude"]))

    def test_unknown_or_unconfigured_authors_fail_closed(self):
        for author, env in (("claude-sonnet", ENV), ("claude-worker", {k: v for k, v in ENV.items() if "WORKER" not in k})):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as file:
                json.dump(dict(MESSAGE, author=author), file)
            self.addCleanup(os.unlink, file.name)
            with self.subTest(author=author), patch.dict(os.environ, env, clear=True), \
                    patch("sys.argv", ["pilot", "publish", "--message", file.name]), self.assertRaises(ValueError):
                cli.main()

    def test_worker_identities_are_accepted_as_dispatch_agent_and_owner_command_recipient(self):
        self.assertEqual(self.run_cli("dispatch", "--agent", "claude-worker", "--target", "n1"),
                         [("dispatch", {"agent": "claude-worker", "target": "n1"})])
        (_, data), = self.run_cli("owner-command", "--to", "claude-worker", "codex", "--mission", "m-1", "--text", "go")
        self.assertEqual(data["message"]["to"], ["claude-worker", "codex"])

    def test_only_director_capable_identities_can_be_set_as_director(self):
        self.assertEqual(self.run_cli("director", "--set", "claude", "--expected-revision", "0"),
                         [("director", {"director": "claude", "expected_revision": 0})])
        with self.assertRaises(SystemExit), redirect_stderr(StringIO()), patch.dict(os.environ, ENV), \
                patch("sys.argv", ["pilot", "director", "--set", "claude-worker", "--expected-revision", "0"]):
            cli.main()


if __name__ == "__main__":
    unittest.main()
