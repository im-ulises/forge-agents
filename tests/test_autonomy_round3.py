"""Block G round 3 regressions: receipt-proven probes, idempotent capacity delivery with
stable time bounds, and bounded traversal of shared dependency DAGs."""
import concurrent.futures
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / "scripts"))
sys.path.insert(2, str(Path(__file__).resolve().parent))
import delivery_workflow as dw  # noqa: E402
import forge_autonomy as fa  # noqa: E402
import missions  # noqa: E402
from forge_link import Store  # noqa: E402
from missions import AuthorityError  # noqa: E402
from test_autonomy import Base  # noqa: E402


class CountingDeps(list):
    """A dependency list that counts every traversal and fails past a hard budget."""
    visits = 0

    def __iter__(self):
        CountingDeps.visits += 1
        if CountingDeps.visits > 500:
            raise RuntimeError("exponential traversal")
        return super().__iter__()


class TraversalTests(unittest.TestCase):
    def fibonacci(self, n=18):
        by_id = {}
        for i in range(n):
            deps = [] if i == 0 else [str(i - 1)] if i == 1 else [str(i - 1), str(i - 2)]
            by_id[str(i)] = {"id": str(i), "deps": CountingDeps(deps)}
        return by_id

    def test_shared_dag_is_linear_in_backend_and_controller(self):
        for name, call in (("missions", lambda b: missions.ancestors("17", b)),
                           ("controller", lambda b: dw.ancestors(b["17"], b))):
            by_id = self.fibonacci()
            CountingDeps.visits = 0
            found = call(by_id)
            self.assertEqual(found, {str(i) for i in range(17)}, name)
            self.assertLessEqual(CountingDeps.visits, 18, name)  # Each list read once.

    def test_cycles_and_unknown_dependencies_still_rejected(self):
        cyclic = {"a": {"id": "a", "deps": ["b"]}, "b": {"id": "b", "deps": ["c"]}, "c": {"id": "c", "deps": ["a"]}}
        with self.assertRaises(AuthorityError):
            missions.ancestors("a", cyclic)
        with self.assertRaisesRegex(ValueError, "cycle"):
            dw.ancestors(cyclic["a"], cyclic)
        unknown = {"a": {"id": "a", "deps": ["zz"]}}
        with self.assertRaises(AuthorityError):
            missions.ancestors("a", unknown)
        with self.assertRaisesRegex(ValueError, "Unknown dependency"):
            dw.ancestors(unknown["a"], unknown)
        # A diamond is not a cycle.
        diamond = {"a": {"id": "a", "deps": []}, "b": {"id": "b", "deps": ["a"]},
                   "c": {"id": "c", "deps": ["a"]}, "d": {"id": "d", "deps": ["b", "c"]}}
        self.assertEqual(missions.ancestors("d", diamond), {"a", "b", "c"})
        self.assertEqual(dw.ancestors(diamond["d"], diamond), {"a", "b", "c"})


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "forge.sqlite3")
        self.a = self.store.authority

    def tearDown(self):
        self.temp.cleanup()

    def gate(self, now):
        with self.store.db() as c:
            return self.a.capacity_gate(c, now, self.a.settings(c), "claude")

    def test_lost_ack_replay_keeps_first_receipt_and_later_allowed_evidence(self):
        t = time.time()
        with self.store.db() as c:
            c.execute("INSERT INTO dispatch_log(id,mission_id,block_id,generation,kind,provider,round,at) "
                      "VALUES(1,'m1','a',1,'developer','claude',1,?)", (t - 200,))
        replay = {"provider": "claude", "source": "controller-live", "observed_at": None, "dispatch_id": 1,
                  "windows": [{"window": "five_hour", "status": "rejected", "resets_at": t + 1000}]}
        with patch.object(missions.time, "time", return_value=t):
            first = self.a.report_capacity(dict(replay), allow_dispatch=True)
        self.assertFalse(first["duplicate"])
        with patch.object(missions.time, "time", return_value=t + 10):
            self.a.report_capacity({"provider": "claude", "source": "statusline", "observed_at": t + 10, "windows": [
                {"window": w, "status": "allowed", "resets_at": t + 3600, "remaining_percent": 80}
                for w in ("five_hour", "seven_day")]})
        self.assertTrue(self.gate(t + 15)[0])
        with patch.object(missions.time, "time", return_value=t + 20):
            again = self.a.report_capacity(dict(replay), allow_dispatch=True)
        self.assertTrue(again["duplicate"])
        self.assertEqual((again["received_at"], again["content_hash"]), (t, first["content_hash"]))
        ok, reasons, detail = self.gate(t + 25)
        self.assertTrue(ok, reasons)  # Old rejection not resurrected by the replay.
        with self.store.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM capacity_reports WHERE report_key='dispatch:1'").fetchone()[0], 1)
        conflict = dict(replay, windows=[{"window": "five_hour", "status": "allowed", "resets_at": t + 1000}])
        with self.assertRaises(AuthorityError) as ctx:
            self.a.report_capacity(conflict, allow_dispatch=True)
        self.assertEqual(ctx.exception.status, 409)

    def test_unreported_window_rejection_blocks_until_later_evidence(self):
        t = time.time()
        self.a.update_settings({"operational_caps": {"claude": {"max_active_missions": 1, "max_dispatches_per_24h": 9}}})
        self.a.report_capacity({"provider": "claude", "source": "live", "observed_at": t - 5,
                                "windows": [{"window": "unreported", "status": "rejected"}]})
        self.assertFalse(self.gate(t)[0])
        self.a.report_capacity({"provider": "claude", "source": "old", "observed_at": t - 50,
                                "windows": [{"window": "seven_day", "status": "allowed"}]})
        self.assertFalse(self.gate(t)[0])  # Older evidence never clears it.
        self.a.report_capacity({"provider": "claude", "source": "live", "observed_at": t,
                                "windows": [{"window": "seven_day", "status": "allowed"}]})
        self.assertTrue(self.gate(t + 1)[0])

    def test_live_normalization_keeps_any_rejection_of_the_call(self):
        sticky = fa.quota_windows([{"status": "rejected", "windows": {"five_hour": 100}},
                                   {"status": "allowed", "windows": {"five_hour": 200, "seven_day": 300}}])
        self.assertEqual({w["window"]: (w["status"], w["resets_at"]) for w in sticky},
                         {"five_hour": ("rejected", 100), "seven_day": ("allowed", 300)})
        windowless = fa.quota_windows([{"status": "rejected", "windows": {}}])
        self.assertEqual(windowless, [{"window": "unreported", "status": "rejected", "resets_at": None}])
        self.assertEqual(fa.quota_windows([{"status": "allowed", "windows": {}}]), [])
        # Through the controller's own parser: an unknown rateLimitType still rejects.
        report = dw.provider_result(1, json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "rateLimitType": "hourly_future_window"}}))
        self.assertTrue(report["quota_rejected"])
        self.assertEqual(fa.quota_windows(report["quotas"])[0]["window"], "unreported")


class ReceiptProofTests(Base):
    def setUp(self):
        super().setUp()
        self.local = Path(self.temp.name) / "local"
        self.local.mkdir(mode=0o700)
        token = self.local / "sup.token"
        fd = os.open(token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, b"supervisor-test-token\n")
        os.close(fd)
        self.source = Path(self.temp.name) / "repo"
        self.source.mkdir()
        self.runs = self.local / "runs"
        fa.write_private_json(self.local / "policy.json", {"projects": {"proj": {
            "source": str(self.source), "run_root": str(self.runs), "approved_plan_hashes": []}}})
        self.config = {"url": self.url, "token_file": str(token), "executor": "vps-test",
                       "policy_file": str(self.local / "policy.json"), "state_dir": str(self.local / "state"),
                       "heartbeat_seconds": 0.2}

    def local_rejection(self, name="m1/abc"):
        run_dir = self.runs / name
        run_dir.mkdir(parents=True, mode=0o700)
        artifact = str(run_dir / "attempts" / "a" / "develop-r1-1.provider.json")
        (run_dir / "state.json").write_text(json.dumps({"provider_capacity": {"claude": {
            "status": "rejected", "artifact": artifact, "received_at": time.time() - 300,
            "quotas": [{"status": "rejected", "windows": {"five_hour": time.time() - 1}, "observed_at": None}]}}}))
        return run_dir, artifact

    def old_positive_history(self):
        now = time.time()
        self.ok(self.act("capacity", {"provider": "claude", "source": "live", "observed_at": now - 600, "windows": [
            {"window": w, "status": "allowed", "resets_at": now + 3600, "remaining_percent": 80}
            for w in ("five_hour", "seven_day")]}))

    def test_no_acknowledgment_means_no_automatic_probe(self):
        self.old_positive_history()
        run_dir, _ = self.local_rejection()
        with self.store.db() as c:
            a = self.store.authority
            ok, reasons, detail = a.capacity_gate(c, time.time(), a.settings(c), "claude")
        self.assertTrue(ok, reasons)  # The server only knows older positive evidence.
        sup = object.__new__(fa.Supervisor)  # Reviewer's mechanics: no client needed.
        sup.capacity = fa.CapacityOutbox(self.local / "empty-outbox.json")
        sup.overview = {"capacity": {"claude": dict(detail, ok=True, reasons=[])}}
        self.assertEqual(sup.local_probes(run_dir, False), [])
        real = fa.Supervisor(self.config)  # Same with the real client and a legacy counter.
        fa.write_private_json(real.capacity.path, {"pending": [], "rejected": [], "delivered": 7})
        real.overview = sup.overview
        self.assertEqual(real.local_probes(run_dir, False), [])

    def test_unreported_local_rejection_is_reconciled_before_any_claim(self):
        self.ready()
        self.old_positive_history()
        run_dir, artifact = self.local_rejection()
        result = fa.Supervisor(self.config).tick(respect_interval=False)
        self.assertEqual(result["status"], "idle", result)
        self.assertTrue(any("rechazada" in r for r in result["reasons"]))  # No claim on stale positives.
        with self.store.db() as c:
            rows = c.execute("SELECT status, observed_at, source, report_key FROM capacity_reports "
                             "WHERE source='controller-reconciled'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0][0], rows[0][1]), ("rejected", None))  # Unknown observation stays unknown.
        receipt = fa.CapacityOutbox(self.local / "state" / "capacity-outbox.json").receipt(artifact)
        self.assertEqual(receipt["report_key"], rows[0][3])
        fa.Supervisor(self.config).tick(respect_interval=False)  # Idempotent: not re-queued.
        with self.store.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM capacity_reports WHERE source='controller-reconciled'")
                             .fetchone()[0], 1)
        # Proof now exists, but only an explicit grant (after receipt) permits the local probe.
        sup = fa.Supervisor(self.config)
        self.assertEqual(sup.local_probes(run_dir, False), [])
        self.ok(self.admin("providers/claude/probe"))
        self.assertEqual(sup.local_probes(run_dir, False), ["claude"])

    def test_permanent_refusal_quarantines_and_blocks_until_operator_release(self):
        self.ready()
        sup = fa.Supervisor(self.config)
        # Restored backend: the grant this live report refers to does not exist here.
        sup.capacity.add({"provider": "claude", "source": "controller-live", "observed_at": None, "dispatch_id": 4242,
                          "windows": [{"window": "five_hour", "status": "rejected", "resets_at": None}]}, "/x.provider.json")
        result = sup.tick(respect_interval=False)
        self.assertEqual(result["status"], "capacity_reconciliation_required", result)
        self.assertEqual(sup.capacity.pending(), [])
        self.assertEqual(len(sup.capacity.quarantined()), 1)  # Kept, never silently dropped.
        self.assertIsNone(sup.capacity.receipt("/x.provider.json"))
        self.assertEqual(self.row()["status"], "idle")  # Nothing claimed.
        self.assertEqual(sup.tick(respect_interval=False)["status"], "capacity_reconciliation_required")
        self.assertEqual(self.dispatch_count(), 0)
        config = self.local / "supervisor.json"
        fa.write_private_json(config, self.config)
        self.assertEqual(fa.main(["supervise", "--config", str(config), "--ignore-interval"]), fa.EXIT_BLOCKED)
        self.assertEqual(fa.main(["capacity-quarantine", "--config", str(config), "--release"]), 0)
        data = json.loads(sup.capacity.path.read_text())
        self.assertEqual((data["quarantined"], len(data["operator_released"])), ([], 1))
        self.assertNotEqual(sup.tick(respect_interval=False)["status"], "capacity_reconciliation_required")

    def test_unverifiable_receipt_is_quarantined(self):
        class WrongReceipt:
            def call(self, *_):
                return {"ok": True, "report_key": "dispatch:999", "content_hash": "x"}
        outbox = fa.CapacityOutbox(self.local / "o.json")
        outbox.add({"provider": "claude", "source": "controller-live", "dispatch_id": 1,
                    "windows": [{"window": "five_hour", "status": "rejected"}]}, "/a.provider.json")
        with self.assertRaises(fa.Quarantined):
            outbox.flush(WrongReceipt())
        self.assertIsNone(outbox.receipt("/a.provider.json"))
        self.assertEqual(len(outbox.quarantined()), 1)

    def test_http_duplicate_race_and_conflict(self):
        self.ready()
        m = self.claim()["mission"]
        granted = self.ok(self.dispatch(m))
        body = {"provider": "claude", "source": "controller-live", "dispatch_id": granted["dispatch_id"],
                "windows": [{"window": "five_hour", "status": "rejected", "resets_at": time.time() + 900}]}
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            replies = list(pool.map(lambda _: self.sup("capacity", body), range(8)))
        self.assertTrue(all(status == 201 for status, _ in replies))
        self.assertEqual(sum(1 for _, r in replies if not r["duplicate"]), 1)
        self.assertEqual(len({r["received_at"] for _, r in replies}), 1)  # One stable receipt bound.
        with self.store.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM capacity_reports").fetchone()[0], 1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM capacity_receipts").fetchone()[0], 1)
        status, data = self.sup("capacity", dict(body, windows=[{"window": "five_hour", "status": "allowed"}]))
        self.assertEqual(status, 409)
        status, proof = self.sup("capacity/status", {"report_key": f"dispatch:{granted['dispatch_id']}"})
        self.assertEqual((status, proof["known"], proof["rejected_windows"], proof["superseded"]),
                         (200, True, ["five_hour"], False))
        self.assertEqual(self.sup("capacity/status", {"report_key": ["x"]})[0], 400)
        self.assertEqual(self.call("POST", "/api/activity/capacity", dict(body, dispatch_id=None, report_id="r1"),
                                   {"Authorization": "Bearer activity-test-token"})[0], 201)
        self.assertEqual(self.sup("capacity/status", {"report_key": "report:r1"})[1]["known"], True)


if __name__ == "__main__":
    unittest.main()
