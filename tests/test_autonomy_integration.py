"""Block G end-to-end: ForgeLink HTTP authority -> scripts/forge_autonomy.py supervisor ->
the REAL scripts/delivery_workflow.py Controller (isolated clones, bwrap, verifiers,
independent reviews, checkpoints, acceptance packet). Agents are deterministic fixture
processes (tests/fixtures/agent_fixture.py); no model, credential or network is used."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / "scripts"))
sys.path.insert(2, str(Path(__file__).resolve().parent))
import forge_autonomy as fa  # noqa: E402
from missions import plan_digest  # noqa: E402
from test_autonomy import ADMIN, Base  # noqa: E402

PYTHON = "/usr/bin/python3"


import delivery_workflow as dw  # noqa: E402

NAMESPACE_DENIED = ("No permissions to create new namespace", "setting up uid map: Permission denied",
                    "Creating new namespace failed")


def sandbox_problem():
    """Probe with the REAL engine's sandbox arguments (Controller.sandbox: /usr, /bin,
    /lib, /lib64 where present, /dev, /proc, tmpfs...). Skip only when the kernel or an
    enclosing development sandbox explicitly denies user namespaces; any other failure
    returns None so the real tests run and fail loudly instead of hiding behind a skip."""
    missing = [name for name, ok in (("bwrap", shutil.which("bwrap")), ("git", shutil.which("git")),
                                     (PYTHON, os.path.exists(PYTHON))) if not ok]
    if missing:
        return "missing: " + ", ".join(missing)
    with tempfile.TemporaryDirectory() as workspace:
        args = dw.Controller.sandbox(None, Path(workspace), False) + [PYTHON, "-c", "pass"]
        probe = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
    if probe.returncode != 0 and any(marker in probe.stderr for marker in NAMESPACE_DENIED):
        return ("user namespaces denied in THIS environment (may be a nested development sandbox; "
                "says nothing about the deployment host): " + probe.stderr.strip()[:160])
    return None


PROBLEM = sandbox_problem()


class Fixture(Base):
    def setUp(self):
        super().setUp()
        root = Path(self.temp.name)
        self.local = root / "local"
        self.local.mkdir(mode=0o700)
        self.fixtures = root / "fixtures"
        self.fixtures.mkdir(mode=0o700)
        shutil.copy(Path(__file__).resolve().parent / "fixtures" / "agent_fixture.py", self.fixtures / "agent.py")
        self.source = root / "repo"
        self.source.mkdir()
        (self.source / "README.md").write_text("fixture\n")
        env = {"PATH": "/usr/bin:/bin", "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
        for args in (["init", "-q"], ["add", "README.md"], ["commit", "-q", "-m", "base"]):
            subprocess.run(git + args, cwd=self.source, env=env, check=True, capture_output=True)
        self.base = subprocess.run(git + ["rev-parse", "HEAD"], cwd=self.source, env=env, check=True,
                                   capture_output=True, text=True).stdout.strip()
        token = self.local / "sup.token"
        fd = os.open(token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, b"supervisor-test-token\n")
        os.close(fd)
        self.policy = self.local / "policy.json"
        self.config = {"url": self.url, "token_file": str(token), "executor": "vps-test",
                       "policy_file": str(self.policy), "state_dir": str(self.local / "state"), "heartbeat_seconds": 0.2}

    def role(self, identity, provider, mode):
        return {"identity": identity, "provider": provider, "model": "fixture-model", "effort": "low", "timeout": 120,
                "argv": [PYTHON, "/home/agent/fixture/agent.py", mode, "--model", "{model}", "--effort", "{effort}"],
                "runtime_mounts": [{"source": str(self.fixtures), "target": "/home/agent/fixture", "write": False}]}

    def plan(self, blocks):
        check = lambda path: [PYTHON, "-c", f"import pathlib,sys; sys.exit(0 if pathlib.Path('{path}/out.txt').exists() else 1)"]
        return {"id": "fixture-delivery", "base": self.base, "source": str(self.source), "max_workers": 2,
                "blocks": [{"id": key, "deps": deps, "risk": "low", "risk_reason": "fixture", "mission": mission,
                            "paths": [key], "baseline_verifiers": [{"id": "health", "argv": [PYTHON, "-c", "pass"]}],
                            "verifiers": [{"id": "exists", "argv": check(key), "timeout": 60}],
                            "acceptance": [{"id": "written", "description": "file written", "verifiers": ["exists"]}],
                            "profiles": [{"review_depth": "low", "reason": "fixture", "evidence": "fixture",
                                          "developer": self.role("claude-dev", "claude", "dev"),
                                          "reviewer": self.role("codex-review", "codex", "review")}]}
                           for key, deps, mission in blocks],
                "integration": {"verifiers": [{"id": "all", "kind": "integration", "argv": [
                                    PYTHON, "-c", "import glob,sys; sys.exit(0 if len(glob.glob('*/out.txt')) == %d else 1)"
                                    % len(blocks)]}],
                                "acceptance": [{"id": "composed", "description": "all blocks", "verifiers": ["all"]}],
                                "reviewer": self.role("codex-final", "codex", "review"), "review_depth": "low"}}

    def approve_locally(self, plan):
        fa.write_private_json(self.policy, {"projects": {"proj": {
            "source": str(self.source), "run_root": str(self.local / "runs"),
            "approved_plan_hashes": [plan_digest(plan)]}}})

    def attempts(self):
        runs = self.local / "runs"
        return sorted("/" + str(p.relative_to(runs)) for p in runs.glob("*/*/attempts/*/*.json")
                      if not p.name.endswith(".provider.json"))

    def tick(self):
        return fa.Supervisor(self.config).tick(respect_interval=False)


@unittest.skipUnless(shutil.which("git") and shutil.which("bwrap"), "bwrap and git required")
class InfrastructureFailureTests(Fixture):
    def test_sandbox_refusal_preserves_phase_and_rounds_without_retry_loop(self):
        """Deterministic, test-scoped infrastructure failure: the engine's sandbox command
        is replaced, for this test only, by a bwrap invocation that bwrap itself rejects
        before running anything (stricter, never weaker)."""
        plan = self.plan([("api", [], "Implement api"), ("docs", [], "Write docs")])
        self.approve_locally(plan)
        self.ready(p=plan)
        broken = lambda _self, workspace, writable, role=None: ["bwrap", "--forge-link-test-invalid-option", "--"]
        config = self.local / "supervisor.json"
        fa.write_private_json(config, self.config)
        out = io.StringIO()
        with patch.object(dw.Controller, "sandbox", broken), contextlib.redirect_stdout(out):
            code = fa.main(["supervise", "--config", str(config), "--ignore-interval"])
        result = json.loads(out.getvalue())
        self.assertEqual((result["status"], code), ("blocked", fa.EXIT_BLOCKED), result)  # Honest: not "finished".
        self.assertIn("blocked: api,docs", result["error"])
        self.assertEqual(self.row()["status"], "blocked")
        self.assertIn("blocked: api,docs", self.row()["error"])
        local = json.loads((Path(result["run_dir"]) / "state.json").read_text())
        self.assertTrue(all(b["status"] == "blocked" and b["phase"] == "baseline" for b in local["blocks"].values()))
        self.assertIn("Infrastructure prevented execution", local["blocks"]["api"]["error"])
        row = self.row()
        self.assertEqual({k: (b["status"], b["phase"], b["rounds_used"]) for k, b in row["blocks"].items() if k != "integration"},
                         {"api": ("blocked", "baseline", 0), "docs": ("blocked", "baseline", 0)})
        with self.store.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM dispatch_log").fetchone()[0], 0)  # No agent call.
        # No unlimited retries: blocked infrastructure needs an explicit operator unblock.
        self.assertEqual(self.tick()["status"], "idle")
        self.ok(self.admin("missions/m1/blocks/api/unblock"))
        self.assertEqual(self.row()["runnable_blocks"], ["api"])


@unittest.skipIf(PROBLEM, PROBLEM or "")
class ControllerIntegrationTests(Fixture):
    def test_composed_blocks_reach_pending_human_approval(self):
        plan = self.plan([("api", [], "Implement api TWO-ROUNDS:api"), ("ui", ["api"], "Implement ui"),
                          ("docs", [], "Write docs")])
        self.approve_locally(plan)
        self.ready(p=plan)
        result = self.tick()
        self.assertEqual(result["status"], "awaiting_human_approval", result)
        run_dir = Path(result["run_dir"])
        local = json.loads((run_dir / "state.json").read_text())
        self.assertEqual(local["status"], "awaiting_human_approval")
        self.assertEqual(local["blocks"]["api"]["round"], 2)
        packet_bytes = (run_dir / "acceptance-packet.json").read_bytes()
        packet = json.loads(packet_bytes)
        self.assertEqual(packet["human_approval"], "pending")
        row = self.row()
        self.assertEqual(row["status"], "awaiting_human_approval")
        self.assertEqual({k: (b["status"], b["rounds_used"]) for k, b in row["blocks"].items()},
                         {"api": ("technical_approved", 2), "ui": ("technical_approved", 1),
                          "docs": ("technical_approved", 1), "integration": ("technical_approved", 0)})
        self.assertEqual(row["checkpoint"]["candidate"], packet["candidate"])
        import hashlib
        self.assertEqual(row["checkpoint"]["packet_sha256"], hashlib.sha256(packet_bytes).hexdigest())
        merge = [a for a in row["human_actions"] if a["kind"] == "merge_approval"]
        self.assertEqual([(a["status"], a["refs"]["candidate"]) for a in merge], [("pending", packet["candidate"])])
        # The composed integration workspace contains every block's delta.
        composed = run_dir / "workspaces" / "integration"
        self.assertTrue(all((composed / k / "out.txt").exists() for k in ("api", "ui", "docs")))
        with self.store.db() as c:
            kinds = [r[0] for r in c.execute("SELECT kind FROM dispatch_log ORDER BY id")]
            capacity = c.execute("SELECT provider, observed_at, dispatch_id FROM capacity_reports "
                                 "WHERE source='controller-live'").fetchall()
        self.assertEqual(kinds.count("developer"), 4)  # api x2, ui, docs.
        self.assertEqual(kinds.count("reviewer"), 5)   # 4 block reviews + final review.
        self.assertEqual({r[0] for r in capacity}, {"claude", "codex"})
        self.assertTrue(all(r[1] is None for r in capacity))  # Observation time never invented.
        self.assertTrue(all(r[2] is not None for r in capacity))  # Each linked to its live grant.
        self.assertEqual(len({r[2] for r in capacity}), 9)  # One live report per agent call.
        # Nothing left to do: a second tick invokes no process.
        before = self.attempts()
        self.assertEqual(self.tick()["status"], "idle")
        self.assertEqual(self.attempts(), before)
        # Technical approval never became human acceptance.
        self.assertEqual(self.row()["status"], "awaiting_human_approval")

    def test_revocation_while_waiting_for_runtime_lease_prevents_launch(self):
        """Revoke AFTER any earlier check and BEFORE Popen (inside the runtime lease): the
        grant at the dispatch boundary must refuse it; no process, no file, no round."""
        plan = self.plan([("api", [], "Implement api")])
        self.approve_locally(plan)
        self.ready(p=plan)
        original, test, revoked = dw.Controller.runtime_lease, self, []

        @contextlib.contextmanager
        def racing(controller, role):
            with original(controller, role):
                if role and role.get("identity") == "claude-dev" and not revoked:
                    status, _ = test.call("POST", "/api/autonomy/missions/m1/revoke", {}, ADMIN)
                    test.assertEqual(status, 200)
                    revoked.append(True)
                yield
        with patch.object(dw.Controller, "runtime_lease", racing):
            result = self.tick()
        self.assertEqual(revoked, [True])
        self.assertIn(result["status"], ("deferred", "yielded"), result)
        run_dir = Path(result["run_dir"])
        self.assertFalse((run_dir / "workspaces" / "api" / "api" / "out.txt").exists())
        meta = json.loads((run_dir / "attempts" / "api" / "develop-r1-1.json").read_text())
        self.assertEqual(meta["status"], "refused")
        self.assertNotIn("pid", meta)
        row = self.row()
        self.assertFalse(row["authorized"])
        self.assertEqual((row["blocks"]["api"]["rounds_used"], row["blocks"]["api"]["phase"]), (0, "develop"))
        with self.store.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM dispatch_log").fetchone()[0], 0)

    def test_live_rejection_published_before_next_phase_and_never_auto_probed(self):
        plan = self.plan([("one", [], "Implement one REJECT"), ("two", [], "Implement two")])
        plan["max_workers"] = 1
        self.approve_locally(plan)
        self.ready(p=plan)
        result = self.tick()
        self.assertEqual(result["status"], "waiting_capacity", result)
        with self.store.db() as c:
            rows = c.execute("SELECT status, dispatch_id, observed_at FROM capacity_reports "
                             "WHERE provider='claude' AND window='five_hour' AND source='controller-live'").fetchall()
            developers = c.execute("SELECT COUNT(*) FROM dispatch_log WHERE kind='developer'").fetchone()[0]
        self.assertEqual([(r[0], r[1] is not None, r[2]) for r in rows], [("rejected", True, None)])
        self.assertEqual(developers, 1)  # "two" never reached the provider.
        self.assertEqual(fa.CapacityOutbox(self.local / "state" / "capacity-outbox.json").pending(), [])
        before = self.attempts()
        second = self.tick()
        self.assertEqual(second["status"], "idle")
        self.assertTrue(any("rechazada" in r for r in second["reasons"]))
        self.assertEqual(self.attempts(), before)

    def test_tablet_request_holds_dependents_only_then_resumes_same_run(self):
        plan = self.plan([("api", [], "Implement api"), ("ui", ["api"], "Implement ui"), ("docs", [], "Write docs")])
        self.approve_locally(plan)
        self.ready(p=plan)
        action = self.ok(self.admin("missions/m1/human-actions", {
            "block_id": "api", "kind": "tablet_test", "instructions": "Abrir la API en la tablet física",
            "expected_result": "Respuesta correcta", "evidence_required": "Captura física"}))
        first = self.tick()
        self.assertEqual(first["status"], "deferred", first)
        row = self.row()
        self.assertEqual(row["blocks"]["api"]["status"], "technical_approved")
        self.assertEqual(row["blocks"]["docs"]["status"], "technical_approved")
        self.assertEqual(row["blocks"]["ui"]["status"], "deferred")
        self.assertEqual(row["blocks"]["ui"]["rounds_used"], 0)
        self.assertEqual(row["status"], "idle")
        self.assertEqual(row["runnable_blocks"], [])
        self.assertFalse(any(a["kind"] == "merge_approval" for a in row["human_actions"]))
        self.assertFalse(any("/ui/" in a and "develop" in a for a in self.attempts()))
        self.assertEqual(self.tick()["status"], "idle")  # Held work is not executable.
        self.ok(self.admin(f"human-actions/{action['id']}/resolve", {"status": "completed", "evidence_ref": "photo-1"}))
        second = self.tick()
        self.assertEqual(second["status"], "awaiting_human_approval", second)
        self.assertEqual(second["run_dir"], first["run_dir"])  # Resumed from the captured local state.
        self.assertEqual(self.row()["blocks"]["api"]["rounds_used"], 1)
        self.assertEqual(self.row()["blocks"]["ui"]["rounds_used"], 1)

    def test_manual_priority_yields_cooperatively_and_new_run_dir_keeps_round_count(self):
        plan = self.plan([("solo", [], "Implement solo SLEEP:1.5 TWO-ROUNDS:solo")])
        self.approve_locally(plan)
        self.ready(p=plan)
        results = []
        worker = threading.Thread(target=lambda: results.append(self.tick()))
        worker.start()
        deadline = time.time() + 60
        meta = None
        while time.time() < deadline:
            found = list((self.local / "runs").glob("*/*/attempts/solo/develop-r1-1.json"))
            if found and json.loads(found[0].read_text()).get("status") == "running":
                meta = found[0]
                break
            time.sleep(0.05)
        self.assertIsNotNone(meta, "developer fixture never started")
        self.ok(self.act("report", {"collector": "claude-wrap", "agent": "claude", "state": "busy",
                                    "last_active_at": time.time(), "observed_at": time.time()}))
        worker.join(timeout=120)
        self.assertIn(results[0]["status"], ("yielded", "deferred"), results)
        developer = json.loads(meta.read_text())
        self.assertEqual((developer["status"], developer["exit_code"]), ("finished", 0))  # Not killed.
        row = self.row()
        self.assertEqual(row["status"], "idle")
        self.assertFalse(row["yield_requested"])
        self.assertEqual(row["blocks"]["solo"]["rounds_used"], 1)
        self.assertEqual(row["blocks"]["solo"]["status"], "deferred")
        self.assertEqual(row["blocks"]["solo"]["phase"], "verify")  # Checkpoint kept; next phase not dispatched.
        self.assertFalse(list(meta.parent.glob("review-*.json")))
        # Manual work finished long ago; local run directory lost.
        with self.store.db() as c:
            c.execute("UPDATE activity_reports SET last_active_at=?, last_busy_received_at=? WHERE collector='claude-wrap'",
                      (time.time() - 3600, time.time() - 3600))
        self.idle("claude", 60)  # A genuinely newer, timed idle observation.
        with self.store.db() as c:
            self.assertEqual(c.execute("SELECT state FROM activity_reports WHERE collector='claude-wrap'").fetchone()[0],
                             "idle")
        shutil.rmtree(meta.parents[2])
        final = self.tick()
        self.assertEqual(final["status"], "awaiting_human_approval", final)
        local = json.loads((Path(final["run_dir"]) / "state.json").read_text())
        self.assertEqual(local["blocks"]["solo"]["round"], 2)  # Seeded from ForgeLink, not restarted at 1.
        self.assertEqual(self.row()["blocks"]["solo"]["rounds_used"], 2)


if __name__ == "__main__":
    unittest.main()
