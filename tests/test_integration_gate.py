"""Combined CI + independent review gate per PR commit (#62). GitHub is a stub behind the controller's read
transport; controller, SQLite and HTTP API are real."""
import json
import os
import unittest
import urllib.error
from unittest.mock import patch

import github_publication as publisher
import integration_gate
from scripts import mission_github
from tests import test_github_publication as base
from tests import test_review_gate as reviews

REPO = base.REPO
APPROVE = {"verdict": "approved_technically", "findings": []}
CHANGES = {"verdict": "changes_requested", "findings": [{"path": "a.py", "line": 3, "summary": "off by one"}]}


def run(head, name="tests (3.12)", status="completed", conclusion="success"):
    return {"head_sha": head, "name": name, "status": status, "conclusion": conclusion, "app": {"slug": "github-actions"}}


class FakeGitHub:
    """Read-only GitHub API double: per-PR head and state, per-commit check runs and statuses."""

    def __init__(self):
        self.pulls, self.runs, self.statuses, self.paths = {}, {}, {}, []

    def get(self, path):
        self.paths.append(path)
        prefix = f"/repos/{REPO}/"
        assert path.startswith(prefix), path
        rest = path[len(prefix):]
        if rest.startswith("pulls/"):
            number = int(rest.split("/")[1])
            head, state = self.pulls[number]
            return {"state": state, "head": {"sha": head}}
        head = rest.split("/")[1]
        if "/check-runs" in rest:
            return {"total_count": len(self.runs.get(head, [])), "check_runs": self.runs.get(head, [])}
        return {"state": "pending", "statuses": self.statuses.get(head, [])}


class EvaluateTests(unittest.TestCase):
    head = "a" * 40

    def test_states_from_check_runs_and_commit_statuses(self):
        h = self.head
        cases = [
            (([], []), "pending", "Todavía no hay checks"),
            (([run(h, status="in_progress", conclusion=None)], []), "pending", "CI en curso"),
            (([run(h), run(h, "lint", conclusion="failure")], []), "failure", "lint"),
            (([run(h), run(h, "docs", conclusion="skipped"), run(h, "opt", conclusion="neutral")], []), "success", None),
            (([run(h)], [{"context": "ext", "state": "error"}]), "failure", "ext"),
            (([run(h)], [{"context": "ext", "state": "pending"}]), "pending", "ext"),
            # GitHub lists the newest status of a context first; older ones never override it.
            (([run(h)], [{"context": "ext", "state": "success"}, {"context": "ext", "state": "failure"}]), "success", None),
            (([run(h, conclusion="cancelled")], []), "failure", "tests (3.12)"),
        ]
        for (runs, statuses), state, reason in cases:
            with self.subTest(state=state, reason=reason):
                got, checks, why = integration_gate.evaluate(h, runs, statuses)
                self.assertEqual(got, state)
                if reason is None:
                    self.assertIsNone(why)
                else:
                    self.assertIn(reason, why)

    def test_required_checks_must_be_present(self):
        state, _, reason = integration_gate.evaluate(self.head, [run(self.head, "lint")], [], ["tests (3.11)", "lint"])
        self.assertEqual(state, "pending")
        self.assertIn("tests (3.11)", reason)

    def test_a_check_of_another_commit_is_refused(self):
        with self.assertRaises(ValueError):
            integration_gate.evaluate(self.head, [run("b" * 40)], [])

    def test_the_controller_token_only_reads(self):
        self.assertEqual(mission_github.CI_PERMISSIONS, {"checks": "read", "statuses": "read", "pull_requests": "read"})


class IntegrationGateTests(unittest.TestCase):
    request = base.PublicationTests.request
    onboard = base.PublicationTests.onboard
    claim = base.PublicationTests.claim
    upload = base.PublicationTests.upload
    complete = base.PublicationTests.complete
    publish_pr = reviews.ReviewGateTests.publish_pr
    ship = reviews.ReviewGateTests.ship
    run_review = reviews.ReviewGateTests.run_review

    def setUp(self):
        reviews.ReviewGateTests.setUp(self)
        self.github = FakeGitHub()
        self.server.ci_transport_for = lambda env, repository: self.github.get

    def refresh(self, project="canary"):
        return self.request(f"/api/multi-agent/github-projects/{project}/ci", {})

    def reviewed(self, sha, verdict=APPROVE, number=7, mission="m-gate"):
        self.ship(mission, sha, number)
        self.run_review(sha, text=verdict, number=number)

    def test_ready_only_when_review_and_ci_pass_on_the_same_commit_and_integration_stays_off(self):
        contract = self.onboard(max_publications=50, independent_review=True, required_checks=["tests (3.12)"])
        self.assertTrue(contract["merge"] and contract["deploy"])  # Even a contract that allows them.
        sha = "a" * 40
        self.reviewed(sha)
        self.github.pulls[7] = (sha, "open")
        self.github.runs[sha] = [run(sha, status="in_progress", conclusion=None)]
        [gate] = self.refresh()["integration"]
        self.assertFalse(gate["ready"])
        self.assertEqual(gate["ci"]["state"], "pending")
        self.github.runs[sha] = [run(sha)]
        answer = self.refresh()
        self.assertEqual((answer["observed"], answer["errors"]), (1, []))
        [gate] = answer["integration"]
        self.assertEqual((gate["pull"], gate["head"], gate["ready"], gate["blockers"]), (7, sha, True, []))
        self.assertEqual((gate["review"]["verdict"], gate["ci"]["state"]), ("approved_technically", "success"))
        self.assertEqual((gate["merge"], gate["deploy"]), ("disabled", "disabled"))
        with self.store.db() as db:
            [shown] = publisher.project_view(db, "canary")["integration"]
            merged = db.execute("SELECT COUNT(*) FROM jobs WHERE type LIKE '%merge%' OR type LIKE '%deploy%'").fetchone()[0]
        self.assertTrue(shown["ready"])
        self.assertEqual(merged, 0)  # The gate queues nothing.
        self.assertTrue(all(p.startswith(f"/repos/{REPO}/") for p in self.github.paths))

    def test_green_ci_does_not_cover_a_review_that_requested_changes_and_vice_versa(self):
        self.onboard(max_publications=50, independent_review=True)
        sha, other = "a" * 40, "b" * 40
        self.reviewed(sha, CHANGES)
        self.github.pulls[7] = (sha, "open")
        self.github.runs[sha] = [run(sha)]
        [gate] = self.refresh()["integration"]
        self.assertFalse(gate["ready"])
        self.assertEqual(gate["blockers"], ["La revisión independiente no aprobó este commit"])
        self.reviewed(other, APPROVE, number=8, mission="m-other")
        self.github.pulls[8] = (other, "open")
        self.github.runs[other] = [run(other, conclusion="failure")]
        gates = {g["pull"]: g for g in self.refresh()["integration"]}
        self.assertFalse(gates[8]["ready"])
        self.assertIn("CI falló", gates[8]["blockers"][0])

    def test_without_required_checks_some_check_must_exist(self):
        self.onboard(max_publications=50, independent_review=True)
        sha = "a" * 40
        self.reviewed(sha)
        self.github.pulls[7] = (sha, "open")
        [gate] = self.refresh()["integration"]
        self.assertFalse(gate["ready"])
        self.assertIn("Todavía no hay checks", gate["blockers"][0])

    def test_a_new_commit_leaves_the_earlier_gate_behind(self):
        self.onboard(max_publications=50, independent_review=True)
        old, new = "a" * 40, "b" * 40
        self.reviewed(old)
        self.github.pulls[7] = (old, "open")
        self.github.runs[old] = [run(old)]
        self.assertTrue(self.refresh()["integration"][0]["ready"])
        self.ship("m-gate", new)  # Same PR, newer commit: a new review is queued and the old one superseded.
        self.github.pulls[7] = (new, "open")
        self.github.runs[new] = [run(new)]
        [gate] = self.refresh()["integration"]
        self.assertEqual((gate["head"], gate["ready"]), (new, False))
        self.assertEqual(gate["blockers"], ["La revisión independiente no aprobó este commit"])
        # Reading an old commit after the PR moved records it as superseded, never as green.
        self.assertEqual(integration_gate.observe(REPO, 7, old, self.github.get)[0], "superseded")

    def test_the_read_token_is_released_after_each_repository(self):
        self.onboard(max_publications=50, independent_review=True)
        sha = "a" * 40
        self.reviewed(sha)
        self.github.pulls[7] = (sha, "open")
        closed = []

        def transport(env, repository):
            def get(path):
                raise integration_gate.CIUnavailable(502, "GitHub no permitió leer el CI (denied)")
            get.close = lambda: closed.append(repository)
            return get
        self.server.ci_transport_for = transport
        answer = self.refresh()
        self.assertEqual(answer["errors"], [{"repository": REPO, "pull": 7,
                                             "error": "GitHub no permitió leer el CI (denied)"}])
        self.assertEqual(closed, [REPO])

    def test_missing_read_configuration_is_reported_without_failing(self):
        self.onboard(max_publications=50, independent_review=True)
        self.reviewed("a" * 40)
        del self.server.ci_transport_for
        answer = self.refresh()
        self.assertEqual(answer["observed"], 0)
        self.assertEqual(answer["errors"], [{"repository": REPO,
                                             "error": "Sin configuración de lectura de GitHub en el controlador"}])
        self.assertEqual(answer["integration"][0]["blockers"][-1], "CI de este commit sin observar")

    def test_unknown_project_and_contract_validation(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.refresh("nope")
        self.assertEqual(error.exception.code, 404)
        error.exception.close()
        for bad in ("tests", [""], ["a", "a"], [" a"], [1], ["x" * 101], ["a\nb"]):
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.onboard(required_checks=bad)
            self.assertEqual(error.exception.code, 400, bad)
            error.exception.close()
        self.assertEqual(self.onboard()["required_checks"], [])

    def test_maintenance_fence_defers_a_first_observation(self):
        self.onboard(max_publications=50, independent_review=True)
        sha = "a" * 40
        self.reviewed(sha)
        self.github.pulls[7] = (sha, "open")
        self.github.runs[sha] = [run(sha)]
        with self.store.db() as db:
            db.execute("CREATE TABLE contabo_deployment_fence (owner TEXT)")
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.refresh()
        self.assertEqual(error.exception.code, 503)
        error.exception.close()


if __name__ == "__main__":
    unittest.main()
