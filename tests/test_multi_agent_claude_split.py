"""Claude Opus (director) -> Claude Sonnet (worker): identity, provider, role and model are separate.

Only the provider's answers are simulated (a fake worker completes queued jobs); routing, signatures,
persistence, deduplication and recovery run for real against SQLite.
"""
import json
import tempfile
import unittest
from pathlib import Path

import agent_catalog
import agent_settings
import multi_agent_agents as agents
from forge_link import Store
from multi_agent_conversations import ConversationError, append_message, director_change
from multi_agent_dispatch import identity_of, profile_for, route
from multi_agent_identity import sign, verify
from multi_agent_processor import Settings, process_once, usable_agents
from multi_agent_prompts import parse_director_reply
from multi_agent_promotion import UnauthorizedAgent, promote, promote_owner
from multi_agent_result import result_envelope
from test_multi_agent_processor import FakeGitHub, director_reply


def command(**changes):
    value = {"id": "message-1234", "at": "2026-11-20T10:00:00Z", "author": "claude", "to": ["claude-worker"],
             "mission_id": "demo-1", "kind": "command", "text": "Implement it."}
    value.update(changes)
    return value


ALL = {"claude", "claude-worker", "codex"}


class RegistryTests(unittest.TestCase):
    def test_identity_provider_role_and_model_are_separate(self):
        director, worker = agents.spec("claude"), agents.spec("claude-worker")
        self.assertEqual((director.provider, worker.provider), ("claude", "claude"))  # same CLI
        self.assertNotEqual(director.identity, worker.identity)                       # different agents
        self.assertIn("director", director.roles)
        self.assertEqual(worker.roles, frozenset({"worker"}))
        self.assertEqual((director.model, worker.model), (None, "sonnet"))
        self.assertEqual(profile_for("claude"), profile_for("claude-worker"))
        self.assertEqual(profile_for("claude-worker"), "profile:agent.claude")  # legacy profile: no new pool needed

    def test_aliases_resolve_to_one_identity(self):
        for alias in ("claude", " Claude ", "claude-opus", "CLAUDE-DIRECTOR", "opus"):
            self.assertEqual(agents.resolve(alias), "claude")
        for alias in ("claude-worker", "claude-sonnet", "Sonnet", "claude-executor"):
            self.assertEqual(agents.resolve(alias), "claude-worker")
        self.assertIsNone(agents.resolve("claude-haiku"))
        self.assertIsNone(agents.resolve(None))
        self.assertFalse(agents.same_agent("claude", "claude-worker"))
        self.assertTrue(agents.same_agent("claude-opus", "claude"))
        self.assertFalse(agents.same_agent("nobody", "nobody"))

    def test_a_worker_only_identity_can_never_be_director(self):
        with self.assertRaises(ConversationError):
            director_change({"director": "claude", "revision": 0}, actor="owner", new_director="claude-worker", expected_revision=0)
        self.assertEqual(director_change({"director": "claude-worker", "revision": 0}, actor="owner",
                                         new_director="claude", expected_revision=0)["director"], "claude")


class RouteTests(unittest.TestCase):
    def test_opus_director_delegates_to_sonnet_worker_on_the_same_provider(self):
        tasks = route(command(), director="claude", enabled=ALL)
        self.assertEqual([(t.agent, t.message_id) for t in tasks], [("claude-worker", "message-1234")])

    def test_self_delegation_is_rejected_by_identity(self):
        with self.assertRaises(ConversationError):
            route(command(to=["claude"]), director="claude", enabled=ALL)
        with self.assertRaises(ConversationError):  # an alias of the active director is still the director
            route(command(to=["claude"]), director="claude-opus", enabled=ALL)
        with self.assertRaises(ConversationError):  # a worker identity cannot delegate to itself either
            route(command(author="claude-worker", to=["claude-worker"]), director="claude", enabled=ALL)

    def test_disabled_destination_is_rejected(self):
        with self.assertRaises(ConversationError):
            route(command(), director="claude", enabled={"claude", "codex"})

    def test_unauthorized_senders_are_rejected(self):
        for author in ("claude-worker", "codex"):  # a worker, even on the director's provider, cannot delegate
            with self.assertRaises(ConversationError):
                route(command(author=author, to=["codex" if author == "claude-worker" else "claude-worker"]),
                      director="claude", enabled=ALL)
        with self.assertRaises(ConversationError):
            route(command(author="claude-worker", to=["claude"]), director="claude", enabled=ALL)

    def test_a_worker_only_identity_is_not_a_valid_active_director(self):
        with self.assertRaises(ConversationError):
            route(command(author="claude-worker", to=["codex"]), director="claude-worker", enabled=ALL)

    def test_owner_may_address_either_claude_identity(self):
        for to in ("claude", "claude-worker"):
            self.assertEqual(route(command(author="owner", to=[to]), director="codex", enabled=ALL)[0].agent, to)

    def test_legacy_messages_route_exactly_as_before(self):
        self.assertEqual(route(command(to=["codex"]), director="claude", enabled=ALL)[0].agent, "codex")
        with self.assertRaises(ConversationError):
            route(command(author="grok", to=["codex"]), director="claude", enabled=ALL | {"grok"})


class DirectorReplyTests(unittest.TestCase):
    def reply(self, to, director="claude", enabled=frozenset(ALL)):
        text = json.dumps({"summary": "s", "delegations": [{"to": to, "text": "do it"}]})
        return parse_director_reply(text, director=director, enabled=set(enabled))

    def test_sonnet_worker_and_its_aliases_become_the_canonical_identity(self):
        for to in ("claude-worker", "claude-sonnet", "Sonnet"):
            _, found, notes = self.reply(to)
            self.assertEqual([d.to for d in found], ["claude-worker"], to)
            self.assertEqual(notes, [])

    def test_self_delegation_is_dropped_under_any_spelling(self):
        for to in ("claude", "Claude", " claude ", "claude-opus", "claude-director", "opus"):
            _, found, notes = self.reply(to)
            self.assertEqual(found, [], to)
            self.assertEqual(len(notes), 1)

    def test_disabled_unknown_and_malformed_targets_are_dropped(self):
        self.assertEqual(self.reply("claude-worker", enabled={"claude", "codex"})[1], [])
        for to in ("claude-haiku", "", 7, None, ["claude-worker"]):
            self.assertEqual(self.reply(to)[1], [], repr(to))

    def test_each_drop_names_its_own_reason(self):
        self.assertIn("disabled", self.reply("claude-worker", enabled={"claude", "codex"})[2][0])
        self.assertIn("self-delegation", self.reply("claude-opus")[2][0])
        self.assertIn("unknown recipient", self.reply("claude-haiku")[2][0])
        for to in ("", 7, None, ["claude-worker"]):
            self.assertIn("malformed", self.reply(to)[2][0], repr(to))

    def test_worker_director_pairing_is_symmetric_for_other_providers(self):
        self.assertEqual([d.to for d in self.reply("codex", director="claude")[1]], ["codex"])
        self.assertEqual(self.reply("codex", director="codex")[1], [])


class SignatureTests(unittest.TestCase):
    SECRETS = {"claude": "claude-secret-0001", "claude-worker": "worker-secret-0002", "codex": "codex-secret-3"}

    def test_each_identity_signs_with_its_own_secret(self):
        message = command(author="claude-worker", to=["claude"], kind="result", id="result-12345678")
        self.assertTrue(verify(message, sign(message, self.SECRETS["claude-worker"]), self.SECRETS))
        # the director's secret cannot speak as the worker, nor the reverse
        self.assertFalse(verify(message, sign(message, self.SECRETS["claude"]), self.SECRETS))
        legacy = command(author="claude", to=["codex"])
        self.assertTrue(verify(legacy, sign(legacy, self.SECRETS["claude"]), self.SECRETS))
        self.assertFalse(verify(legacy, sign(legacy, self.SECRETS["claude-worker"]), self.SECRETS))

    def test_unknown_authors_and_missing_secrets_fail(self):
        message = command(author="claude-worker", to=["claude"])
        self.assertFalse(verify(message, sign(message, "x" * 8), {"claude": "x" * 8}))
        with self.assertRaises(ValueError):
            sign(dict(message, author="claude-sonnet"), "x" * 8)  # aliases are not authors

    def test_promote_requires_a_valid_signature_from_the_director_identity(self):
        import sqlite3
        db = sqlite3.connect(":memory:")
        message = command()
        self.assertEqual(promote(db, message=message, signature=sign(message, self.SECRETS["claude"]),
                                 agent_secrets=self.SECRETS, director="claude", enabled=ALL), 1)
        with self.assertRaises(UnauthorizedAgent):  # signed by the worker identity: not the director
            promote(db, message=command(id="message-5678"), signature=sign(command(id="message-5678"), self.SECRETS["claude-worker"]),
                    agent_secrets=self.SECRETS, director="claude", enabled=ALL)
        self.assertEqual(promote(db, message=message, signature=sign(message, self.SECRETS["claude"]),
                                 agent_secrets=self.SECRETS, director="claude", enabled=ALL), 0)  # replay: deduplicated


class ModelSelectionTests(unittest.TestCase):
    """Model *requested* per role; the model actually served is runner evidence, covered in test_agent_runner."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "db.sqlite")
        self.catalog = agent_catalog.load()

    def tearDown(self):
        self.temp.cleanup()

    def test_director_uses_the_owners_setting_and_the_worker_is_pinned_to_sonnet(self):
        with self.store.db() as db:
            agent_settings.set_settings(db, self.catalog, "claude", "opus", "high")
            agent_settings.set_grants(db, "claude", "o/r", ["review"])
            director = agent_settings.resolve(db, "claude", "o/r", "director")
            worker = agent_settings.resolve(db, "claude-worker", "o/r", "worker")
            legacy_worker = agent_settings.resolve(db, "claude", "o/r", "worker")
        self.assertEqual(director, {"model": "opus", "effort": "high", "skills": []})
        self.assertEqual(worker, {"model": "sonnet", "effort": "high", "skills": ["review"]})  # per-repo grants kept
        self.assertEqual(legacy_worker["model"], "opus")  # the global configuration is untouched
        self.assertIsNotNone(agent_catalog.entry(self.catalog, "claude", worker["model"]))

    def test_without_settings_the_cli_default_remains_for_legacy_and_sonnet_for_the_worker(self):
        with self.store.db() as db:
            self.assertEqual(agent_settings.resolve(db, "claude", None, "director")["model"], None)
            self.assertEqual(agent_settings.resolve(db, "claude-worker", None, "worker")["model"], "sonnet")
            self.assertEqual(agent_settings.resolve(db, "codex", None, "worker")["model"], None)


class JobIdentityTests(unittest.TestCase):
    def test_legacy_jobs_without_an_identity_belong_to_their_provider(self):
        self.assertEqual(identity_of({"type": "profile:agent.claude", "payload": {"role": "worker"}}), "claude")
        self.assertEqual(identity_of({"type": "profile:agent.claude", "payload": {"agent": "claude-worker"}}), "claude-worker")
        self.assertIsNone(identity_of({"type": "profile:agent.codex", "payload": {"agent": "claude-worker"}}))  # provider mismatch
        self.assertIsNone(identity_of({"type": "profile:agent.claude", "payload": {"agent": "claude-sonnet"}}))
        self.assertIsNone(identity_of({"type": "build", "payload": {}}))

    def test_a_malformed_agent_in_the_payload_is_no_identity_and_never_raises(self):
        for bad in (["claude"], {"a": 1}, 5, True, ""):
            self.assertIsNone(identity_of({"type": "profile:agent.claude", "payload": {"agent": bad}}), repr(bad))

    def test_a_result_is_signed_only_for_the_identity_that_ran_it(self):
        job = {"id": "j1", "type": "profile:agent.claude", "status": "succeeded", "finished": 1.0,
               "payload": {"mission_id": "m-1", "message_id": "message-1234", "agent": "claude-worker"}}
        message, _ = result_envelope(job, agent="claude-worker", director="claude", secret="s" * 8)
        self.assertEqual((message["author"], message["to"]), ("claude-worker", ["claude"]))
        with self.assertRaises(ValueError):
            result_envelope(job, agent="claude", director="claude", secret="s" * 8)


class OpusToSonnetFlowTests(unittest.TestCase):
    ENV = {"FORGE_AGENT_AUTONOMOUS": "1", "FORGE_AGENT_DIRECTOR": "claude",
           "FORGE_AGENT_SECRET_CLAUDE": "claude-secret-0001", "FORGE_AGENT_SECRET_CLAUDE_WORKER": "worker-secret-0002",
           "FORGE_AGENT_SECRET_CODEX": "codex-secret-0003"}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "db.sqlite")
        self.profiles = ["profile:agent.claude", "profile:agent.codex"]
        self.node = self.store.add_node({"name": "agents", "kind": "vps", "grants": self.profiles})
        self.env = dict(self.ENV, FORGE_AGENT_TARGET_CLAUDE=self.node["id"], FORGE_AGENT_TARGET_CODEX=self.node["id"])
        self.github = FakeGitHub()
        with self.store.db() as db:
            agent_settings.set_settings(db, agent_catalog.load(), "claude", "opus", "high")

    def tearDown(self):
        self.temp.cleanup()

    def tick(self, env=None):
        return process_once(self.store, env or self.env, self.github, log=lambda text: None)

    def owner(self, to="claude", id="owner-cmd-0001"):
        message = {"id": id, "at": "2026-11-20T09:00:00Z", "author": "owner", "to": [to], "mission_id": "m-100",
                   "kind": "command", "text": "Implement priority 1."}
        self.github.append(message)
        with self.store.db() as db:
            promote_owner(db, message=message, director="claude", enabled=usable_agents(self.env))

    def work(self, answer):
        done = []
        while True:
            self.store.heartbeat(self.node["id"], {"capabilities": self.profiles, "info": {}})
            job = self.store.claim(self.node["id"])["job"]
            if job is None:
                return done
            status, data = answer(job)
            self.store.complete(self.node["id"], job["id"], {"lease": job["lease"], "status": status, "output": "",
                                "result": {"exit_code": 0, "data": data}})
            done.append(identity_of(job))

    def payloads(self):
        with self.store.db() as db:
            return [(r["type"], json.loads(r["payload"])) for r in db.execute("SELECT type, payload FROM jobs ORDER BY created, rowid")]

    def test_end_to_end_opus_director_to_sonnet_worker_and_back(self):
        self.owner()
        self.tick()
        self.work(lambda job: ("succeeded", {"text": director_reply("go", ("claude-sonnet", "Write the tests"))}))
        self.tick()
        jobs = self.payloads()
        self.assertEqual([(t, p["agent"], p["role"], p["agent_config"]["model"]) for t, p in jobs],
                         [("profile:agent.claude", "claude", "director", "opus"),
                          ("profile:agent.claude", "claude-worker", "worker", "sonnet")])
        self.assertEqual(jobs[1][1]["director"], "claude")
        self.assertIn("You are 'claude-worker', working for director 'claude'", jobs[1][1]["instruction"])
        self.work(lambda job: ("succeeded", {"text": "Tests written."}))
        self.tick()
        self.tick()
        authors = [(m["author"], tuple(m["to"]), m["kind"]) for m in self.github.messages()]
        self.assertIn(("claude-worker", ("claude",), "result"), authors)
        self.assertIn(("claude", ("claude-worker",), "command"), authors)
        # the result went back to the director identity, which got exactly one continuation job
        self.assertEqual([p["agent"] for _, p in self.payloads()], ["claude", "claude-worker", "claude"])
        self.assertEqual(self.payloads()[2][1]["agent_config"]["model"], "opus")

    def problem(self, **changes):
        env = dict(self.env, **changes)
        return Settings(self.store, env, self.github).problem()

    def test_the_configuration_is_valid_with_distinct_secrets(self):
        self.assertIsNone(self.problem())

    def test_a_worker_only_identity_configured_as_director_is_a_configuration_problem(self):
        problem = self.problem(FORGE_AGENT_DIRECTOR="claude-worker")
        self.assertIn("director role", problem)
        self.assertEqual(self.tick(dict(self.env, FORGE_AGENT_DIRECTOR="claude-worker"))["skipped"], problem)

    def test_identical_secrets_between_identities_are_rejected_without_printing_them(self):
        for left, right in (("CLAUDE", "CLAUDE_WORKER"), ("CLAUDE", "CODEX"), ("CLAUDE_WORKER", "CODEX")):
            with self.subTest(pair=(left, right)):
                env = dict(self.env, **{"FORGE_AGENT_SECRET_" + right: self.env["FORGE_AGENT_SECRET_" + left]})
                problem = Settings(self.store, env, self.github).problem()
                self.assertIn("own secret", problem)
                self.assertIn("FORGE_AGENT_SECRET_" + left, problem)
                self.assertIn("FORGE_AGENT_SECRET_" + right, problem)
                for secret in env.values():
                    self.assertNotIn(secret, problem)

    def test_the_director_cannot_delegate_to_itself_even_through_an_alias(self):
        self.owner()
        self.tick()
        self.work(lambda job: ("succeeded", {"text": director_reply("go", ("claude-opus", "Do it yourself"))}))
        self.tick()
        self.assertEqual([p["agent"] for _, p in self.payloads()], ["claude"])  # nothing was queued
        self.assertTrue(any("self-delegation" in m["text"] for m in self.github.messages()))

    def test_without_the_worker_secret_the_sonnet_identity_is_disabled(self):
        env = {k: v for k, v in self.env.items() if k != "FORGE_AGENT_SECRET_CLAUDE_WORKER"}
        self.assertNotIn("claude-worker", usable_agents(env))
        self.owner()
        self.tick(env)
        self.work(lambda job: ("succeeded", {"text": director_reply("go", ("claude-worker", "x"))}))
        self.tick(env)
        self.assertEqual([p["agent"] for _, p in self.payloads()], ["claude"])

    def test_a_worker_job_queued_without_an_identity_is_published_as_its_linked_worker(self):
        # Grok's low finding on 908d2ae: a claude-worker job whose payload lacks ``agent`` (as 13771cd's manual
        # dispatch queued it) must be published by the autonomous loop too, as publish-result already does.
        self.owner()
        self.tick()
        self.work(lambda job: ("succeeded", {"text": director_reply("go", ("claude-worker", "Write the tests"))}))
        self.tick()
        with self.store.db() as db:
            db.execute("UPDATE jobs SET payload = json_remove(payload, '$.agent', '$.provider') "
                       "WHERE json_extract(payload, '$.agent') = 'claude-worker'")
        self.work(lambda job: ("succeeded", {"text": "Tests written."}))
        for _ in range(3):
            self.tick()
        authors = [(m["author"], tuple(m["to"]), m["kind"]) for m in self.github.messages()]
        self.assertEqual(authors.count(("claude-worker", ("claude",), "result")), 1)
        with self.store.db() as db:
            states = dict(db.execute("SELECT agent, state FROM agent_job_links WHERE agent = 'claude-worker'").fetchall())
            failed = db.execute("SELECT COUNT(*) FROM agent_job_links WHERE state = 'publish_failed'").fetchone()[0]
        self.assertEqual((states, failed), ({"claude-worker": "published"}, 0))

    def test_jobs_queued_before_the_split_are_recovered_once_without_duplicates(self):
        self.owner()
        self.tick()
        with self.store.db() as db:  # what an older controller queued: no identity fields in the payload
            db.execute("UPDATE jobs SET payload = json_remove(payload, '$.agent', '$.provider')")
        self.assertEqual(identity_of({"type": "profile:agent.claude", "payload": self.payloads()[0][1]}), "claude")
        self.work(lambda job: ("succeeded", {"text": director_reply("go", ("claude-worker", "Write the tests"))}))
        for _ in range(3):  # repeated passes (a restart, an expired lease) must not publish or queue twice
            self.tick()
        self.work(lambda job: ("succeeded", {"text": "ok"}))
        for _ in range(3):
            self.tick()
        self.work(lambda job: ("succeeded", {"text": director_reply("all done")}))  # director's final summary
        for _ in range(3):
            self.tick()
        messages = [(m["id"], m["author"], m["kind"]) for m in self.github.messages()]
        self.assertEqual(len(messages), len(set(messages)))
        self.assertEqual(sum(1 for _, a, k in messages if (a, k) == ("claude", "result")), 2)  # first plan + final summary
        self.assertEqual(sum(1 for _, a, k in messages if (a, k) == ("claude-worker", "result")), 1)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(DISTINCT job_id), COUNT(*) FROM agent_job_links").fetchone()[:], (3, 3))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_job_links WHERE state != 'published'").fetchone()[0], 0)

    def test_legacy_ids_are_unchanged_for_the_old_agents(self):
        from multi_agent_job_bridge import job_id_for
        import hashlib
        self.assertEqual(job_id_for("message-1", "claude"), hashlib.sha256(b"message-1:claude").hexdigest()[:32])
        self.assertNotEqual(job_id_for("message-1", "claude"), job_id_for("message-1", "claude-worker"))


if __name__ == "__main__":
    unittest.main()
