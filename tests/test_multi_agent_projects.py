"""Multi-repository mission isolation: authorization, immutable binding and runner paths."""
import fcntl
import json
import shutil
import sqlite3
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from multi_agent_projects import (
    allowed_repositories, bind_mission, job_context, mission_project, work_branch,
)
from scripts import agent_runner


ENV = {
    "FORGE_GITHUB_REPOSITORY": "example-org/forge-link",
    "FORGE_AGENT_REPOSITORIES": "example-org/client-ops,example-org/beta-marketing-agent",
}


class RepositoryBindingTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")

    def tearDown(self):
        self.db.close()

    def test_allowlist_is_explicit_and_deduplicated(self):
        self.assertEqual(allowed_repositories(ENV), [
            "example-org/forge-link", "example-org/client-ops", "example-org/beta-marketing-agent",
        ])
        self.assertNotIn("../evil", allowed_repositories(dict(ENV, FORGE_AGENT_REPOSITORIES="../evil")))

    def test_new_mission_is_bound_to_repo_and_stable_branch(self):
        first = bind_mission(self.db, "chat-001", "example-org/client-ops", ENV)
        self.assertEqual(first["repository"], "example-org/client-ops")
        self.assertEqual(first["branch"], work_branch("example-org/client-ops", "chat-001"))
        self.assertEqual(job_context(self.db, "chat-001"),
                         {"repository": first["repository"], "work_branch": first["branch"]})
        self.assertEqual(bind_mission(self.db, "chat-001", None, ENV), first)
        with self.assertRaisesRegex(ValueError, "cannot change"):
            bind_mission(self.db, "chat-001", "example-org/beta-marketing-agent", ENV)
        self.assertEqual(mission_project(self.db, "chat-001"), first)

    def test_unlisted_and_malformed_repositories_rejected(self):
        for repo in ("example-org/secret-project", "../evil", "https://github.com/repo", 23, ""):
            with self.assertRaises(ValueError):
                bind_mission(self.db, "chat-002", repo, ENV)
        self.assertIsNone(mission_project(self.db, "chat-002"))

    def test_new_legacy_cli_mission_still_uses_original_workspace(self):
        project = bind_mission(self.db, "cli-original", None, ENV)
        self.assertEqual(project, {"repository": "example-org/forge-link", "branch": None})
        self.assertEqual(job_context(self.db, "cli-original"), {})

    def test_legacy_missions_remain_on_old_shared_checkout(self):
        self.db.execute("CREATE TABLE agent_messages (mission_id TEXT)")
        self.db.execute("INSERT INTO agent_messages VALUES ('old')")
        self.assertEqual(bind_mission(self.db, "old", None, ENV)["repository"], ENV["FORGE_GITHUB_REPOSITORY"])
        self.assertEqual(job_context(self.db, "old"), {})
        with self.assertRaises(ValueError):
            bind_mission(self.db, "old", "example-org/client-ops", ENV)

    def test_mission_known_only_to_the_task_queue_stays_legacy(self):
        # promoted work can sit in agent_inbox before any conversation message is recorded
        self.db.execute("CREATE TABLE agent_inbox (message_id TEXT, agent TEXT, mission_id TEXT)")
        self.db.execute("INSERT INTO agent_inbox VALUES ('m1', 'codex', 'old-1')")
        with self.assertRaises(ValueError):
            bind_mission(self.db, "old-1", "example-org/client-ops", ENV)
        self.assertEqual(bind_mission(self.db, "old-1", "example-org/forge-link", ENV)["branch"], None)
        self.assertIsNone(mission_project(self.db, "old-1"))

    def test_distinct_missions_have_distinct_branches(self):
        self.assertNotEqual(work_branch("example-org/forge-link", "one"),
                            work_branch("example-org/forge-link", "two"))
        self.assertNotEqual(work_branch("example-org/forge-link", "one"),
                            work_branch("example-org/client-ops", "one"))


class ProjectCheckoutTests(unittest.TestCase):
    def test_worker_rejects_unknown_repo_or_wrong_branch_before_clone(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaises(agent_runner.RunnerError):
                agent_runner.project_workdir(root, {
                    "repository": "someone/private", "mission_id": "m", "work_branch": "agent-work/foo"
                }, {"example-org/client-ops"})
            with self.assertRaises(agent_runner.RunnerError):
                agent_runner.project_workdir(root, {
                    "repository": "example-org/client-ops", "mission_id": "m", "work_branch": "main"
                }, {"example-org/client-ops"})
            self.assertFalse(list(root.iterdir()))

    def test_checkout_is_separate_and_reused_per_mission(self):
        allowed = {"example-org/client-ops", "example-org/beta-marketing-agent"}
        current = {}
        clones = []

        def fake_run(cmd, **kwargs):
            if "clone" in cmd:
                target = Path(cmd[4]) if cmd[1:3] == ["repo", "clone"] else Path(cmd[-1])
                target.mkdir(parents=True)
                (target / ".git").mkdir()
                clones.append(target)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if "switch" in cmd:
                current[Path(cmd[2]).name.removesuffix(".staging")] = cmd[-1]
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if "config" in cmd:
                slug = "/".join(Path(cmd[2]).parts[-3:-1])
                return subprocess.CompletedProcess(cmd, 0, "https://github.com/" + slug + ".git\n", "")
            if "branch" in cmd:
                return subprocess.CompletedProcess(cmd, 0, current[Path(cmd[2]).name] + "\n", "")
            raise AssertionError(cmd)

        with tempfile.TemporaryDirectory() as temp, \
                patch.object(agent_runner.shutil, "which", return_value="/usr/bin/gh"), \
                patch.object(agent_runner.subprocess, "run", side_effect=fake_run):
            a = {"repository": "example-org/client-ops", "mission_id": "client-1"}
            b = {"repository": "example-org/beta-marketing-agent", "mission_id": "beta-1"}
            a["work_branch"] = work_branch(a["repository"], a["mission_id"])
            b["work_branch"] = work_branch(b["repository"], b["mission_id"])
            first = agent_runner.project_workdir(Path(temp), a, allowed)
            second = agent_runner.project_workdir(Path(temp), b, allowed)
            again = agent_runner.project_workdir(Path(temp), a, allowed)
            self.assertNotEqual(first, second)
            self.assertEqual(first, again)
            self.assertEqual(len(clones), 2)


class RealGitCheckoutTests(unittest.TestCase):
    """Real git against a local origin (no network): crash recovery of mission checkouts."""
    REPO = "example-org/client-ops"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        origin = base / "origin"
        git = lambda *a, cwd=origin: subprocess.run(
            ["git", *a], cwd=cwd, check=True, capture_output=True,
            env={"PATH": "/usr/bin:/bin", "HOME": str(base / "home"), "GIT_CONFIG_NOSYSTEM": "1"})
        (base / "home").mkdir()
        origin.mkdir()
        git("init", "-q", "-b", "main")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        # every clone of the GitHub URL is served by the local origin
        (base / "home" / ".gitconfig").write_text(
            f'[url "{origin}"]\n\tinsteadOf = https://github.com/{self.REPO}.git\n')
        self.root = base / "projects"
        self.payload = {"repository": self.REPO, "mission_id": "chat-1",
                        "work_branch": work_branch(self.REPO, "chat-1")}
        patches = [patch.dict(agent_runner.os.environ, {"HOME": str(base / "home"), "PATH": "/usr/bin:/bin"}),
                   patch.object(agent_runner.shutil, "which", return_value=None)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def workdir(self):
        return agent_runner.project_workdir(self.root, self.payload, {self.REPO})

    def current_branch(self, path):
        return subprocess.run(["git", "-C", str(path), "branch", "--show-current"],
                              capture_output=True, text=True, check=True).stdout.strip()

    def test_checkout_lands_on_mission_branch_and_is_reused(self):
        first = self.workdir()
        self.assertEqual(self.current_branch(first), self.payload["work_branch"])
        self.assertEqual(self.workdir(), first)
        author = subprocess.run(["git", "-C", str(first), "config", "--local", "user.name"],
                                capture_output=True, text=True).stdout.strip()
        self.assertEqual(author, "Forge Link Agents")

    def test_interrupted_clone_is_recovered_on_retry(self):
        # a worker killed mid-clone used to leave a workspace that failed forever
        parent = self.root.resolve() / "example-org" / "client-ops"
        stale = parent / (agent_runner.hashlib.sha256((self.REPO + "\0chat-1").encode()).hexdigest()[:16] + ".staging")
        stale.mkdir(parents=True)
        (stale / "half-written").write_text("x")
        workdir = self.workdir()
        self.assertEqual(self.current_branch(workdir), self.payload["work_branch"])
        self.assertFalse(stale.exists())

    def test_checkout_survives_an_agent_switching_branches(self):
        # agents with a shell create their own branches; that must not break later jobs
        first = self.workdir()
        subprocess.run(["git", "-C", str(first), "switch", "-q", "-c", "codex/my-feature"], check=True)
        self.assertEqual(self.workdir(), first)

    def test_planted_staging_symlink_is_not_followed(self):
        parent = self.root.resolve() / "example-org" / "client-ops"
        parent.mkdir(parents=True)
        victim = Path(self.tmp.name) / "elsewhere"
        victim.mkdir()
        digest = agent_runner.hashlib.sha256((self.REPO + "\0chat-1").encode()).hexdigest()[:16]
        (parent / (digest + ".staging")).symlink_to(victim)
        workdir = self.workdir()
        self.assertEqual(list(victim.iterdir()), [])
        self.assertFalse(workdir.is_symlink())
        self.assertEqual(self.current_branch(workdir), self.payload["work_branch"])

    def test_failed_branch_creation_leaves_no_workspace(self):
        real_run = subprocess.run

        def fail_switch(cmd, *a, **kw):
            if "switch" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "boom")
            return real_run(cmd, *a, **kw)

        with patch.object(agent_runner.subprocess, "run", side_effect=fail_switch):
            with self.assertRaises(agent_runner.RunnerError):
                self.workdir()
        parent = self.root.resolve() / "example-org" / "client-ops"
        self.assertEqual([p.name for p in parent.iterdir() if p.is_dir()], [])
        self.assertEqual(self.current_branch(self.workdir()), self.payload["work_branch"])


class RunnerEndToEndTests(unittest.TestCase):
    """The runner as the worker launches it, with a fake provider CLI and a local origin."""
    REPO = "example-org/beta-marketing-agent"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        origin, home = self.base / "origin", self.base / "home"
        origin.mkdir()
        home.mkdir()
        run = lambda *a: subprocess.run(["git", *a], cwd=origin, check=True, capture_output=True,
                                        env={"PATH": "/usr/bin:/bin", "HOME": str(home)})
        run("init", "-q", "-b", "main")
        run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        (home / ".gitconfig").write_text(f'[url "{origin}"]\n\tinsteadOf = https://github.com/{self.REPO}.git\n')
        cli = self.base / "fake-cli"
        cli.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                       "print(json.dumps({'result': os.getcwd() + '|' + '|'.join(sys.argv[1:]), 'is_error': False}))\n")
        cli.chmod(0o755)
        # a PATH with git only: the runner then clones over plain git, which the local origin serves
        tools = self.base / "bin"
        tools.mkdir()
        (tools / "git").symlink_to(shutil.which("git"))
        self.cli, self.home, self.tools = str(cli), home, str(tools)

    def run_job(self, mission, extra=(), timeout=60, role=None):
        job = self.base / ("job-" + mission)
        job.mkdir(exist_ok=True)
        payload = {"instruction": "x", "mission_id": mission, "repository": self.REPO,
                   "work_branch": work_branch(self.REPO, mission), **({"role": role} if role else {})}
        (job / "payload.json").write_text(json.dumps(payload))
        env = {"PATH": self.tools, "HOME": str(self.home), "FORGE_JOB_DIR": str(job),
               "FORGE_PAYLOAD_PATH": str(job / "payload.json")}
        subprocess.run([sys.executable, str(Path(agent_runner.__file__)), "claude", "--access", "full", "--bin", self.cli,
                        "--projects-root", str(self.base / "projects"), "--allowed-repos", self.REPO,
                        "--timeout", str(timeout), *extra], env=env, capture_output=True, text=True, timeout=120)
        return json.loads((job / "result.json").read_text())

    def cwd(self, mission, **kw):
        return self.run_job(mission, **kw)["text"].split("|")[0]

    def test_director_of_a_bound_mission_inspects_read_only_inside_the_checkout(self):
        worker = self.run_job("chat-d")["text"].split("|")
        director = self.run_job("chat-d", role="director")["text"].split("|")
        self.assertEqual(director[0], worker[0])                       # the same, correct checkout
        argv = director[1:]
        self.assertNotIn("bypassPermissions", argv)                    # still never acts
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Grep,Glob,Bash")
        allowed = argv[argv.index("--allowedTools") + 1:]
        self.assertIn("Bash(gh issue view:*)", allowed)
        self.assertEqual([rule for rule in allowed if "push" in rule or "merge" in rule], [])

    def test_provider_runs_inside_the_mission_checkout(self):
        a, b = self.cwd("chat-a"), self.cwd("chat-b")
        self.assertNotEqual(a, b)
        self.assertEqual(Path(a).parent, Path(b).parent)
        self.assertEqual(self.cwd("chat-a"), a)  # a later agent reuses the same checkout

    def test_allowlist_with_spaces_matches_the_controller(self):
        # the controller strips entries, so the worker must accept what the chat offered
        result = self.run_job("chat-spaces", extra=("--allowed-repos", f" example-org/other , {self.REPO} ,"))
        self.assertNotIn("error", result)

    def test_worker_fails_closed_without_a_workspace_or_allowlist(self):
        def run(payload_extra, extra=()):
            job = self.base / ("job-closed-" + str(len(list(self.base.glob("job-closed-*")))))
            job.mkdir()
            (job / "payload.json").write_text(json.dumps({"instruction": "x", "mission_id": "chat-z", **payload_extra}))
            env = {"PATH": self.tools, "HOME": str(self.home), "FORGE_JOB_DIR": str(job),
                   "FORGE_PAYLOAD_PATH": str(job / "payload.json")}
            subprocess.run([sys.executable, str(Path(agent_runner.__file__)), "claude", "--access", "full", "--bin", self.cli,
                            "--workdir", str(self.base), *extra], env=env, capture_output=True, text=True, timeout=60)
            return json.loads((job / "result.json").read_text())
        bound = {"repository": self.REPO, "work_branch": work_branch(self.REPO, "chat-z")}
        self.assertIn("not configured", run(bound)["error"])                      # no --projects-root
        projects = self.base / "never"
        self.assertIn("not allowed", run(bound, ("--projects-root", str(projects)))["error"])  # empty allowlist
        self.assertIn("not allowed", run({"work_branch": "agent-work/x"}, ("--projects-root", str(projects)))["error"])
        self.assertFalse(projects.exists())                                         # nothing was cloned or created

    def test_workspace_io_failure_still_writes_a_readable_result(self):
        blocker = self.base / "not-a-directory"
        blocker.write_text("x")  # the projects root cannot be created under a file
        result = self.run_job("chat-io", extra=("--projects-root", str(blocker / "projects")))
        self.assertIn("mission workspace failure", result["error"])

    def test_busy_checkout_fails_cleanly_instead_of_hanging(self):
        workdir = Path(self.cwd("chat-busy"))
        with (workdir.parent / (workdir.name + ".execution.lock")).open("a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = self.run_job("chat-busy", timeout=2)
        self.assertIn("still working", result["error"])


if __name__ == "__main__":
    unittest.main()
