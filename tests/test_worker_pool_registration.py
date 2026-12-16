import json
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from forge_link import Store
from job_pool import POOL_GRANT

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "register_worker_pool.py"


class WorkerPoolRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "data").mkdir(mode=0o700)

    def register(self, spec, allowed="a/one,b/two"):
        return subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), "--port", "18790", "--spec", spec,
                               "--allowed-repos", allowed], capture_output=True, text=True, timeout=60)

    def configs(self):
        return {p.stem: json.loads(p.read_text()) for p in sorted((self.root / "workers").glob("*.json"))}

    def test_each_worker_is_an_independent_node_with_its_own_credentials_and_directory(self):
        done = self.register("claude=2,codex=1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.split(), ["agents-claude-1", "agents-claude-2", "agents-codex-1"])
        configs = self.configs()
        self.assertEqual(len({c["node_id"] for c in configs.values()}), 3)
        self.assertEqual(len({c["token"] for c in configs.values()}), 3)
        self.assertEqual(len({c["work_dir"] for c in configs.values()}), 3)
        for path in (self.root / "workers").glob("*.json"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        claude = configs["agents-claude-2"]
        self.assertEqual(list(claude["profiles"]), ["agent.claude"])  # one provider per worker
        argv = claude["profiles"]["agent.claude"]["argv"]
        self.assertEqual(argv[argv.index("--allowed-repos") + 1], "a/one,b/two")
        self.assertEqual(argv[argv.index("--projects-root") + 1], str(self.root / "projects"))
        self.assertIn("--isolate", argv)
        store = Store(self.root / "data" / "forge.sqlite3")
        with store.db() as db:
            grants = {r["name"]: json.loads(r["grants"]) for r in db.execute("SELECT name, grants FROM nodes")}
        self.assertEqual(set(grants["agents-claude-1"]), {POOL_GRANT, "profile:agent.claude"})

    def test_rerunning_keeps_existing_workers_untouched(self):
        self.register("claude=1")
        before = self.configs()
        done = self.register("claude=1,grok=1")
        self.assertEqual(done.returncode, 0, done.stderr)
        after = self.configs()
        self.assertEqual(after["agents-claude-1"], before["agents-claude-1"])
        self.assertIn("agents-grok-1", after)
        self.assertIn("--model", after["agents-grok-1"]["profiles"]["agent.grok"]["argv"])

    def test_rerunning_updates_the_allowlist_without_rotating_the_credential(self):
        self.assertEqual(self.register("claude=1").returncode, 0)
        before = self.configs()["agents-claude-1"]
        self.assertEqual(self.register("claude=1", "b/two").returncode, 0)
        after = self.configs()["agents-claude-1"]
        self.assertEqual((after["node_id"], after["token"]), (before["node_id"], before["token"]))
        argv = after["profiles"]["agent.claude"]["argv"]
        self.assertEqual(argv[argv.index("--allowed-repos") + 1], "b/two")

    def test_bad_specs_are_rejected_before_anything_is_registered(self):
        for spec in ("", "claude", "claude=1,claude=2", "Gemini=1", "claude=-1", "claude=1.5", "claude=x", "=3"):
            done = self.register(spec)
            self.assertNotEqual(done.returncode, 0, spec)
        self.assertFalse((self.root / "workers").exists())


if __name__ == "__main__":
    unittest.main()
