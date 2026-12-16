"""B2: per-provider worker counts have no hardcoded ceiling. Deterministic; registers nodes only, launches nothing."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts import register_worker_pool as pool  # noqa: E402

SCRIPT = Path(pool.__file__)


class ScalingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "data").mkdir(mode=0o700)

    def register(self, spec, **kw):
        with mock.patch("subprocess.Popen") as popen:  # registration must never start a process
            names = pool.register(self.root, "18790", spec, "a/one", "grok-x", **kw)
            popen.assert_not_called()
        return names

    def configs(self):
        return {p.stem: json.loads(p.read_text()) for p in (self.root / "workers").glob("*.json")}

    def test_no_ceiling_for_5_10_32_50_100(self):
        for n in (5, 10, 32, 50, 100):
            with self.subTest(n=n):
                root = Path(tempfile.mkdtemp(dir=self.root))
                (root / "data").mkdir(mode=0o700)
                names = pool.register(root, "1", {"claude": n}, "a/one", "m")
                self.assertEqual(len(names), n)
                self.assertEqual(len(set(names)), n)
                self.assertEqual(names[-1], f"agents-claude-{n}")
                configs = [json.loads(p.read_text()) for p in (root / "workers").glob("*.json")]
                self.assertEqual(len({c["node_id"] for c in configs}), n)
                self.assertEqual(len({c["token"] for c in configs}), n)
                self.assertEqual(len({c["work_dir"] for c in configs}), n)

    def test_parse_accepts_any_count_and_rejects_only_invalid(self):
        self.assertEqual(pool.parse_spec("claude=100,codex=32,grok=5,future-ai=1000"),
                         {"claude": 100, "codex": 32, "grok": 5, "future-ai": 1000})
        self.assertEqual(pool.parse_spec("claude=0"), {"claude": 0})
        for bad in ("claude=-1", "claude=1.5", "claude=x", "claude=", "claude=1,claude=2", "Claude=1", "=3", ""):
            with self.assertRaises(SystemExit, msg=bad):
                pool.parse_spec(bad)
        self.assertFalse(hasattr(pool, "MAX_PER_PROVIDER"))

    def test_multi_digit_ids_and_numeric_order(self):
        names = self.register({"claude": 12, "codex": 32})
        self.assertIn("agents-claude-12", names)
        self.assertIn("agents-codex-32", names)
        shuffled = sorted(names)  # lexicographic puts -10 before -2
        self.assertLess(shuffled.index("agents-claude-10"), shuffled.index("agents-claude-2"))
        ordered = sorted(names, key=pool.worker_sort_key)
        self.assertLess(ordered.index("agents-claude-2"), ordered.index("agents-claude-10"))
        self.assertEqual(pool.worker_sort_key("agents-claude-12"), ("claude", 12, "agents-claude-12"))
        self.assertEqual(pool.worker_sort_key("agents-future-ai-100")[:2], ("future-ai", 100))

    def test_registration_is_idempotent(self):
        first = self.register({"claude": 12, "codex": 3})
        before = self.configs()
        second = self.register({"claude": 12, "codex": 3})
        self.assertEqual(first, second)
        self.assertEqual(self.configs(), before)  # same credentials, no duplicates
        self.assertEqual(len(before), 15)
        with pool.Store(self.root / "data" / "forge.sqlite3").db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM nodes").fetchone()[0], 15)

    def test_growing_one_provider_leaves_others_untouched(self):
        self.register({"claude": 3, "codex": 2, "grok": 1})
        before = self.configs()
        names = self.register({"claude": 40, "codex": 2, "grok": 1})
        after = self.configs()
        self.assertEqual(len(names), 43)
        for name, config in before.items():
            self.assertEqual(after[name], config)
        self.assertEqual(sum(n.startswith("agents-claude-") for n in after), 40)
        self.assertEqual(sum(n.startswith("agents-codex-") for n in after), 2)

    def test_each_worker_keeps_its_own_identity_and_single_provider(self):
        self.register({"claude": 11, "grok": 2, "future": 1})
        for name, config in self.configs().items():
            provider = pool.WORKER_NAME.match(name).group(1)
            self.assertEqual(config["name"], name)
            self.assertTrue(config["work_dir"].endswith(f"/work/{name}"))
            self.assertEqual(list(config["profiles"]), [f"agent.{provider}"])
            self.assertIn("--isolate", config["profiles"][f"agent.{provider}"]["argv"])

    def test_env_per_provider_and_cli_precedence(self):
        env = {"FORGE_WORKERS_CLAUDE": "12", "FORGE_WORKERS_CODEX": "32", "FORGE_WORKERS_GROK": "", "PATH": "x"}
        self.assertEqual(pool.resolve_spec(None, env), {"claude": 12, "codex": 32})
        self.assertEqual(pool.resolve_spec("codex=7,grok=50", env), {"claude": 12, "codex": 7, "grok": 50})
        for bad in ({"FORGE_WORKERS_CLAUDE": "-2"}, {"FORGE_WORKERS_CLAUDE": "many"}):
            with self.assertRaises(SystemExit):
                pool.resolve_spec(None, bad)
        with self.assertRaises(SystemExit):
            pool.resolve_spec(None, {})

    def test_installer_consumes_env_only_and_cli_worker_settings(self):
        """Installer must derive limits/targets from the same merged counts as the pool registrar."""
        installer = Path(__file__).resolve().parent.parent / "deploy" / "install-agents-user.sh"
        script = installer.read_text()
        self.assertIn("from scripts.register_worker_pool import resolve_spec", script)
        self.assertIn("spec = resolve_spec(sys.argv[1] or None)", script)
        self.assertIn('WORKER_SPEC_ARGS+=(--workers "$FORGE_AGENT_WORKERS")', script)
        self.assertIn("compgen -e", script)
        self.assertIn('python3 - "${FORGE_AGENT_WORKERS:-}"', script)
        syntax = subprocess.run(["bash", "-n", str(installer)], capture_output=True, text=True, timeout=15)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

    def test_cli_workers_flag_and_env_end_to_end(self):
        done = subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), "--port", "1", "--allowed-repos", "a/b",
                               "--workers", "claude=11"], capture_output=True, text=True, timeout=120,
                              env={"PATH": "/usr/bin:/bin", "FORGE_WORKERS_CODEX": "10"})
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.split()
        self.assertEqual(len(lines), 21)
        self.assertIn("agents-claude-11", lines)
        self.assertIn("agents-codex-10", lines)


if __name__ == "__main__":
    unittest.main()
