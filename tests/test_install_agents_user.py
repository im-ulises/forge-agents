"""The VPS installer provisions the claude-worker secret without ever replacing or printing one.

The installer itself is never run here (it clones, registers nodes and restarts services); only the
self-contained block between its markers is executed against a scratch agents.env.
"""
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "install-agents-user.sh"
BLOCK = re.search(r"# --- claude-worker secret begin\n(.*?)# --- claude-worker secret end", SCRIPT.read_text(), re.S).group(1)
KEY = "FORGE_AGENT_SECRET_CLAUDE_WORKER"


class WorkerSecretInstallTests(unittest.TestCase):
    def run_block(self, content):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "agents.env").write_text(content)
            done = subprocess.run(["bash", "-euo", "pipefail", "-c", BLOCK], cwd=root, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            lines = (Path(root) / "agents.env").read_text().splitlines()
        return done, {k: v for k, _, v in (line.partition("=") for line in lines)}, lines

    def test_a_missing_secret_is_generated_distinct_from_the_others_and_not_printed(self):
        done, env, lines = self.run_block("FORGE_AGENT_SECRET_CLAUDE=aaaa\nFORGE_AGENT_SECRET_CODEX=bbbb")  # no final newline
        self.assertEqual(len(lines), 3)
        self.assertRegex(env[KEY], r"^[0-9a-f]{48}$")
        self.assertNotIn(env[KEY], done.stdout + done.stderr)
        self.assertEqual(env["FORGE_AGENT_SECRET_CLAUDE"], "aaaa")
        self.assertNotIn(env[KEY], ("aaaa", "bbbb"))

    def test_an_existing_secret_is_never_overwritten(self):
        original = f"FORGE_AGENT_SECRET_CLAUDE=aaaa\n{KEY}=keep-me-0001\n"
        _, env, lines = self.run_block(original)
        self.assertEqual(lines, original.splitlines())
        self.assertEqual(env[KEY], "keep-me-0001")

    def test_it_is_idempotent(self):
        first = self.run_block("FORGE_AGENT_DIRECTOR=claude\n")[2]
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "agents.env").write_text("\n".join(first) + "\n")
            subprocess.run(["bash", "-euo", "pipefail", "-c", BLOCK], cwd=root, check=True)
            self.assertEqual((Path(root) / "agents.env").read_text().splitlines(), first)


if __name__ == "__main__":
    unittest.main()
