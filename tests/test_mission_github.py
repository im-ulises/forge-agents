import base64
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import mission_github


class MissionGitHubTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.config = Path(home.name) / "app.json"
        self.config.write_text(json.dumps({
            "client_id": "Iv23fixture", "private_key": "/private/app.pem",
            "repositories": {"fixture/repo": {"installation_id": 17, "repository_id": 23}},
        }))
        self.config.chmod(0o600)

    def responses(self, scope, permissions=None, **grant):
        return [io.BytesIO(json.dumps(item).encode()) for item in (
            {"token": "ghs_fixture_read_only_credential", "permissions": permissions or mission_github.PERMISSIONS,
             "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), **grant},
            scope,
        )]

    def test_accepts_stateless_installation_token(self):
        token = "ghs_17_" + ".".join(["a" * 200] * 3)
        with patch.object(mission_github, "jwt", return_value="signed"), patch.object(mission_github, "build_opener") as opener:
            opener.return_value.open.side_effect = self.responses(
                {"total_count": 1, "repositories": [{"id": 23, "full_name": "fixture/repo"}]}, token=token)
            self.assertEqual(mission_github.read_env(self.config, "fixture/repo")["GH_TOKEN"], token)

    def test_revokes_tokens_for_another_repository_or_invalid_expiration(self):
        with patch.object(mission_github, "jwt", return_value="signed"), patch.object(mission_github, "build_opener") as opener:
            call = opener.return_value.open
            for scope, overrides, error in (
                ({"total_count": 1, "repositories": [{"id": 24, "full_name": "fixture/other"}]}, {}, "scope"),
                ({}, {"expires_at": "2036-01-01T00:00:00Z"}, "one-hour lifetime"),
            ):
                call.reset_mock()
                grant, repositories = self.responses(scope, **overrides)
                call.side_effect = [grant, repositories, io.BytesIO()] if not overrides else [grant, io.BytesIO()]
                with self.assertRaisesRegex(ValueError, error):
                    mission_github.read_env(self.config, "fixture/repo")
                revoked = call.call_args.args[0]
                self.assertEqual(revoked.get_method(), "DELETE")
                self.assertEqual(revoked.full_url, "https://api.github.com/installation/token")

    def test_revokes_an_issued_token_if_scope_verification_is_interrupted(self):
        grant, _ = self.responses({})
        with patch.object(mission_github, "jwt", return_value="signed"), patch.object(mission_github, "build_opener") as opener:
            call = opener.return_value.open
            call.side_effect = [grant, SystemExit(143), io.BytesIO()]
            with self.assertRaises(SystemExit):
                mission_github.read_env(self.config, "fixture/repo")
            self.assertEqual(call.call_args.args[0].get_method(), "DELETE")

    def test_only_expected_repository_and_read_permissions_are_requested(self):
        with patch.object(mission_github, "jwt", return_value="synthetic-jwt"), patch.object(mission_github, "build_opener") as opener:
            call = opener.return_value.open
            call.side_effect = self.responses({"total_count": 1, "repositories": [{"id": 23, "full_name": "Fixture/Repo"}]})
            env = mission_github.read_env(self.config, "fixture/repo")
            self.assertEqual(env["GH_REPO"], "github.com/fixture/repo")
            self.assertEqual(env["GIT_CONFIG_VALUE_1"], "!gh auth git-credential")
            first, second = [item.args[0] for item in call.call_args_list]
            self.assertEqual(json.loads(first.data), {"repository_ids": [23], "permissions": mission_github.PERMISSIONS})
            self.assertEqual(second.full_url, "https://api.github.com/installation/repositories?per_page=2")
            self.assertEqual(second.get_header("Authorization"), "Bearer " + env["GH_TOKEN"])

    def test_write_or_broader_repository_scope_stops_before_exposing_token(self):
        with patch.object(mission_github, "jwt", return_value="synthetic-jwt"), patch.object(mission_github, "build_opener") as opener:
            for permissions in (mission_github.PERMISSIONS, {**mission_github.PERMISSIONS, "contents": "write"}):
                grant, repositories = self.responses({"total_count": 2, "repositories": []}, permissions)
                calls = [grant, repositories] if permissions == mission_github.PERMISSIONS else [grant]
                opener.return_value.open.side_effect = calls + [io.BytesIO()]
                with self.assertRaises(ValueError):
                    mission_github.read_env(self.config, "fixture/repo")

    def test_publisher_requests_only_its_repository_and_exact_permissions(self):
        with patch.object(mission_github, "jwt", return_value="synthetic-jwt"), patch.object(mission_github, "build_opener") as opener:
            call = opener.return_value.open
            call.side_effect = self.responses(
                {"total_count": 1, "repositories": [{"id": 23, "full_name": "fixture/repo"}]},
                mission_github.WRITE_PERMISSIONS,
            )
            env = mission_github.publication_env(self.config, "fixture/repo")
            request = call.call_args_list[0].args[0]
            self.assertEqual(json.loads(request.data), {
                "repository_ids": [23], "permissions": {"contents": "write", "pull_requests": "write"},
            })
            self.assertEqual(env["GH_REPO"], "github.com/fixture/repo")
            self.assertEqual(env["GIT_CONFIG_VALUE_1"], "!/usr/bin/gh auth git-credential")

    def test_historical_write_opt_in_has_no_effect_on_worker_token(self):
        config = json.loads(self.config.read_text())
        config["repositories"]["fixture/repo"]["codex_write"] = True
        self.config.write_text(json.dumps(config))
        with patch.object(mission_github, "jwt", return_value="synthetic-jwt"), patch.object(mission_github, "build_opener") as opener:
            call = opener.return_value.open
            call.side_effect = self.responses({"total_count": 1, "repositories": [{"id": 23, "full_name": "fixture/repo"}]})
            mission_github.read_env(self.config, "fixture/repo")
            self.assertEqual(json.loads(call.call_args_list[0].args[0].data)["permissions"], mission_github.PERMISSIONS)
            self.assertEqual(mission_github.publication_env(self.config, "fixture/other"), {})
            self.assertEqual(call.call_count, 2)

    def test_write_grant_with_unexpected_permissions_fails_closed(self):
        config = json.loads(self.config.read_text())
        config["repositories"]["fixture/repo"]["codex_write"] = True
        self.config.write_text(json.dumps(config))
        with patch.object(mission_github, "jwt", return_value="synthetic-jwt"), patch.object(mission_github, "build_opener") as opener:
            for granted in (
                mission_github.PERMISSIONS,  # read-only token cannot satisfy write
                {**mission_github.WRITE_PERMISSIONS, "administration": "write"},  # excessive scope
                {**mission_github.WRITE_PERMISSIONS, "issues": "write"},
            ):
                grant, _ = self.responses({}, granted)
                opener.return_value.open.side_effect = [grant, io.BytesIO()]
                with self.subTest(granted=granted), self.assertRaisesRegex(ValueError, "unexpected token permissions"):
                    mission_github.publication_env(self.config, "fixture/repo")

    def test_pull_api_reads_complete_large_responses(self):
        pull = {"number": 42, "body": "x" * 100_000}
        with patch.object(mission_github, "build_opener") as opener:
            for path, response in (("/repos/fixture/repo/pulls?per_page=2", [pull, pull]),
                                   ("/repos/fixture/repo/pulls/42", pull)):
                opener.return_value.open.return_value = io.BytesIO(json.dumps(response).encode())
                self.assertEqual(mission_github.repository_api("fixture-token", path), response)
            opener.return_value.open.return_value = io.BytesIO(b"x" * 4_000_001)
            with self.assertRaisesRegex(ValueError, "confirmó"):
                mission_github.repository_api("fixture-token", "/repos/fixture/repo/pulls/42")

    def test_missing_binding_and_public_config(self):
        with patch.object(mission_github, "jwt") as signer:
            self.assertEqual(mission_github.read_env(self.config, "fixture/other"), {})
            signer.assert_not_called()
        self.config.chmod(0o644)
        with self.assertRaises(ValueError):
            mission_github.read_env(self.config, "fixture/repo")

    def test_jwt_signature_verifies_with_generated_fixture_key(self):
        root = self.config.parent
        key, public, signature = [root / name for name in ("key.pem", "public.pem", "signature")]
        subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(key)],
                       check=True, capture_output=True)
        key.chmod(0o600)
        subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(public)],
                       check=True, capture_output=True)
        header, claims, proof = mission_github.jwt("Iv23fixture", key).split(".")
        signature.write_bytes(base64.urlsafe_b64decode(proof + "=" * (-len(proof) % 4)))
        signed = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(public), "-signature", str(signature)],
                                input=f"{header}.{claims}".encode(), capture_output=True)
        self.assertEqual(signed.returncode, 0, signed.stderr)
