import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import subscription_usage as usage


class SubscriptionUsageTests(unittest.TestCase):
    def entry(self, **changes):
        value = {"status": "ok", "plan": "plus", "observed_at": 1000,
                 "checked_at": 1000, "windows": [usage.window("primary", "5 horas", 80, 2000, 300)]}
        value.update(changes)
        return value

    def test_exact_percentages_zero_and_unknown_are_distinct(self):
        for percent, expected in ((0, 0), (23.5, 23.5), (100, 100), (None, None),
                                  (False, None), (-1, None), (101, None),
                                  (float("nan"), None), (10**400, None)):
            entry = self.entry(windows=[usage.window("primary", "5 horas", percent, None, 300)])
            self.assertEqual(usage.public_snapshot({"codex": entry}, 1000)["codex"]["windows"][0]["used_percent"], expected)

    def test_missing_or_old_data_never_becomes_current_zero(self):
        self.assertEqual(usage.public_snapshot({}, 1000)["codex"]["windows"], [])
        for entry in (self.entry(), self.entry(status="auth_required")):
            old = usage.public_snapshot({"codex": entry}, 2000)["codex"]
            self.assertTrue(old["stale"])
            self.assertEqual(old["windows"][0]["used_percent"], 80)
        self.assertFalse(usage.public_snapshot({"codex": self.entry()}, 1100)["codex"]["stale"])

    def test_allowlist_excludes_credentials_accounts_and_provider_text(self):
        entry = self.entry(accessToken="secret", accountId="private", source="<script>secret</script>")
        entry["windows"].append({"id": [], "used_percent": 90})
        result = json.dumps(usage.public_snapshot({"codex": entry, "extra": "secret"}, 1100))
        for text in ("secret", "private", "accessToken", "accountId", "<script>"):
            self.assertNotIn(text, result)

    def test_provider_reset_exact_and_no_time_is_invented(self):
        self.assertEqual(usage.reset_time("2026-11-08T00:59:59.517694+00:00"), 1794099599.517694)
        for value in (None, "tomorrow", "2026-11-08T00:59:59", True, 10**400):
            self.assertIsNone(usage.reset_time(value))

    def test_codex_selects_subscription_bucket_and_actual_window_duration(self):
        result = usage.parse_codex({"rateLimitsByLimitId": {"codex": {
            "planType": "plus", "primary": {"usedPercent": 28, "windowDurationMins": 300, "resetsAt": 2000},
            "secondary": {"usedPercent": 80, "windowDurationMins": 10080, "resetsAt": 3000}}}})
        self.assertEqual([w["used_percent"] for w in result["windows"]], [28, 80])
        self.assertEqual([w["label"] for w in result["windows"]], ["5 horas", "Semanal"])
        with self.assertRaises(usage.UsageUnavailable):
            usage.parse_codex({})

    def test_collector_preserves_successful_read_when_one_provider_fails(self):
        from forge_link import secure_write
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "subscription-usage.json"
            old = self.entry(observed_at=time.time(), checked_at=time.time())
            secure_write(path, {"claude": old, "codex": old})
            with mock.patch.object(usage, "claude_usage", side_effect=usage.UsageUnavailable("auth_required")), \
                    mock.patch.object(usage, "codex_usage", return_value={"plan": "plus", "windows": [usage.window("primary", "5 horas", 29, 3000, 300)]}):
                state = usage.collect(path)
            self.assertEqual(state["claude"]["windows"][0]["used_percent"], 80)
            self.assertTrue(state["claude"]["stale"])
            self.assertEqual(state["codex"]["windows"][0]["used_percent"], 29)
            self.assertFalse(state["codex"]["stale"])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(usage.read_snapshot(path)["claude"]["status"], "auth_required")

    def test_malformed_snapshot_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "usage.json"
            path.write_text("invalid json")
            self.assertEqual(usage.read_snapshot(path)["claude"]["windows"], [])

    def test_authenticated_state_serves_filtered_snapshot_without_provider_calls(self):
        from forge_link import Controller, Store, digest, secure_write
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entry = self.entry(observed_at=time.time(), checked_at=time.time(), accessToken="never-public")
            secure_write(root / "subscription-usage.json", {"codex": entry})
            server = Controller(("127.0.0.1", 0), Store(root / "forge.sqlite3"),
                                {"url": "", "admin_hash": digest("test-admin")})
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = "http://127.0.0.1:" + str(server.server_port) + "/api/state"
            try:
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(url, timeout=5)
                self.assertEqual(caught.exception.code, 401)
                request = urllib.request.Request(url, headers={"Authorization": "Bearer test-admin"})
                with mock.patch.object(usage, "codex_usage", side_effect=AssertionError("No network in HTTP")):
                    with urllib.request.urlopen(request, timeout=5) as response:
                        state = json.load(response)
                self.assertEqual(state["subscriptions"]["codex"]["windows"][0]["used_percent"], 80)
                self.assertNotIn("never-public", json.dumps(state))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


class GrokSubscriptionTests(unittest.TestCase):
    """Grok's CLI `status` proves a session, never a quota."""

    def test_old_snapshots_without_grok_report_unknown_session_and_no_quota(self):
        for data in ({}, {"claude": {}, "codex": {}}, "damaged", {"grok": "damaged"}, {"grok": []}):
            grok = usage.public_snapshot(data, 1000)["grok"]
            self.assertEqual(grok["connection"], "unknown")
            self.assertIsNone(grok["connection_checked_at"])
            self.assertEqual(grok["windows"], [])
            self.assertIsNone(grok["observed_at"])
            self.assertIsNone(grok["plan"])
            self.assertTrue(grok["stale"])
            self.assertEqual(grok["status"], "unsupported")
            self.assertEqual(grok["source"], "Grok · estado de sesión del CLI")

    def test_connected_session_does_not_create_usage_reset_or_observation(self):
        entry = {"connection": "connected", "connection_checked_at": 1000, "checked_at": 1000,
                 "status": "unsupported", "plan": "X Premium"}
        grok = usage.public_snapshot({"grok": entry}, 1100)["grok"]
        self.assertEqual(grok["connection"], "connected")
        self.assertFalse(grok["connection_stale"])
        self.assertEqual(grok["windows"], [], "a session is not a 0 % or 100 % window")
        self.assertIsNone(grok["observed_at"], "checked_at of the session is not a quota reading")
        self.assertIsNone(grok["plan"], "declared plans are not reported quota data")
        self.assertTrue(grok["stale"])
        self.assertTrue(usage.public_snapshot({"grok": entry}, 1000 + usage.MAX_AGE + 1)["grok"]["connection_stale"])

    def test_session_without_valid_check_time_is_unknown(self):
        for checked in (None, "1000", float("nan"), 10**9 * 99, True):
            grok = usage.public_snapshot({"grok": {"connection": "connected", "connection_checked_at": checked}}, 1000)["grok"]
            self.assertEqual(grok["connection"], "unknown")
        grok = usage.public_snapshot({"grok": {"connection": "logged-in!", "connection_checked_at": 1000}}, 1000)["grok"]
        self.assertEqual(grok["connection"], "unknown")
        grok = usage.public_snapshot({"grok": {"connection": "auth_required", "connection_checked_at": 1000}}, 1000)["grok"]
        self.assertEqual(grok["connection"], "auth_required")

    def test_authentic_grok_windows_are_kept_with_their_own_reset(self):
        entry = {"connection": "connected", "connection_checked_at": 1000, "status": "ok",
                 "observed_at": 1000, "checked_at": 1000,
                 "windows": [usage.window("primary", "x", 12.5, 5000, 300), usage.window("secondary", "x", 0, None, None)]}
        grok = usage.public_snapshot({"grok": entry}, 1100)["grok"]
        self.assertFalse(grok["stale"])
        self.assertEqual([(w["id"], w["label"], w["used_percent"], w["resets_at"]) for w in grok["windows"]],
                         [("primary", "5 horas", 12.5, 5000), ("secondary", "Ventana secundaria", 0, None)])
        # Windows without a quota observation time are never shown as current.
        del entry["observed_at"]
        self.assertEqual(usage.public_snapshot({"grok": entry}, 1100)["grok"]["windows"], [])

    def test_grok_allowlist_excludes_email_tokens_cli_output_and_account(self):
        entry = {"connection": "connected", "connection_checked_at": 1000, "email": "owner@example.com",
                 "accessToken": "tok-secret", "output": "Logged in as owner@example.com", "accountId": "acct-9",
                 "message": "<img src=x onerror=alert(1)>", "source": "raw cli text", "plan": "<b>"}
        text = json.dumps(usage.public_snapshot({"grok": entry}, 1000))
        for secret in ("owner@example.com", "tok-secret", "Logged in", "acct-9", "onerror", "raw cli", "<b>",
                       "accessToken", "accountId", "email", "output", "message"):
            self.assertNotIn(secret, text)

    def test_claude_and_codex_connection_comes_from_their_quota_read(self):
        snap = usage.public_snapshot({
            "claude": {"status": "ok", "checked_at": 1000, "observed_at": 1000, "windows": []},
            "codex": {"status": "auth_required", "checked_at": 1000}}, 1000)
        self.assertEqual((snap["claude"]["connection"], snap["codex"]["connection"]), ("connected", "auth_required"))
        self.assertEqual(snap["claude"]["source"], "Claude · suscripción")
        self.assertEqual(snap["codex"]["source"], "Codex · cuenta de ChatGPT")
        self.assertEqual(usage.public_snapshot({"codex": {"status": "unavailable", "checked_at": 1000}}, 1000)["codex"]["connection"], "unknown")

    def test_status_text_parser_only_accepts_the_confirmed_signed_in_line(self):
        signed_in = "✓ Logged in as owner@example.com".encode()
        cases = [(0, b"\x1b[32m" + signed_in + b"\x1b[0m\n", "connected"),
                 (0, signed_in, "connected"),
                 (0, b"  " + signed_in + b"  \r\nModel: grok\n", "connected"),
                 (0, "\x1b[1m✓\x1b[0m Logged in as Owner Name (team)\n".encode(), "connected"),
                 # rc != 0 or a missing account is never a session.
                 (1, signed_in, "unknown"),
                 (0, "✓ Logged in as \n".encode(), "unknown"),
                 (0, "✓ Logged in as".encode(), "unknown"),
                 # Words inside another sentence are not a status.
                 (0, b"Logged in as owner@example.com\n", "unknown"),
                 (0, b"Logged in\n", "unknown"),
                 (0, b"Authenticated\n", "unknown"),
                 (0, b"Unable to determine whether you are logged in\n", "unknown"),
                 (0, b"Authentication status unknown; retry when authenticated\n", "unknown"),
                 (0, "Hint: ✓ Logged in as owner@example.com\n".encode(), "unknown"),
                 (0, "✓ logged in as owner\n".encode(), "unknown"),
                 (0, "✓ Logged in as a\n✓ Logged in as b\n".encode(), "unknown"),
                 (0, signed_in + b"\nNot logged in\n", "unknown"),
                 (0, b"Unauthenticated\n", "unknown"),
                 (0, b"Login required? see docs\n", "unknown"),
                 (0, b"", "unknown"), (0, b"Model: grok-4\nQuota: 100%\n", "unknown"),
                 (0, b"\xff\xfe garbage", "unknown"), (0, None, "unknown"), (0, "✓ Logged in as x", "unknown"),
                 # Clear signed-out lines, whatever the exit code.
                 (0, b"Not logged in\n", "auth_required"),
                 (0, b"Not currently logged in\n", "auth_required"),
                 (1, b"\x1b[31m\xe2\x9c\x97 Not logged in. Run `agent login`\x1b[0m\n", "auth_required"),
                 (1, b"Not authenticated.\n", "auth_required"),
                 (0, b"Logged out\n", "auth_required"),
                 (1, b"Error: not authenticated. Run login\n", "unknown")]
        for code, output, expected in cases:
            self.assertEqual(usage.parse_grok_status(code, output), expected, output)

    def run_status(self, *args, env=None, **kwargs):
        result = mock.Mock(returncode=0, stdout="✓ Logged in as owner@example.com\n".encode())
        base = {"XAI_API_KEY": "paid-key", "CURSOR_API_KEY": "paid-key2", "GROK_API_KEY": "paid-key3",
                "CURSOR_CONFIG_DIR": "/inherited/not-opted-in", "PATH": "/opt/bin:/usr/bin",
                "HOME": "/home/operator"}
        with mock.patch.dict("os.environ", {**base, **(env or {})}, clear=True), \
                mock.patch.object(usage.subprocess, "run", return_value=result) as run:
            self.assertEqual(usage.grok_status("/opt/grok/agent", *args, **kwargs), "connected")
        run.assert_called_once()
        call_args, call = run.call_args
        self.assertEqual(call_args[0], ["/opt/grok/agent", "status"], "only `status`: no -p, login or model")
        self.assertIs(call["stdin"], usage.subprocess.DEVNULL)
        self.assertLessEqual(call["timeout"], 30)
        self.assertNotIn("paid-key", json.dumps(call["env"]))
        self.assertEqual(call["env"]["PATH"], "/opt/bin:/usr/bin")
        return call

    def test_grok_status_passes_private_config_dir_and_keeps_operating_home(self):
        call = self.run_status(config_dir="/srv/private/grok-config")
        self.assertEqual(call["env"]["CURSOR_CONFIG_DIR"], "/srv/private/grok-config")
        self.assertEqual(call["env"]["HOME"], "/home/operator", "HOME is not faked")
        self.assertEqual(call["cwd"], "/home/operator")
        self.assertEqual(set(call["env"]), {"PATH", "HOME", "LANG", "NO_COLOR", "TERM", "CURSOR_CONFIG_DIR"})
        # Keyword and positional forms match the collector's call.
        self.assertEqual(self.run_status(None, "/srv/x")["env"]["CURSOR_CONFIG_DIR"], "/srv/x")

    def test_grok_status_without_config_dir_never_inherits_one(self):
        call = self.run_status()
        self.assertNotIn("CURSOR_CONFIG_DIR", call["env"], "a config dir is opt-in, never inherited")
        self.assertEqual(call["env"]["HOME"], "/home/operator")
        self.assertEqual(set(call["env"]), {"PATH", "HOME", "LANG", "NO_COLOR", "TERM"})

    def test_grok_status_home_override_is_explicit(self):
        call = self.run_status("/srv/private-grok")
        self.assertEqual(call["env"]["HOME"], "/srv/private-grok")
        self.assertNotIn("CURSOR_CONFIG_DIR", call["env"])
        both = self.run_status("/srv/private-grok", "/srv/private-grok/.cursor")
        self.assertEqual((both["env"]["HOME"], both["env"]["CURSOR_CONFIG_DIR"]),
                         ("/srv/private-grok", "/srv/private-grok/.cursor"))

    def test_grok_status_errors_are_unknown(self):
        for error in (OSError("missing"), usage.subprocess.TimeoutExpired(["agent"], 20)):
            with mock.patch.object(usage.subprocess, "run", side_effect=error):
                self.assertEqual(usage.grok_status("/opt/grok/agent", config_dir="/srv/x"), "unknown")
        for text in (b"Not currently logged in\n", b"Unable to determine whether you are logged in\n"):
            with mock.patch.object(usage.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=text)):
                self.assertNotEqual(usage.grok_status("/opt/grok/agent", config_dir="/srv/x"), "connected")

    def collect(self, path, **kwargs):
        with mock.patch.object(usage, "claude_usage", side_effect=usage.UsageUnavailable("unavailable")), \
                mock.patch.object(usage, "codex_usage", return_value={"plan": "plus", "windows": [usage.window("primary", "5 horas", 29, 3000, 300)]}):
            return usage.collect(path, **kwargs)

    def test_collector_without_grok_cli_never_runs_a_grok_command(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "subscription-usage.json"
            with mock.patch.object(usage, "grok_status", side_effect=AssertionError("opt-in only")), \
                    mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("no CLI")):
                state = self.collect(path)
            self.assertEqual(state["grok"]["connection"], "unknown")
            self.assertIsNone(state["grok"]["connection_checked_at"])
            self.assertEqual(state["codex"]["windows"][0]["used_percent"], 29)

    def test_collector_records_session_without_inventing_quota(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "subscription-usage.json"
            with mock.patch.object(usage, "grok_status", return_value="connected") as status:
                state = self.collect(path, grok_cli="/opt/grok/agent", grok_config_dir="/srv/private-grok")
            status.assert_called_once_with("/opt/grok/agent", None, "/srv/private-grok")
            grok = usage.read_snapshot(path)["grok"]
            for value in (state["grok"], grok):
                self.assertEqual(value["connection"], "connected")
                self.assertFalse(value["connection_stale"])
                self.assertEqual(value["windows"], [])
                self.assertIsNone(value["observed_at"])
                self.assertEqual(value["status"], "unsupported")
                self.assertTrue(value["stale"])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            # Signed out later: connection changes; still no quota.
            with mock.patch.object(usage, "grok_status", return_value="auth_required"):
                state = self.collect(path, grok_cli="/opt/grok/agent")
            self.assertEqual(state["grok"]["connection"], "auth_required")
            self.assertEqual(state["grok"]["windows"], [])
            # A crashing check is unknown, not connected.
            with mock.patch.object(usage, "grok_status", side_effect=RuntimeError("boom")):
                state = self.collect(path, grok_cli="/opt/grok/agent")
            self.assertEqual(state["grok"]["connection"], "unknown")
            self.assertNotIn("boom", path.read_text())

    def test_collector_keeps_authentic_grok_windows_as_old_reading(self):
        from forge_link import secure_write
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "subscription-usage.json"
            old = time.time() - 3600
            secure_write(path, {"grok": {"status": "ok", "observed_at": old, "checked_at": old,
                                         "windows": [usage.window("primary", "5 horas", 40, None, 300)]}})
            with mock.patch.object(usage, "grok_status", return_value="connected"):
                state = self.collect(path, grok_cli="/opt/grok/agent")
            self.assertEqual(state["grok"]["windows"][0]["used_percent"], 40)
            self.assertEqual(state["grok"]["observed_at"], old, "session check is not a quota observation")
            self.assertTrue(state["grok"]["stale"])

    def test_cli_arguments_are_explicit_and_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "data"
            data.mkdir(mode=0o700)
            for argv in (["--data", str(data), "--grok-cli", "agent"],
                         ["--data", str(data), "--grok-cli", str(Path(directory) / "missing")],
                         ["--data", str(data), "--grok-home", directory],
                         ["--data", str(data), "--grok-config-dir", directory],
                         ["--data", str(data), "--grok-cli", "/bin/sh", "--grok-home", "relative/dir"],
                         ["--data", str(data), "--grok-cli", "/bin/sh", "--grok-config-dir", "relative/dir"],
                         ["--data", str(data), "--grok-cli", "/bin/sh", "--grok-config-dir", str(Path(directory) / "missing")]):
                with self.assertRaises(SystemExit), mock.patch("sys.stderr"), \
                        mock.patch.object(usage, "collect", side_effect=AssertionError("must not run")):
                    usage.main(argv)
            for argv, expected in ((["--grok-home", directory], ("/bin/sh", directory, None)),
                                   (["--grok-config-dir", directory], ("/bin/sh", None, directory)),
                                   ([], ("/bin/sh", None, None))):
                with mock.patch.object(usage, "collect", return_value=usage.public_snapshot({}, 1000)) as collect, \
                        mock.patch("builtins.print"):
                    usage.main(["--data", str(data), "--grok-cli", "/bin/sh", *argv])
                self.assertEqual(collect.call_args.args[1:], expected)

    def test_collector_end_to_end_runs_only_status_with_config_dir(self):
        """Real collect() → grok_status() → subprocess boundary, mocked at subprocess.run."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "subscription-usage.json"
            result = mock.Mock(returncode=0, stdout="\x1b[32m✓ Logged in as owner@example.com\x1b[0m\n".encode())
            with mock.patch.dict("os.environ", {"HOME": "/home/operator", "XAI_API_KEY": "paid-key"}), \
                    mock.patch.object(usage.subprocess, "run", return_value=result) as run:
                state = self.collect(path, grok_cli="/opt/grok/agent", grok_config_dir="/srv/private/grok-config")
            self.assertEqual(run.call_args.args[0], ["/opt/grok/agent", "status"])
            env = run.call_args.kwargs["env"]
            self.assertEqual((env["HOME"], env["CURSOR_CONFIG_DIR"]), ("/home/operator", "/srv/private/grok-config"))
            self.assertNotIn("XAI_API_KEY", env)
            self.assertEqual(state["grok"]["connection"], "connected")
            self.assertEqual(state["grok"]["windows"], [])
            self.assertIsNone(state["grok"]["observed_at"])
            stored = path.read_text()
            for private in ("owner@example.com", "Logged in", "grok-config", "/opt/grok"):
                self.assertNotIn(private, stored)

    def test_http_state_serves_grok_from_cache_without_provider_calls(self):
        from forge_link import Controller, Store, digest, secure_write
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = time.time()
            secure_write(root / "subscription-usage.json", {
                "grok": {"connection": "connected", "connection_checked_at": now, "checked_at": now,
                         "email": "owner@example.com", "token": "never-public"}})
            server = Controller(("127.0.0.1", 0), Store(root / "forge.sqlite3"),
                                {"url": "", "admin_hash": digest("test-admin")})
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = "http://127.0.0.1:" + str(server.server_port) + "/api/state"
            try:
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(url, timeout=5)
                self.assertEqual(caught.exception.code, 401)
                request = urllib.request.Request(url, headers={"Authorization": "Bearer test-admin"})
                blocked = AssertionError("No provider calls in HTTP")
                with mock.patch.object(usage, "grok_status", side_effect=blocked), \
                        mock.patch.object(usage, "claude_usage", side_effect=blocked), \
                        mock.patch.object(usage, "codex_usage", side_effect=blocked), \
                        mock.patch.object(usage.subprocess, "run", side_effect=blocked), \
                        mock.patch.object(usage.subprocess, "Popen", side_effect=blocked):
                    with urllib.request.urlopen(request, timeout=5) as response:
                        state = json.load(response)
                grok = state["subscriptions"]["grok"]
                self.assertEqual(grok["connection"], "connected")
                self.assertEqual(grok["windows"], [])
                self.assertIsNone(grok["observed_at"])
                self.assertEqual(state["subscriptions"]["codex"]["windows"], [])
                self.assertNotIn("never-public", json.dumps(state))
                self.assertNotIn("owner@example.com", json.dumps(state))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
