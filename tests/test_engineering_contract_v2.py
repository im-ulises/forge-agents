"""Engineering role contract v2: Opus directs, Sonnet executes, Haiku assists (read-only), Codex reviews.

v1 stays valid for what was already accepted. The contract names actors; it never authorizes anything.
"""
import copy
import unittest

import missions
from missions import AuthorityError, check_engineering_roles
from tests.test_autonomy import Base, plan, role


def v2_roles():
    return {"version": 2,
            "director": {"identity": "claude", "provider": "claude", "model": "opus"},
            "executor": {"identity": "claude-worker", "provider": "claude", "model": "sonnet"},
            "auxiliary": {"identity": "claude-aux", "provider": "claude", "model": "haiku",
                          "access": "read_only"},
            "reviewer": {"identity": "codex-review", "provider": "codex", "access": "read_only"}}


def v2_plan():
    candidate = plan()
    candidate["engineering_roles"] = v2_roles()
    for block in candidate["blocks"]:
        profile = block["profiles"][0]
        profile["developer"] = dict(role("claude-worker", "claude"), model="sonnet")
        profile["reviewer"] = role("codex-review", "codex")
    candidate["integration"]["reviewer"] = role("codex-review", "codex")
    return candidate


def v1_plan():
    candidate = plan()
    candidate["engineering_roles"] = {"version": 1, "director": {
        "identity": "director", "provider": "claude", "model": "opus"}}
    for block in candidate["blocks"]:
        block["profiles"][0]["developer"]["provider"] = "codex"
    return candidate


class ContractV2Tests(unittest.TestCase):
    def rejected(self, mutate, fragment=None):
        candidate = v2_plan()
        mutate(candidate)
        with self.assertRaises(AuthorityError) as caught:
            check_engineering_roles(candidate)
        self.assertEqual(caught.exception.status, 400)
        if fragment:
            self.assertIn(fragment, str(caught.exception))

    def test_the_complete_contract_is_accepted_and_the_historical_one_still_is(self):
        check_engineering_roles(v2_plan())
        check_engineering_roles(v1_plan())
        check_engineering_roles(plan())  # no field: a legacy plan, untouched

    def test_director_must_be_claude_opus(self):
        for field, value in (("provider", "codex"), ("model", "sonnet"), ("model", "haiku"), ("model", "gpt-5")):
            with self.subTest(field=field, value=value):
                self.rejected(lambda c, f=field, v=value: c["engineering_roles"]["director"].update({f: v}))

    def test_executor_must_be_claude_sonnet_and_the_only_implementer(self):
        for field, value in (("provider", "codex"), ("model", "opus"), ("model", "haiku")):
            with self.subTest(field=field, value=value):
                self.rejected(lambda c, f=field, v=value: c["engineering_roles"]["executor"].update({f: v}))
        self.rejected(lambda c: c["blocks"][0]["profiles"][0]["developer"].update(provider="codex"),
                      "ejecutor Sonnet")
        self.rejected(lambda c: c["blocks"][0]["profiles"][0]["developer"].update(identity="claude"),
                      "ejecutor Sonnet")
        self.rejected(lambda c: c["blocks"][1]["profiles"][0]["developer"].update(model="opus"),
                      "ejecutor Sonnet")

    def test_auxiliary_must_be_claude_haiku_and_read_only(self):
        for field, value in (("provider", "codex"), ("model", "sonnet"), ("access", "write"),
                             ("access", "read_write"), ("access", None)):
            with self.subTest(field=field, value=value):
                self.rejected(lambda c, f=field, v=value: c["engineering_roles"]["auxiliary"].update({f: v}))
        self.rejected(lambda c: c["engineering_roles"]["auxiliary"].pop("access"))
        self.rejected(lambda c: c["engineering_roles"]["auxiliary"].update(extra="x"))

    def test_reviewer_must_be_codex_read_only_and_the_only_reviewer(self):
        for field, value in (("provider", "claude"), ("access", "write")):
            with self.subTest(field=field, value=value):
                self.rejected(lambda c, f=field, v=value: c["engineering_roles"]["reviewer"].update({f: v}))
        self.rejected(lambda c: c["blocks"][-1]["profiles"][0]["reviewer"].update(provider="claude"),
                      "revisor Codex")
        self.rejected(lambda c: c["blocks"][-1]["profiles"][0]["reviewer"].update(identity="someone-else"),
                      "revisor Codex")
        self.rejected(lambda c: c["integration"]["reviewer"].update(provider="claude"), "integración")
        self.rejected(lambda c: c["integration"]["reviewer"].update(identity="claude-worker"), "integración")

    def test_the_four_logical_identities_must_be_distinct(self):
        for a, b in (("director", "executor"), ("director", "auxiliary"), ("director", "reviewer"),
                     ("executor", "auxiliary"), ("executor", "reviewer"), ("auxiliary", "reviewer")):
            with self.subTest(pair=(a, b)):
                def collide(candidate, a=a, b=b):
                    candidate["engineering_roles"][b]["identity"] = candidate["engineering_roles"][a]["identity"]
                self.rejected(collide)

    def test_shape_and_version_errors_are_rejections_not_crashes(self):
        for roles in ({"version": 2}, {**v2_roles(), "extra": 1}, {**v2_roles(), "version": 3},
                      {**v2_roles(), "version": True}, {**v2_roles(), "version": [2]},
                      {**v2_roles(), "version": "2"}, {**v2_roles(), "version": 0}, [], None, "v2"):
            with self.subTest(roles=roles):
                self.rejected(lambda c, r=roles: c.update(engineering_roles=copy.deepcopy(r)))
        for role_name in ("director", "executor", "auxiliary", "reviewer"):
            with self.subTest(missing=role_name):
                self.rejected(lambda c, n=role_name: c["engineering_roles"].pop(n))
            with self.subTest(not_a_dict=role_name):
                self.rejected(lambda c, n=role_name: c["engineering_roles"].update({n: "x"}))
        self.rejected(lambda c: c["engineering_roles"]["executor"].update(identity="bad identity"))


class ContractV2PersistenceTests(Base):
    def test_a_v2_mission_is_stored_but_never_authorized_for_unattended_execution(self):
        candidate = v2_plan()
        created = self.mission(p=candidate, authorize=False)
        self.assertEqual(self.row()["plan"]["engineering_roles"], candidate["engineering_roles"])
        status, body = self.admin("missions/m1/authorize", {"version": created["version"],
                                                           "plan_hash": created["plan_hash"],
                                                           "unattended": True})
        self.assertEqual(status, 409, body)
        self.assertFalse(self.row()["authorized"])
        self.assertIsNone(self.claim()["mission"])
        self.assertEqual(self.dispatch_count(), 0)

    def test_a_v1_mission_prepared_before_still_loads_and_stays_blocked(self):
        created = self.mission(p=v1_plan(), authorize=False)
        status, _ = self.admin("missions/m1/authorize", {"version": created["version"],
                                                        "plan_hash": created["plan_hash"], "unattended": True})
        self.assertEqual(status, 409)
        self.assertEqual(self.row()["plan"]["engineering_roles"]["version"], 1)

    def test_an_invalid_v2_plan_is_a_400_and_creates_nothing(self):
        self.ok(self.admin("objectives", {"id": "o1", "title": "Objetivo"}))
        candidate = v2_plan()
        candidate["engineering_roles"]["auxiliary"]["access"] = "write"
        status, _ = self.admin("missions", {"id": "bad", "objective_id": "o1", "project": "proj",
                                           "title": "Misión", "plan": candidate})
        self.assertEqual(status, 400)
        self.assertEqual(self.store.authority.status()["missions"], [])


if __name__ == "__main__":
    unittest.main()
