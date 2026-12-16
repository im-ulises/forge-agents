import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests.test_autonomy import fa, plan


class SupervisorCheckoutTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / "checkout"
        self.source.mkdir()
        self.git("init", "--template=")
        self.git("-c", "user.name=Forge Fixture", "-c", "user.email=fixture@example.test",
                 "commit", "--allow-empty", "-m", "source")
        self.git("remote", "add", "origin", "https://github.com/Fixture/Private.git")
        self.plan = dict(plan(source=str(self.source)), repository="fixture/private")
        self.digest = fa.dw.digest(self.plan)
        self.policy = {"projects": {"fixture": {"source": str(self.source),
                                                 "run_root": str(self.source.parent / "runs"),
                                                 "approved_plan_hashes": [self.digest]}}}

    def git(self, *args):
        return subprocess.check_output(
            ["/usr/bin/git", *args], cwd=self.source, stderr=subprocess.DEVNULL, text=True,
            env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
        ).strip()

    def observe(self):
        return fa.observe_checkout(self.policy, "fixture", self.plan, self.digest)

    def test_cli_observes_git_and_outputs_only_receipt_fields(self):
        policy_file = self.source.parent / "policy.json"
        fa.write_private_json(policy_file, self.policy)
        plan_file = self.source.parent / "plan.json"
        plan_file.write_text(json.dumps(self.plan))
        with patch.dict(os.environ, {"GIT_DIR": "/bogus", "GIT_WORK_TREE": "/bogus"}):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = fa.main(["checkout-observe", "--policy", str(policy_file),
                                "--project", "fixture", "--plan", str(plan_file)])
        self.assertEqual(code, fa.EXIT_OK)
        result = json.loads(out.getvalue())
        self.assertGreater(result.pop("observed_at"), 0)
        self.assertEqual(result, {"project": "fixture", "plan_hash": self.digest,
                                  "repository": "fixture/private", "head": self.git("rev-parse", "HEAD")})

    def test_rejects_different_ambiguous_or_malformed_remote(self):
        for url in ("https://github.com/fixture/other.git", "https://example.test/fixture/private.git",
                    "https://credential@github.com/fixture/private.git",
                    "https://github.com/fixture/private.git?token=secret", "file:///fixture/private"):
            with self.subTest(url=url):
                self.git("remote", "set-url", "origin", url)
                with self.assertRaisesRegex(fa.Refused, "remoto origin"):
                    self.observe()
        self.git("remote", "set-url", "origin", "git@github.com:fixture/private.git")
        self.assertEqual(self.observe()["repository"], "fixture/private")
        self.git("remote", "set-url", "--add", "origin", "https://github.com/fixture/private")
        with self.assertRaisesRegex(fa.Refused, "remoto origin"):
            self.observe()

    def test_missing_commit_cannot_trigger_a_promisor_fetch(self):
        backup = self.source.parent / "backup"
        self.git("clone", "--quiet", "--bare", str(self.source), str(backup))
        self.git("remote", "add", "backup", backup.as_uri())
        self.git("config", "remote.backup.promisor", "true")
        head = self.git("rev-parse", "HEAD")
        obj = self.source / ".git" / "objects" / head[:2] / head[2:]
        obj.unlink()
        with self.assertRaises(fa.Refused):
            self.observe()
        self.assertFalse(obj.exists())

    def test_checkout_replaced_between_probes_is_rejected(self):
        replacement = self.source.parent / "replacement"
        self.git("clone", "--quiet", str(self.source), str(replacement))
        subprocess.run(["/usr/bin/git", "-C", str(replacement), "remote", "set-url", "origin",
                        "https://github.com/fixture/private.git"], check=True)
        check_output = subprocess.check_output
        swapped = False

        def replace_after_origin(args, **kwargs):
            nonlocal swapped
            answer = check_output(args, **kwargs)
            if args[1:3] == ["remote", "get-url"] and not swapped:
                self.source.rename(self.source.parent / "previous")
                replacement.rename(self.source)
                swapped = True
            return answer

        with patch.object(subprocess, "check_output", side_effect=replace_after_origin):
            with self.assertRaisesRegex(fa.Refused, "cambió durante la observación"):
                self.observe()

    def test_rejects_checkout_subfolder_and_unapproved_plan(self):
        with self.assertRaisesRegex(fa.Refused, "no corresponde a su hash"):
            fa.observe_checkout(self.policy, "fixture", self.plan, self.digest + "bad")
        nested = self.source / "nested"
        nested.mkdir()
        self.plan["source"] = str(nested)
        self.digest = fa.dw.digest(self.plan)
        self.policy["projects"]["fixture"].update(source=str(nested), approved_plan_hashes=[self.digest])
        with self.assertRaisesRegex(fa.Refused, "raíz del checkout"):
            self.observe()
