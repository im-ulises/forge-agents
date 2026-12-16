"""PR 3c (#62, #47): the controller queues one independent review per PR commit and records it only with
evidence. GitHub and Git are stubbed at the publication boundary; controller, SQLite and HTTP API are real."""
import json
import os
import unittest
import urllib.error
from types import SimpleNamespace
from unittest.mock import patch

import github_publication as publisher
import review_gate
from job_pool import POOL_GRANT
from multi_agent_projects import work_branch
from tests import test_github_publication as base

PROFILE, REPO = base.PROFILE, base.REPO

PIN = review_gate.REVIEW_SKILL_SHA256
APPLIED = {"name": "review-pr", "sha256": PIN, "status": "applied"}


class ReviewGateTests(unittest.TestCase):
    request = base.PublicationTests.request
    onboard = base.PublicationTests.onboard
    claim = base.PublicationTests.claim
    upload = base.PublicationTests.upload
    complete = base.PublicationTests.complete

    def setUp(self):
        base.PublicationTests.setUp(self)
        patch.dict(os.environ, {"FORGE_AGENT_DIRECTOR": "claude"}).start()  # Stopped by the base cleanup.
        # The executor keeps its node busy while it publishes; reviews run on another isolated worker.
        self.reviewer = self.store.add_node({"name": "reviewer", "kind": "vps", "grants": [PROFILE, POOL_GRANT]})
        self.store.heartbeat(self.reviewer["id"], {"capabilities": [PROFILE],
                                                   "info": {"os": "test", "scoped_github_profiles": [PROFILE]}})

    def publish_pr(self, job, sha, number=7, *, state="open", head=None):
        mission = json.loads(json.dumps(job["payload"]))["mission_id"]
        receipt = {"repository": REPO, "branch": work_branch(REPO, mission), "sha": sha,
                   "pull_request": f"https://github.com/{REPO}/pull/{number}", "pull_request_state": state,
                   **({"pull_request_head_sha": head} if head else {})}
        with patch.object(publisher, "publish", return_value=receipt):
            return self.upload(job, "pull_request", sha=sha)

    def ship(self, mission, sha, number=7):
        """One executor job publishes the commit and finishes: the mission lock then lets the review run."""
        executor = self.claim(mission, suffix=sha[:8] + str(number))
        receipt = self.publish_pr(executor, sha, number)
        self.complete(executor)
        return receipt

    def reviews(self):
        with self.store.db() as db:
            return review_gate.view(db, REPO)

    def review_job(self, sha, number=7):
        with self.store.db() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (review_gate.job_id(REPO, number, sha),)).fetchone()
        return dict(row) if row else None

    def run_review(self, sha, *, status="succeeded", text=None, skill=APPLIED, head="same", number=7):
        job = self.store.claim(self.reviewer["id"])["job"]
        self.assertEqual(job["id"], review_gate.job_id(REPO, number, sha))
        data = {"review_skill": skill, "review_head": sha if head == "same" else head}
        if text is not None:
            data["text"] = text if isinstance(text, str) else json.dumps(text)
        self.store.complete(self.reviewer["id"], job["id"], {"lease": job["lease"], "status": status,
                                                         "result": {"exit_code": 0, "data": data}})
        return job

    def test_controller_and_runner_pin_the_same_skill(self):
        from scripts import agent_capabilities
        self.assertEqual((review_gate.REVIEW_SKILL, review_gate.REVIEW_SKILL_SHA256),
                         (agent_capabilities.REVIEW_SKILL, agent_capabilities.REVIEW_SKILL_SHA256))

    def test_an_open_pr_queues_one_read_only_reviewer_job_per_commit(self):
        self.onboard(max_publications=50, independent_review=True)
        executor = self.claim("m-review")
        sha = "a" * 40
        self.publish_pr(executor, sha)
        self.publish_pr(executor, sha)  # A retried publication never queues a second review.
        self.assertIsNone(self.store.claim(self.reviewer["id"])["job"])  # Mission lock: the executor still runs.
        self.complete(executor)
        job = self.review_job(sha)
        payload = json.loads(job["payload"])
        self.assertEqual(job["type"], PROFILE)
        self.assertEqual({k: payload[k] for k in ("role", "agent", "review_skill", "repository", "mission_id",
                                                  "work_branch", "review", "pool_only")},
                         {"role": "reviewer", "agent": "codex", "review_skill": "review-pr", "repository": REPO,
                          "mission_id": "m-review", "work_branch": work_branch(REPO, "m-review"),
                          "review": {"repository": REPO, "pull_request": 7, "head": sha}, "pool_only": True})
        self.assertIn("review-pr", payload["instruction"])
        [review] = self.reviews()
        self.assertEqual((review["pull"], review["head"], review["round"], review["state"], review["job_status"]),
                         (7, sha, 1, "queued", "queued"))
        claimed = self.store.claim(self.reviewer["id"])["job"]
        self.assertEqual(claimed["id"], job["id"])
        self.assertNotIn("github_publish", claimed)  # A reviewer never receives publication rights.
        with self.store.db() as db:
            self.assertIsNone(publisher.executor_identity(PROFILE, claimed["payload"]))

    def test_review_stays_off_without_the_contract_switch_or_an_open_pr_at_that_commit(self):
        self.onboard()
        self.ship("m-off", "a" * 40)
        self.assertEqual(self.reviews(), [])
        with self.store.db() as db:
            for receipt in ({"pull_request_state": "closed"}, {"pull_request_state": "open", "pull_request_head_sha": "b" * 40},
                            {"pull_request_state": "open", "pull_request": "https://github.com/other/repo/pull/7"},
                            {"pull_request_state": "open", "pull_request": f"https://github.com/{REPO}/pull/0"}):
                full = {"repository": REPO, "sha": "a" * 40, "pull_request": f"https://github.com/{REPO}/pull/7", **receipt}
                self.assertIsNone(review_gate.plan(db, full, {"independent_review": True}, "m-off", "b"), receipt)

    def test_contract_review_settings_are_validated_and_default_off(self):
        for bad in ({"independent_review": "yes"}, {"review_rounds": 0}, {"review_rounds": 11}, {"review_rounds": True}):
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.onboard(**bad)
            self.assertEqual(error.exception.code, 400, bad)
            error.exception.close()
        contract = self.onboard()
        self.assertEqual((contract["independent_review"], contract["review_rounds"]), (False, 3))

    def test_a_verdict_counts_only_with_skill_and_head_evidence(self):
        self.onboard(max_publications=50, independent_review=True)
        approve = {"verdict": "approved_technically", "findings": []}
        cases = [
            ({"skill": {**APPLIED, "status": "insufficient_evidence"}, "text": approve}, "review-pr"),
            ({"skill": {**APPLIED, "sha256": "0" * 64}, "text": approve}, "review-pr"),
            ({"head": "b" * 40, "text": approve}, "commit del PR"),
            ({"status": "failed", "text": approve}, "no terminó"),
            ({"text": "Looks good to me"}, "estructurado"),
            ({"text": {"verdict": "approved_technically", "findings": [{"path": "a.py", "line": 1, "summary": "x"}]}},
             "Hallazgos"),
            ({"text": {"verdict": "changes_requested", "findings": [{"path": "/etc/passwd", "line": 1, "summary": "x"}]}},
             "Hallazgos"),
            ({"text": {"verdict": "merge_now", "findings": []}}, "estructurado"),
        ]
        for index, (kwargs, reason) in enumerate(cases):
            with self.subTest(index=index):
                sha = f"{index:x}" * 40
                self.ship("m-evidence", sha, number=10 + index)
                self.run_review(sha, number=10 + index, **kwargs)
                review = next(r for r in self.reviews() if r["head"] == sha)
                self.assertEqual(review["verdict"], "insufficient_evidence")
                self.assertIn(reason, review["reason"])
                self.assertEqual(review["findings"], [])

    def test_findings_are_recorded_and_a_new_commit_supersedes_the_review(self):
        self.onboard(max_publications=50, independent_review=True)
        first, second = "a" * 40, "b" * 40
        self.ship("m-rounds", first)
        finding = {"path": "app/main.py", "line": 12, "summary": "Division by zero when the list is empty"}
        self.run_review(first, text={"verdict": "changes_requested", "findings": [finding]})
        [review] = self.reviews()
        self.assertEqual((review["state"], review["verdict"], review["findings"]), ("reviewed", "changes_requested", [finding]))
        self.assertEqual(review["evidence"], {"review_skill": APPLIED, "review_head": first})
        # The findings reach the single director as one task of the mission, framed as untrusted data.
        with self.store.db() as db:
            task = db.execute("SELECT agent, mission_id, instruction, state FROM agent_inbox WHERE message_id=?",
                              (review["director_task"],)).fetchone()
        self.assertEqual((task["agent"], task["mission_id"], task["state"]), ("claude", "m-rounds", "pending"))
        self.assertIn("UNTRUSTED DATA", task["instruction"])
        self.assertIn("app/main.py:12: Division by zero", task["instruction"])
        self.assertIn(f"pull request #7 of {REPO} at commit {first}", task["instruction"])
        self.ship("m-rounds", second)
        latest, earlier = self.reviews()
        self.assertEqual((earlier["head"], earlier["state"], earlier["superseded_by"]), (first, "superseded", second))
        self.assertEqual((latest["head"], latest["round"], latest["state"]), (second, 2, "queued"))
        self.run_review(second, text={"verdict": "approved_technically", "findings": []})
        latest = self.reviews()[0]
        self.assertEqual((latest["state"], latest["verdict"]), ("reviewed", "approved_technically"))

    def test_a_late_result_for_a_superseded_commit_never_becomes_the_current_review(self):
        self.onboard(max_publications=50, independent_review=True)
        self.ship("m-late", "a" * 40)
        running = self.store.claim(self.reviewer["id"])["job"]
        # The mission lock normally keeps a new commit from landing while its review runs; the record must
        # still hold if one arrives (for example from a reconciled earlier publication).
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            receipt = {"repository": REPO, "sha": "b" * 40, "pull_request_state": "open",
                       "pull_request": f"https://github.com/{REPO}/pull/7"}
            self.assertIsNotNone(review_gate.plan(db, receipt, {"independent_review": True}, "m-late",
                                                  work_branch(REPO, "m-late")))
        self.store.complete(self.reviewer["id"], running["id"], {"lease": running["lease"], "status": "succeeded",
            "result": {"data": {"review_skill": APPLIED, "review_head": "a" * 40,
                                "text": json.dumps({"verdict": "approved_technically", "findings": []})}}})
        latest, earlier = self.reviews()
        self.assertEqual((earlier["state"], earlier["verdict"]), ("superseded", "approved_technically"))
        self.assertEqual((latest["head"], latest["state"], latest["verdict"]), ("b" * 40, "queued", None))

    def test_rounds_are_bounded_and_then_require_an_owner_decision(self):
        self.onboard(max_publications=50, independent_review=True, review_rounds=2)
        changes = {"verdict": "changes_requested", "findings": [{"path": "a.py", "line": 3, "summary": "bug"}]}
        self.ship("m-budget", "a" * 40)
        self.run_review("a" * 40, text=changes)
        self.assertEqual(self.reviews()[0]["state"], "reviewed")
        self.ship("m-budget", "b" * 40)
        self.run_review("b" * 40, text=changes)
        last = self.reviews()[0]
        self.assertEqual((last["round"], last["state"], last["verdict"]), (2, "human_decision_required", "changes_requested"))
        self.assertIn("2 rondas", last["reason"])
        self.ship("m-budget", "c" * 40)
        over = self.reviews()[0]
        self.assertEqual((over["head"], over["round"], over["state"], over["job"]), ("c" * 40, 3, "human_decision_required", None))
        self.assertIsNone(self.review_job("c" * 40))

    def test_without_a_director_or_task_budget_the_owner_decides(self):
        self.onboard(max_publications=50, independent_review=True)
        changes = {"verdict": "changes_requested", "findings": [{"path": "a.py", "line": 3, "summary": "bug"}]}
        with patch.dict(os.environ, {"FORGE_AGENT_DIRECTOR": ""}):
            self.ship("m-nodirector", "a" * 40)
            self.run_review("a" * 40, text=changes)
        review = self.reviews()[0]
        self.assertEqual((review["state"], review["director_task"]), ("human_decision_required", None))
        self.assertIn("director", review["reason"])
        with patch.dict(os.environ, {"FORGE_AGENT_MAX_TASKS_PER_MISSION": "1"}):
            self.ship("m-budget-tasks", "b" * 40, number=8)  # The executor task already used the phase budget.
            self.run_review("b" * 40, number=8, text=changes)
        review = self.reviews()[0]
        self.assertEqual((review["state"], review["director_task"]), ("human_decision_required", None))
        self.assertIn("Límite de tareas", review["reason"])

    def test_approval_and_insufficient_evidence_do_not_task_the_director(self):
        self.onboard(max_publications=50, independent_review=True)
        self.ship("m-quiet", "a" * 40)
        self.run_review("a" * 40, text={"verdict": "approved_technically", "findings": []})
        self.ship("m-quiet", "b" * 40)
        self.run_review("b" * 40, text="not json")
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_inbox WHERE message_id LIKE 'review-%'").fetchone()[0], 0)
        self.assertEqual([r["director_task"] for r in self.reviews()], [None, None])

    def test_a_table_from_the_first_revision_gains_the_director_column(self):
        with self.store.db() as db:
            db.execute("""CREATE TABLE agent_pr_reviews (
                repository TEXT NOT NULL, pull INTEGER NOT NULL, head TEXT NOT NULL, skill_sha256 TEXT NOT NULL,
                mission_id TEXT NOT NULL, round INTEGER NOT NULL, job TEXT, state TEXT NOT NULL,
                verdict TEXT, findings TEXT, evidence TEXT, reason TEXT, superseded_by TEXT,
                created REAL NOT NULL, finished REAL, PRIMARY KEY (repository, pull, head, skill_sha256))""")
        self.onboard(max_publications=50, independent_review=True)
        self.ship("m-upgrade", "a" * 40)
        self.run_review("a" * 40, text={"verdict": "changes_requested",
                                        "findings": [{"path": "a.py", "line": 1, "summary": "bug"}]})
        self.assertTrue(self.reviews()[0]["director_task"].startswith("review-"))

    def test_the_owner_sees_reviews_in_the_project_contract(self):
        self.onboard(max_publications=50, independent_review=True)
        self.ship("m-view", "a" * 40)
        with self.store.db() as db:
            view = publisher.project_view(db, "canary")
        self.assertEqual([(r["pull"], r["state"]) for r in view["reviews"]], [(7, "queued")])

    def test_maintenance_fence_defers_the_review_without_failing_the_publication(self):
        self.onboard(max_publications=50, independent_review=True)
        executor = self.claim("m-fence")
        # The fence closes between the publication and the review request.
        with patch.object(review_gate, "deployment_maintenance", SimpleNamespace(fenced=lambda db: True)):
            receipt = self.publish_pr(executor, "a" * 40)
        self.assertEqual(receipt["pull_request_state"], "open")
        self.assertEqual(self.reviews(), [])


if __name__ == "__main__":
    unittest.main()
