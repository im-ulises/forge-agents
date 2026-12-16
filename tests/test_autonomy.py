"""Block G: ForgeLink mission authority over real HTTP + SQLite (no models, no runner)."""
import argparse
import concurrent.futures
import http.client
import http.server
import json
import os
import sqlite3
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
import forge_autonomy as fa  # noqa: E402
from forge_link import Controller, Store, digest, run_command, secure_write  # noqa: E402
from missions import plan_digest  # noqa: E402

ADMIN = {"Authorization": "Bearer admin-test"}
SUP = {"Authorization": "Bearer supervisor-test-token"}
ACT = {"Authorization": "Bearer activity-test-token"}
REP = {"Authorization": "Bearer reporter-test"}


def role(identity, provider):
    return {"identity": identity, "provider": provider, "model": "m", "effort": "low",
            "argv": ["agent", "{model}", "{effort}"]}


def plan(blocks=(("a", []), ("b", ["a"]), ("c", [])), source="/srv/repo"):
    return {"id": "fixture", "base": "0" * 40, "source": source, "max_workers": 1,
            "blocks": [{"id": k, "deps": d, "risk": "low", "risk_reason": "r", "mission": "m " + k, "paths": [k],
                        "verifiers": [{"id": "v", "argv": ["true"]}],
                        "acceptance": [{"id": "ok", "description": "d", "verifiers": ["v"]}],
                        "profiles": [{"review_depth": "low", "reason": "r", "evidence": "e",
                                      "developer": role("dev", "claude"), "reviewer": role("rev", "codex")}]}
                       for k, d in blocks],
            "integration": {"verifiers": [{"id": "i", "kind": "integration", "argv": ["true"]}],
                            "acceptance": [{"id": "all", "description": "d", "verifiers": ["i"]}],
                            "reviewer": role("final", "codex"), "review_depth": "low"}}


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "forge.sqlite3")
        self.server = Controller(("127.0.0.1", 0), self.store, {
            "url": "", "admin_hash": digest("admin-test"), "reporter_hash": digest("reporter-test"),
            "supervisor_hash": digest("supervisor-test-token"), "activity_hash": digest("activity-test-token")})
        self.port = self.server.server_port
        self.url = "http://127.0.0.1:%d" % self.port
        self.server.config["url"] = self.url
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp.cleanup()

    def call(self, method, path, body=None, headers=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        h = {"Content-Type": "application/json"} if data is not None else {}
        h.update(headers or {})
        conn.request(method, path, data, h)
        r = conn.getresponse()
        text = r.read()
        conn.close()
        try:
            return r.status, json.loads(text)
        except ValueError:
            return r.status, None

    def admin(self, path, body=None, method="POST"):
        status, data = self.call(method, "/api/autonomy/" + path, {} if body is None and method == "POST" else body, ADMIN)
        return status, data

    def ok(self, result, status=(200, 201)):
        self.assertIn(result[0], status, result[1])
        return result[1]

    def sup(self, path, body):
        return self.call("POST", "/api/supervisor/" + path, body, SUP)

    def act(self, path, body):
        return self.call("POST", "/api/activity/" + path, body, ACT)

    def mission(self, mid="m1", p=None, authorize=True, objective="o1", priority=0):
        if objective not in {o["id"] for o in self.store.authority.status()["objectives"]}:
            self.ok(self.admin("objectives", {"id": objective, "title": "Objetivo", "priority": 0}))
        p = p or plan()
        created = self.ok(self.admin("missions", {"id": mid, "objective_id": objective, "project": "proj",
                                                  "title": "Misión", "priority": priority, "plan": p}))
        self.assertEqual(created["plan_hash"], plan_digest(p))
        if authorize:
            self.ok(self.admin(f"missions/{mid}/authorize", {"version": created["version"],
                                                             "plan_hash": created["plan_hash"], "unattended": True}))
        return created

    def coverage(self, minutes_ago=50, agents=("codex", "claude")):
        for agent in agents:
            self.ok(self.admin("collectors", {"id": agent + "-wrap", "agent": agent, "description": "wrapper"}))
            self.idle(agent, minutes_ago)

    def idle(self, agent, minutes_ago=50, **extra):
        body = {"collector": agent + "-wrap", "agent": agent, "state": "idle",
                "last_active_at": time.time() - minutes_ago * 60, "observed_at": time.time()}
        body.update(extra)
        return self.ok(self.act("report", body))

    def caps(self, **extra):
        settings = {"operational_caps": {p: {"max_active_missions": 1, "max_dispatches_per_24h": 50}
                                         for p in ("claude", "codex")}}
        settings.update(extra)
        self.ok(self.admin("settings", settings))

    def ready(self, mid="m1", p=None):
        created = self.mission(mid, p)
        self.coverage()
        self.caps()
        return created

    def claim(self, executor="exec-1"):
        status, data = self.sup("claim", {"executor": executor, "projects": ["proj"]})
        self.assertEqual(status, 200, data)
        return data

    def dispatch(self, mission, block="a", kind="developer", run_id="run-1", rnd=1, provider="claude", **over):
        body = {"generation": mission["generation"], "token": mission["token"], "version": mission["version"],
                "plan_hash": mission["plan_hash"], "block_id": block, "kind": kind, "run_id": run_id, "round": rnd}
        if kind != "verifier":
            body["provider"] = provider if kind == "developer" else "codex"
        body.update(over)
        return self.sup(f"missions/{mission['id']}/dispatch", body)

    def creds(self, mission, **extra):
        body = {k: mission[k] for k in ("generation", "token", "version", "plan_hash")}
        body.update(extra)
        return body

    def row(self, mid="m1"):
        return self.store.authority.mission(mid)

    def dispatch_count(self):
        with self.store.db() as c:
            return c.execute("SELECT COUNT(*) FROM dispatch_log").fetchone()[0]


class AuthScopeTests(Base):
    def test_scopes_cannot_impersonate_each_other(self):
        self.mission(authorize=False)
        m = self.store.authority.mission("m1")
        auth = {"version": 1, "plan_hash": m["plan_hash"], "unattended": True}
        for headers in (SUP, ACT, REP):
            status, _ = self.call("POST", "/api/autonomy/missions/m1/authorize", auth, headers)
            self.assertEqual(status, 401)
        for headers in (ADMIN, ACT, REP, {}):
            status, _ = self.call("POST", "/api/supervisor/claim", {"executor": "x", "projects": ["proj"]}, headers)
            self.assertEqual(status, 401)
        for headers in (ADMIN, SUP, REP):
            status, _ = self.call("POST", "/api/activity/report", {}, headers)
            self.assertEqual(status, 401)
        # Worker credential cannot reach supervisor routes either.
        node = self.store.add_node({"name": "w", "grants": ["system.info"]})
        status, _ = self.call("POST", "/api/supervisor/claim", {"executor": "x", "projects": ["proj"]},
                              {"Authorization": "Bearer " + node["token"]})
        self.assertEqual(status, 401)
        self.assertFalse(self.row()["authorized"])

    def test_cookie_session_needs_origin_and_cannot_use_supervisor_routes(self):
        status, _ = self.call("POST", "/api/login", {"token": "admin-test"})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/api/login", json.dumps({"token": "admin-test"}), {"Content-Type": "application/json"})
        cookie = conn.getresponse().getheader("Set-Cookie").split(";")[0]
        conn.close()
        body = {"id": "o1", "title": "t"}
        status, _ = self.call("POST", "/api/autonomy/objectives", body, {"Cookie": cookie})
        self.assertEqual(status, 403)  # CSRF: cookie POST without Origin.
        status, _ = self.call("POST", "/api/autonomy/objectives", body, {"Cookie": cookie, "Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        status, _ = self.call("POST", "/api/autonomy/objectives", body, {"Cookie": cookie, "Origin": self.url})
        self.assertEqual(status, 201)
        status, _ = self.call("POST", "/api/supervisor/claim", {"executor": "x", "projects": ["proj"]},
                              {"Cookie": cookie, "Origin": self.url})
        self.assertEqual(status, 401)

    def test_supervisor_cannot_record_human_approval_or_self_authorize(self):
        self.ready()
        m = self.claim()["mission"]
        status, _ = self.sup(f"missions/m1/heartbeat", self.creds(m, human_action_requests=[
            {"kind": "merge_approval", "instructions": "x", "expected_result": "y", "evidence_required": "z"}]))
        self.assertEqual(status, 400)
        status, _ = self.call("POST", "/api/autonomy/human-actions/whatever/resolve", {"status": "completed"}, SUP)
        self.assertEqual(status, 401)
        status, _ = self.sup("missions/m1/authorize", self.creds(m))
        self.assertEqual(status, 404)


class ValidationTests(Base):
    def test_engineering_contract_separates_director_and_codex_identities(self):
        candidate = plan()
        candidate["engineering_roles"] = {"version": 1, "director": {
            "identity": "director", "provider": "claude", "model": "opus",
        }}
        for block in candidate["blocks"]:
            block["profiles"][0]["developer"]["provider"] = "codex"
        self.ok(self.admin("objectives", {"id": "o1", "title": "Objetivo"}))
        with self.store.db() as c:
            c.execute("DROP TABLE prepared_engineering_contracts")
            c.execute("CREATE TABLE contabo_deployment_fence (owner TEXT)")
            baseline = c.execute("PRAGMA schema_version").fetchone()[0]
        self.store = Store(self.store.path)
        self.server.store = self.store
        response, _ = self.admin("missions", {"id": "m1", "objective_id": "o1", "project": "proj",
                                                "title": "Misión", "plan": candidate})
        self.assertEqual(response, 503)
        with self.store.db() as c:
            self.assertEqual(c.execute("PRAGMA schema_version").fetchone()[0], baseline)
            self.assertIsNone(c.execute("SELECT 1 FROM missions WHERE id='m1'").fetchone())
        # The release owner removes this fence through its own connection.
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.store.path)) as c, c:
            c.execute("DROP TABLE contabo_deployment_fence")
        created = self.mission(p=candidate, authorize=False)
        self.assertEqual(self.row()["plan"]["engineering_roles"], candidate["engineering_roles"])
        status, _ = self.admin("missions/m1/authorize", {"version": 1, "plan_hash": created["plan_hash"],
                                                       "unattended": True})
        self.assertEqual(status, 409)
        self.assertFalse(self.row()["authorized"])

        def submit(plan_candidate):
            return self.admin("missions", {"id": "rejected", "objective_id": "o1",
                                          "project": "proj", "title": "Misión", "plan": plan_candidate})

        director = candidate["engineering_roles"]["director"]
        for field, rejected in (("provider", "grok"), ("model", "sonnet"), ("identity", "rev")):
            original = director[field]
            with self.subTest(field=field):
                director[field] = rejected
                self.assertEqual(submit(candidate)[0], 400)
                director[field] = original
        candidate["blocks"][-1]["profiles"][0]["reviewer"]["identity"] = "dev"
        self.assertEqual(submit(candidate)[0], 400)
        candidate["blocks"][-1]["profiles"][0]["reviewer"]["identity"] = "rev"
        candidate["integration"]["reviewer"]["provider"] = "claude"
        self.assertEqual(submit(candidate)[0], 400)
        self.mission("legacy", authorize=False)

    def test_upgrade_does_not_reinterpret_extra_fields_from_legacy_plans(self):
        self.ready()
        legacy = dict(plan(), engineering_roles={"arbitrary_legacy_metadata": True})
        plan_hash = plan_digest(legacy)
        with self.store.db() as c:
            c.execute("UPDATE missions SET plan=?,plan_hash=? WHERE id='m1'", (json.dumps(legacy), plan_hash))
        self.ok(self.admin("missions/m1/authorize", {"unattended": True, "version": 1, "plan_hash": plan_hash}))
        self.assertEqual(self.claim()["mission"]["plan_hash"], plan_hash)

    def test_untrusted_values_are_400_not_500(self):
        self.ok(self.admin("objectives", {"id": "o1", "title": "t"}))
        bad_bodies = [
            b'{"id":"m1","objective_id":"o1","project":"p","title":"t","plan":{"id":NaN}}',
            b'{"id":"m1","objective_id":"o1","project":"p","title":"t","plan":{"id":1e400}}',
            json.dumps({"id": "m1", "objective_id": "o1", "project": "p", "title": "t",
                        "plan": dict(plan(), max_workers=10**400)}).encode(),
            json.dumps({"id": "m1", "objective_id": "o1", "project": "p", "title": "t",
                        "plan": dict(plan(), x=json.loads("[" * 40 + "1" + "]" * 40))}).encode(),
            json.dumps({"id": "m1", "objective_id": "o1", "project": "p", "title": "t", "plan": "x"}).encode(),
            json.dumps({"id": "m1", "objective_id": "o1", "project": "p", "title": ["t"], "plan": plan()}).encode(),
            json.dumps({"id": "m1", "objective_id": "o1", "project": "p", "title": "t", "priority": True,
                        "plan": plan()}).encode(),
            json.dumps({"id": "../x", "objective_id": "o1", "project": "p", "title": "t", "plan": plan()}).encode(),
            json.dumps({"id": "m1", "objective_id": "o1", "project": "p", "title": "t",
                        "plan": plan(blocks=(("a", ["b"]), ("b", ["a"])))}).encode(),
        ]
        for raw in bad_bodies:
            status, data = self.call("POST", "/api/autonomy/missions", headers=ADMIN, raw=raw)
            self.assertEqual(status, 400, (raw[:80], data))
        self.coverage()
        for window in ({"window": "five_hour", "status": "allowed", "remaining_percent": 1e300},
                       {"window": "five_hour", "status": "allowed", "resets_at": 10**30},
                       {"window": "hourly", "status": "allowed"}, {"window": "five_hour", "status": "maybe"}):
            status, _ = self.act("capacity", {"provider": "claude", "source": "s", "windows": [window]})
            self.assertEqual(status, 400)
        status, _ = self.act("report", {"collector": "codex-wrap", "agent": "codex", "state": "idle",
                                        "last_active_at": time.time() + 10**6})
        self.assertEqual(status, 400)
        status, _ = self.act("report", {"collector": "nobody", "agent": "codex", "state": "idle"})
        self.assertEqual(status, 403)
        self.assertEqual(self.store.authority.status()["missions"], [])

    def test_unhashable_and_wrong_types_on_supervisor_routes_are_never_500(self):
        self.ready()
        m = self.claim()["mission"]
        weird = [[], {}, ["a"], {"a": 1}, 1, True, None, 1.5]
        for value in weird:
            for field in ("block_id", "kind", "provider", "run_id", "round", "generation", "token", "plan_hash"):
                if value == 1 and type(value) is int and field in ("round", "generation"):
                    continue  # Genuinely valid values.
                status, _ = self.dispatch(m, **{field: value})
                self.assertIn(status, (400, 409), (field, value))
            for body in (self.creds(m, outcome=value),
                         self.creds(m, outcome="finished", checkpoint={"candidate": value if value is not None else 5}),
                         self.creds(m, outcome="finished", blocks={"a": {"status": value, "phase": "develop"}}),
                         self.creds(m, outcome="finished", blocks={"a": {"status": "running", "phase": value}})):
                result = self.sup("missions/m1/release", body)
                self.assertIn(result[0], (400, 409), {k: v for k, v in body.items() if k != "token"})
            self.assertIn(self.sup("missions/m1/heartbeat", self.creds(m, human_action_requests=[
                {"kind": value, "block_id": value, "instructions": "i", "expected_result": "e",
                 "evidence_required": "x"}]))[0], (400, 409))
            self.assertEqual(self.act("capacity", {"provider": "claude", "source": "s",
                                                   "windows": [{"window": value, "status": value}]})[0], 400)
            self.assertIn(self.act("report", {"collector": value, "agent": value, "state": value})[0], (400, 403))
            self.assertEqual(self.sup("claim", {"executor": value, "projects": value})[0], 400)
        status, _ = self.call("POST", "/api/autonomy/missions", {"id": "m9", "objective_id": "o1", "project": "p",
                              "title": "t", "plan": dict(plan(), blocks=[dict(plan()["blocks"][0], deps=[["x"]])])}, ADMIN)
        self.assertEqual(status, 400)
        self.assertEqual(self.row()["status"], "running")  # Garbage changed nothing.

    def test_settings_bounds_and_separate_idle_threshold(self):
        self.assertEqual(self.admin("settings", {"supervisor_interval_minutes": 29})[0], 400)
        self.assertEqual(self.admin("settings", {"supervisor_interval_minutes": 46})[0], 400)
        settings = self.ok(self.admin("settings", {"supervisor_interval_minutes": 30}))
        self.assertEqual(settings["supervisor_interval_minutes"], 30)
        self.assertEqual(settings["manual_idle_minutes"], 45)
        settings = self.ok(self.admin("settings", {"manual_idle_minutes": 60}))
        self.assertEqual((settings["supervisor_interval_minutes"], settings["manual_idle_minutes"]), (30, 60))
        self.assertEqual(self.admin("settings", {"operational_caps": {"claude": {"max_active_missions": 9,
                                                                                 "max_dispatches_per_24h": 1}}})[0], 400)

    def test_migration_preserves_existing_data(self):
        path = Path(self.temp.name) / "old.sqlite3"
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE nodes (id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, token_hash TEXT NOT NULL,
              grants TEXT NOT NULL, capabilities TEXT NOT NULL DEFAULT '[]', paused INTEGER NOT NULL DEFAULT 0,
              last_seen REAL NOT NULL DEFAULT 0, info TEXT NOT NULL DEFAULT '{}');
            INSERT INTO nodes(id,name,kind,token_hash,grants) VALUES('n1','old','vps','h','["system.info"]');""")
        conn.commit()
        conn.close()
        os.chmod(path, 0o600)
        store = Store(path)
        store.authority.create_objective({"id": "o1", "title": "t"})
        store2 = Store(path)  # Second open: schema is additive and idempotent.
        with store2.db() as c:
            self.assertEqual(c.execute("SELECT name FROM nodes").fetchone()[0], "old")
            self.assertEqual(c.execute("SELECT id FROM objectives").fetchone()[0], "o1")


class QueueAndGateTests(Base):
    def test_empty_queue_claims_nothing_and_dispatches_nothing(self):
        self.coverage()
        self.caps()
        data = self.claim()
        self.assertIsNone(data["mission"])
        self.assertIn("no hay misión autorizada ejecutable", data["reasons"])
        self.mission(authorize=False)  # Unauthorized work is not work.
        self.assertIsNone(self.claim()["mission"])
        self.assertEqual(self.dispatch_count(), 0)

    def test_activity_missing_busy_stale_unknown_and_recent_block_claim(self):
        self.mission()
        self.caps()
        data = self.claim()
        self.assertIsNone(data["mission"])
        self.assertTrue(any("cobertura" in r for r in data["reasons"]))
        self.coverage(agents=("codex",))
        self.assertIsNone(self.claim()["mission"])  # Claude still uncovered.
        self.ok(self.admin("collectors", {"id": "claude-wrap", "agent": "claude", "description": "w"}))
        # Registered but silent collector: unknown.
        self.assertTrue(any("no ha reportado" in r for r in self.claim()["reasons"]))
        # Idle with old activity but NO observation time (e.g. just imported): unknown.
        self.ok(self.act("report", {"collector": "claude-wrap", "agent": "claude", "state": "idle",
                                    "observed_at": None}))
        self.assertTrue(any("hora de observación" in r for r in self.claim()["reasons"]))
        # Current observation without any known last activity: unknown, never inferred idle.
        time.sleep(0.01)
        self.ok(self.act("report", {"collector": "claude-wrap", "agent": "claude", "state": "idle",
                                    "observed_at": time.time()}))
        self.assertTrue(any("última actividad" in r for r in self.claim()["reasons"]))
        # Later imports of untimed or older observations cannot replace it.
        self.assertEqual(self.idle("claude", 600, observed_at=None).get("ignored"), "out_of_order")
        self.assertEqual(self.idle("claude", 600, observed_at=time.time() - 3600).get("ignored"), "out_of_order")
        self.assertTrue(any("última actividad" in r for r in self.claim()["reasons"]))
        # Recent manual work (< 45 min): wait.
        self.idle("claude", 10)
        self.assertTrue(any("menos de 45" in r for r in self.claim()["reasons"]))
        # Busy even if silent/long-running.
        busy_at = time.time() - 5
        self.ok(self.act("report", {"collector": "claude-wrap", "agent": "claude", "state": "busy",
                                    "observed_at": busy_at}))
        self.assertTrue(any("trabajo manual en curso" in r for r in self.claim()["reasons"]))
        # An idle observed BEFORE the busy one arrives late: ignored, still busy.
        late = self.idle("claude", 120, observed_at=busy_at - 30)
        self.assertEqual(late.get("ignored"), "out_of_order")
        self.assertTrue(any("trabajo manual en curso" in r for r in self.claim()["reasons"]))
        # A genuinely newer idle is accepted, but the busy evidence is recent: wait.
        self.idle("claude", 120)
        self.assertTrue(any("menos de 45" in r for r in self.claim()["reasons"]))
        with self.store.db() as c:
            c.execute("UPDATE activity_reports SET last_busy_received_at=?, received_at=?, observed_at=?, last_active_at=? "
                      "WHERE collector='claude-wrap'", (time.time() - 7200, time.time() - 3600, time.time() - 3600,
                                                        time.time() - 7200))
        self.assertTrue(any("caducada" in r for r in self.claim()["reasons"]))  # Stale report.
        self.idle("claude", 120)
        self.assertEqual(self.claim()["mission"]["id"], "m1")

    def test_untimed_idle_import_never_admits_work_store_level(self):
        a, now = self.store.authority, time.time()
        for agent in ("codex", "claude"):
            a.register_collector({"id": agent, "agent": agent, "description": "fixture"})
            a.report_activity({"collector": agent, "agent": agent, "state": "idle",
                               "last_active_at": now - 3600, "observed_at": None})
        with self.store.db() as c:
            self.assertFalse(a.activity_gate(c, time.time(), a.settings(c))[0])
        with self.store.db() as c:  # Distinct receipt time preserved; observation stays null.
            row = c.execute("SELECT observed_at, received_at FROM activity_reports WHERE collector='claude'").fetchone()
        self.assertIsNone(row[0])
        self.assertIsNotNone(row[1])
        # Freshly imported historical observations (old observed_at) are not current idle.
        for agent in ("codex", "claude"):
            a.remove_collector(agent)
            a.register_collector({"id": agent, "agent": agent, "description": "fixture"})
            a.report_activity({"collector": agent, "agent": agent, "state": "idle",
                               "last_active_at": now - 7200, "observed_at": now - 3600})
        with self.store.db() as c:
            ok, reasons, _ = a.activity_gate(c, time.time(), a.settings(c))
        self.assertFalse(ok)
        self.assertTrue(all("caducada" in r for r in reasons))

    def test_concurrent_manual_sessions_on_one_collector(self):
        self.mission()
        self.caps()
        self.coverage()
        session = lambda s, state, **kw: self.ok(self.act("report", dict(
            {"collector": "claude-wrap", "agent": "claude", "state": state, "session": s, "observed_at": time.time()}, **kw)))
        session("s1", "busy")
        session("s2", "busy")
        session("s1", "ended")
        self.idle("claude", 120)  # Periodic idle heartbeat cannot hide s2.
        self.assertTrue(any("sesión manual activa s2" in r for r in self.claim()["reasons"]))
        # s2 goes silent beyond the staleness window: unknown, still blocking.
        with self.store.db() as c:
            c.execute("UPDATE activity_sessions SET received_at=?, observed_at=? WHERE session='s2'",
                      (time.time() - 3600, time.time() - 3600))
        self.idle("claude", 120)
        self.assertTrue(any("s2 sin heartbeat reciente" in r for r in self.claim()["reasons"]))
        # A late ended report for s1 older than its stored state is ignored; s1 cannot be resurrected.
        stale = session("s1", "busy", observed_at=time.time() - 1000)
        self.assertEqual(stale.get("ignored"), "out_of_order")
        session("s2", "ended")
        # s2 just ended: manual activity is recent.
        self.assertTrue(any("menos de 45" in r for r in self.claim()["reasons"]))
        with self.store.db() as c:
            c.execute("UPDATE activity_sessions SET observed_at=?, received_at=?", (time.time() - 3600, time.time() - 3600))
            c.execute("UPDATE activity_reports SET last_busy_received_at=NULL")
        self.idle("claude", 120)
        self.assertEqual(self.claim()["mission"]["id"], "m1")
        self.assertEqual(self.act("report", {"collector": "claude-wrap", "agent": "claude", "state": "ended",
                                             "observed_at": time.time()})[0], 400)  # ended needs a session.

    def test_agent_telemetry_never_counts_as_idle(self):
        self.mission()
        self.caps()
        for agent in ("codex", "claude"):
            status, _ = self.call("POST", "/api/agent-events", {
                "id": "evt-available-" + agent, "mission_id": "x", "project": "p", "agent": agent,
                "kind": "agent.available", "message": "idle", "occurred_at": time.time() - 4000}, REP)
            self.assertEqual(status, 201)
        self.assertIsNone(self.claim()["mission"])

    def test_capacity_unknown_cap_rejected_reset_probe_and_reserve(self):
        self.mission()
        self.coverage()
        reasons = self.claim()["reasons"]
        self.assertTrue(any("sin límite operativo" in r for r in reasons))
        self.caps()
        status = self.store.authority.status()
        self.assertEqual(status["capacity"]["claude"]["basis"], "operational_cap_not_guaranteed_quota_reserve")
        # Rejection blocks the provider; observed_at stays null, received_at is separate.
        reset = time.time() + 3600
        self.ok(self.act("capacity", {"provider": "claude", "source": "stream", "windows": [
            {"window": "five_hour", "status": "rejected", "resets_at": reset},
            {"window": "seven_day", "status": "allowed", "resets_at": reset + 86400}]}))
        with self.store.db() as c:
            row = c.execute("SELECT observed_at, received_at FROM capacity_reports WHERE window='five_hour'").fetchone()
        self.assertIsNone(row[0])
        self.assertIsNotNone(row[1])
        self.assertTrue(any("rechazada" in r for r in self.claim()["reasons"]))
        # An older (timed) allowed observation imported later never clears it.
        self.ok(self.act("capacity", {"provider": "claude", "source": "historic", "observed_at": time.time() - 7200,
                                      "windows": [{"window": "five_hour", "status": "allowed",
                                                   "resets_at": reset, "remaining_percent": 80}]}))
        self.assertTrue(any("rechazada" in r for r in self.claim()["reasons"]))
        # Reset passes: still blocked (no inferred capacity, no automatic probe).
        with self.store.db() as c:
            c.execute("UPDATE capacity_reports SET resets_at=? WHERE window='five_hour'", (time.time() - 5,))
        self.assertTrue(any("rechazada" in r for r in self.claim()["reasons"]))
        # Operator probe grant after the reported reset admits exactly one dispatch.
        self.ok(self.admin("providers/claude/probe"))
        m = self.claim()["mission"]
        self.assertIsNotNone(m)
        granted = self.ok(self.dispatch(m))
        with self.store.db() as c:
            probe = c.execute("SELECT id, consumed_at FROM provider_probes").fetchone()
            linked = c.execute("SELECT probe_id FROM dispatch_log WHERE id=?", (granted["dispatch_id"],)).fetchone()[0]
        self.assertIsNotNone(probe[1])
        self.assertEqual(linked, probe[0])  # Auditable: the grant names the probe it consumed.
        status, data = self.dispatch(m, kind="developer", run_id="run-2")
        self.assertEqual(status, 409)  # Probe consumed; still rejected.
        # The probe call's own live result, linked to its grant, is later evidence and clears it.
        self.ok(self.sup("capacity", {"provider": "claude", "source": "controller-live", "dispatch_id": granted["dispatch_id"],
                                      "windows": [{"window": "five_hour", "status": "allowed",
                                                   "resets_at": time.time() + 18000}]}))
        cleared = self.store.authority.status()["capacity"]["claude"]
        self.assertFalse(cleared["windows"]["five_hour"]["active_rejection"])
        self.assertFalse(any("rechazada" in r for r in cleared["reasons"]))
        # Remaining below reserve blocks; reserve label when above.
        self.ok(self.admin("settings", {"reserve_percent": {"claude": 20}}))
        self.ok(self.act("capacity", {"provider": "claude", "source": "statusline", "observed_at": time.time(), "windows": [
            {"window": "five_hour", "status": "allowed", "resets_at": time.time() + 3600, "remaining_percent": 10},
            {"window": "seven_day", "status": "allowed", "resets_at": time.time() + 86400, "remaining_percent": 80}]}))
        status, data = self.dispatch(m, run_id="run-2")
        self.assertEqual(status, 409)
        self.assertIn("reserva", data["error"])
        self.ok(self.act("capacity", {"provider": "claude", "source": "statusline", "observed_at": time.time(), "windows": [
            {"window": "five_hour", "status": "allowed", "resets_at": time.time() + 3600, "remaining_percent": 50}]}))
        self.assertEqual(self.store.authority.status()["capacity"]["claude"]["basis"], "reported_remaining_above_reserve")
        # Window reset since report: remaining no longer used -> falls back to the cap.
        with self.store.db() as c:
            c.execute("UPDATE capacity_reports SET resets_at=? WHERE window='five_hour' AND remaining_percent=50",
                      (time.time() - 1,))
        self.assertEqual(self.store.authority.status()["capacity"]["claude"]["basis"],
                         "operational_cap_not_guaranteed_quota_reserve")

    def test_capacity_history_order_store_level(self):
        """Reviewer reproduction: untimed history is never current capacity, and an older
        allowed report never clears a newer rejection."""
        a, now = self.store.authority, time.time()
        a.report_capacity({"provider": "claude", "source": "historic", "observed_at": None, "windows": [
            {"window": w, "status": "allowed", "resets_at": now + 86400, "remaining_percent": 80}
            for w in ("five_hour", "seven_day")]})
        with self.store.db() as c:
            ok, reasons, detail = a.capacity_gate(c, time.time(), a.settings(c), "claude")
        self.assertFalse(ok)
        self.assertIsNone(detail["basis"])
        self.assertFalse(detail["windows"]["five_hour"]["timed"])
        a.report_capacity({"provider": "claude", "source": "live", "observed_at": now, "windows": [
            {"window": "five_hour", "status": "rejected", "resets_at": now + 300}]})
        a.report_capacity({"provider": "claude", "source": "historic", "observed_at": now - 7200, "windows": [
            {"window": "five_hour", "status": "allowed", "resets_at": now + 3600, "remaining_percent": 80}]})
        a.update_settings({"operational_caps": {"claude": {"max_active_missions": 1, "max_dispatches_per_24h": 9}}})
        with self.store.db() as c:
            ok, reasons, detail = a.capacity_gate(c, time.time(), a.settings(c), "claude")
        self.assertFalse(ok)  # The cap never overrides a known rejection.
        self.assertTrue(detail["windows"]["five_hour"]["active_rejection"])
        # A short and a long rejection both stay blocking; a later timed allowed for one only clears that one.
        a.report_capacity({"provider": "claude", "source": "live", "observed_at": now + 1, "windows": [
            {"window": "seven_day", "status": "rejected", "resets_at": now + 86400}]})
        a.report_capacity({"provider": "claude", "source": "statusline", "observed_at": now + 2, "windows": [
            {"window": "five_hour", "status": "allowed", "resets_at": now + 18000}]})
        with self.store.db() as c:
            ok, reasons, detail = a.capacity_gate(c, time.time(), a.settings(c), "claude")
        self.assertFalse(ok)
        self.assertEqual({w for w, v in detail["windows"].items() if v["active_rejection"]}, {"seven_day"})
        for bad in ({"window": "five_hour", "status": "allowed", "remaining_percent": True},
                    {"window": "five_hour", "status": "allowed", "resets_at": False},
                    {"window": "five_hour", "status": "allowed", "remaining_percent": float("nan")}):
            with self.assertRaises(Exception) as ctx:
                a.report_capacity({"provider": "claude", "source": "s", "windows": [bad]})
            self.assertEqual(getattr(ctx.exception, "status", None), 400)
        with self.assertRaises(Exception) as ctx:  # Duplicate window in one report.
            a.report_capacity({"provider": "claude", "source": "s", "windows": [
                {"window": "five_hour", "status": "allowed"}, {"window": "five_hour", "status": "rejected"}]})
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(Exception) as ctx:  # Collectors cannot claim a live dispatch link.
            a.report_capacity({"provider": "claude", "source": "s", "dispatch_id": 1,
                               "windows": [{"window": "five_hour", "status": "allowed"}]})
        self.assertEqual(ctx.exception.status, 400)

    def test_operational_cap_counts_real_dispatches(self):
        self.mission()
        self.coverage()
        self.ok(self.admin("settings", {"operational_caps": {
            "claude": {"max_active_missions": 1, "max_dispatches_per_24h": 1},
            "codex": {"max_active_missions": 1, "max_dispatches_per_24h": 5}}}))
        m = self.claim()["mission"]
        self.ok(self.dispatch(m))
        status, data = self.dispatch(m, run_id="run-2")
        self.assertEqual(status, 409)
        self.assertIn("llamadas/24h", data["error"])


class ClaimLeaseTests(Base):
    def test_concurrent_claims_produce_one_lease(self):
        self.ready()
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda i: self.sup("claim", {"executor": f"e{i}", "projects": ["proj"]}), range(8)))
        claimed = [d["mission"] for s, d in results if d["mission"]]
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0]["generation"], 1)
        self.assertIsNone(self.claim()["mission"])  # A duplicate tick gets nothing.
        winner = [i for i, (s, d) in enumerate(results) if d["mission"]][0]
        self.assertEqual(self.row()["claim_executor"], f"e{winner}")
        self.assertEqual(self.row()["claim_generation"], 1)

    def test_revoke_or_cancel_between_claim_and_dispatch(self):
        self.ready()
        m = self.claim()["mission"]
        self.ok(self.admin("missions/m1/revoke"))
        status, data = self.dispatch(m)
        self.assertEqual(status, 409)
        self.assertIn("autorización", data["error"])
        hb = self.ok(self.sup("missions/m1/heartbeat", self.creds(m)))
        self.assertTrue(hb["stop"])
        self.ok(self.admin("missions/m1/authorize", {"version": 1, "plan_hash": m["plan_hash"], "unattended": True}))
        self.ok(self.dispatch(m))
        self.ok(self.admin("missions/m1/cancel"))
        status, _ = self.dispatch(m, block="c", kind="verifier")
        self.assertEqual(status, 409)
        released = self.ok(self.sup("missions/m1/release", self.creds(m, outcome="yielded")))
        self.assertEqual(released["status"], "cancelled")
        self.assertIsNone(self.claim()["mission"])
        status, _ = self.admin("missions/m1/authorize", {"version": 1, "plan_hash": m["plan_hash"], "unattended": True})
        self.assertEqual(status, 409)

    def test_expired_lease_requires_explicit_recovery_and_rejects_late_writers(self):
        self.ready()
        m = self.claim()["mission"]
        self.ok(self.dispatch(m))
        with self.store.db() as c:
            c.execute("UPDATE missions SET lease_expires=? WHERE id='m1'", (time.time() - 1,))
        self.assertIsNone(self.claim("exec-2")["mission"])  # Never requeued automatically.
        self.assertEqual(self.row()["status"], "recovery_required")
        for path, body in (("heartbeat", self.creds(m)), ("release", self.creds(m, outcome="finished"))):
            status, data = self.sup("missions/m1/" + path, body)
            self.assertEqual(status, 409, data)
        self.assertEqual(self.dispatch(m, block="c")[0], 409)
        self.assertEqual(self.admin("missions/m1/recover", {"generation": 1})[0], 400)
        self.assertEqual(self.admin("missions/m1/recover", {"generation": 2, "confirm": "executor-stopped"})[0], 409)
        self.ok(self.admin("missions/m1/recover", {"generation": 1, "confirm": "executor-stopped"}))
        self.assertEqual(self.row()["blocks"]["a"]["rounds_used"], 1)  # Preserved.
        m2 = self.claim("exec-2")["mission"]
        self.assertEqual(m2["generation"], 2)
        self.assertEqual(m2["blocks"]["a"]["rounds_used"], 1)
        self.assertEqual(self.dispatch(m)[0], 409)  # Old generation stays fenced.
        self.assertEqual(self.sup("missions/m1/heartbeat", self.creds(m))[0], 409)
        self.ok(self.sup("missions/m1/heartbeat", self.creds(m2)))

    def test_heartbeat_extends_live_lease(self):
        self.ready()
        self.ok(self.admin("settings", {"lease_seconds": 120}))
        m = self.claim()["mission"]
        before = self.row()["lease_expires"]
        time.sleep(0.05)
        self.ok(self.sup("missions/m1/heartbeat", self.creds(m)))
        self.assertGreater(self.row()["lease_expires"], before)

    def test_plan_change_invalidates_claim_and_authorization(self):
        self.ready()
        m = self.claim()["mission"]
        new = plan(blocks=(("a", []), ("c", [])))
        changed = self.ok(self.admin("missions/m1/plan", {"plan": new, "expected_version": 1}))
        self.assertEqual(changed["version"], 2)
        self.assertEqual(self.dispatch(m)[0], 409)
        hb = self.ok(self.sup("missions/m1/heartbeat", self.creds(m)))
        self.assertTrue(hb["stop"])
        self.ok(self.sup("missions/m1/release", self.creds(m, outcome="yielded")))
        self.assertIsNone(self.claim()["mission"])  # Needs re-authorization of v2.
        self.ok(self.admin("missions/m1/authorize", {"version": 2, "plan_hash": changed["plan_hash"], "unattended": True}))
        self.assertEqual(self.claim()["mission"]["version"], 2)


class RoundTests(Base):
    def test_max_three_rounds_across_run_dirs_and_recovery(self):
        self.ready()
        m = self.claim()["mission"]
        self.assertEqual(self.ok(self.dispatch(m, run_id="run-1", rnd=1))["rounds_used"], 1)
        self.assertEqual(self.ok(self.dispatch(m, run_id="run-1", rnd=1))["rounds_used"], 1)  # Same round resumed.
        self.assertEqual(self.ok(self.dispatch(m, run_id="run-1", rnd=2))["rounds_used"], 2)
        with self.store.db() as c:
            c.execute("UPDATE missions SET lease_expires=? WHERE id='m1'", (time.time() - 1,))
        self.store.authority.status()
        self.ok(self.admin("missions/m1/recover", {"generation": 1, "confirm": "executor-stopped"}))
        m = self.claim()["mission"]
        # A brand-new local run dir restarting at local round 1 still counts as round 3.
        self.assertEqual(self.ok(self.dispatch(m, run_id="run-new", rnd=1))["rounds_used"], 3)
        status, data = self.dispatch(m, run_id="run-other", rnd=1)
        self.assertEqual(status, 409)
        self.assertIn("máximo de 3", data["error"])
        self.assertEqual(self.row()["blocks"]["a"]["status"], "max_rounds_reached")
        self.assertEqual(self.row()["blocks"]["a"]["rounds_used"], 3)
        # Reports cannot regress the terminal state.
        self.ok(self.sup("missions/m1/heartbeat", self.creds(m, blocks={"a": {"status": "pending", "phase": "develop",
                                                                              "round": 1}})))
        self.assertEqual(self.row()["blocks"]["a"]["status"], "max_rounds_reached")
        self.assertNotIn("a", self.row()["runnable_blocks"])
        self.assertEqual(self.sup("missions/m1/heartbeat", self.creds(m, blocks={"a": {"status": "pending",
                         "phase": "develop", "round": 99}}))[0], 400)


class HumanActionTests(Base):
    def test_tablet_test_holds_only_dependents(self):
        self.ready()
        action = self.ok(self.admin("missions/m1/human-actions", {
            "block_id": "a", "kind": "tablet_test", "instructions": "Abrir en tablet física",
            "expected_result": "Se ve correcto", "evidence_required": "Foto del dispositivo"}))
        m = self.claim()["mission"]
        self.ok(self.dispatch(m, block="a"))
        self.ok(self.dispatch(m, block="c", run_id="r"))
        status, data = self.dispatch(m, block="b", run_id="r")
        self.assertEqual(status, 409)
        self.assertIn("acción humana", data["error"])
        self.assertEqual(self.dispatch(m, block="integration", kind="reviewer")[0], 409)
        self.assertEqual(sorted(self.row()["runnable_blocks"]), [])  # Running -> not claimable view.
        self.ok(self.sup("missions/m1/release", self.creds(m, outcome="deferred")))
        self.assertEqual(sorted(self.row()["runnable_blocks"]), ["a", "c"])
        self.assertEqual(self.call("POST", f"/api/autonomy/human-actions/{action['id']}/resolve",
                                   {"status": "completed"}, SUP)[0], 401)
        self.ok(self.admin(f"human-actions/{action['id']}/resolve", {"status": "completed",
                                                                      "evidence_ref": "photo-sha256:abc"}))
        self.assertEqual(sorted(self.row()["runnable_blocks"]), ["a", "b", "c"])

    def test_supervisor_requested_action_and_merge_approval_stays_human(self):
        self.ready(p=plan(blocks=(("a", []),)))
        m = self.claim()["mission"]
        self.ok(self.sup("missions/m1/heartbeat", self.creds(m, human_action_requests=[{
            "block_id": "a", "kind": "tablet_test", "instructions": "Probar en tablet", "expected_result": "ok",
            "evidence_required": "captura física"}])))
        actions = self.row()["human_actions"]
        self.assertEqual((actions[0]["requested_by"], actions[0]["status"]), ("supervisor", "pending"))
        sha = "a" * 40
        approved = {"a": {"status": "technical_approved", "phase": "done", "round": 1, "checkpoint": sha},
                    "integration": {"status": "technical_approved", "phase": "done", "checkpoint": sha}}
        status, _ = self.sup("missions/m1/release", self.creds(m, outcome="awaiting_human_approval", blocks=approved,
                                                               checkpoint={"run_id": "r1"}))
        self.assertEqual(status, 409)  # No packet references.
        released = self.ok(self.sup("missions/m1/release", self.creds(
            m, outcome="awaiting_human_approval", blocks=approved,
            checkpoint={"run_id": "r1", "candidate": sha, "packet_sha256": "b" * 64, "phase": "awaiting_human_approval"})))
        self.assertEqual(released["status"], "awaiting_human_approval")
        row = self.row()
        merge = [a for a in row["human_actions"] if a["kind"] == "merge_approval"][0]
        self.assertEqual((merge["status"], merge["refs"]["candidate"]), ("pending", sha))
        self.assertEqual(row["blocks"]["a"]["status"], "technical_approved")
        self.assertIsNone(self.claim()["mission"])
        self.ok(self.admin(f"human-actions/{merge['id']}/resolve", {"status": "completed"}))
        self.assertEqual(self.row()["status"], "human_approved")

    def test_manual_activity_requests_cooperative_yield(self):
        self.ready()
        m = self.claim()["mission"]
        self.ok(self.dispatch(m))
        self.ok(self.act("report", {"collector": "claude-wrap", "agent": "claude", "state": "busy",
                                    "last_active_at": time.time()}))
        hb = self.ok(self.sup("missions/m1/heartbeat", self.creds(m)))
        self.assertTrue(hb["stop"])
        self.assertTrue(any("trabajo manual" in r for r in hb["reasons"]))
        self.assertEqual(self.dispatch(m, block="a", kind="reviewer")[0], 409)
        self.assertEqual(self.row()["status"], "running")  # Lease kept; nothing killed.
        self.assertEqual(self.ok(self.sup("missions/m1/release", self.creds(m, outcome="yielded")))["status"], "idle")
        self.assertEqual(self.row()["blocks"]["a"]["rounds_used"], 1)


class SupervisorClientTests(Base):
    """scripts/forge_autonomy.py against the real HTTP API (no controller execution)."""

    def setUp(self):
        super().setUp()
        self.local = Path(self.temp.name) / "local"
        self.local.mkdir(mode=0o700)
        token = self.local / "sup.token"
        secure = os.open(token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(secure, b"supervisor-test-token\n")
        os.close(secure)
        self.source = Path(self.temp.name) / "repo"
        self.source.mkdir()
        self.policy = self.local / "policy.json"
        fa.write_private_json(self.policy, {"projects": {"proj": {"source": str(self.source),
                                                                  "run_root": str(self.local / "runs"),
                                                                  "approved_plan_hashes": []}}})
        self.config = {"url": self.url, "token_file": str(token), "executor": "vps-test",
                       "policy_file": str(self.policy), "state_dir": str(self.local / "state"), "heartbeat_seconds": 0.2}

    def approve_locally(self, p):
        fa.write_private_json(self.policy, {"projects": {"proj": {"source": str(self.source),
                                                                  "run_root": str(self.local / "runs"),
                                                                  "approved_plan_hashes": [plan_digest(p)]}}})

    def test_empty_queue_tick_invokes_nothing(self):
        self.coverage()
        self.caps()
        result = fa.Supervisor(self.config).tick(respect_interval=False)
        self.assertEqual(result["status"], "idle")
        self.assertFalse((self.local / "runs").exists())
        self.assertEqual(self.dispatch_count(), 0)

    def test_unapproved_plan_is_rejected_by_local_policy(self):
        self.ready(p=plan(source=str(self.source)))
        result = fa.Supervisor(self.config).tick(respect_interval=False)
        self.assertEqual(result["status"], "policy_rejected")
        self.assertIn("no aprobado", result["reason"])
        self.assertEqual(self.row()["status"], "blocked")
        self.assertFalse((self.local / "runs").exists())
        self.assertEqual(self.dispatch_count(), 0)

    def test_restart_after_claim_resumes_leased_plan_before_first_run(self):
        p = plan(source=str(self.source))
        self.ready(p=p)
        sup = fa.Supervisor(self.config)
        with patch.object(sup, "run", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                sup.tick(respect_interval=False)
        claim = fa.read_private_json(sup.claim_path("m1"))
        self.assertEqual(claim["plan"], p)
        self.assertNotIn("run_dir", claim)
        self.assertEqual(self.dispatch_count(), 0)

        reopened = fa.Supervisor(self.config)
        with patch.object(reopened, "run", return_value={"status": "finished"}) as run:
            self.assertEqual(reopened.tick(respect_interval=False), {"status": "finished"})
        recovered, plan_arg = run.call_args.args
        self.assertEqual(plan_arg, p)
        self.assertEqual((recovered["generation"], recovered["token"]), (claim["generation"], claim["token"]))
        self.assertEqual(self.dispatch_count(), 0)

    def test_restart_after_run_dir_is_recorded_but_before_local_state_resumes_the_leased_plan(self):
        # The claim already names the run directory, but the controller never wrote plan.json or
        # state.json: nothing ran locally, so the leased plan is still the one to resume.
        p = plan(source=str(self.source))
        self.ready(p=p)
        self.approve_locally(p)
        sup = fa.Supervisor(self.config)
        with patch.object(sup, "local_probes", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                sup.tick(respect_interval=False)
        claim = fa.read_private_json(sup.claim_path("m1"))
        run_dir = Path(claim["run_dir"])
        self.assertFalse((run_dir / "plan.json").exists())
        self.assertFalse((run_dir / "state.json").exists())

        reopened = fa.Supervisor(self.config)
        seen = []

        def spy(this, recovered, plan_arg):
            seen.append((recovered["run_id"], plan_arg))
            return {"status": "finished"}

        with patch.object(fa.Supervisor, "run", spy):
            self.assertEqual(reopened.tick(respect_interval=False), {"status": "finished"})
        self.assertEqual(seen, [(claim["run_id"], p)])
        self.assertFalse(fa.read_private_json(reopened.claim_path("m1")).get("released"))  # Same lease.
        self.assertEqual(self.dispatch_count(), 0)

    def test_restart_with_local_state_but_no_plan_file_stays_blocked(self):
        # Local state without its plan file is damage, not an interrupted start: never rerun it.
        p = plan(source=str(self.source))
        self.ready(p=p)
        self.approve_locally(p)
        sup = fa.Supervisor(self.config)
        with patch.object(sup, "local_probes", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                sup.tick(respect_interval=False)
        claim = fa.read_private_json(sup.claim_path("m1"))
        (Path(claim["run_dir"]) / "state.json").write_text("{}")

        reopened = fa.Supervisor(self.config)
        with patch.object(fa.Supervisor, "run") as run:
            self.assertEqual(reopened.tick(respect_interval=False)["status"], "blocked")
            run.assert_not_called()
        self.assertEqual(self.dispatch_count(), 0)

    def test_restarted_claim_still_honors_revocation_before_first_run(self):
        p = plan(source=str(self.source))
        self.ready(p=p)
        sup = fa.Supervisor(self.config)
        with patch.object(sup, "run", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                sup.tick(respect_interval=False)

        self.ok(self.admin("missions/m1/revoke", {}))
        reopened = fa.Supervisor(self.config)
        with patch.object(reopened, "run") as run:
            self.assertEqual(reopened.tick(respect_interval=False)["status"], "yielded")
            run.assert_not_called()
        self.assertEqual(self.dispatch_count(), 0)

    def test_remote_source_mismatch_rejected_even_if_hash_approved(self):
        p = plan(source="/somewhere/else")
        self.ready(p=p)
        fa.write_private_json(self.policy, {"projects": {"proj": {"source": str(self.source),
                                                                  "run_root": str(self.local / "runs"),
                                                                  "approved_plan_hashes": [plan_digest(p)]}}})
        result = fa.Supervisor(self.config).tick(respect_interval=False)
        self.assertEqual(result["status"], "policy_rejected")
        self.assertIn("repositorio", result["reason"])

    def test_offline_tick_starts_nothing_and_keeps_outbox(self):
        self.ready()
        m = self.claim()["mission"]
        sup = fa.Supervisor(self.config)
        claim = {"mission_id": "m1", "project": "proj", "generation": m["generation"], "token": m["token"],
                 "version": m["version"], "plan_hash": m["plan_hash"], "outbox": []}
        self.server.shutdown()
        self.server.server_close()
        with self.assertRaises(fa.Offline):
            sup.send(claim, "release", self.creds(m, outcome="yielded"))
        saved = fa.read_private_json(sup.claim_path("m1"))
        self.assertEqual(len(saved["outbox"]), 1)
        self.assertEqual(sup.tick(respect_interval=False)["status"], "offline")
        # ForgeLink returns on the same database: the queued release reconciles.
        self.server = Controller(("127.0.0.1", self.port), self.store, self.server.config)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        sup.flush(saved)
        saved = fa.read_private_json(sup.claim_path("m1"))
        self.assertEqual((saved["outbox"], saved["released"]), ([], True))
        self.assertEqual(self.row()["status"], "idle")

    def test_rejection_during_outage_is_durable_blocks_phases_and_is_never_auto_probed(self):
        import types
        self.ready()
        m = self.claim()["mission"]
        sup = fa.Supervisor(self.config)
        claim = {"mission_id": "m1", "project": "proj", **{k: m[k] for k in ("generation", "token", "version", "plan_hash")}}
        auth = fa.ForgeLinkAuthority(sup.client, claim, "run-x", 60, sup.capacity)
        engine = types.SimpleNamespace(state={"blocks": {"a": {"round": 1}, "c": {"round": 1}}, "integration": {}})
        developer = {"identity": "dev", "provider": "claude"}
        ticket = auth.before_dispatch(engine, "a", "develop-r1", developer, True)
        self.assertIsInstance(ticket["dispatch_id"], int)
        # ForgeLink goes down while the call runs; the provider then reports a rejection.
        self.server.shutdown()
        self.server.server_close()
        rejected = {"quotas": [{"status": "rejected", "windows": {"five_hour": time.time() + 600}}]}
        artifact = str(self.local / "run-local" / "attempts" / "a" / "develop-r1-1.provider.json")
        auth.after_result(ticket, developer, rejected, artifact)
        self.assertTrue(auth.offline)
        self.assertEqual(len(sup.capacity.pending()), 1)  # Durable, not marked delivered.
        for block, role, writable in (("c", developer, True), ("a", {"identity": "rev", "provider": "codex"}, False)):
            with self.assertRaises(fa.AuthorityDeferred):
                auth.before_dispatch(engine, block, "x", role, writable)
        self.assertEqual(self.dispatch_count(), 1)  # The two queued phases never reached ForgeLink.
        saved = json.loads((self.local / "state" / "capacity-outbox.json").read_text())
        self.assertEqual(saved["pending"][0]["payload"]["dispatch_id"], ticket["dispatch_id"])
        self.assertEqual(saved["pending"][0]["artifact"], artifact)
        self.assertNotIn("stdout", json.dumps(saved))
        # Restart: ForgeLink back on the same DB. A new supervisor process flushes first.
        self.server = Controller(("127.0.0.1", self.port), self.store, self.server.config)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        restarted = fa.Supervisor(self.config)
        run_dir = self.local / "run-local"
        run_dir.mkdir(mode=0o700)
        (run_dir / "state.json").write_text(json.dumps({"provider_capacity": {"claude": {
            "status": "rejected", "artifact": artifact,
            "quotas": [{"status": "rejected", "windows": {"five_hour": time.time() + 600}}]}}}))
        restarted.overview = {"capacity": {"claude": {"ok": True, "probe": None, "windows": {}}}}
        self.assertEqual(restarted.local_probes(run_dir, fresh=False), [])  # Pending report: never probe.
        restarted.capacity.flush(restarted.client)
        self.assertEqual(restarted.capacity.pending(), [])
        self.assertEqual(restarted.capacity.receipt(artifact)["report_key"], f"dispatch:{ticket['dispatch_id']}")
        with self.store.db() as c:
            row = c.execute("SELECT status, dispatch_id, observed_at FROM capacity_reports").fetchone()
        self.assertEqual((row[0], row[1], row[2]), ("rejected", ticket["dispatch_id"], None))
        self.ok(self.sup("missions/m1/release", self.creds(m, outcome="deferred")))  # As the real tick would.
        restarted.overview = self.sup("poll", {"projects": ["proj"]})[1]
        self.assertFalse(restarted.overview["capacity"]["claude"]["ok"])
        self.assertEqual(restarted.local_probes(run_dir, fresh=False), [])  # No automatic probe.
        # Only an explicit operator grant (after the reported reset) enables the local probe.
        with self.store.db() as c:
            c.execute("UPDATE capacity_reports SET resets_at=?", (time.time() - 1,))
        self.ok(self.admin("providers/claude/probe"))
        restarted.overview = self.sup("poll", {"projects": ["proj"]})[1]
        self.assertIsNotNone(restarted.overview["capacity"]["claude"]["probe"])
        self.assertEqual(restarted.local_probes(run_dir, fresh=False), ["claude"])

    def test_client_refuses_redirect_without_forwarding_token(self):
        seen = []

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(307)
                self.send_header("Location", "http://127.0.0.1:%d/api/supervisor/claim" % self.server.server_port)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass
        httpd = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            client = fa.Client("http://127.0.0.1:%d" % httpd.server_port, "secret-token-value-123")
            with self.assertRaises(fa.ApiError) as ctx:
                client.call("POST", "/api/supervisor/claim", {})
            self.assertEqual(ctx.exception.status, 307)
            self.assertEqual(len(seen), 1)
        finally:
            httpd.shutdown()
            httpd.server_close()
        with self.assertRaises(fa.Refused):
            fa.Client("http://example.com", "t" * 20)  # Plain HTTP off loopback.

    def test_private_files_required(self):
        loose = self.local / "loose.token"
        loose.write_text("supervisor-test-token")
        os.chmod(loose, 0o644)
        with self.assertRaises(fa.Refused):
            fa.read_token(loose)
        link = self.local / "link.token"
        link.symlink_to(self.local / "sup.token")
        with self.assertRaises(fa.Refused):
            fa.read_token(link)

    def collector_config(self):
        token = self.local / "act.token"
        fd = os.open(token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, b"activity-test-token\n")
        os.close(fd)
        return {"url": self.url, "token_file": str(token), "state_dir": str(self.local / "collector")}

    def test_two_wrapped_sessions_one_ends_other_still_blocks(self):
        self.ok(self.admin("collectors", {"id": "claude-wrap", "agent": "claude", "description": "wrapper"}))
        config = self.collector_config()
        results, threads = {}, []
        for name, seconds in (("short", 1.0), ("long", 4.0)):
            def wrapped(name=name, seconds=seconds):
                results[name] = fa.activity_wrap(config, "claude-wrap", "claude",
                                                 [sys.executable, "-c", f"import time; time.sleep({seconds})"], interval=1)
            threads.append(threading.Thread(target=wrapped, daemon=True))
            threads[-1].start()
        sessions = lambda: self.store.authority.status()["activity_sessions"]
        deadline = time.time() + 10
        while time.time() < deadline and len(sessions()) < 2:
            time.sleep(0.05)
        self.assertEqual(sorted(s["state"] for s in sessions()), ["busy", "busy"])
        threads[0].join(timeout=10)
        self.assertEqual(results["short"], 0)
        self.assertEqual(sorted(s["state"] for s in sessions()), ["busy", "ended"])
        # A periodic idle heartbeat while the long session runs cannot hide it.
        fa.activity_report(config, "claude-wrap", "claude", "idle")
        status = self.store.authority.status()
        self.assertEqual(status["activity"]["agents"]["claude"], "busy")
        self.assertTrue(any("sesión manual activa" in r for r in status["activity"]["reasons"]))
        threads[1].join(timeout=15)
        self.assertEqual(results["long"], 0)
        self.assertEqual([s["state"] for s in sessions()], ["ended", "ended"])
        fa.activity_report(config, "claude-wrap", "claude", "idle")
        status = self.store.authority.status()
        self.assertEqual(status["activity"]["agents"]["claude"], "recent")  # Just ended: still waits.
        self.assertIsNotNone(status["activity_reports"][0]["last_active_at"])

    def test_standalone_controller_mode_still_works(self):
        import delivery_workflow as dw
        p = plan(source=str(self.source))
        path = self.local / "plan.json"
        path.write_text(json.dumps(p))
        self.assertEqual(dw.cli(["--delivery-plan", str(path), "--run-dir", str(self.local / "run"), "--validate-only"]), 0)
        controller = dw.Controller(p, self.local / "standalone-run")
        try:
            self.assertIsNone(controller.authority)
            self.assertEqual(controller.state["plan_hash"], plan_digest(p))
        finally:
            controller.lock.close()

    def test_capacity_from_stream_uses_only_structured_fields(self):
        stream = "\n".join([json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "rateLimitType": "five_hour", "resetsAt": 1900000000}}),
            json.dumps({"type": "assistant", "message": "5h limit maybe 80%"}), "not json"])
        body = fa.capacity_from_stream("claude", stream)
        self.assertEqual(body["windows"], [{"window": "five_hour", "status": "rejected", "resets_at": 1900000000}])
        self.assertIsNone(body["observed_at"])
        with self.assertRaises(fa.Refused):
            fa.capacity_from_stream("claude", json.dumps({"type": "result", "is_error": False}))


class TokenCommandTests(unittest.TestCase):
    def test_supervisor_token_uses_rotation_protection(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp) / "data"
            data.mkdir(mode=0o700)
            secure_write(data / "controller.json", {"url": "http://127.0.0.1:8787", "admin_hash": digest("a")})
            out = Path(temp) / "sup.token"
            run_command(argparse.Namespace(command="supervisor-token", data=str(data), rotate=False, output=str(out)))
            config = json.loads((data / "controller.json").read_text())
            self.assertEqual(config["supervisor_hash"], digest(out.read_text().strip()))
            self.assertEqual(out.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(SystemExit):
                run_command(argparse.Namespace(command="supervisor-token", data=str(data), rotate=False, output=None))
            with self.assertRaises(SystemExit):  # Never overwrites an existing token file.
                run_command(argparse.Namespace(command="supervisor-token", data=str(data), rotate=True, output=str(out)))
            run_command(argparse.Namespace(command="activity-token", data=str(data), rotate=False,
                                           output=str(Path(temp) / "act.token")))
            config = json.loads((data / "controller.json").read_text())
            self.assertNotEqual(config["activity_hash"], config["supervisor_hash"])


if __name__ == "__main__":
    unittest.main()
