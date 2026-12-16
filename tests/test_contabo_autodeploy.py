"""Exercise the pinned runner with real local Git/SQLite and simulated services/GitHub."""

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from threading import Thread
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy/contabo"))
import policy
import release
import runtime
from runtime import CHAT, CONTROLLER, WORKER, Runtime, git, read_json

from deployment_maintenance import fenced
import forge_chat
from forge_chat_deploy_health import PATH as DEPLOY_HEALTH_PATH, health_token
import forge_link
from forge_link import Store
import multi_agent_inbox
import multi_agent_job_bridge


BASE = "a" * 40
NEW = "b" * 40


class GitHubFixture:
    def __init__(self):
        canonical = sorted(policy.REQUIRED)
        self.protected = True
        self.merge = True
        self.status = "completed"
        self.conclusion = "success"
        self.actual_jobs = list(canonical)
        self.required_checks = [{"context": name, "integration_id": 15368} for name in canonical]
        self.checks = [{"name": name, "url": f"https://api.github.com/check-runs/{index}", "head_sha": NEW,
                        "status": "completed", "conclusion": "success",
                        "app": {"slug": "github-actions", "id": 15368}}
                       for index, name in enumerate(canonical)]
        self.statuses = []

    def get(self, path, *, pages=False, optional=False):
        if path == "branches/main":
            return {"protected": self.protected, "commit": {"sha": NEW}}
        if path == "rules/branches/main":
            return [[{"type": "pull_request"}, {"type": "required_status_checks",
                       "parameters": {"required_status_checks": self.required_checks}}]]
        if path == "branches/main/protection":
            return {}
        if path.startswith("commits/") and "/pulls?" in path:
            sha = path.split("/")[1]
            return [[{"merged_at": "now", "merge_commit_sha": sha if self.merge else BASE,
                      "base": {"ref": "main", "repo": {"full_name": policy.REPO}}}]]
        if path.startswith("actions/workflows/"):
            return {"workflow_runs": [{
                "path": policy.WORKFLOW, "head_branch": "main", "event": "push", "head_sha": NEW,
                "head_repository": {"full_name": policy.REPO},
                "status": self.status, "conclusion": self.conclusion, "id": 1, "run_attempt": 2,
            }]}
        if path.startswith("actions/runs/1/attempts/2/jobs?"):
            return [{"jobs": [{"name": check["name"], "check_run_url": check["url"], "run_id": 1,
                              "run_attempt": 2, "head_sha": NEW, "status": "completed", "conclusion": "success"}
                             for check in self.checks if check["name"] in self.actual_jobs]}]
        if "/check-runs?" in path:
            return [{"check_runs": self.checks}]
        if "/status?" in path:
            return [{"statuses": self.statuses}]
        raise AssertionError(path)


class PolicyTests(unittest.TestCase):
    def test_latest_successful_main_attempt_and_all_protected_checks(self):
        github = GitHubFixture()
        required = policy.verify_main(NEW, [NEW], github.get)
        policy.verify_ci(NEW, required, github.get)
        github.required_checks.append({"context": "second workflow", "integration_id": 99})
        required = policy.verify_main(NEW, [NEW], github.get)
        with self.assertRaisesRegex(policy.Hold, "branch protection is missing"):
            policy.verify_ci(NEW, required, github.get)

    def test_pending_failed_cancelled_and_partial_rerun(self):
        for status, conclusion in (("in_progress", None), ("completed", "failure"), ("completed", "cancelled")):
            with self.subTest(status=status, conclusion=conclusion):
                github = GitHubFixture()
                github.status, github.conclusion = status, conclusion
                with self.assertRaisesRegex(policy.Hold, "CI is not green"):
                    policy.verify_ci(NEW, set(), github.get)
        github = GitHubFixture()
        github.actual_jobs.remove("tests (3.11)")
        with self.assertRaisesRegex(policy.Hold, "latest CI attempt"):
            policy.verify_ci(NEW, set(), github.get)

    def test_reject_direct_push_unprotected_branch_and_non_green_external_status(self):
        github = GitHubFixture()
        github.merge = False
        with self.assertRaisesRegex(policy.Hold, "without a merged PR"):
            policy.verify_main(NEW, [NEW], github.get)
        github.protected = False
        with self.assertRaisesRegex(policy.Hold, "not protected"):
            policy.verify_main(NEW, [NEW], github.get)
        github.statuses.append({"context": "external CI", "state": "pending"})
        with self.assertRaisesRegex(policy.Hold, "commit status is not green"):
            policy.verify_ci(NEW, set(), github.get)

    def test_selective_service_plan(self):
        self.assertEqual(policy.classify(["chat/app.js", "docs/a.md"]), {"ui"})
        self.assertEqual(policy.classify(["forge_chat.py", "forge_chat_deploy_health.py"]), {"chat"})
        self.assertEqual(policy.classify(["multi_agent_inbox.py", "static/app.js"]), {"controller"})
        self.assertEqual(policy.classify(["forge_link.py"]), {"controller", "workers"})
        self.assertEqual(policy.classify(["scripts/agent_runner.py"]), {"workers"})
        self.assertEqual(policy.classify(["scripts/agent_runner.py", "config/agent_catalog.json"]), {"controller", "workers"})
        self.assertEqual(policy.classify(["requirements-build.lock.txt", "deploy/forge-link-controller.service"]), {"operator"})


class HealthTests(unittest.TestCase):
    """Exercise real runner HTTP checks against loopback gateway and controller."""

    ADMIN = "fixture-controller-admin-token"
    INITIAL = "fixture-bootstrap-password"
    ROTATED = "fixture-rotated-password"

    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.host = Runtime(home, home / "state")
        self.host.db.parent.mkdir(parents=True, mode=0o700)
        self.store = Store(self.host.db)
        shutil.copytree(ROOT / "chat", self.host.app / "chat")
        self.capability = self.host.app / "forge_chat_deploy_health.py"
        self.capability.touch()
        self.workers = {WORKER: self.host.root / "worker.json",
                        "forge-link-agents-worker@agents-claude-1.service": self.host.root / "workers/agents-claude-1.json",
                        "forge-link-agents-worker@agents-claude-2.service": self.host.root / "workers/agents-claude-2.json"}
        for path in self.host.config_paths(self.workers):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("isolated configuration")
        self.nodes = {}
        for unit, path in self.workers.items():
            node = self.register(unit, online=True)
            path.write_text(json.dumps({"node_id": node}))
            self.nodes[unit] = node

        (self.host.root / "admin.token").write_text(self.ADMIN)
        self.auth = self.host.root / "chat/chat-auth.json"
        self.auth.write_text(json.dumps({"password_hash": forge_chat.hash_password(self.INITIAL)}))
        self.initial = self.host.root / "chat/initial-password.txt"
        self.sessions = self.host.root / "chat/chat-sessions.json"
        self.controller = forge_link.Controller(("127.0.0.1", 0), self.store,
                                               {"admin_hash": forge_link.digest(self.ADMIN)})
        self.controller_url = self.start(self.controller)
        self.controller.config["url"] = self.controller_url
        self.enterContext(mock.patch.object(runtime, "CONTROLLER_URL", self.controller_url))
        self.enterContext(mock.patch.object(self.host, "service", return_value={"ActiveState": "active"}))
        self.enterContext(mock.patch("multi_agent_processor.status", return_value={
            "autonomous": True, "problem": None, "inbox": {}, "results": {},
        }))

    def start(self, server):
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        return f"http://127.0.0.1:{server.server_port}"

    def start_gateway(self):
        gateway = forge_chat.Gateway(("127.0.0.1", 0), forge_chat.Controller(self.controller_url, self.ADMIN),
                                    read_json(self.auth)["password_hash"], forge_chat.Sessions(self.sessions))
        self.chat_url = self.start(gateway)
        self.enterContext(mock.patch.object(runtime, "CHAT_URL", self.chat_url))
        return gateway

    def register(self, name, *, online=False):
        node = self.store.add_node({"name": name})["id"]
        if online:
            self.store.heartbeat(node, {"capabilities": ["system.info"]})
        return node

    def check(self):
        self.host.health(self.workers, self.host.config_digest(self.workers))

    def test_rotated_password_with_stale_or_removed_bootstrap_file(self):
        self.initial.write_text(self.INITIAL)
        with (mock.patch.object(forge_chat.getpass, "getpass", return_value=self.ROTATED),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            self.assertEqual(forge_chat.main(["set-password", "--data", str(self.auth.parent)]), 0)
        self.assertTrue(forge_chat.check_password(self.ROTATED, read_json(self.auth)["password_hash"]))
        gateway = self.start_gateway()
        with mock.patch.object(gateway.sessions, "create") as create, \
                mock.patch.object(forge_chat, "check_password") as login:
            self.check()
            self.initial.unlink()
            self.check()
            create.assert_not_called()
            login.assert_not_called()
        self.assertFalse(self.sessions.exists())
        self.assertEqual(gateway.throttle.recent, [])

    def test_password_verifier_drift_prevents_a_positive_canary(self):
        self.start_gateway()
        self.auth.write_text(json.dumps({"password_hash": forge_chat.hash_password(self.ROTATED)}))
        with self.assertRaisesRegex(policy.Hold, "HTTP 401 on /api/chat/deploy-health"):
            self.check()

    def test_legacy_gateway_bootstrap_or_rollback_uses_the_public_auth_boundary(self):
        self.capability.unlink()
        self.start_gateway()
        with mock.patch.object(forge_chat.Handler, "deploy_health") as canary:
            self.check()
            canary.assert_not_called()

    def test_expected_canary_cannot_fall_back_when_route_is_missing(self):
        self.start_gateway()
        with mock.patch.object(forge_chat.Handler, "deploy_health", side_effect=forge_chat.Refused(404, "missing")):
            with self.assertRaisesRegex(policy.Hold, "HTTP 404 on /api/chat/deploy-health"):
                self.check()

    def test_gateway_queue_failure_fails_the_canary(self):
        gateway = self.start_gateway()
        with mock.patch.object(gateway.controller, "call", side_effect=forge_chat.Refused(502, "unavailable")):
            with self.assertRaisesRegex(policy.Hold, "HTTP 502 on /api/chat/deploy-health"):
                self.check()

    def test_extra_remote_and_stale_nodes_do_not_fail_managed_inventory(self):
        self.start_gateway()
        self.register("remote Windows", online=True)
        self.register("old offline Linux")
        self.store.revoke_node(self.register("retired remote"))
        self.check()

    def test_missing_offline_revoked_or_duplicate_managed_identity_fails(self):
        self.start_gateway()
        unit, path = next(iter(self.workers.items()))
        managed = self.nodes[unit]
        remaining = next(node for node in self.nodes.values() if node != managed)
        for node in ("unknown", remaining):
            with self.subTest(node=node):
                path.write_text(json.dumps({"node_id": node}))
                with self.assertRaisesRegex(policy.Hold, "managed worker"):
                    self.check()
        path.write_text(json.dumps({"node_id": managed}))
        with self.store.db() as db:
            db.execute("UPDATE nodes SET last_seen=0 WHERE id=?", (managed,))
        with self.assertRaisesRegex(policy.Hold, "managed worker"):
            self.check()
        self.store.heartbeat(managed, {"capabilities": ["system.info"]})
        self.store.revoke_node(managed)
        with self.assertRaisesRegex(policy.Hold, "managed worker"):
            self.check()

    def test_canary_never_grants_chat_session_or_works_over_proxied_requests(self):
        self.start_gateway()
        token = health_token(self.ADMIN, read_json(self.auth)["password_hash"])
        for headers, expected in (
            ({}, 401),
            ({"Authorization": "Bearer " + self.ADMIN}, 401),
            ({"Authorization": "Bearer " + token, "CF-Connecting-IP": "192.0.2.1"}, 404),
            ({"Authorization": "Bearer " + token, "Host": "public.example"}, 404),
        ):
            with self.subTest(expected=expected):
                request = urllib.request.Request(self.chat_url + DEPLOY_HEALTH_PATH, headers=headers)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(request)
                with error.exception as response:
                    self.assertEqual(response.code, expected)
        request = urllib.request.Request(self.chat_url + DEPLOY_HEALTH_PATH,
                                         headers={"Authorization": "Bearer " + token})
        with urllib.request.urlopen(request) as response:
            self.assertEqual(json.load(response), {"ok": True})
            self.assertIsNone(response.headers.get("Set-Cookie"))
        runtime.request(self.chat_url, "/api/chat/state", token=token, expected=401)
        runtime.request(self.controller_url, "/api/state", token=token, expected=401)
        self.assertFalse(self.sessions.exists())


class SimulatedHost(Runtime):
    def __init__(self, home, state):
        super().__init__(home, state)
        self.restarts = []
        self.checked = []
        self.fail_at = None
        self.failure = None
        self.append_during_restart = False

    def main(self):
        return self.head(self.mirror, "refs/heads/main")

    def legacy_inactive(self):
        pass

    def inventory(self):
        return {WORKER: self.root / "worker.json",
                "forge-link-agents-worker@agents-claude-1.service": self.root / "workers/agents-claude-1.json",
                "forge-link-agents-worker@agents-claude-2.service": self.root / "workers/agents-claude-2.json"}

    def health_retry(self, workers, config, *, maintenance=False):
        sha = self.head(self.app)
        self.checked.append(sha)
        assert self.config_digest(workers) == config
        if sha == self.fail_at:
            raise self.failure
        # Exercise the real candidate's startup against the fenced database.
        Store(self.db)

    def busy(self, owner, workers, *, recovering=False):
        return self.activity(owner)

    def restart(self, units):
        self.restarts.append(tuple(units))
        if self.append_during_restart and len(self.restarts) == 1:
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("INSERT INTO jobs (id,title,type,payload,status,created,timeout) "
                           "VALUES ('new','queued during maintenance','system.info','{}','queued',0,20)")

    def process_cwd(self, _):
        return self.app

    def sync_stage(self, stage):
        pass


class SimulatedCrash(BaseException):
    pass


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.source = self.home / "source"
        self.source.mkdir()
        self.state = self.home / "state"
        self.state.mkdir(mode=0o700)
        self.host = SimulatedHost(self.home, self.state)
        self.host.root.mkdir()
        self.host.db.parent.mkdir(mode=0o700)
        store = Store(self.host.db)
        with store.db() as db:
            multi_agent_inbox.create_schema(db)
            multi_agent_job_bridge.create_schema(db)
            db.execute("INSERT INTO jobs (id,title,type,payload,status,created,timeout,result) "
                       "VALUES ('old','finished','system.info','{}','succeeded',0,20,'{}')")
        for path in self.host.config_paths(self.host.inventory()):
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text("fixture: never production data\n")
        self.config = self.host.config_digest(self.host.inventory())
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

        git(self.source, "init", "--quiet")
        git(self.state, "init", "--bare", "--template=", str(self.host.mirror))
        (self.source / "chat").mkdir()
        self.base = self.commit({"forge_link.py": "print('fixture')\n", "chat/index.html": "old ui\n"})
        self.host.stage("full", self.base, self.host.app)
        self.provenance = mock.Mock(return_value=set())
        self.checks = mock.Mock()
        self.deploy = release.Releases(self.host, self.provenance, self.checks)
        self.deploy.bootstrap(self.base)

    def commit(self, replacements):
        for name, contents in replacements.items():
            path = self.source / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(contents)
        git(self.source, "add", "-A")
        git(self.source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--quiet", "-m", "fixture")
        git(self.host.mirror, "fetch", "--quiet", str(self.source), "HEAD:refs/heads/main")
        return self.host.main()

    def assert_live(self, logical, backend):
        state = read_json(self.deploy.current)["live"]
        self.assertEqual((state["sha"], state["backend"], self.host.head(self.host.app)),
                         (logical, backend, backend))
        self.assertFalse(self.deploy.pending.exists())
        with closing(sqlite3.connect(self.host.db)) as db:
            self.assertFalse(fenced(db))

    def test_stale_ui_pin_is_replaced_by_verified_checkout_on_bootstrap(self):
        stale = self.home / ".local/state/forge-chat-autodeploy"
        stale.mkdir(parents=True)
        (stale / "deployed.tsv").write_text(BASE + "\told asset reference\n")
        self.deploy.current.unlink()
        self.deploy.bootstrap(self.base)
        self.assert_live(self.base, self.base)
        self.assertEqual((stale / "deployed.tsv").read_text(), BASE + "\told asset reference\n")

    def test_ci_hold_never_stages_or_restarts(self):
        self.commit({"forge_link.py": "# new\n"})
        self.checks.side_effect = policy.Hold("CI is not green")
        with mock.patch.object(self.host, "stage", wraps=self.host.stage) as stage:
            with self.assertRaisesRegex(policy.Hold, "CI is not green"):
                self.deploy.poll()
            stage.assert_not_called()
        self.assert_live(self.base, self.base)
        self.assertEqual(self.host.restarts, [])

    def test_ui_only_fast_swap_preserves_checkout_and_can_rollback_while_busy(self):
        target = self.commit({"chat/index.html": "fresh ui\n"})
        with mock.patch.object(self.host, "fence", side_effect=AssertionError("UI fenced jobs")):
            self.deploy.poll()
            self.assert_live(target, self.base)
            self.assertEqual((self.host.app / "chat/index.html").read_text(), "fresh ui\n")
            self.deploy.rollback()
        self.assert_live(self.base, self.base)
        self.assertEqual(self.host.restarts, [])
        self.assertTrue(self.deploy.paused.exists())

    def test_backend_restarts_only_affected_services_and_keeps_state(self):
        self.host.append_during_restart = True
        target = self.commit({"multi_agent_inbox.py": "# new\n"})
        self.deploy.poll()
        self.assert_live(target, target)
        self.assertEqual(self.host.restarts, [(CONTROLLER,)])
        self.assertEqual(self.provenance.call_count, 2)
        self.assertEqual(self.host.config_digest(self.host.inventory()), self.config)
        with closing(sqlite3.connect(self.host.db)) as db:
            self.assertEqual(db.execute("SELECT id,status,result FROM jobs ORDER BY id").fetchall(),
                             [("new", "queued", None), ("old", "succeeded", "{}")])
        backup, = (self.state / "backups").iterdir()
        manifest = read_json(backup / "manifest.json")
        self.assertEqual(manifest["release"]["sha"], self.base)
        with closing(sqlite3.connect(backup / "forge.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("SELECT id,result FROM jobs").fetchall(), [("old", "{}")])
        self.deploy.poll()
        self.assertEqual(self.host.restarts, [(CONTROLLER,)])

    def test_active_job_defers_then_retries_without_cancel_or_data_restore(self):
        target = self.commit({"forge_chat.py": "# new gateway\n"})
        with closing(sqlite3.connect(self.host.db)) as db, db:
            db.execute("UPDATE jobs SET status='running',result=NULL WHERE id='old'")
        with mock.patch("release.time.monotonic", side_effect=[0, 31]):
            with self.assertRaisesRegex(policy.Hold, "running job"):
                self.deploy.poll()
        self.assert_live(self.base, self.base)
        self.assertEqual(self.host.restarts, [])
        with closing(sqlite3.connect(self.host.db)) as db, db:
            self.assertEqual(db.execute("SELECT status,cancel_requested FROM jobs").fetchone(), ("running", 0))
            db.execute("UPDATE jobs SET status='succeeded',result='42' WHERE id='old'")
        self.deploy.poll()
        self.assert_live(target, target)
        self.assertEqual(self.host.restarts, [(CHAT,)])

    def test_health_failure_restores_code_and_preserves_queue_entries(self):
        target = self.commit({"forge_link.py": "# failed candidate\n"})
        self.host.fail_at, self.host.failure = target, policy.Hold("failed health")
        self.host.append_during_restart = True
        with self.assertRaisesRegex(policy.Hold, "failed health"):
            self.deploy.poll()
        self.assert_live(self.base, self.base)
        ordered = (CONTROLLER, *sorted(self.host.inventory()))
        self.assertEqual(self.host.restarts, [ordered, ordered])
        self.assertEqual(read_json(self.deploy.reject), {"sha": target})
        with closing(sqlite3.connect(self.host.db)) as db:
            self.assertEqual(db.execute("SELECT id FROM jobs ORDER BY id").fetchall(), [("new",), ("old",)])
        self.deploy.poll()
        self.assertEqual(self.host.restarts, [ordered, ordered])

    def test_post_exchange_drift_does_not_launch_the_unverified_candidate(self):
        target = self.commit({"forge_chat.py": "# expected gateway\n"})
        exchange = self.deploy.exchange
        started = []

        def alter_after_exchange(transaction):
            exchange(transaction)
            if self.host.head(self.host.app) == target:
                (self.host.app / "forge_chat.py").write_text("# unexpected contents\n")

        with (mock.patch.object(self.deploy, "exchange", side_effect=alter_after_exchange),
              mock.patch.object(self.host, "restart", side_effect=lambda units: started.append(self.host.head(self.host.app)))):
            with self.assertRaisesRegex(policy.Hold, "files differ"):
                self.deploy.poll()
        self.assert_live(self.base, self.base)
        self.assertEqual(started, [self.base])

    def test_backup_failure_never_swaps_or_leaves_assignments_fenced(self):
        self.commit({"forge_chat.py": "# backup fails before restart\n"})
        with mock.patch.object(self.host, "backup", side_effect=policy.Hold("backup failed")):
            with self.assertRaisesRegex(policy.Hold, "backup failed"):
                self.deploy.poll()
        self.assert_live(self.base, self.base)
        self.assertEqual(self.host.restarts, [])

    def test_restart_failure_restores_old_tree_and_restarts_known_units(self):
        self.commit({"scripts/agent_runner.py": "# worker release\n"})
        restart = self.host.restart
        calls = []

        def fail_once(services):
            calls.append(tuple(services))
            if len(calls) == 1:
                raise policy.Hold("restart failed")
            restart(services)

        with mock.patch.object(self.host, "restart", side_effect=fail_once):
            with self.assertRaisesRegex(policy.Hold, "restart failed"):
                self.deploy.poll()
        self.assert_live(self.base, self.base)
        workers = tuple(sorted(self.host.inventory()))
        self.assertEqual(calls, [workers, workers])
        self.assertEqual(self.host.restarts, [workers])

    def test_verified_rollback_recovers_without_a_second_restart(self):
        target = self.commit({"forge_chat.py": "# rejected candidate\n"})
        self.host.fail_at, self.host.failure = target, policy.Hold("failed health")
        remove = release.remove

        def interrupted_after_unfence(path):
            if path == self.deploy.pending:
                raise SimulatedCrash()
            remove(path)

        with mock.patch("release.remove", side_effect=interrupted_after_unfence):
            with self.assertRaises(SimulatedCrash):
                self.deploy.poll()
        self.assertEqual(read_json(self.deploy.pending)["phase"], "rolled_back_verified")
        with closing(sqlite3.connect(self.host.db)) as db, db:
            db.execute("UPDATE jobs SET status='running' WHERE id='old'")
        self.deploy.recover()
        self.assert_live(self.base, self.base)
        self.assertEqual(self.host.restarts, [(CHAT,), (CHAT,)])

    def test_recover_after_interruption_between_swap_and_commit(self):
        target = self.commit({"forge_chat.py": "# crash candidate\n"})
        self.host.fail_at, self.host.failure = target, SimulatedCrash()
        with self.assertRaises(SimulatedCrash):
            self.deploy.poll()
        self.assertTrue(self.deploy.pending.exists())
        self.assertEqual(self.host.head(self.host.app), target)
        self.deploy.recover()
        self.assert_live(self.base, self.base)
        self.assertEqual(self.host.restarts, [(CHAT,), (CHAT,)])
        self.deploy.recover()
        self.assertEqual(self.host.restarts, [(CHAT,), (CHAT,)])

    def test_recover_after_commit_never_restarts_active_work(self):
        target = self.commit({"forge_chat.py": "# committed before crash\n"})
        with mock.patch.object(self.host, "unfence", side_effect=SimulatedCrash):
            with self.assertRaises(SimulatedCrash):
                self.deploy.poll()
        self.assertEqual(self.host.restarts, [(CHAT,)])
        self.assertEqual(read_json(self.deploy.current)["live"]["sha"], target)
        self.deploy.recover()
        self.assert_live(target, target)
        self.assertEqual(self.host.restarts, [(CHAT,)])

    def test_second_run_cannot_hold_the_deploy_lock(self):
        path = self.state / "deploy.lock"
        with release.lock(path) as first:
            with release.lock(path) as second:
                self.assertTrue(first)
                self.assertFalse(second)
        with release.lock(path) as third:
            self.assertTrue(third)

    def test_sqlite_fence_rejects_new_claims_and_allows_existing_results(self):
        owner = "d" * 32
        with closing(sqlite3.connect(self.host.db)) as db, db:
            db.execute("UPDATE jobs SET status='running',result=NULL WHERE id='old'")
            db.execute("INSERT INTO jobs (id,title,type,payload,status,created,timeout) "
                       "VALUES ('new','queued','system.info','{}','queued',0,20)")
            db.execute("INSERT INTO agent_inbox (message_id,agent,mission_id,instruction) "
                       "VALUES ('msg','codex','mission','fixture')")
        self.host.fence(owner)
        store = Store(self.host.db)
        self.assertEqual(store.claim("unknown"), {"job": None})
        with store.db() as db:
            self.assertIsNone(multi_agent_inbox.claim(db, "codex"))
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("ALTER TABLE jobs ADD COLUMN unexpected INTEGER")
            db.execute("UPDATE jobs SET status='succeeded',result='42' WHERE id='old'")
        with closing(sqlite3.connect(self.host.db)) as db, db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "maintenance"):
                db.execute("UPDATE jobs SET status='running' WHERE id='new'")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "maintenance"):
                db.execute("UPDATE agent_inbox SET state='leased' WHERE message_id='msg'")
        self.host.unfence(owner)
        with store.db() as db:
            self.assertEqual(db.execute("SELECT status,result FROM jobs WHERE id='old'").fetchone()[:], ("succeeded", "42"))
            self.assertIsNotNone(multi_agent_inbox.claim(db, "codex"))
