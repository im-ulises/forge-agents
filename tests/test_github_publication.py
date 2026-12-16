"""Real controller, worker, sandbox and Git; GitHub's remote and App are fixtures."""
import http.client
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import github_publication as publisher
from job_pool import POOL_GRANT
from forge_link import Controller, Store, Worker, digest
from multi_agent_dispatch import Dispatch
from multi_agent_inbox import enqueue
from multi_agent_job_bridge import dispatch_one
from multi_agent_projects import bind_mission, job_context, work_branch

ROOT = Path(__file__).resolve().parents[1]
REPO = "fixture/private"
PROFILE = "profile:agent.codex"


def pull_fixture(number, branch, sha, *, state="open", merged_at=None, base="main", repository=REPO):
    return {
        "number": number, "state": state, "merged_at": merged_at,
        "head": {"sha": sha, "ref": branch, "repo": {"full_name": repository}},
        "base": {"sha": "c" * 40, "ref": base, "repo": {"full_name": REPO}},
    }


def github_pull_response(path, pulls):
    route = urlsplit(path)
    if route.path == f"/repos/{REPO}":
        return {"default_branch": "main"}
    if route.path == f"/repos/{REPO}/pulls":
        filters = parse_qs(route.query)
        matches = sorted(pulls, key=lambda pull: pull["number"], reverse=True)
        if filters["state"] != ["all"]:
            matches = [pull for pull in matches if pull["state"] in filters["state"]]
        if "base" in filters:
            matches = [pull for pull in matches if pull["base"]["ref"] in filters["base"]]
        return matches[:int(filters["per_page"][0])]
    number = int(route.path.rsplit("/", 1)[-1])
    for pull in pulls:
        if pull["number"] == number:
            return pull
    raise ValueError("PR unavailable")


class PublicationTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="forge-test-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        env = {"FORGE_GITHUB_REPOSITORY": REPO, "FORGE_AGENT_REPOSITORIES": "fixture/outside",
               "FORGE_GITHUB_PUBLISH_CONFIG": str(self.root / "controller-app.json"),
               "FORGE_GITHUB_TOKEN": "synthetic-owner-credential"}
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, env).start()
        self.store = Store(self.root / "forge.db")
        config = {"url": "", "admin_hash": digest("fixture-owner")}
        self.server = Controller(("127.0.0.1", 0), self.store, config)
        config["url"] = self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.node = self.store.add_node({"name": "codex", "kind": "vps", "grants": [PROFILE, POOL_GRANT]})
        self.store.heartbeat(self.node["id"], {"capabilities": [PROFILE], "info": {"os": "test", "scoped_github_profiles": [PROFILE]}})

    def request(self, path, body, *, token="fixture-owner", headers=None):
        if headers is None:
            headers = {"Content-Type": "application/json"}
            body = json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, body, {"Authorization": f"Bearer {token}", **headers})
        with urllib.request.urlopen(req, timeout=25) as response:
            return json.load(response)

    def onboard(self, **changes):
        return self.request("/api/multi-agent/github-projects/canary", {
            "action": "authorize", "revision": 0, "repositories": [REPO], "publish": True,
            "pull_requests": True, "merge": True, "deploy": True, "max_publications": 2, **changes,
        })

    def test_fenced_restart_defers_publication_schema_and_keeps_ordinary_jobs(self):
        with self.store.db() as db:
            for table in ("agent_project_contracts", "agent_project_repositories", "agent_project_contract_history",
                          "agent_github_publications", "agent_github_publication_attempts"):
                db.execute(f"DROP TABLE {table}")
            db.execute("ALTER TABLE jobs DROP COLUMN github_write")
            db.execute("CREATE TABLE contabo_deployment_fence (owner TEXT)")
            baseline = db.execute("PRAGMA schema_version").fetchone()[0]
        self.store = Store(self.store.path)
        self.server.store = self.store
        with self.assertRaises(urllib.error.HTTPError) as response:
            self.onboard()
        self.assertEqual(response.exception.code, 503)
        response.exception.close()
        job = self.store.enqueue({"type": PROFILE, "title": "Ordinary job", "payload": {"text": "fixture"}})
        with closing(sqlite3.connect(self.store.path)) as db, db:
            self.assertEqual(db.execute("PRAGMA schema_version").fetchone()[0], baseline)
            db.execute("DROP TABLE contabo_deployment_fence")
        self.assertEqual(self.onboard()["revision"], 1)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT github_write FROM jobs WHERE id=?", (job["id"],)).fetchone()[0], 0)

    def claim(self, mission, repo=REPO, suffix="first"):
        with self.store.db() as db:
            bind_mission(db, mission, repo, os.environ)
            context = {**job_context(db, mission), "role": "worker"}
            enqueue(db, [Dispatch(mission, f"task-{mission}-{suffix}", "codex", "Publish the checkout")])
            dispatch_one(db, agent="codex", store=self.store, profile=PROFILE, target=self.node["id"],
                         context=lambda task: context)
        return self.store.claim(self.node["id"])["job"]

    def upload(self, job, operation="publish", *, lease=None, sha="a" * 40, bundle=b"fixture"):
        return self.request(f"/api/worker/{self.node['id']}/publication/{job['id']}", bundle,
                            token=self.node["token"], headers={"Content-Type": "application/octet-stream",
                            "X-Forge-Lease": job["lease"] if lease is None else lease,
                            "X-Forge-Operation": operation, "X-Forge-Commit": sha})

    def complete(self, job):
        self.store.complete(self.node["id"], job["id"], {"lease": job["lease"], "status": "succeeded"})

    def claim_as(self, mission, agent, profile, *, role="worker", payload_agent="same", suffix="x"):
        """Queue and claim a job for `agent` on `profile`; payload identity is what the controller recorded."""
        node = self.store.add_node({"name": profile, "kind": "vps", "grants": [profile, POOL_GRANT]})
        self.store.heartbeat(node["id"], {"capabilities": [profile],
                                          "info": {"os": "test", "scoped_github_profiles": [profile]}})
        with self.store.db() as db:
            bind_mission(db, mission, REPO, os.environ)
            context = {**job_context(db, mission), "role": role}
            enqueue(db, [Dispatch(mission, f"task-{mission}-{suffix}", agent, "Publish the checkout")])
            meta = {"agent": agent if payload_agent == "same" else payload_agent}
            dispatch_one(db, agent=agent, store=self.store, profile=profile, target=node["id"],
                         context=lambda task: context, meta={k: v for k, v in meta.items() if v is not None})
        job = self.store.claim(node["id"])["job"]
        with self.store.db() as db:
            write = db.execute("SELECT github_write FROM jobs WHERE id=?", (job["id"],)).fetchone()[0]
        return node, job, write

    def authorized(self, node, job):
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                return publisher.authorize(db, node["id"], job["id"], job["lease"], "a" * 40, "publish")
            finally:
                db.rollback()

    def test_sonnet_executor_publishes_only_with_explicit_provenance_and_nobody_else_does(self):
        self.onboard()
        # The Sonnet executor: profile claude, identity claude-worker, role worker.
        node, job, write = self.claim_as("m-sonnet", "claude-worker", "profile:agent.claude")
        self.assertEqual(write, 1)
        self.assertIs(job.get("github_publish"), True)
        key, _, _ = self.authorized(node, job)
        self.assertEqual(key[:2], (REPO, work_branch(REPO, "m-sonnet")))
        # Historical Codex provenance is untouched.
        legacy = self.claim("m-codex")
        self.assertIs(legacy.get("github_publish"), True)
        # Opus (the director identity on the same provider), Haiku, and reviewers never publish.
        cases = {
            "opus-worker-role": ("claude", "profile:agent.claude", "worker", "same"),
            "claude-worker-reviewer": ("claude-worker", "profile:agent.claude", "reviewer", "same"),
            "claude-worker-director": ("claude-worker", "profile:agent.claude", "director", "same"),
            "codex-reviewer": ("codex", PROFILE, "reviewer", "same"),
            "haiku-identity": ("claude-worker", "profile:agent.claude", "worker", "claude-aux"),
            "unnamed-claude": ("claude-worker", "profile:agent.claude", "worker", None),
            "codex-named-claude": ("codex", PROFILE, "worker", "claude-worker"),
        }
        for name, (agent, profile, role, payload_agent) in cases.items():
            with self.subTest(case=name):
                node, job, write = self.claim_as(f"m-{name}", agent, profile, role=role,
                                                 payload_agent=payload_agent, suffix=name)
                self.assertEqual(write, 0)
                self.assertIsNot(job.get("github_publish"), True)
                with self.assertRaises(publisher.PublicationError) as refused:
                    self.authorized(node, job)
                self.assertEqual(refused.exception.status, 403)

    def test_a_write_flag_on_a_non_executor_job_is_still_refused_at_authorization(self):
        """Defense in depth: even a forged flag cannot make the director or an auxiliary an executor."""
        self.onboard()
        node, job, write = self.claim_as("m-forged", "claude", "profile:agent.claude")
        self.assertEqual(write, 0)
        with self.store.db() as db:
            db.execute("UPDATE jobs SET github_write=1 WHERE id=?", (job["id"],))
        with self.assertRaises(publisher.PublicationError) as refused:
            self.authorized(node, job)
        self.assertEqual(refused.exception.status, 403)
        with self.store.db() as db:
            self.assertFalse(publisher.can_request(db, db.execute("SELECT * FROM jobs WHERE id=?",
                                                                  (job["id"],)).fetchone()))

    def test_contract_is_owner_only_and_revocable_without_regranting_per_task(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/multi-agent/github-projects/canary", {}, token=self.node["token"])
        self.assertEqual(error.exception.code, 401)
        self.assertEqual(self.onboard()["revision"], 1)
        first = self.claim("mission-a")
        self.assertIs(first["github_publish"], True)
        self.complete(first)
        outside = self.claim("mission-outside", "fixture/outside")
        self.assertNotIn("github_publish", outside)
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.upload(outside)
        self.assertEqual(error.exception.code, 403)
        self.complete(outside)
        self.store.heartbeat(self.node["id"], {"capabilities": [PROFILE], "info": {"os": "legacy"}})
        self.assertIsNone(self.claim("mission-b"))
        self.store.heartbeat(self.node["id"], {"capabilities": [PROFILE], "info": {"scoped_github_profiles": [PROFILE]}})
        second = self.store.claim(self.node["id"])["job"]
        self.assertIs(second["github_publish"], True)
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.upload(second, lease="forged")
        self.assertEqual(error.exception.code, 403)
        for operation in ("merge", "deploy"):
            with self.subTest(operation=operation), self.assertRaises(urllib.error.HTTPError) as error:
                self.upload(second, operation)
            self.assertEqual(error.exception.code, 409)
        self.request("/api/multi-agent/github-projects/canary", {"action": "revoke", "revision": 1})
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.upload(second)
        self.assertEqual(error.exception.code, 403)
        self.complete(second)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM agent_project_contract_history").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM agent_github_publication_attempts").fetchone()[0], 0)

    def test_reservation_recovers_after_restart_and_enforces_project_budget(self):
        self.onboard(max_publications=1)
        job = self.claim("mission")
        args = (self.store, self.node["id"], job["id"], job["lease"], "a" * 40, "publish")
        key, interrupted, _ = publisher.reserve(*args)
        with self.assertRaises(publisher.PublicationError) as error:
            publisher.reserve(*args[:-2], "b" * 40, "publish")
        self.assertEqual(error.exception.status, 503)
        with self.store.db() as db:
            db.execute("UPDATE agent_github_publications SET expires=?", (time.time() - 1,))
        reopened = Store(self.store.path)
        _, retry, _ = publisher.reserve(reopened, *args[1:])
        self.assertNotEqual(interrupted, retry)
        with self.assertRaises(publisher.PublicationError):
            publisher.check_attempt(*args, interrupted)
        receipt = {"branch": key[1], "sha": key[2]}
        publisher.finish(reopened, key, retry, receipt)
        with (
            patch.object(publisher, "git", return_value=f"{key[2]}\trefs/heads/{key[1]}") as git,
            patch.object(publisher.mission_github, "repository_api", return_value={"default_branch": "main"}),
            patch.object(publisher.mission_github, "publication_env", return_value={"GH_TOKEN": "fixture"}),
            patch.object(publisher.mission_github, "revoke_token"),
        ):
            self.assertEqual(self.upload(job, bundle=b"x" * (4 * 1024 * 1024)), {"repository": REPO, **receipt})
            for branch_sha in ("b" * 40, ""):
                git.return_value = f"{branch_sha}\trefs/heads/{key[1]}" if branch_sha else ""
                with self.assertRaises(urllib.error.HTTPError) as error:
                    self.upload(job)
                self.assertEqual(error.exception.code, 409)
                error.exception.close()
            self.assertEqual([call.args[1] for call in git.call_args_list], ["ls-remote"] * 3)
        with self.assertRaisesRegex(publisher.PublicationError, "Presupuesto"):
            publisher.reserve(reopened, *args[1:-2], "b" * 40, "publish")

    def test_repository_alias_cannot_bypass_project_or_worker_scope(self):
        self.onboard()
        alias = "Fixture/Private"
        with patch.dict(os.environ, {"FORGE_AGENT_REPOSITORIES": alias}):
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.request("/api/multi-agent/github-projects/other", {
                    "action": "authorize", "revision": 0, "repositories": [alias],
                    "publish": True, "pull_requests": True, "merge": False,
                    "deploy": False, "max_publications": 2,
                })
            self.assertEqual(error.exception.code, 409)
            error.exception.close()
            self.store.heartbeat(self.node["id"], {"capabilities": [PROFILE], "info": {"os": "legacy"}})
            self.assertIsNone(self.claim("case-alias", alias))
            self.store.heartbeat(self.node["id"], {"capabilities": [PROFILE],
                                                  "info": {"scoped_github_profiles": [PROFILE]}})
            self.assertTrue(self.store.claim(self.node["id"])["job"]["github_publish"])

    def test_revocation_after_push_persists_partial_publication(self):
        self.onboard()
        mission, sha = "revoked-after-push", "a" * 40
        branch = work_branch(REPO, mission)
        job = self.claim(mission)
        real_checkpoint = publisher.checkpoint

        def checkpoint(store, attempt, receipt):
            real_checkpoint(store, attempt, receipt)
            self.request("/api/multi-agent/github-projects/canary", {"action": "revoke", "revision": 1})

        with (
            patch.object(publisher, "checkpoint", side_effect=checkpoint),
            patch.object(publisher, "git", side_effect=["", "", sha, sha, "", ""]) as git,
            patch.object(publisher.mission_github, "publication_env", return_value={"GH_TOKEN": "fixture"}),
            patch.object(publisher.mission_github, "revoke_token"),
            patch.object(publisher.mission_github, "repository_api",
                         side_effect=lambda token, path: github_pull_response(path, [])) as remote,
        ):
            result = self.upload(job, "pull_request", sha=sha)
            self.assertEqual(result, {"repository": REPO, "branch": branch, "sha": sha,
                                      "publication_state": "reconciliation_required"})
            self.assertEqual([call.args[1] for call in git.call_args_list].count("push"), 1)
            self.assertTrue(all(len(call.args) == 2 for call in remote.call_args_list))
        with self.store.db() as db:
            self.assertEqual(publisher.project_view(db, "canary")["publications"][0]["receipt"], result)
            self.assertEqual(db.execute("SELECT state FROM agent_github_publications").fetchone()[0],
                             "reconciliation_required")

    def test_head_advanced_during_pull_creation_preserves_pull_number(self):
        self.onboard()
        mission, sha = "changed-head", "a" * 40
        branch = work_branch(REPO, mission)
        job = self.claim(mission)
        pulls = []

        def github(token, path, body=None):
            if body is None:
                return github_pull_response(path, pulls)
            pull = pull_fixture(5, branch, "b" * 40)
            pulls.append(pull)
            return pull

        with (
            patch.object(publisher, "git", side_effect=["", "", sha, sha, "", ""]) as git,
            patch.object(publisher.mission_github, "publication_env", return_value={"GH_TOKEN": "fixture"}),
            patch.object(publisher.mission_github, "revoke_token"),
            patch.object(publisher.mission_github, "repository_api", side_effect=github),
        ):
            result = self.upload(job, "pull_request", sha=sha)
            self.assertEqual(result["publication_state"], "reconciliation_required")
            self.assertEqual(result["pull_request_head_sha"], "b" * 40)
            self.assertEqual(result["pull_request"], f"https://github.com/{REPO}/pull/5")
            with self.store.db() as db:
                self.assertEqual(publisher.project_view(db, "canary")["publications"][0]["receipt"], result)
            retry = self.upload(job, "pull_request", sha=sha)
            self.assertEqual(retry["pull_request_state"], "superseded")
            self.assertEqual(retry["publication_state"], "reconciliation_required")
            self.assertEqual(retry["pull_request"], result["pull_request"])
            self.assertEqual(git.call_count, 6)
        self.assertEqual(len(pulls), 1)

    def test_reservation_is_renewed_immediately_before_a_mutation(self):
        self.onboard()
        job = self.claim("renew-publish")
        args = (self.store, self.node["id"], job["id"], job["lease"], "a" * 40, "publish")
        _, attempt, _ = publisher.reserve(*args)
        now = time.time()
        with self.store.db() as db:
            db.execute("UPDATE agent_github_publications SET expires=?", (now + 1,))
        with patch.object(publisher.time, "time", return_value=now):
            publisher.check_attempt(*args, attempt)
        with patch.object(publisher.time, "time", return_value=now + 2):
            with self.assertRaisesRegex(publisher.PublicationError, "publicación en curso"):
                publisher.reserve(*args[:-2], "b" * 40, "publish")
        with self.store.db() as db:
            self.assertGreaterEqual(db.execute("SELECT expires FROM agent_github_publications").fetchone()[0],
                                    now + publisher.LEASE_SECONDS)

    def test_retry_preserves_branch_checkpoint_if_pull_closes_after_lost_response(self):
        self.onboard()
        mission, sha = "lost-response-closed", "a" * 40
        branch = work_branch(REPO, mission)
        job = self.claim(mission)
        pulls = []

        def github(token, path, body=None):
            if body is None:
                return github_pull_response(path, pulls)
            pulls.append(pull_fixture(5, branch, sha, state="closed"))
            raise ValueError("response lost")

        with (
            patch.object(publisher, "git", side_effect=["", "", sha, sha, "", ""]) as git,
            patch.object(publisher.mission_github, "publication_env", return_value={"GH_TOKEN": "fixture"}),
            patch.object(publisher.mission_github, "revoke_token"),
            patch.object(publisher.mission_github, "repository_api", side_effect=github),
        ):
            with self.assertRaises(urllib.error.HTTPError) as failure:
                self.upload(job, "pull_request", sha=sha)
            self.assertEqual(failure.exception.code, 502)
            failure.exception.close()
            with self.store.db() as db:
                persisted = json.loads(db.execute("SELECT receipt FROM agent_github_publications").fetchone()[0])
                self.assertEqual(persisted["publication_state"], "branch_confirmed")
            receipt = self.upload(job, "pull_request", sha=sha)
            self.assertEqual(self.upload(job, "pull_request", sha=sha), receipt)
            pulls[0] = pull_fixture(5, branch, sha, state="open")
            resolved = self.upload(job, "pull_request", sha=sha)
            self.assertEqual(resolved["pull_request_state"], "open")
            self.assertNotIn("publication_state", resolved)
        self.assertEqual(receipt["publication_state"], "reconciliation_required")
        self.assertEqual(receipt["pull_request_state"], "closed")
        self.assertEqual(git.call_count, 6)
        self.assertEqual(len(pulls), 1)

    def test_worker_retries_ambiguous_response_failures(self):
        self.onboard()
        job = self.claim("response-timeout")
        worker = Worker({"url": self.url, "node_id": self.node["id"], "token": self.node["token"],
                         "work_dir": "worker", "profiles": {}}, self.root)
        (worker.work / "publication.bundle").write_bytes(b"bundle")
        receipt = {"repository": REPO, "sha": "a" * 40}
        for error in (TimeoutError(), http.client.RemoteDisconnected(), http.client.IncompleteRead(b"")):
            with self.subTest(error=type(error)), patch("forge_link.urllib.request.build_opener") as opener:
                requests = opener.return_value.open
                requests.side_effect = [error, io.BytesIO(json.dumps(receipt).encode())]
                result = worker.publish_github(job, {"commit": "a" * 40, "operation": "publish"}, worker.work)
                self.assertEqual(result, receipt)
                self.assertEqual(requests.call_count, 2)

    def test_pull_closed_after_push_requires_reconciliation(self):
        self.onboard()
        mission, sha = "closed-after-push", "a" * 40
        branch = work_branch(REPO, mission)
        job = self.claim(mission)
        replies = [{"default_branch": "main"}, pull_fixture(5, branch, sha),
                   pull_fixture(5, branch, sha, state="closed")]
        with (
            patch.object(publisher, "find_pull", return_value=5),
            patch.object(publisher, "git", side_effect=["", "", sha, sha, "", ""]) as git,
            patch.object(publisher.mission_github, "publication_env", return_value={"GH_TOKEN": "fixture"}),
            patch.object(publisher.mission_github, "revoke_token"),
            patch.object(publisher.mission_github, "repository_api", side_effect=replies),
        ):
            receipt = self.upload(job, "pull_request", sha=sha)
        self.assertEqual(receipt["pull_request_state"], "closed")
        self.assertEqual(receipt["publication_state"], "reconciliation_required")
        self.assertEqual(git.call_args.args[1], "push")

    def test_worker_deadline_does_not_wait_for_a_stalled_publication(self):
        self.onboard()
        job = self.claim("publication-deadline")
        worker = Worker({"url": self.url, "node_id": self.node["id"], "token": self.node["token"],
                         "work_dir": "worker", "profiles": {}}, self.root)
        (worker.work / "publication.bundle").write_bytes(b"bundle")
        stalled = threading.Event()
        finished = threading.Event()

        def open_response(*args, **kwargs):
            try:
                stalled.wait(5)
                raise TimeoutError()
            finally:
                finished.set()

        with patch("forge_link.urllib.request.build_opener") as opener:
            requests = opener.return_value.open
            requests.side_effect = open_response
            started = time.monotonic()
            try:
                with self.assertRaisesRegex(OSError, "publication interrupted"):
                    worker.publish_github(job, {"commit": "a" * 40, "operation": "publish"}, worker.work,
                                          deadline=started + 0.3)
                self.assertFalse(finished.is_set())
            finally:
                stalled.set()
                self.assertTrue(finished.wait(2))
            self.assertEqual(requests.call_count, 1)

    def git(self, cwd, *args):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.root), "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_CONFIG_NOSYSTEM": "1"}
        command = ["/usr/bin/git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args]
        return subprocess.check_output(command, cwd=cwd, env=env, text=True, stderr=subprocess.PIPE).strip()

    def test_diverged_ref_is_a_confirmed_conflict(self):
        checkout, remote = self.root / "checkout", self.root / "remote"
        checkout.mkdir()
        self.git(checkout, "init", "-b", "main")
        self.git(self.root, "init", "--bare", str(remote))
        self.git(checkout, "commit", "--allow-empty", "-m", "base")
        self.git(checkout, "branch", "other")
        self.git(checkout, "commit", "--allow-empty", "-m", "published")
        ref = "refs/heads/agent-work/fixture"
        self.git(checkout, "push", str(remote), f"HEAD:{ref}")
        published = self.git(remote, "rev-parse", ref)
        self.git(checkout, "checkout", "other")
        self.git(checkout, "commit", "--allow-empty", "-m", "diverged")
        rejected = self.git(checkout, "rev-parse", "HEAD")
        with self.assertRaises(publisher.PublicationError) as failure:
            publisher.git(checkout, "push", "--porcelain", str(remote), f"{rejected}:{ref}", credentials={})
        self.assertEqual(failure.exception.status, 409)
        self.assertEqual(self.git(remote, "rev-parse", ref), published)

    def test_worker_publishes_bundle_and_recovers_a_lost_pull_response(self):
        self.onboard()
        mission = "mission"
        branch = work_branch(REPO, mission)
        checkout, remote, home = (self.root / name for name in ("checkout", "remote", "home"))
        checkout.mkdir()
        self.git(checkout, "init", "-b", "main")
        self.git(self.root, "init", "--bare", "-b", "main", str(remote))
        (checkout / "evidence").write_text("initial")
        self.git(checkout, "add", "evidence")
        self.git(checkout, "commit", "-m", "initial")
        main_sha = self.git(checkout, "rev-parse", "HEAD")
        self.git(checkout, "push", str(remote), "HEAD:refs/heads/main")
        self.git(checkout, "checkout", "-b", branch)
        (checkout / "evidence").write_text("candidate")
        self.git(checkout, "commit", "-am", "candidate")
        sha = self.git(checkout, "rev-parse", "HEAD")
        (home / ".codex").mkdir(parents=True)
        (home / ".codex" / "auth.json").write_text("{}")
        fake = checkout / "fake-codex"
        fake.write_text(textwrap.dedent(f"""\
            #!/usr/bin/python3
            import json, os, subprocess, sys
            from pathlib import Path
            if "--version" in sys.argv:
                print("test fixture")
                raise SystemExit
            assert os.environ["GH_TOKEN"] == "synthetic-read-token"
            assert "FORGE_GITHUB_PUBLISH_CONFIG" not in os.environ
            assert "FORGE_GITHUB_TOKEN" not in os.environ
            assert "FORGE_JOB_GITHUB_WRITE" not in os.environ
            request = Path(os.environ["FORGE_PUBLICATION_REQUEST"])
            commit = subprocess.check_output(["/usr/bin/git", "rev-parse", "HEAD"], text=True).strip()
            request.write_text(json.dumps({{"operation": "pull_request", "commit": commit}}))
            Path(sys.argv[sys.argv.index("-o") + 1]).write_text("Commit listo")
        """))
        fake.chmod(0o700)
        runner = self.root / "runner.py"
        runner.write_text(textwrap.dedent(f"""\
            import sys
            from pathlib import Path
            from unittest.mock import patch
            sys.path.insert(0, {str(ROOT / 'scripts')!r})
            sys.path.insert(0, {str(ROOT)!r})
            import agent_runner
            import mission_github
            with (
                patch.object(agent_runner, "project_workdir", return_value=Path({str(checkout)!r})),
                patch.object(mission_github, "read_env", return_value={{"GH_TOKEN": "synthetic-read-token"}}),
                patch.object(mission_github, "revoke_token"),
            ):
                raise SystemExit(agent_runner.main(sys.argv[1:]))
        """))
        job = self.claim(mission)
        argv = [sys.executable, str(runner), "codex", "--access", "full", "--isolate", "--bin", str(fake),
                "--allowed-repos", REPO, "--projects-root", str(self.root / "projects"), "--github-read-config", "/read-only"]
        worker = Worker({"url": self.url, "node_id": self.node["id"], "token": self.node["token"],
                         "work_dir": "worker", "profiles": {"agent.codex": {"argv": argv}}}, self.root)
        pulls, pushes = [], []
        real_git = publisher.git

        def git_with_remote(directory, *args, credentials=None):
            if f"https://github.com/{REPO}.git" in args:
                self.assertEqual(credentials["GH_TOKEN"], "synthetic-publisher-token")
                args = tuple(str(remote) if arg == f"https://github.com/{REPO}.git" else arg for arg in args)
                if args[0] == "push":
                    pushes.append(args[-1])
            else:
                self.assertIsNone(credentials)
            return real_git(directory, *args)

        def github(token, path, body=None):
            self.assertEqual(token, "synthetic-publisher-token")
            self.assertTrue(path.startswith(f"/repos/{REPO}"))
            if body is not None:
                self.assertEqual((body["head"], body["base"]), (branch, "main"))
                pulls.append(pull_fixture(3, branch, sha))
                raise ValueError("response lost after PR creation")
            for pull in pulls:
                if pull["state"] == "open":
                    pull["head"]["sha"] = self.git(remote, "rev-parse", branch)
            return github_pull_response(path, pulls)

        with (patch.dict(os.environ, {"HOME": str(home), "PATH": "/usr/bin:/bin"}),
              patch.object(publisher, "git", side_effect=git_with_remote),
              patch.object(publisher.mission_github, "repository_api", side_effect=github),
              patch.object(publisher.mission_github, "publication_env", return_value={"GH_TOKEN": "synthetic-publisher-token"}) as mint,
              patch.object(publisher.mission_github, "revoke_token") as revoke):
            worker.execute(job)
            worker.flush_outbox()
            receipt = json.loads((worker.work / f"{job['id']}.receipt.json").read_text())
            self.assertEqual(receipt["status"], "succeeded", receipt)
            (checkout / "evidence").write_text("correction in a later job")
            self.git(checkout, "commit", "-am", "correction")
            next_sha = self.git(checkout, "rev-parse", "HEAD")
            continued = self.claim(mission, suffix="correction")
            worker.execute(continued)
            worker.flush_outbox()
            continuation = json.loads((worker.work / f"{continued['id']}.receipt.json").read_text())
            self.assertEqual(continuation["status"], "succeeded", continuation)
            pulls[0]["state"] = "closed"
            restarted = Store(self.store.path)
            restarted.recover()
            self.store = self.server.store = restarted
            self.store.heartbeat(self.node["id"], {"capabilities": [PROFILE], "info": worker.info})
            repeated = self.claim(mission, suffix="retry-after-close")
            worker.execute(repeated)
            worker.flush_outbox()
            after_close = json.loads((worker.work / f"{repeated['id']}.receipt.json").read_text())
        self.assertEqual(receipt["result"]["data"]["github_publication"]["pull_request"], f"https://github.com/{REPO}/pull/3")
        self.assertEqual(receipt["result"]["data"]["github_publication"]["pull_request_state"], "open")
        self.assertEqual(continuation["result"]["data"]["github_publication"],
                         {**receipt["result"]["data"]["github_publication"], "sha": next_sha})
        self.assertEqual(pushes, [f"{sha}:refs/heads/{branch}", f"{next_sha}:refs/heads/{branch}"])
        self.assertEqual(len(pulls), 1)
        self.assertEqual(after_close["status"], "failed", after_close)
        self.assertEqual(after_close["result"]["data"]["github_publication"]["pull_request_state"], "closed")
        self.assertIn("cierre", after_close["error"])
        self.assertEqual(mint.call_count, 4)
        self.assertEqual(revoke.call_count, 4)
        self.assertEqual(self.git(remote, "rev-parse", "main"), main_sha)
        self.assertEqual(self.git(remote, "rev-parse", branch), next_sha)
        self.assertNotIn("synthetic-publisher-token", json.dumps(receipt))
        with self.store.db() as db:
            attempts = publisher.project_view(db, "canary")["publications"]
        self.assertEqual(len(attempts), 4)
        first, retry, correction, closed = [attempt["receipt"] for attempt in reversed(attempts)]
        self.assertEqual(first, {"repository": REPO, "branch": branch, "sha": sha})
        self.assertEqual(retry["pull_request"], correction["pull_request"])
        self.assertEqual(closed["pull_request_state"], "closed")

    def test_terminal_prs_block_a_new_commit_before_push_or_creation(self):
        self.onboard()
        for state, merged_at in (("closed", None), ("merged", "2026-11-22T10:00:00Z")):
            mission = f"terminal-{state}"
            branch, sha = work_branch(REPO, mission), "a" * 40
            pull = pull_fixture(5, branch, "b" * 40, state="closed", merged_at=merged_at)
            job = self.claim(mission)
            with (
                self.subTest(state=state),
                patch.object(publisher, "git", side_effect=["", "", sha, sha]) as git,
                patch.object(publisher.mission_github, "publication_env", return_value={"GH_TOKEN": "fixture"}),
                patch.object(publisher.mission_github, "revoke_token"),
                patch.object(publisher.mission_github, "repository_api",
                             side_effect=lambda token, path: github_pull_response(path, [pull])),
            ):
                receipt = self.upload(job, "pull_request", sha=sha)
                self.assertEqual(receipt["pull_request_state"], state)
                self.assertEqual(receipt["pull_request_head_sha"], "b" * 40)
                self.assertEqual([call.args[1] for call in git.call_args_list], ["init", "fetch", "rev-parse", "rev-parse"])
            self.complete(job)
            with self.store.db() as db:
                row = db.execute("SELECT state FROM agent_github_publications WHERE branch=?", (branch,)).fetchone()
                self.assertEqual(row["state"], state)

    def test_open_pr_wins_over_history_and_exact_retries_revalidate_its_head(self):
        self.onboard(max_publications=1)
        mission, sha = "history", "a" * 40
        branch = work_branch(REPO, mission)
        old_closed = pull_fixture(1, branch, "b" * 40, state="closed")
        old_merge = pull_fixture(2, branch, "b" * 40, state="closed", merged_at="2026-11-22T10:00:00Z")
        active = pull_fixture(3, branch, sha)
        pulls = [old_closed, old_merge, active]
        job = self.claim(mission)
        with (
            patch.object(publisher, "git", side_effect=["", "", sha, sha, f"{sha}\trefs/heads/{branch}"]) as git,
            patch.object(publisher.mission_github, "publication_env", return_value={"GH_TOKEN": "fixture"}),
            patch.object(publisher.mission_github, "revoke_token"),
            patch.object(publisher.mission_github, "repository_api",
                         side_effect=lambda token, path: github_pull_response(path, pulls)),
        ):
            receipt = self.upload(job, "pull_request", sha=sha)
            self.assertEqual(receipt["pull_request"], f"https://github.com/{REPO}/pull/3")
            self.assertEqual(receipt["pull_request_state"], "open")
            self.assertEqual(self.upload(job, "pull_request", sha=sha), receipt)
            pulls.remove(active)
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.upload(job, "pull_request", sha=sha)
            self.assertEqual(error.exception.code, 502)
            error.exception.close()
            pulls.append(active)
            active["head"]["sha"] = "b" * 40
            stale = self.upload(job, "pull_request", sha=sha)
            self.assertEqual(stale["pull_request_state"], "superseded")
            self.assertEqual(stale["pull_request_head_sha"], "b" * 40)
            active.update(state="closed", merged_at="2026-11-22T11:00:00Z")
            merged = self.upload(job, "pull_request", sha=sha)
            self.assertEqual(merged["pull_request_state"], "merged")
            self.assertEqual(merged["pull_request_head_sha"], "b" * 40)
            self.assertEqual(git.call_count, 5)

    def test_open_pr_with_wrong_identity_is_not_reused_or_replaced(self):
        self.onboard()
        mission, sha = "wrong-target", "a" * 40
        branch = work_branch(REPO, mission)
        job = self.claim(mission)
        for key, pull in (
            ("base", pull_fixture(4, branch, sha, base="different")),
            ("repository", pull_fixture(4, branch, sha, repository="fixture/outside")),
            ("head", pull_fixture(4, "other-branch", sha)),
        ):
            with (
                self.subTest(field=key),
                patch.object(publisher, "git", side_effect=["", "", sha, sha]) as git,
                patch.object(publisher.mission_github, "publication_env", return_value={"GH_TOKEN": "fixture"}),
                patch.object(publisher.mission_github, "revoke_token"),
                patch.object(publisher.mission_github, "repository_api",
                             side_effect=lambda token, path: github_pull_response(path, [pull])),
            ):
                with self.assertRaises(urllib.error.HTTPError) as error:
                    self.upload(job, "pull_request", sha=sha)
                self.assertEqual(error.exception.code, 409)
                error.exception.close()
                self.assertEqual(git.call_count, 4)

    def test_transport_rejects_default_namespace_and_wrong_bundle_before_push(self):
        with patch.object(publisher, "git") as git, patch.object(publisher.mission_github, "publication_env") as mint:
            with self.assertRaises(publisher.PublicationError):
                publisher.publish(self.root, (REPO, "main", "a" * 40, 0), Path("/app"), lambda: None, lambda receipt: None)
            git.assert_not_called()
            mint.assert_not_called()
            git.side_effect = ["", "", "b" * 40]
            with self.assertRaisesRegex(publisher.PublicationError, "bundle"):
                publisher.publish(self.root, (REPO, work_branch(REPO, "mission"), "a" * 40, 0), Path("/app"), lambda: None, lambda receipt: None)
            mint.assert_not_called()
