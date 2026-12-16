"""Supervisor checkout refresh: bounded turns that rotate, and a checkout outage that spares the heartbeat.

The authority is replaced by a scripted client; no network, no git, no model.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import forge_autonomy as fa  # noqa: E402

RECEIPT_LIFETIME = 15 * 60
TICK_GAP = 40 * 60  # ticks are 30-45 minutes apart: a receipt never survives to the next one


class FakeAuthority:
    """Answers poll/claim/heartbeat/release; records every call it receives."""

    def __init__(self, missions):
        self.missions = missions
        self.clock = 1_000_000.0
        self.receipts = {}
        self.calls = []
        self.heartbeat = {"stop": True, "reasons": ["checkout pendiente"]}
        self.heartbeat_error = None

    def pending_ids(self):
        return {m["id"] for m in self.missions if self.receipts.get(m["id"], 0) <= self.clock}

    def call(self, method, path, data=None):
        self.calls.append(path)
        if path == "/api/supervisor/poll":
            pending = self.pending_ids()
            return {"settings": {"supervisor_interval_minutes": 30},
                    "missions": [dict(m, checkout_pending=m["id"] in pending) for m in self.missions]}
        if path == "/api/supervisor/claim":
            return {"mission": None, "reasons": ["hold"]}
        if path.endswith("/heartbeat"):
            if self.heartbeat_error:
                raise self.heartbeat_error
            return self.heartbeat
        if path.endswith("/release"):
            return {}
        raise AssertionError(path)


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.state = root / "state"
        token = root / "sup.token"
        token.write_text("supervisor-test-token\n")
        token.chmod(0o600)
        self.missions = [{"id": f"m{i}", "project": "proj", "plan_hash": f"{i}" * 64} for i in range(1, 6)]
        policy = root / "policy.json"
        fa.write_private_json(policy, {"projects": {"proj": {
            "source": str(root), "run_root": str(root / "runs"),
            "approved_plan_hashes": [m["plan_hash"] for m in self.missions]}}})
        self.config = {"url": "http://127.0.0.1:9", "token_file": str(token), "executor": "t",
                       "policy_file": str(policy), "state_dir": str(self.state)}
        self.authority = FakeAuthority(self.missions)

    def supervisor(self):
        supervisor = fa.Supervisor(self.config)  # a fresh process each tick: nothing lives in memory
        supervisor.client = self.authority
        return supervisor

    def submit(self, served, failing=None):
        def fake(client, policy, mission_id, project, *, expected_plan_hash=None):
            served.append(mission_id)
            if failing is not None:
                raise failing
            expires = self.authority.clock + RECEIPT_LIFETIME
            self.authority.receipts[mission_id] = expires
            return {"expires_at": expires}
        return patch.object(fa, "submit_checkout", fake)


class FairnessTests(Base):
    def test_five_eligible_missions_all_get_a_turn_with_the_limit_of_four_kept(self):
        seen, per_tick = set(), []
        with patch.object(fa.time, "time", lambda: self.authority.clock):
            for _ in range(3):
                served = []
                with self.submit(served):
                    result = self.supervisor().tick(respect_interval=False)
                per_tick.append(served)
                self.assertEqual(result["status"], "idle")
                self.assertEqual([item["mission_id"] for item in result["checkout"]], served)
                seen.update(served)
                self.authority.clock += TICK_GAP  # every receipt has expired by the next tick
        self.assertTrue(all(len(served) <= 4 for served in per_tick), per_tick)
        self.assertEqual(seen, {m["id"] for m in self.missions})
        # The fifth mission is served on the very next tick, not never.
        self.assertIn("m5", per_tick[1])
        # And nobody waits more than one full rotation between turns.
        for mission in self.missions:
            turns = [i for i, served in enumerate(per_tick) if mission["id"] in served]
            self.assertTrue(turns and turns[0] <= 1, (mission["id"], per_tick))

    def test_refused_and_unverifiable_missions_still_spend_their_turn(self):
        with patch.object(fa.time, "time", lambda: self.authority.clock):
            served = []
            with self.submit(served, failing=fa.Refused("política")):
                self.supervisor().tick(respect_interval=False)
            self.assertEqual(served, ["m1", "m2", "m3", "m4"])
            self.authority.clock += TICK_GAP
            again = []
            with self.submit(again, failing=fa.Refused("política")):
                self.supervisor().tick(respect_interval=False)
        self.assertEqual(again[0], "m5")  # the permanently refused four do not hold the front

    def test_a_damaged_turn_file_degrades_to_the_default_order(self):
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        (self.state / "checkout-turns.json").write_text("{not json")
        (self.state / "checkout-turns.json").chmod(0o600)
        served = []
        with self.submit(served):
            self.supervisor().tick(respect_interval=False)
        self.assertEqual(served, ["m1", "m2", "m3", "m4"])


class OutageTests(Base):
    def stored_lease(self, mission_id="m1"):
        claim = {"mission_id": mission_id, "project": "proj", "generation": 1, "token": "t" * 32,
                 "version": 1, "plan_hash": "1" * 64, "outbox": []}
        fa.write_private_json(self.state / "claims" / f"{mission_id}.json", claim)

    def run_forbidden(self):
        return patch.object(fa.Supervisor, "run", side_effect=AssertionError("dispatch without authority"))

    def test_checkout_503_does_not_hide_a_stored_lease_from_its_heartbeat(self):
        self.supervisor()  # creates the state tree
        self.stored_lease()
        served = []
        with self.submit(served, failing=fa.Offline("HTTP 503")), self.run_forbidden():
            result = self.supervisor().tick(respect_interval=False)
        self.assertIn("/api/supervisor/missions/m1/heartbeat", self.authority.calls)
        self.assertIn("/api/supervisor/missions/m1/release", self.authority.calls)  # authority asked to stop
        self.assertEqual(result["status"], "yielded")
        self.assertEqual(result["checkout"], [{"mission_id": "m1", "status": "unavailable", "reason": "HTTP 503"}])
        self.assertEqual(served, ["m1"])  # stopped asking after the first outage
        self.assertNotIn("/api/supervisor/claim", self.authority.calls)

    def test_heartbeat_that_is_also_down_still_reports_offline_without_dispatch(self):
        self.supervisor()
        self.stored_lease()
        self.authority.heartbeat_error = fa.Offline("HTTP 503")
        with self.submit([], failing=fa.Offline("HTTP 503")), self.run_forbidden():
            result = self.supervisor().tick(respect_interval=False)
        self.assertEqual(result["status"], "offline")

    def test_checkout_503_without_a_lease_starts_nothing_new(self):
        with self.submit([], failing=fa.Offline("HTTP 503")), self.run_forbidden():
            result = self.supervisor().tick(respect_interval=False)
        self.assertEqual(result["status"], "offline")
        self.assertEqual(result["checkout"][0]["status"], "unavailable")
        self.assertNotIn("/api/supervisor/claim", self.authority.calls)

    def test_an_outage_never_supplies_the_receipt_the_authority_requires(self):
        self.supervisor()
        self.stored_lease()
        served = []
        with self.submit(served, failing=fa.Offline("HTTP 503")), self.run_forbidden():
            self.supervisor().tick(respect_interval=False)
        self.assertEqual(self.authority.receipts, {})


if __name__ == "__main__":
    unittest.main()
