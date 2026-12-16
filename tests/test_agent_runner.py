"""The provider runner is exercised with fake CLIs: no network, no real models."""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
import unittest.mock
from pathlib import Path

RUNNER = Path(__file__).resolve().parent.parent / "scripts" / "agent_runner.py"


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.job = self.root / "job"
        self.job.mkdir()
        (self.job / "payload.json").write_text(json.dumps({"instruction": "Say hi", "mission_id": "m-1"}))

    def tearDown(self):
        self.tmp.cleanup()

    def fake(self, *parts):
        path = self.root / "fake-cli"
        path.write_text("#!/usr/bin/env python3\n" + "\n".join(textwrap.dedent(p) for p in parts))
        path.chmod(0o755)
        return str(path)

    def run_runner(self, provider, binary, *extra):
        env = dict(os.environ, FORGE_JOB_DIR=str(self.job), FORGE_PAYLOAD_PATH=str(self.job / "payload.json"),
                   ANTHROPIC_API_KEY="sk-must-not-leak-1234567890", FORGE_ADMIN_TOKEN="admin-must-not-leak",
                   OPENAI_API_KEY="sk-also-secret-1234567890", GH_TOKEN="ghp_secretsecretsecretsecret")
        done = subprocess.run([sys.executable, str(RUNNER), provider, "--bin", binary, *extra],
                              env=env, capture_output=True, text=True, timeout=60)
        result = json.loads((self.job / "result.json").read_text())
        return done, result

    def seen(self):
        return json.loads((self.root / "seen.json").read_text())

    RECORD = """
        import json, os, sys
        seen = {"argv": sys.argv[1:], "env": sorted(os.environ), "stdin": sys.stdin.read() if not sys.stdin.isatty() else ""}
        open(os.path.join(%r, "seen.json"), "w").write(json.dumps(seen))
    """

    def test_claude_runs_tool_less_with_scrubbed_environment(self):
        binary = self.fake(self.RECORD % str(self.root), 'print(json.dumps({"result": "hi from claude", "is_error": False}))')
        done, result = self.run_runner("claude", binary)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual({k: result[k] for k in ("provider", "access", "text")},
                         {"provider": "claude", "access": "read", "text": "hi from claude"})
        self.assertEqual(result["meta"]["model"]["status"], "unverified")  # fake CLI reports no model: never claimed as verified
        seen = self.seen()
        self.assertEqual(seen["stdin"], "Say hi")
        for flag in ("--tools", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"):
            self.assertIn(flag, seen["argv"])
        self.assertEqual(seen["argv"][seen["argv"].index("--tools") + 1], "")
        for name in ("ANTHROPIC_API_KEY", "FORGE_ADMIN_TOKEN", "OPENAI_API_KEY", "GH_TOKEN", "FORGE_JOB_DIR"):
            self.assertNotIn(name, seen["env"])

    def test_codex_is_read_only_and_returns_last_message(self):
        binary = self.fake(self.RECORD % str(self.root), """
            out = sys.argv[sys.argv.index("-o") + 1]
            open(out, "w").write("codex answer")
        """)
        done, result = self.run_runner("codex", binary, "--workdir", str(self.root))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(result["text"], "codex answer")
        argv = self.seen()["argv"]
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertEqual(argv[argv.index("-C") + 1], str(self.root))

    def test_grok_uses_ask_mode(self):
        binary = self.fake(self.RECORD % str(self.root), 'print(json.dumps({"result": "grok review", "is_error": False}))')
        done, result = self.run_runner("grok", binary)
        self.assertEqual(result["text"], "grok review")
        argv = self.seen()["argv"]
        self.assertEqual(argv[argv.index("--mode") + 1], "ask")
        self.assertEqual(argv[-1], "Say hi")

    def mission_payload(self, role="worker"):
        (self.job / "payload.json").write_text(json.dumps({
            "instruction": "Say hi", "mission_id": "m-1", "role": role, "repository": "a/b", "work_branch": "agent-work/forge-x"}))

    def test_scoped_github_token_config_is_never_silently_ignored(self):
        self.mission_payload()
        config = self.root / "github.json"
        config.write_text(json.dumps({"client_id": "x", "private_key": "/k", "repositories": {"c/d": {}}}))
        config.chmod(0o600)
        binary = self.fake('print("unused")')
        common = ("--projects-root", str(self.root / "projects"), "--allowed-repos", "a/b", "--github-read-config", str(config))
        done, result = self.run_runner("claude", binary, *common)  # config given, but the worker is not isolated
        self.assertEqual(done.returncode, 1)
        self.assertIn("--isolate", result["error"])
        done, result = self.run_runner("claude", binary, "--isolate", *common)  # isolated, but a/b has no binding
        self.assertEqual(done.returncode, 1)
        self.assertIn("refusing to use the worker's own login", result["error"])
        self.assertFalse((self.root / "projects").exists())  # nothing was cloned with ambient credentials

    def test_unknown_api_error_code_does_not_hide_a_quota_failure(self):
        binary = self.fake('import json, sys\nprint(json.dumps({"result": "You\'ve hit your session limit", "is_error": True, "api_error": "some_new_code"}))\nsys.exit(1)')
        _, result = self.run_runner("claude", binary)
        self.assertTrue(result["quota"])

    def test_unexpected_provider_output_after_a_full_access_run_is_marked_interrupted(self):
        binary = self.fake('print("[]")')  # valid JSON, wrong shape
        done, result = self.run_runner("claude", binary, "--access", "full")
        self.assertEqual(done.returncode, 1)
        self.assertIn("could not be processed", result["error"])
        self.assertTrue(result.get("interrupted"))  # work may have happened: the owner reconciles
        done, result = self.run_runner("claude", binary)  # read-only run: nothing to reconcile
        self.assertFalse(result.get("interrupted"))

    def test_very_long_instruction_reaches_claude_and_codex_untouched(self):
        brief = "BRIEF-START ñ 🎬\n" + ("requirement line\n" * 12000) + "BRIEF-END-MARKER"
        (self.job / "payload.json").write_text(json.dumps({"instruction": brief, "mission_id": "m-1"}, ensure_ascii=False), encoding="utf-8")
        binary = self.fake(self.RECORD % str(self.root), 'print(json.dumps({"result": "ok", "is_error": False}))')
        done, _ = self.run_runner("claude", binary)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.seen()["stdin"], brief)  # delivered on stdin: no argv limit, no truncation
        binary = self.fake(self.RECORD % str(self.root), 'open(sys.argv[sys.argv.index("-o") + 1], "w").write("ok")')
        done, _ = self.run_runner("codex", binary)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.seen()["stdin"], brief)

    def test_grok_refuses_a_prompt_the_os_cannot_pass_as_an_argument(self):
        (self.job / "payload.json").write_text(json.dumps({"instruction": "x" * 130_000, "mission_id": "m-1"}))
        binary = self.fake(self.RECORD % str(self.root), 'print(json.dumps({"result": "never", "is_error": False}))')
        done, result = self.run_runner("grok", binary)
        self.assertEqual(done.returncode, 1)
        self.assertIn("120 KB", result["error"])
        seen = self.seen()
        self.assertEqual(seen["argv"], ["--version"])  # the model probe only; the task itself is never started
        self.assertNotIn("x" * 1000, seen["stdin"])

    def test_quota_failure_is_flagged(self):
        binary = self.fake('import json, sys\nprint(json.dumps({"result": "You\'ve hit your limit", "is_error": True}))\nsys.exit(1)')
        done, result = self.run_runner("claude", binary)
        self.assertEqual(done.returncode, 1)
        self.assertTrue(result["quota"])
        self.assertNotIn("text", result)

    def test_ordinary_failure_is_not_quota(self):
        binary = self.fake('import sys\nprint("boom", file=sys.stderr)\nsys.exit(2)')
        done, result = self.run_runner("codex", binary, "--workdir", str(self.root))
        self.assertEqual(done.returncode, 1)
        self.assertFalse(result["quota"])

    def test_provider_timeout_marks_the_result_uncertain(self):
        done, result = self.run_runner("claude", self.fake("import time; time.sleep(5)"), "--timeout", "1")
        self.assertEqual(done.returncode, 1)
        self.assertTrue(result["interrupted"])

    def test_trusted_result_write_replaces_symlink_and_does_not_read_linked_provider_output(self):
        sentinel = self.root / "outside.txt"
        sentinel.write_text("trusted fixture")
        (self.job / "result.json").symlink_to(sentinel)
        binary = self.fake("""
            import os, sys
            out = sys.argv[sys.argv.index("-o") + 1]
            os.symlink(%r, out)
        """ % str(sentinel))
        done, result = self.run_runner("codex", binary)
        self.assertEqual(done.returncode, 1)
        self.assertEqual(result["error"], "provider produced no final message")
        self.assertFalse((self.job / "result.json").is_symlink())
        self.assertEqual(sentinel.read_text(), "trusted fixture")

    def test_empty_answer_is_a_failure(self):
        binary = self.fake('import json\nprint(json.dumps({"result": "  ", "is_error": False}))')
        done, result = self.run_runner("claude", binary)
        self.assertEqual(done.returncode, 1)
        self.assertIn("empty", result["error"])

    def test_glm_is_contemplated_but_unavailable(self):
        done, result = self.run_runner("glm", "/bin/true")
        self.assertEqual(done.returncode, 1)
        self.assertIn("GLM", result["error"])

    def set_role(self, role):
        (self.job / "payload.json").write_text(json.dumps({"instruction": "Say hi", "mission_id": "m-1", "role": role}))

    def test_full_access_lets_a_worker_act_with_each_providers_own_switch(self):
        self.set_role("worker")
        claude = self.fake(self.RECORD % str(self.root), 'print(json.dumps({"result": "ok", "is_error": False}))')
        _, result = self.run_runner("claude", claude, "--access", "full", "--workdir", str(self.root))
        argv = self.seen()["argv"]
        self.assertEqual(result["access"], "full")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
        self.assertNotIn("--tools", argv)
        codex = self.fake(self.RECORD % str(self.root), 'open(sys.argv[sys.argv.index("-o") + 1], "w").write("ok")')
        self.run_runner("codex", codex, "--access", "full", "--workdir", str(self.root))
        argv = self.seen()["argv"]
        self.assertEqual(argv[argv.index("--sandbox") + 1], "danger-full-access")
        grok = self.fake(self.RECORD % str(self.root), 'print(json.dumps({"result": "ok", "is_error": False}))')
        self.run_runner("grok", grok, "--access", "full", "--workdir", str(self.root))
        argv = self.seen()["argv"]
        self.assertIn("--force", argv)
        self.assertNotIn("ask", argv)

    def test_a_director_job_is_read_only_even_with_full_access(self):
        self.set_role("director")
        for provider, answer, extra in (
                ("claude", 'print(json.dumps({"result": "ok", "is_error": False}))', ()),
                ("codex", 'open(sys.argv[sys.argv.index("-o") + 1], "w").write("ok")', ("--workdir", str(self.root))),
                ("grok", 'print(json.dumps({"result": "ok", "is_error": False}))', ())):
            binary = self.fake(self.RECORD % str(self.root), answer)
            _, result = self.run_runner(provider, binary, "--access", "full", *extra)
            self.assertEqual(result["access"], "read", provider)
            argv = self.seen()["argv"]
            self.assertNotIn("bypassPermissions", argv)
            self.assertNotIn("danger-full-access", argv)
            self.assertNotIn("--force", argv)

    def test_pass_env_hands_only_named_variables_to_the_provider(self):
        binary = self.fake(self.RECORD % str(self.root), 'print(json.dumps({"result": "ok", "is_error": False}))')
        with unittest.mock.patch.dict(os.environ, {"GH_TOKEN": "gho_x", "OTHER_SECRET": "y"}):
            self.run_runner("claude", binary, "--pass-env", "GH_TOKEN")
        seen = self.seen()["env"]
        self.assertIn("GH_TOKEN", seen)
        self.assertNotIn("OTHER_SECRET", seen)

    def test_no_forge_or_agent_secret_reaches_any_provider(self):
        parent = {"FORGE_AGENT_SECRET_CLAUDE": "s1", "FORGE_AGENT_SECRET_CODEX": "s2", "FORGE_GITHUB_TOKEN": "t",
                  "FORGE_GITHUB_WEBHOOK_SECRET": "w", "CURSOR_API_KEY": "c", "XAI_API_KEY": "x"}
        for provider, extra in (("claude", ()), ("codex", ("--workdir", str(self.root))), ("grok", ())):
            with self.subTest(provider=provider):
                answer = ('print(json.dumps({"result": "ok", "is_error": False}))' if provider != "codex" else
                          'open(sys.argv[sys.argv.index("-o") + 1], "w").write("ok")')
                binary = self.fake(self.RECORD % str(self.root), answer)
                with unittest.mock.patch.dict(os.environ, parent):
                    done, result = self.run_runner(provider, binary, *extra)
                self.assertEqual(result.get("text"), "ok", done.stderr)
                for name in parent:
                    self.assertNotIn(name, self.seen()["env"])

    def test_missing_payload_still_reports_through_result_file(self):
        (self.job / "payload.json").unlink()
        binary = self.fake('print("unused")')
        done, result = self.run_runner("claude", binary)
        self.assertEqual(done.returncode, 1)
        self.assertIn("payload", result["error"])

    def test_non_ascii_answer_stays_under_the_result_file_limit(self):
        binary = self.fake('import json\nprint(json.dumps({"result": "é" * 20000, "is_error": False}))')
        _, result = self.run_runner("claude", binary)
        self.assertLess((self.job / "result.json").stat().st_size, 30000)

    def test_long_answer_is_truncated_explicitly(self):
        binary = self.fake('import json\nprint(json.dumps({"result": "x" * 40000, "is_error": False}))')
        _, result = self.run_runner("claude", binary)
        self.assertTrue(result["text"].endswith("[truncated]"))
        self.assertLess(len(result["text"].encode()), 22100)


if __name__ == "__main__":
    unittest.main()
