"""Kernel-level checks for the pool worker's filesystem boundary."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.agent_sandbox import command


@unittest.skipUnless(shutil.which("bwrap"), "bubblewrap unavailable")
class AgentSandboxTests(unittest.TestCase):
    def test_worker_sees_only_its_workspace_and_provider_login(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            home, work, other, job = [root / name for name in ("home", "work", "other", "job")]
            for directory in (home / ".claude", home / ".codex", work, other, job):
                directory.mkdir(parents=True)
            auth = home / ".claude" / ".credentials.json"
            auth.write_text("synthetic")
            (home / ".codex" / "auth.json").write_text("another provider")
            (other / "keep").write_text("other mission")
            probe = """
                set -eu
                test -r "$HOME/.claude/.credentials.json"
                test ! -e "$HOME/.codex/auth.json"
                test ! -e "$1/keep"
                if (echo change > "$1/keep") 2>/dev/null; then exit 1; fi
                if (echo change > "$HOME/.claude/.credentials.json") 2>/dev/null; then exit 1; fi
                echo local > proof
            """
            env = dict(os.environ, HOME=str(home))
            args = command(["/bin/sh", "-c", probe, "probe", str(other)], provider="claude",
                           home=home, job_dir=job, workdir=work, writable=True)
            result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=10)
            if result.returncode and result.stderr.startswith("bwrap:") and "namespace" in result.stderr:
                self.skipTest("the test host disallows user namespaces")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((work / "proof").read_text(), "local\n")
            self.assertEqual((other / "keep").read_text(), "other mission")
            self.assertEqual(auth.read_text(), "synthetic")

    def test_pool_namespace_cannot_reach_the_host_network(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            home, work, job = root / "home", root / "work", root / "job"
            (home / ".claude").mkdir(parents=True)
            work.mkdir()
            job.mkdir()
            (home / ".claude" / ".credentials.json").write_text("synthetic")
            import socket
            server = socket.socket()
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            port = server.getsockname()[1]
            probe = (
                "import socket,sys\n"
                "s=socket.socket(); s.settimeout(2)\n"
                f"try:\n s.connect(('127.0.0.1', {port}))\n"
                "except OSError:\n sys.exit(0)\n"
                "sys.exit(3)\n"
            )
            args = command(["/usr/bin/python3", "-c", probe], provider="claude",
                           home=home, job_dir=job, workdir=work, writable=True)
            self.assertIn("--unshare-net", args)
            try:
                result = subprocess.run(args, env=dict(os.environ, HOME=str(home)),
                                        capture_output=True, text=True, timeout=10)
            finally:
                server.close()
            if result.returncode and result.stderr.startswith("bwrap:") and "namespace" in result.stderr:
                self.skipTest("the test host disallows user namespaces")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
