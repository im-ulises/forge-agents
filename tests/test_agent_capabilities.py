"""Model selection evidence and skill profiles in agent_runner, using stand-in provider CLIs."""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNNER = ROOT / "scripts" / "agent_runner.py"
GATE = ROOT / "scripts" / "skill_gate.py"
SKILL = "---\nname: {n}\ndescription: test skill\n---\nReply {n}-TOKEN\n"


class Rig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.work = self.root / "work"
        self.work.mkdir()
        self.job = self.root / "job"
        self.job.mkdir()

    def skill(self, base, name):
        path = self.work / base / name
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text(SKILL.format(n=name))

    def fake(self, *parts):
        path = self.root / "fake-cli"
        path.write_text("#!/usr/bin/env python3\n" + "\n".join(textwrap.dedent(p) for p in parts))
        path.chmod(0o755)
        return str(path)

    def run_runner(self, provider, binary, config=None, role="worker", access="full"):
        payload = {"instruction": "Do it", "mission_id": "m-1", "role": role}
        if config is not None:
            payload["agent_config"] = config
        (self.job / "payload.json").write_text(json.dumps(payload))
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "FORGE_JOB_DIR": str(self.job),
               "FORGE_PAYLOAD_PATH": str(self.job / "payload.json")}
        done = subprocess.run([sys.executable, str(RUNNER), provider, "--bin", binary, "--workdir", str(self.work), "--access", access],
                              env=env, capture_output=True, text=True, timeout=60)
        return done, json.loads((self.job / "result.json").read_text())

    def seen(self):
        return json.loads((self.home / "seen.json").read_text())


RECORD = """
    import json, os, sys
    argv = sys.argv[1:]
    if argv == ["--version"]:
        print("fake-cli 1.2.3"); raise SystemExit
    open(os.path.join(os.environ["HOME"], "seen.json"), "w").write(json.dumps({"argv": argv, "stdin": sys.stdin.read()}))
"""


class ModelTests(Rig):
    def claude(self, model_usage, config):
        binary = self.fake(RECORD, f'print(json.dumps({{"result": "done", "is_error": False, "modelUsage": {json.dumps(model_usage)}}}))')
        return self.run_runner("claude", binary, config)

    def test_requested_model_and_effort_reach_the_cli_and_the_observed_model_is_recorded(self):
        done, result = self.claude({"claude-opus-5-5": {}}, {"model": "opus", "effort": "high"})
        self.assertEqual(done.returncode, 0, done.stderr)
        argv = self.seen()["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertNotIn("--fallback-model", argv)  # a different model must never answer silently
        model = result["meta"]["model"]
        self.assertEqual((model["requested"], model["observed"], model["status"], model["cli_version"]),
                         ("opus", ["claude-opus-5-5"], "confirmed", "fake-cli 1.2.3"))

    def test_a_different_model_than_requested_is_flagged_in_the_answer(self):
        _, result = self.claude({"claude-sonnet-5-5": {}}, {"model": "opus", "effort": "high"})
        self.assertEqual(result["meta"]["model"]["status"], "mismatch")
        self.assertTrue(result["text"].startswith("⚠ Modelo solicitado: opus; modelo observado: claude-sonnet-5-5"))

    def test_a_model_the_provider_did_not_report_is_unverified_not_assumed(self):
        _, result = self.claude({}, {"model": "opus"})
        self.assertEqual(result["meta"]["model"]["status"], "unverified")

    def test_models_outside_the_verified_catalog_or_unavailable_are_refused_without_running_the_cli(self):
        binary = self.fake(RECORD, 'print(json.dumps({"result": "never", "is_error": False}))')
        for config in ({"model": "gpt-9"}, {"model": "fable"}, {"model": "opus", "effort": "turbo"}, {"model": "opus; rm -rf /"},
                       {"unknown": 1}, {"skills": ["../escape"]}):
            done, result = self.run_runner("claude", binary, config)
            self.assertEqual(done.returncode, 1, config)
            self.assertIn("error", result)
            self.assertFalse((self.home / "seen.json").exists(), config)

    def test_codex_effort_flag_does_not_use_legacy_session_files(self):
        binary = self.fake(RECORD, '''
            import pathlib
            out = argv[argv.index("-o") + 1]
            pathlib.Path(out).write_text("codex answer")
            print(json.dumps({"type": "thread.started", "thread_id": "01a1f26f-b697-7c50-b8f1-f478191d3273"}))
            d = pathlib.Path(os.environ["HOME"], ".codex", "sessions", "2026", "11", "19"); d.mkdir(parents=True)
            (d / "rollout-2026-11-19T07-12-50-01a1f26f-b697-7c50-b8f1-f478191d3273.jsonl").write_text(
                json.dumps({"type": "session_meta", "payload": {"cli_version": "0.166.0"}}) + "\\n" +
                json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol", "effort": "high"}}) + "\\n")
        ''')
        done, result = self.run_runner("codex", binary, {"model": "gpt-6.2-sol", "effort": "high"})
        self.assertEqual(done.returncode, 0, done.stderr)
        argv = self.seen()["argv"]
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-6.2-sol")
        self.assertIn('model_reasoning_effort="high"', argv)
        model = result["meta"]["model"]
        self.assertEqual((model["observed"], model["status"], model["observed_effort"]), ([], "unverified", None))
        self.assertIn("not a server confirmation", model["source"])
        self.assertIn("--ephemeral", argv)
        self.assertEqual(len(list((self.home / ".codex" / "sessions").rglob("rollout-*.jsonl"))), 1)

    def test_grok_never_claims_a_verified_model(self):
        binary = self.fake(RECORD, 'print(json.dumps({"result": "grok says hi", "is_error": False}))')
        _, result = self.run_runner("grok", binary, {"model": "grok-4.7-high"})
        model = result["meta"]["model"]
        self.assertEqual((model["requested"], model["observed"], model["status"]), ("grok-4.7-high", [], "unverified"))


class SkillGateTests(Rig):
    def gate(self, skill, allow="forge-allowed:a"):
        log = self.root / "events.jsonl"
        done = subprocess.run([sys.executable, str(GATE), "--allow", allow, "--log", str(log)],
                              input=json.dumps({"tool_name": "Skill", "tool_input": {"skill": skill}}), capture_output=True, text=True)
        return done, [json.loads(line) for line in log.read_text().splitlines()]

    def test_allowed_skill_passes_and_is_logged(self):
        done, rows = self.gate("forge-allowed:a")
        self.assertEqual((done.returncode, done.stdout), (0, ""))
        self.assertEqual([(r["skill"], r["allowed"]) for r in rows], [("forge-allowed:a", True)])

    def test_every_other_skill_is_denied_and_logged(self):
        for skill in ("dataviz", "forge-allowed:b", "", "forge-allowed:a "):
            done, rows = self.gate(skill)
            decision = json.loads(done.stdout)["hookSpecificOutput"]
            self.assertEqual(decision["permissionDecision"], "deny", skill)
            self.assertFalse(rows[-1]["allowed"])

    def test_unreadable_input_is_denied(self):
        done = subprocess.run([sys.executable, str(GATE), "--allow", "x", "--log", str(self.root / "e.jsonl")],
                              input="not json", capture_output=True, text=True)
        self.assertEqual(json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")


class ClaudeSkillTests(Rig):
    FAKE = '''
        import subprocess
        settings = json.loads(argv[argv.index("--settings") + 1])
        command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        plugin = argv[argv.index("--plugin-dir") + 1]
        for skill in ("forge-allowed:a", "dataviz"):  # the model tries an allowed skill and a bundled one
            subprocess.run(command, shell=True, input=json.dumps({"tool_input": {"skill": skill}}), text=True)
        names = sorted(os.listdir(os.path.join(plugin, "skills")))
        print(json.dumps({"type": "system", "subtype": "init", "skills": ["forge-allowed:a", "dataviz", "debug"], "model": "claude-opus-5-5"}))
        print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "forge-allowed:a"}}]}}))
        print(json.dumps({"type": "result", "result": "plugin has " + ",".join(names), "is_error": False, "modelUsage": {"claude-opus-5-5": {}}}))
    '''

    def test_only_the_allowed_project_skill_is_loaded_and_the_others_are_blocked_and_reported(self):
        self.skill(".claude/skills", "a")
        self.skill(".claude/skills", "b")  # exists in the repo but the owner did not allow it
        (self.home / ".claude" / "skills" / "global-one").mkdir(parents=True)
        (self.home / ".claude" / "skills" / "global-one" / "SKILL.md").write_text(SKILL.format(n="global-one"))
        done, result = self.run_runner("claude", self.fake(RECORD, self.FAKE), {"model": "opus", "effort": "high", "skills": ["a", "ghost"]})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(result["text"], "plugin has a")  # skill b never reached the plugin directory
        argv = self.seen()["argv"]
        self.assertNotIn("--disable-slash-commands", argv)  # needed for skills to load at all
        self.assertIn("--plugin-dir", argv)
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")  # user/project settings stay off
        self.assertIn("--strict-mcp-config", argv)
        skills = result["meta"]["skills"]
        self.assertEqual(skills["available"], {"project": ["a", "b"], "global": ["global-one"]})
        self.assertEqual(skills["allowed"], ["a", "ghost"])
        self.assertEqual(skills["missing"], ["ghost"])
        self.assertEqual([s["name"] for s in skills["invoked"]], ["forge-allowed:a"])
        self.assertEqual(skills["denied"], ["dataviz"])
        self.assertEqual(skills["builtin"], ["dataviz", "debug"])

    def test_without_a_grant_skills_stay_fully_disabled_as_before(self):
        self.skill(".claude/skills", "a")
        binary = self.fake(RECORD, 'print(json.dumps({"result": "ok", "is_error": False, "modelUsage": {}}))')
        done, result = self.run_runner("claude", binary, {"model": "opus", "skills": []})
        argv = self.seen()["argv"]
        self.assertIn("--disable-slash-commands", argv)
        self.assertNotIn("--plugin-dir", argv)
        self.assertEqual(result["meta"]["skills"]["available"]["project"], ["a"])  # available, but neither allowed nor invoked
        self.assertEqual((result["meta"]["skills"]["allowed"], result["meta"]["skills"]["invoked"]), ([], []))

    def test_a_director_or_read_only_job_never_gets_skills(self):
        self.skill(".claude/skills", "a")
        binary = self.fake(RECORD, 'print(json.dumps({"result": "ok", "is_error": False, "modelUsage": {}}))')
        for role, access in (("director", "full"), ("worker", "read")):
            self.run_runner("claude", binary, {"skills": ["a"]}, role=role, access=access)
            self.assertNotIn("--plugin-dir", self.seen()["argv"], (role, access))

    def test_a_skill_with_a_symlink_is_refused(self):
        self.skill(".claude/skills", "a")
        os.symlink("/etc/passwd", self.work / ".claude" / "skills" / "a" / "leak")
        done, result = self.run_runner("claude", self.fake(RECORD, self.FAKE), {"skills": ["a"]})
        self.assertEqual(done.returncode, 1)
        self.assertIn("link", result["error"])


class CodexSkillTests(Rig):
    FAKE = '''
        import pathlib
        pathlib.Path(argv[argv.index("-o") + 1]).write_text("codex answer")
        print(json.dumps({"type": "thread.started", "thread_id": "01a1f26f-b697-7c50-b8f1-f478191d3273"}))
        skill = [a for a in argv if a.startswith("skills.config=")]
        enabled = os.environ.get("ENABLED_SKILL")
        print(json.dumps({"type": "item.completed", "item": {"type": "command_execution", "exit_code": 0, "command": "/bin/bash -lc 'cat .agents/skills/a/SKILL.md'"}}))
        print(json.dumps({"type": "item.completed", "item": {"type": "command_execution", "exit_code": 0, "command": "cat " + os.getcwd() + "/.codex/skills/b/SKILL.md"}}))
    '''

    def test_every_skill_but_the_allowed_one_is_disabled_by_path_and_use_is_evidenced(self):
        self.skill(".agents/skills", "a")
        self.skill(".codex/skills", "b")
        (self.home / ".codex" / "skills" / "global-one").mkdir(parents=True)
        (self.home / ".codex" / "skills" / "global-one" / "SKILL.md").write_text(SKILL.format(n="global-one"))
        enabled = self.work / ".agents" / "skills" / "a"
        binary = self.fake(RECORD, self.FAKE.replace('os.environ.get("ENABLED_SKILL")', repr(str(enabled))))
        done, result = self.run_runner("codex", binary, {"model": "gpt-6.2-sol", "effort": "high", "skills": ["a"]})
        self.assertEqual(done.returncode, 0, done.stderr)
        argv = self.seen()["argv"]
        for flag in ("--ignore-user-config", "--ignore-rules"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--disable") + 1], "plugins")
        self.assertIn("apps", argv)
        self.assertIn("skills.bundled.enabled=false", argv)
        config = next(a for a in argv if a.startswith("skills.config="))
        self.assertIn(str(self.work / ".codex" / "skills" / "b" / "SKILL.md"), config)
        self.assertIn(str(self.home / ".codex" / "skills" / "global-one" / "SKILL.md"), config)
        self.assertNotIn(str(enabled / "SKILL.md"), config)  # the allowed one stays enabled
        skills = result["meta"]["skills"]
        self.assertEqual([s["name"] for s in skills["invoked"]], ["a"])  # found even though Codex used a relative path
        self.assertEqual(skills["outside_profile"], ["b"])
        self.assertEqual(skills["denied"], [])
        self.assertEqual(skills["available"], {"project": ["a", "b"], "global": ["global-one"]})

    def test_without_a_grant_nothing_is_enabled_and_nothing_is_invoked(self):
        self.skill(".agents/skills", "a")
        binary = self.fake(RECORD, self.FAKE.replace('os.environ.get("ENABLED_SKILL")', '"/nowhere"'))
        _, result = self.run_runner("codex", binary, {"skills": []})
        config = next(a for a in self.seen()["argv"] if a.startswith("skills.config="))
        self.assertIn(str(self.work / ".agents" / "skills" / "a" / "SKILL.md"), config)
        self.assertEqual(result["meta"]["skills"]["invoked"], [])


if __name__ == "__main__":
    unittest.main()
