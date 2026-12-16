"""Pool scheduling: several independent worker nodes, one job each, never two writers per mission."""
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

import job_pool
from forge_link import Fault, Store
from multi_agent_job_bridge import AUTO_TARGET, dispatch_one
from multi_agent_views import overview

CLAUDE, CODEX = "profile:agent.claude", "profile:agent.codex"


class PoolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "db.sqlite")
        self.nodes = {}

    def worker(self, name, *profiles, pool=True):
        node = self.store.add_node({"name": name, "kind": "vps",
                                    "grants": [*profiles, *([job_pool.POOL_GRANT] if pool else [])]})
        self.nodes[name] = node["id"]
        self.beat(name, profiles)
        return node["id"]

    def beat(self, name, profiles=None):
        profiles = profiles or [CLAUDE]
        self.store.heartbeat(self.nodes[name], {"capabilities": list(profiles), "info": {}})

    def submit(self, mission, profile=CLAUDE, target=None, *, pooled=False):
        return self.store.enqueue({"type": profile, "target": target, "payload": {
            "instruction": "x", "mission_id": mission, "pool_only": pooled}})["id"]

    def claim(self, name):
        self.beat(name)
        return self.store.claim(self.nodes[name])["job"]

    def finish(self, name, job, status="succeeded", data=None):
        self.store.complete(self.nodes[name], job["id"], {"lease": job["lease"], "status": status, "output": "",
                                                          "result": {"exit_code": 0, "data": data or {}}})

    def test_two_missions_run_at_once_on_separate_workers_and_a_third_queues(self):
        self.worker("claude-1", CLAUDE), self.worker("claude-2", CLAUDE)
        a, b, c = self.submit("mission-a"), self.submit("mission-b"), self.submit("mission-c")
        first, second = self.claim("claude-1"), self.claim("claude-2")
        self.assertEqual({first["id"], second["id"]}, {a, b})
        with self.store.db() as db:
            owners = {r["id"]: r["assigned"] for r in db.execute("SELECT id, assigned FROM jobs WHERE status = 'running'")}
        self.assertEqual(set(owners.values()), {self.nodes["claude-1"], self.nodes["claude-2"]})  # two independent workers
        self.assertIsNone(self.claim("claude-1"))  # every worker is busy: mission-c waits, visibly
        self.assertEqual(self.store.capacity()[CLAUDE]["queued"], 1)
        self.finish("claude-1", first)
        self.assertEqual(self.claim("claude-1")["id"], c)

    def test_two_jobs_of_one_mission_never_run_together(self):
        self.worker("claude-1", CLAUDE), self.worker("claude-2", CLAUDE)
        a1, a2, b = self.submit("mission-a"), self.submit("mission-a"), self.submit("mission-b")
        first = self.claim("claude-1")
        self.assertEqual(first["id"], a1)
        second = self.claim("claude-2")  # a free worker skips mission-a's second job and takes mission-b
        self.assertEqual(second["id"], b)
        self.finish("claude-1", first)
        self.assertEqual(self.claim("claude-1")["id"], a2)

    def test_provider_limit_caps_concurrency_below_the_number_of_workers(self):
        self.store.limits = job_pool.parse_limits("claude=1")
        self.worker("claude-1", CLAUDE), self.worker("claude-2", CLAUDE)
        self.submit("mission-a"), self.submit("mission-b")
        self.assertIsNotNone(self.claim("claude-1"))
        self.assertIsNone(self.claim("claude-2"))
        self.assertEqual(self.store.capacity()[CLAUDE]["limit"], 1)

    def test_providers_are_limited_independently(self):
        self.store.limits = job_pool.parse_limits("claude=1,codex=1")
        self.worker("claude-1", CLAUDE), self.worker("codex-1", CODEX)
        self.submit("mission-a", CLAUDE), self.submit("mission-b", CODEX)
        self.assertIsNotNone(self.claim("claude-1"))
        self.beat("codex-1", [CODEX])
        self.assertIsNotNone(self.store.claim(self.nodes["codex-1"])["job"])

    def test_cancelling_one_session_does_not_touch_the_other(self):
        self.worker("claude-1", CLAUDE), self.worker("claude-2", CLAUDE)
        self.submit("mission-a"), self.submit("mission-b")
        a, b = self.claim("claude-1"), self.claim("claude-2")
        self.store.cancel(a["id"])
        with self.store.db() as db:
            flags = {r["id"]: r["cancel_requested"] for r in db.execute("SELECT id, cancel_requested FROM jobs")}
        self.assertEqual(flags, {a["id"]: 1, b["id"]: 0})

    def test_a_dead_worker_frees_its_mission_after_the_lease_expires(self):
        self.worker("claude-1", CLAUDE), self.worker("claude-2", CLAUDE)
        a1, a2 = self.submit("mission-a"), self.submit("mission-a")
        self.claim("claude-1")
        self.assertIsNone(self.claim("claude-2"))
        with self.store.db() as db:  # claude-1 dies silently
            db.execute("UPDATE jobs SET touched = ? WHERE id = ?", (time.time() - 10_000, a1))
        taken = self.claim("claude-2")
        self.assertEqual(taken["id"], a2)  # the lost job is marked interrupted, never silently re-run

    def test_cancel_and_claim_serialize_without_losing_cancellation(self):
        self.worker("one", CLAUDE)
        jid = self.submit("a", pooled=True)
        barrier = threading.Barrier(2)
        claimed = []

        def claim():
            barrier.wait(timeout=5)
            claimed.append(self.store.claim(self.nodes["one"])["job"])

        thread = threading.Thread(target=claim)
        thread.start()
        barrier.wait(timeout=5)
        self.store.cancel(jid)
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(claimed), 1)
        with self.store.db() as db:
            row = db.execute("SELECT status,cancel_requested FROM jobs WHERE id=?", (jid,)).fetchone()
        self.assertEqual(tuple(row), ("running", 1) if claimed[0] else ("cancelled", 0))

    def test_late_completion_cannot_win_against_expiration_and_other_mission_runs(self):
        self.worker("one", CLAUDE)
        self.worker("two", CLAUDE)
        first = self.submit("a", pooled=True)
        prior = self.claim("one")
        other = self.submit("b", pooled=True)
        with self.store.db() as db:
            db.execute("UPDATE jobs SET touched=? WHERE id=?", (time.time() - 500, first))
        barrier = threading.Barrier(2)
        claims = []

        def expire_and_claim():
            barrier.wait(timeout=5)
            claims.append(self.store.claim(self.nodes["two"])["job"]["id"])

        thread = threading.Thread(target=expire_and_claim)
        thread.start()
        barrier.wait(timeout=5)
        with self.assertRaises(Fault) as error:
            self.finish("one", prior, data={"text": "late"})
        self.assertEqual(error.exception.status, 409)
        thread.join(timeout=5)
        self.assertEqual(claims, [other])
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT status,result FROM jobs WHERE id=?", (first,)).fetchone()[:], ("interrupted", None))

    def test_recovery_preserves_external_effect_and_requires_new_instruction(self):
        self.worker("one", CLAUDE)
        self.worker("two", CLAUDE)
        first = self.submit("a", pooled=True)
        old_followup = self.submit("a", pooled=True)
        job = self.claim("one")
        root = Path(self.temp.name)
        workspace = root / "checkout"
        remote = root / "remote.git"

        def git(*args):
            return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL, text=True).strip()

        git("init", "--bare", str(remote))
        git("init", str(workspace))
        git("-C", str(workspace), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--allow-empty", "-m", "first and only effect")
        git("-C", str(workspace), "push", str(remote), "HEAD:refs/heads/agent-work/recovery-fixture")
        pushed = git("--git-dir", str(remote), "rev-parse", "refs/heads/agent-work/recovery-fixture")
        with self.store.db() as db:
            db.execute("UPDATE jobs SET touched=? WHERE id=?", (time.time() - 500, first))
        self.assertIsNone(self.claim("two"))
        self.assertIsNone(self.claim("one"))
        with self.assertRaises(Fault) as late:
            self.finish("one", job, data={"external_ref": "draft-pr-17"})
        self.assertEqual(late.exception.status, 409)
        self.store.reconcile_mission("a", first)
        self.assertIsNone(self.claim("two"))
        new = self.submit("a", pooled=True)
        self.assertEqual(self.claim("two")["id"], new)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT status FROM jobs WHERE id=?", (old_followup,)).fetchone()[0], "cancelled")
        self.assertEqual(git("--git-dir", str(remote), "rev-parse", "refs/heads/agent-work/recovery-fixture"), pushed)
        self.assertEqual(git("--git-dir", str(remote), "rev-list", "--count", pushed), "1")

    def test_acknowledged_interrupted_receipt_is_idempotent_and_holds_mission(self):
        self.worker("one", CLAUDE)
        self.worker("two", CLAUDE)
        jid = self.submit("a", pooled=True)
        job = self.claim("one")
        self.finish("one", job, "interrupted", {"text": "review external state"})
        self.finish("one", job, "interrupted", {"text": "repeat delivery"})
        waiting = self.submit("a", pooled=True)
        self.assertIsNone(self.claim("two"))
        with self.store.db() as db:
            detail = {"id": "a", "jobs": [{"id": waiting, "status": "queued"}]}
            self.store.add_queue_status(db, detail)
            result = db.execute("SELECT result FROM jobs WHERE id=?", (jid,)).fetchone()[0]
        self.assertEqual(detail["reconciliation_job"], jid)
        self.assertEqual(detail["jobs"][0]["wait_reason"], "reconciliation")
        self.assertIn("review external state", result)

    def test_chat_distinguishes_capacity_quota_and_mission_lock(self):
        self.worker("one", CLAUDE)
        self.worker("two", CLAUDE)
        self.store.limits = {CLAUDE: 1}
        self.submit("a", pooled=True)
        self.claim("one")
        same = self.submit("a", pooled=True)
        other = self.submit("b", pooled=True)
        with self.store.db() as db:
            a = {"id": "a", "jobs": [{"id": same, "status": "queued"}]}
            b = {"id": "b", "jobs": [{"id": other, "status": "queued"}]}
            self.store.add_queue_status(db, a)
            self.store.add_queue_status(db, b)
            self.assertEqual(a["jobs"][0]["wait_reason"], "mission_lock")
            self.assertEqual(b["jobs"][0]["wait_reason"], "capacity")
            job_pool.pause_provider(db, CLAUDE, 60, "limit")
            self.store.add_queue_status(db, b)
            self.assertEqual(b["jobs"][0]["wait_reason"], "quota")

    def test_usage_limit_pauses_only_that_provider_for_a_while(self):
        self.store.quota_pause = 600
        self.worker("claude-1", CLAUDE), self.worker("claude-2", CLAUDE), self.worker("codex-1", CODEX)
        self.submit("mission-a"), self.submit("mission-b"), self.submit("mission-c", CODEX)
        job = self.claim("claude-1")
        self.finish("claude-1", job, "failed", {"quota": True, "error": "You've hit your limit"})
        self.assertIsNone(self.claim("claude-2"))  # a queued Claude job is NOT sent into the exhausted subscription
        self.beat("codex-1", [CODEX])
        self.assertIsNotNone(self.store.claim(self.nodes["codex-1"])["job"])  # other providers keep working
        paused_until = self.store.capacity()[CLAUDE]["paused_until"]
        self.assertGreater(paused_until, time.time() + 500)
        with self.store.db() as db:  # the rest period ends
            db.execute("UPDATE provider_pauses SET until = ?", (time.time() - 1,))
        self.assertIsNotNone(self.claim("claude-2"))

    def test_an_ordinary_failure_does_not_pause_the_provider(self):
        self.worker("claude-1", CLAUDE)
        self.submit("mission-a"), self.submit("mission-b")
        self.finish("claude-1", self.claim("claude-1"), "failed", {"error": "tests failed"})
        self.assertIsNotNone(self.claim("claude-1"))

    def test_limits_reject_typos_instead_of_dropping_the_guard(self):
        for bad in ("claude", "claude=0", "claude=two", "claude=1,claude=2", "Claude=1", "claude=-1", "claude=1.5"):
            with self.assertRaises(ValueError, msg=bad):
                job_pool.parse_limits(bad)
        self.assertEqual(job_pool.parse_limits(" claude=2 , grok=1 "), {CLAUDE: 2, "profile:agent.grok": 1})
        self.assertEqual(job_pool.parse_limits("claude=100,codex=32,grok=250"),
                         {CLAUDE: 100, "profile:agent.codex": 32, "profile:agent.grok": 250})  # no ceiling
        with self.assertRaises(ValueError):
            job_pool.quota_pause_seconds({"FORGE_QUOTA_PAUSE_SECONDS": "-5"})

    def test_limit_of_zero_is_rejected_with_a_clear_message(self):
        for bad in ("claude=0", "codex=1,grok=00"):
            with self.assertRaises(ValueError) as caught:
                job_pool.parse_limits(bad)
            self.assertIn("0 is not accepted", str(caught.exception))
            self.assertIn("FORGE_PROVIDER_LIMITS", str(caught.exception))

    def test_overview_shows_pool_capacity_queue_and_quota_pause(self):
        env = {"FORGE_AGENT_SECRET_CLAUDE": "s", "FORGE_AGENT_TARGET_CLAUDE": AUTO_TARGET, "FORGE_AGENT_DIRECTOR": "claude"}
        self.worker("claude-1", CLAUDE), self.worker("claude-2", CLAUDE)
        for mission in ("a", "b", "c"):
            self.submit(f"mission-{mission}")
        self.claim("claude-1"), self.claim("claude-2")
        claude = next(a for a in overview(self.store, env, {})["agents"] if a["name"] == "claude")
        self.assertEqual(claude["state"], "busy")
        self.assertEqual(claude["capacity"], {"workers": 2, "running": 2, "queued": 1, "limit": None, "paused_until": None})
        with self.store.db() as db:
            job_pool.pause_provider(db, CLAUDE, 60, "usage limit")
        claude = next(a for a in overview(self.store, env, {})["agents"] if a["name"] == "claude")
        self.assertEqual(claude["state"], "quota_paused")

    def test_auto_target_dispatch_leaves_the_job_open_to_any_pool_worker(self):
        from multi_agent_inbox import create_schema, enqueue
        from multi_agent_dispatch import Dispatch
        self.worker("claude-1", CLAUDE)
        self.worker("legacy", CLAUDE, pool=False)
        with self.store.db() as db:
            create_schema(db)
            enqueue(db, [Dispatch("mission-a", "msg-00000001", "claude", "do it")], max_per_mission=12)
            job_id = dispatch_one(db, agent="claude", store=self.store, profile=CLAUDE, target=AUTO_TARGET)
        with self.store.db() as db:
            self.assertIsNone(db.execute("SELECT target FROM jobs WHERE id = ?", (job_id,)).fetchone()[0])
        self.assertIsNone(self.claim("legacy"))
        self.assertEqual(self.claim("claude-1")["id"], job_id)

    def test_online_busy_pool_keeps_waiting_jobs_after_queue_timeout(self):
        self.worker("claude-1", CLAUDE)
        self.worker("legacy", CLAUDE, pool=False)
        first = self.submit("a")
        self.assertEqual(self.claim("claude-1")["id"], first)
        queued = self.store.enqueue({"type": CLAUDE, "payload": {"mission_id": "b", "pool_only": True}})["id"]
        with self.store.db() as db:
            db.execute("UPDATE jobs SET created=? WHERE id=?", (time.time() - 100, queued))
        self.store.expire_unserved_job(queued, 20)
        self.assertEqual(self.store.capacity()[CLAUDE]["queued"], 1)
        with self.store.db() as db:
            db.execute("UPDATE nodes SET last_seen=0 WHERE id=?", (self.nodes["claude-1"],))
        self.store.expire_unserved_job(queued, 20)
        self.assertEqual(self.store.capacity()[CLAUDE]["queued"], 0)


if __name__ == "__main__":
    unittest.main()
