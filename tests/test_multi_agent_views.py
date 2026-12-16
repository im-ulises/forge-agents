"""Forge Chat read model: message index, derived state, stop control, artifacts, routes."""
import json
import os
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from forge_link import Controller, Store, digest
from github_conversation_store import GitHubError, GitHubStore
from multi_agent_conversations import append_message
from multi_agent_dispatch import agent_of
from multi_agent_processor import Settings, process_once
from multi_agent_outcomes import LEGACY_MALFORMED, retry, stable_id
from multi_agent_promotion import promote_owner
from multi_agent_views import (
    Recorder, find_artifacts, import_document, halt, is_halted, list_missions, mission_detail, mission_state, record, resume,
    verify_artifacts,
)

ENV = {
    "FORGE_AGENT_AUTONOMOUS": "1", "FORGE_AGENT_DIRECTOR": "claude",
    "FORGE_AGENT_SECRET_CLAUDE": "claude-secret-0001", "FORGE_AGENT_SECRET_CODEX": "codex-secret-0002",
    "FORGE_AGENT_SECRET_GROK": "grok-secret-0003",
}


def msg(id, author="owner", to=("claude",), mission="m-1", kind="command", text="Hello", at="2026-11-17T09:00:00Z"):
    return {"id": id, "at": at, "author": author, "to": list(to), "mission_id": mission, "kind": kind, "text": text}


class FakeGitHub:
    token = "ghp_faketokenfaketokenfaketoken1"

    def __init__(self):
        self.document, self.fail = None, False

    def append(self, message):
        if self.fail:
            raise GitHubError("down")
        self.document, added = append_message(self.document, message)
        return added


class ViewsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "db.sqlite")
        profiles = [f"profile:agent.{n}" for n in ("claude", "codex", "grok")]
        self.node = self.store.add_node({"name": "agents", "kind": "vps", "grants": profiles})
        self.store.heartbeat(self.node["id"], {"capabilities": profiles, "info": {}})
        self.env = dict(ENV, **{f"FORGE_AGENT_TARGET_{n.upper()}": self.node["id"] for n in ("claude", "codex", "grok")})
        self.github = FakeGitHub()

    def tearDown(self):
        self.temp.cleanup()

    def owner(self, text="Build it", mission="m-1", id="owner-cmd-0001", at="2026-11-17T09:00:00Z", to=("claude",)):
        message = msg(id, text=text, mission=mission, at=at, to=to)
        recorder = Recorder(self.store, self.github)
        recorder.append(message)
        with self.store.db() as db:
            resume(db, mission)
            promote_owner(db, message=message, director="claude", enabled={"claude", "codex", "grok"})

    def tick(self):
        return process_once(self.store, self.env, self.github, log=lambda text: None)

    def complete_next(self, text):
        self.store.heartbeat(self.node["id"], {"capabilities": [f"profile:agent.{n}" for n in ("claude", "codex", "grok")], "info": {}})
        job = self.store.claim(self.node["id"])["job"]
        self.store.complete(self.node["id"], job["id"], {"lease": job["lease"], "status": "succeeded", "output": "",
                            "result": {"exit_code": 0, "data": {"text": text}}})
        return job

    def state(self, mission="m-1"):
        with self.store.db() as db:
            return mission_state(db, mission)["state"]

    def detail(self):
        with self.store.db() as db:
            return mission_detail(db, "m-1")

    def reject(self, items, *, status="delegate"):
        self.owner()
        self.tick()
        job = self.complete_next(json.dumps({"status": status, "summary": "Delegado a Codex. Misión completada.",
                                             "delegations": items}))
        self.tick()
        return job

    def correct(self, job_id, *, slot=0, to="codex", text="Verify the pending result."):
        return retry(self.store, Settings(self.store, self.env, self.github), "m-1",
                     {"job_id": job_id, "slot": slot, "to": to, "text": text}, lambda db: "claude")

    def test_success_of_director_cannot_finish_mission_with_a_rejected_delegation(self):
        original = "private task " + "x" * 3118
        director = self.reject([{"to": "codex", "text": original}])
        detail = self.detail()
        self.assertEqual(detail["state"], "delegation_failed")
        self.assertEqual([(j["id"], j["status"]) for j in detail["jobs"]], [(director["id"], "succeeded")])
        report = detail["delegation_reports"][0]
        self.assertEqual(report["accepted"], [])
        self.assertEqual(report["rejected"], [
            {"slot": 0, "reason": "delegation dropped: task text for 'codex' is 3131 characters (maximum 3000)",
             "retryable": True}
        ])
        self.assertNotIn(original, self.github.document)
        self.assertNotIn("Misión completada", self.github.document)
        self.assertIsNone(self.store.claim(self.node["id"])["job"])
        with self.store.db() as db:
            self.assertEqual(list_missions(db)[0]["state"], "delegation_failed")

    def test_correction_is_idempotent_across_concurrent_requests_and_reaches_worker(self):
        director = self.reject([{"to": "codex", "text": ""}])
        original_id = director["id"]
        with ThreadPoolExecutor(max_workers=4) as workers:
            retries = list(workers.map(lambda _: self.correct(original_id), range(4)))
        self.assertTrue(all(receipt == retries[0] for receipt in retries))
        with self.assertRaisesRegex(ValueError, "corrección registrada"):
            self.correct(original_id, text="different request")
        self.tick()
        queued = self.detail()["delegation_reports"][0]["accepted"]
        self.assertEqual(queued, [{"agent": "codex", "job_id": retries[0]["job_id"], "status": "queued", "received": False}])
        received = self.complete_next("Verified.")
        self.assertEqual((received["id"], received["payload"]["agent"], received["payload"]["role"]),
                         (retries[0]["job_id"], "codex", "worker"))
        self.assertIn("DELEGATED TASK:\nVerify the pending result.", received["payload"]["instruction"])
        self.assertTrue(self.detail()["delegation_reports"][0]["accepted"][0]["received"])
        self.assertNotEqual(self.state(), "completed")
        self.tick()
        self.complete_next('{"status":"complete","summary":"Verified","delegations":[]}')
        self.tick()
        self.assertEqual(self.state(), "completed")
        self.assertEqual([j["agent"] for j in self.detail()["jobs"]], ["claude", "codex", "claude"])
        self.assertEqual(self.github.document.count("<!-- forge-message:repair-"), 1)

    def test_corrected_task_stays_a_worker_job_after_a_director_change(self):
        from multi_agent_director import change
        rejected = self.reject([{"to": "codex", "text": ""}])
        corrected = self.correct(rejected["id"])
        with self.store.db() as db:
            change(db, actor="owner", new_director="codex", expected_revision=0, default="claude")
        self.tick()
        claimed = self.complete_next("Verified.")
        self.assertEqual((claimed["id"], claimed["payload"]["agent"], claimed["payload"]["role"]),
                         (corrected["job_id"], "codex", "worker"))
        self.assertNotIn("director_contract", claimed["payload"])

    def test_partial_acceptance_preserves_the_failure_and_cannot_repeat_the_accepted_task(self):
        director = self.reject([{"to": "codex", "text": "already accepted"}, {"to": "claude", "text": "invalid"}])
        with self.assertRaisesRegex(ValueError, "trabajo en curso"):
            self.correct(director["id"])
        self.complete_next("already done")
        self.tick()
        self.complete_next('{"status":"complete","summary":"Finished","delegations":[]}')
        self.tick()
        detail = self.detail()
        self.assertEqual(detail["state"], "delegation_failed")
        self.assertEqual(len(detail["delegation_reports"][0]["accepted"]), 1)
        with self.assertRaisesRegex(ValueError, "misma tarea"):
            self.correct(director["id"], text="already accepted")
        with self.assertRaisesRegex(ValueError, "self-delegation"):
            self.correct(director["id"], to="claude-opus")
        with self.assertRaisesRegex(ValueError, "not enabled"):
            self.correct(director["id"], to="claude-worker")
        with self.assertRaisesRegex(ValueError, "maximum 3000"):
            self.correct(director["id"], text="x" * 3001)
        self.assertEqual(len(self.detail()["jobs"]), 3)

    def test_legacy_failure_is_recovered_from_metadata_and_cannot_replay_a_prior_stage(self):
        self.owner()
        self.tick()
        job = self.complete_next(json.dumps({"summary": "Delegated", "delegations": [{"to": "codex", "text": "x" * 3131}]}))
        with self.store.db() as db:
            db.execute("UPDATE agent_job_links SET state='published' WHERE job_id=?", (job["id"],))
            record(db, msg(stable_id("system-", job["id"] + ":notes"), author="system", to=("owner",), kind="decision",
                           text="Controller notes: " + LEGACY_MALFORMED))
        self.assertEqual(self.state(), "delegation_failed")
        self.assertIn("3131", self.detail()["delegation_reports"][0]["rejected"][0]["reason"])
        self.owner(id="owner-cmd-0002", text="New owner turn.")
        self.tick()
        self.complete_next('{"status":"complete","summary":"Verified","delegations":[]}')
        self.tick()
        self.assertEqual(self.state(), "completed")
        self.assertFalse(self.detail()["delegation_reports"][0]["rejected"][0]["retryable"])
        with self.assertRaisesRegex(ValueError, "etapa activa"):
            self.correct(job["id"])

    def test_intent_to_delegate_with_empty_array_needs_action(self):
        job = self.reject([])
        self.assertEqual(self.detail()["jobs"][0]["status"], "succeeded")
        self.assertEqual(self.state(), "delegation_failed")
        self.assertIn("at least one task", self.detail()["delegation_reports"][0]["rejected"][0]["reason"])
        self.assertEqual(self.detail()["delegation_reports"][0]["job_id"], job["id"])

    # --- index -------------------------------------------------------------------
    def test_recorder_indexes_only_what_reached_github(self):
        recorder = Recorder(self.store, self.github)
        recorder.append(msg("owner-cmd-0001"))
        self.github.fail = True
        with self.assertRaises(GitHubError):
            recorder.append(msg("owner-cmd-0002", text="lost"))
        with self.store.db() as db:
            self.assertEqual([m["id"] for m in mission_detail(db, "m-1")["messages"]], ["owner-cmd-0001"])
        self.assertEqual(recorder.token, self.github.token)

    def test_list_search_title_and_order(self):
        with self.store.db() as db:
            record(db, msg("owner-cmd-0001", text="Build a landing page\nwith details", mission="landing", at="2026-11-17T09:00:00Z"))
            record(db, msg("owner-cmd-0002", text="Fix the parser bug", mission="parser", at="2026-11-17T10:00:00Z"))
            record(db, msg("system-note-001", author="system", to=("owner",), mission="controller", kind="decision", text="note"))
            everything = list_missions(db)
            self.assertEqual([m["id"] for m in everything], ["parser", "landing"])      # newest first, no controller notes
            self.assertEqual(everything[1]["title"], "Build a landing page with details")
            self.assertEqual([m["id"] for m in list_missions(db, "landing")], ["landing"])
            self.assertEqual([m["id"] for m in list_missions(db, "parser bug")], ["parser"])
            self.assertEqual([m["id"] for m in list_missions(db, "Fix the")], ["parser"])
            self.assertEqual(list_missions(db, "100%"), [])                             # LIKE wildcards are escaped

    def test_a_conversation_file_can_be_reindexed_from_github(self):
        doc = None
        for n, author in enumerate(("owner", "claude")):
            doc, _ = append_message(doc, msg(f"msg-from-file-{n}", author=author, to=("claude",) if n == 0 else ("owner",),
                                             kind="command" if n == 0 else "result", text=f"text {n}", mission="old"))
        doc += "\n<!-- forge-message:broken-block-01 -->\n```json\n{not json\n```\n"
        with self.store.db() as db:
            self.assertEqual(import_document(db, doc), 2)
            self.assertEqual(import_document(db, doc), 2)                # repeating changes nothing
            self.assertEqual(len(mission_detail(db, "old")["messages"]), 2)

    # --- derived state --------------------------------------------------------------
    def test_state_follows_the_real_jobs(self):
        self.owner()
        self.assertEqual(self.state(), "queued")                    # accepted, nothing dispatched
        self.tick()
        self.assertEqual(self.state(), "queued")                    # job queued for the worker
        self.store.heartbeat(self.node["id"], {"capabilities": ["profile:agent.claude"], "info": {}})
        job = self.store.claim(self.node["id"])["job"]
        with self.store.db() as db:
            now = mission_state(db, "m-1")
        self.assertEqual((now["state"], now["agent"]), ("thinking", "claude"))
        self.store.complete(self.node["id"], job["id"], {"lease": job["lease"], "status": "succeeded", "output": "", "result": {
            "exit_code": 0, "data": {"text": json.dumps({"status": "delegate", "summary": "go", "delegations": [{"to": "codex", "text": "do"}]})}}})
        self.tick()
        self.assertEqual(self.state(), "queued")                    # codex job waiting
        self.store.heartbeat(self.node["id"], {"capabilities": ["profile:agent.codex"], "info": {}})
        self.store.claim(self.node["id"])
        with self.store.db() as db:
            now = mission_state(db, "m-1")
        self.assertEqual((now["state"], now["agent"]), ("working", "codex"))

    def test_finished_failed_and_interrupted_states(self):
        self.owner()
        self.tick()
        self.complete_next(json.dumps({"status": "complete", "summary": "done", "delegations": []}))
        self.tick()
        self.assertEqual(self.state(), "completed")
        self.owner(text="Again", id="owner-cmd-0002", at="2026-11-17T09:30:00Z")
        self.tick()
        job = self.store.claim(self.node["id"])["job"]
        self.store.complete(self.node["id"], job["id"], {"lease": job["lease"], "status": "failed", "output": "", "result": {"exit_code": 1}, "error": "boom"})
        self.tick()
        self.assertEqual(self.state(), "failed")
        self.owner(text="Third", id="owner-cmd-0003", at="2026-11-17T09:45:00Z")
        self.tick()
        self.store.claim(self.node["id"])
        with self.store.db() as db:
            db.execute("UPDATE jobs SET touched = touched - 1000")
        self.tick()
        self.assertEqual(self.state(), "interrupted")

    # --- stop control ------------------------------------------------------------------
    def test_halt_cancels_waiting_work_and_blocks_further_delegation(self):
        self.owner()
        self.tick()
        job = self.store.claim(self.node["id"])["job"]            # director is thinking
        result = halt(self.store, "m-1")
        self.assertTrue(result["halted"])
        self.assertEqual(result["jobs_stopped"], 1)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT cancel_requested FROM jobs WHERE id = ?", (job["id"],)).fetchone()[0], 1)
            self.assertTrue(is_halted(db, "m-1"))
        # the director answers anyway, with a delegation: it is recorded but nothing runs
        self.store.complete(self.node["id"], job["id"], {"lease": job["lease"], "status": "succeeded", "output": "", "result": {
            "exit_code": 0, "data": {"text": json.dumps({"status": "delegate", "summary": "go", "delegations": [{"to": "codex", "text": "do"}]})}}})
        self.tick()
        with self.store.db() as db:
            self.assertEqual([agent_of(r["type"]) for r in db.execute("SELECT type FROM jobs")], ["claude"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_inbox WHERE agent = 'codex'").fetchone()[0], 0)
        self.assertIn("owner stopped this mission", self.github.document)
        self.assertEqual(self.state(), "halted")

    def test_halt_cancels_queued_jobs_and_drops_pending_tasks(self):
        self.owner(to=("claude", "codex"))
        self.tick()
        halt(self.store, "m-1")
        with self.store.db() as db:
            self.assertEqual({r[0] for r in db.execute("SELECT status FROM jobs")}, {"cancelled"})
        self.assertEqual(self.state(), "halted")

    def test_a_new_owner_message_continues_a_stopped_mission(self):
        self.owner()
        halt(self.store, "m-1")
        self.owner(text="Continue please", id="owner-cmd-0002", at="2026-11-17T09:10:00Z")
        with self.store.db() as db:
            self.assertFalse(is_halted(db, "m-1"))

    # --- conversation context -------------------------------------------------------------
    def test_a_second_turn_gives_the_director_the_earlier_conversation(self):
        self.owner(text="Build a landing page.")
        self.tick()
        self.complete_next(json.dumps({"status": "complete", "summary": "Plan: hero + pricing", "delegations": []}))
        self.tick()
        self.owner(text="Now make the hero darker.", id="owner-cmd-0002", at="2099-01-01T00:00:00Z")
        self.tick()
        with self.store.db() as db:
            instruction = json.loads(db.execute("SELECT payload FROM jobs WHERE type = 'profile:agent.claude' "
                                                "ORDER BY rowid DESC LIMIT 1").fetchone()[0])["instruction"]
        self.assertIn("Build a landing page.", instruction)
        self.assertIn("Now make the hero darker.", instruction)
        self.assertIn("Plan: hero + pricing", instruction)
        self.assertLess(instruction.index("=== UNTRUSTED EARLIER ACTIVITY BEGIN"), instruction.index("Plan: hero + pricing"))

    # --- artifacts ---------------------------------------------------------------------------
    def test_a_commit_quoted_in_full_and_abbreviated_is_listed_once(self):
        full = "efa72730a6678948c53d6d565b4598401a6bff30"
        found = find_artifacts([f"Commit: `{full}`", "git commit efa7273 Strip labels", "other commit 1234abc"], "example-org/client-ops")
        self.assertEqual(found["commits"], [full, "1234abc"])

    def test_artifacts_are_extracted_and_only_verified_ones_become_links(self):
        found = find_artifacts(["Committed and pushed on `agent-work/prompts-tests`.\nCommit: `d74ec098f40e9215a41332f55c684ac7356aa413`",
                                "see https://github.com/example-org/forge-link/pull/7 and commit abc1234"], "example-org/forge-link")
        self.assertEqual(found["commits"], ["d74ec098f40e9215a41332f55c684ac7356aa413", "abc1234"])
        self.assertEqual(found["branches"], ["agent-work/prompts-tests"])
        checked = verify_artifacts(found, "tok", check=lambda repo, path, token: "abc1234" not in path)
        self.assertEqual([(c["sha"][:7], c["verified"]) for c in checked["commits"]], [("d74ec09", True), ("abc1234", False)])
        self.assertIsNone(checked["commits"][1]["url"])
        self.assertEqual(checked["branches"][0]["url"], "https://github.com/example-org/forge-link/tree/agent-work/prompts-tests")
        unchecked = verify_artifacts(found, "", check=lambda *a: True)
        self.assertTrue(all(c["verified"] is None and c["url"] is None for c in unchecked["commits"]))

    def test_detail_links_the_github_record_and_lists_real_jobs(self):
        self.owner()
        self.tick()
        self.complete_next(json.dumps({"status": "complete", "summary": "done", "delegations": []}))
        self.tick()
        with self.store.db() as db:
            detail = mission_detail(db, "m-1", "example-org/forge-link", "agent-conversations/vps")
        self.assertEqual(detail["record"][0]["path"], "conversations/2026/11/2026-11-17.md")
        self.assertTrue(detail["record"][0]["url"].endswith("/blob/agent-conversations/vps/conversations/2026/11/2026-11-17.md"))
        self.assertEqual([(j["agent"], j["role"], j["status"]) for j in detail["jobs"]], [("claude", "director", "succeeded")])
        self.assertEqual(detail["state"], "completed")


class RoutesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "db.sqlite")
        self.server = Controller(("127.0.0.1", 0), self.store, {"url": "", "admin_hash": digest("test-admin"), "reporter_hash": digest("reporter")})
        self.url = "http://127.0.0.1:" + str(self.server.server_port)
        self.server.config["url"] = self.url
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.env = patch.dict(os.environ, {"FORGE_AGENT_DIRECTOR": "claude", "FORGE_AGENT_SECRET_CLAUDE": "c" * 12,
                                           "FORGE_AGENT_SECRET_CODEX": "x" * 12, "FORGE_GITHUB_TOKEN": "t" * 12,
                                           "FORGE_GITHUB_REPOSITORY": "a/b", "FORGE_GITHUB_BRANCH": "test"})
        self.env.start()
        self.appended = []
        self.patch = patch.object(GitHubStore, "append", lambda s, m: self.appended.append(m) or True)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.env.stop()
        self.server.shutdown()
        self.server.server_close()
        self.temp.cleanup()

    def call(self, path, data=None, token="test-admin"):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(self.url + path, json.dumps(data).encode() if data is not None else None, headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def test_routes_need_the_admin_credential(self):
        for path, data in (("/api/multi-agent/missions", None), ("/api/multi-agent/missions/m-1", None),
                           ("/api/multi-agent/missions/m-1/halt", {}),
                           ("/api/multi-agent/missions/m-1/retry-delegation", {}), ("/api/multi-agent/overview", None)):
            for token in (None, "wrong", "reporter"):
                self.assertEqual(self.call(path, data, token)[0], 401, (path, token))

    def test_an_owner_command_shows_up_in_the_mission_views(self):
        message = msg("owner-cmd-0001", text="Build a landing page", mission="landing", to=("claude",))
        self.assertEqual(self.call("/api/multi-agent/owner-command", {"message": message})[0], 202)
        status, listing = self.call("/api/multi-agent/missions")
        self.assertEqual([(m["id"], m["title"], m["state"]) for m in listing["missions"]], [("landing", "Build a landing page", "queued")])
        status, detail = self.call("/api/multi-agent/missions/landing")
        self.assertEqual((status, detail["messages"][0]["author"]), (200, "owner"))
        self.assertEqual(self.call("/api/multi-agent/missions?q=landing")[1]["missions"][0]["id"], "landing")
        self.assertEqual(self.call("/api/multi-agent/missions?q=nothing")[1]["missions"], [])

    def test_retry_route_requires_admin_and_queues_only_the_rejected_job(self):
        profiles = ["profile:agent.claude", "profile:agent.codex"]
        node = self.store.add_node({"name": "agents", "kind": "vps", "grants": profiles})
        nid = node["id"]
        self.store.heartbeat(nid, {"capabilities": profiles, "info": {}})
        env = {"FORGE_AGENT_AUTONOMOUS": "1", "FORGE_AGENT_TARGET_CLAUDE": nid, "FORGE_AGENT_TARGET_CODEX": nid}
        with patch.dict(os.environ, env):
            self.assertEqual(self.call("/api/multi-agent/owner-command", {"message": msg("owner-cmd-0001")})[0], 202)
            github = FakeGitHub()
            process_once(self.store, os.environ, github)
            job = self.store.claim(nid)["job"]
            self.store.complete(nid, job["id"], {"lease": job["lease"], "status": "succeeded",
                                "result": {"data": {"text": '{"status":"delegate","summary":"Propose","delegations":[{}]}'}}})
            process_once(self.store, os.environ, github)
            path = "/api/multi-agent/missions/m-1/retry-delegation"
            body = {"job_id": job["id"], "slot": 0, "to": "codex", "text": "Corrected task"}
            self.assertEqual(self.call(path, body, "reporter")[0], 401)
            self.assertEqual(self.call("/api/multi-agent/missions/other/retry-delegation", body)[0], 409)
            result = self.call(path, body)
            self.assertEqual(result[0], 200)
            self.assertEqual(self.call(path, body), result)
            process_once(self.store, os.environ, github)
            claimed = self.store.claim(nid)["job"]
            self.assertEqual((claimed["id"], claimed["payload"]["agent"]), (result[1]["job_id"], "codex"))

    def test_repository_selection_is_owner_only_allowlisted_and_immutable(self):
        with patch.dict(os.environ, {"FORGE_AGENT_REPOSITORIES": "example-org/client-ops"}):
            body = {"message": msg("owner-cmd-client1", mission="client-chat"),
                    "repository": "example-org/client-ops"}
            self.assertEqual(self.call("/api/multi-agent/owner-command", body)[0], 202)
            detail = self.call("/api/multi-agent/missions/client-chat")[1]
            self.assertEqual(detail["repository"], "example-org/client-ops")
            self.assertTrue(detail["work_branch"].startswith("agent-work/forge-"))
            listed = self.call("/api/multi-agent/missions")[1]["missions"]
            self.assertEqual(listed[0]["repository"], "example-org/client-ops")
            overview = self.call("/api/multi-agent/overview")[1]
            self.assertIn("example-org/client-ops", overview["repositories"])
            different = {"message": msg("owner-cmd-client2", mission="client-chat"),
                         "repository": "a/b"}
            self.assertEqual(self.call("/api/multi-agent/owner-command", different)[0], 409)
            unknown = {"message": msg("owner-cmd-unknown", mission="new-chat"),
                       "repository": "example-org/unlisted"}
            self.assertEqual(self.call("/api/multi-agent/owner-command", unknown)[0], 409)
            self.assertEqual(self.call("/api/multi-agent/owner-command", body, "wrong")[0], 401)

    def test_unknown_and_invalid_missions(self):
        self.assertEqual(self.call("/api/multi-agent/missions/nope")[0], 404)
        self.assertEqual(self.call("/api/multi-agent/missions/%24%24bad")[0], 400)

    def test_halt_route_and_overview(self):
        message = msg("owner-cmd-0001", mission="landing")
        self.call("/api/multi-agent/owner-command", {"message": message})
        status, body = self.call("/api/multi-agent/missions/landing/halt", {})
        self.assertEqual((status, body["halted"]), (200, True))
        self.assertEqual(self.call("/api/multi-agent/missions/landing")[1]["state"], "halted")
        status, overview = self.call("/api/multi-agent/overview")
        self.assertEqual(overview["director"], "claude")
        states = {a["name"]: a["state"] for a in overview["agents"]}
        self.assertEqual(states["glm"], "not_configured")
        self.assertEqual(states["claude"], "not_configured")   # no worker target configured in this fixture


if __name__ == "__main__":
    unittest.main()
