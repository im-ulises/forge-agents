"""Allowlisted egress for a network-namespace pool job. No provider CLI is started."""
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import unittest.mock
from contextlib import redirect_stderr
from http.client import BadStatusLine
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import egress_policy  # noqa: E402
import egress_proxy  # noqa: E402
from scripts.agent_sandbox import command  # noqa: E402


SECRET = "sk-test-secret-do-not-log"
RUNNER = SCRIPTS / "agent_runner.py"


class PolicyTests(unittest.TestCase):
    def test_exact_provider_host_only(self):
        allowed = egress_policy.allowlist("claude")
        self.assertEqual(egress_policy.destination("api.anthropic.com", 443, allowed), "api.anthropic.com")
        self.assertEqual(egress_policy.destination("API.ANTHROPIC.com.", 443, allowed), "api.anthropic.com")
        for host, port in (
            ("api.anthropic.com", 22),
            ("api.anthropic.com.evil", 443),
            ("notapi.anthropic.com", 443),
            ("evil.example", 443),
            ("127.0.0.1", 443),
            ("api.anthropic.com:443", 443),
            ("user@api.anthropic.com", 443),
        ):
            self.assertIsNone(egress_policy.destination(host, port, allowed), host)
        self.assertFalse(egress_policy.public_address("127.0.0.1"))
        self.assertFalse(egress_policy.public_address("10.1.1.1"))
        self.assertFalse(egress_policy.public_address("169.254.1.1"))
        self.assertTrue(egress_policy.public_address("1.1.1.1"))
        self.assertIn("github.com", egress_policy.allowlist("claude", github=True))
        self.assertNotIn("github.com", egress_policy.allowlist("claude", github=False))
        self.assertTrue(egress_policy.allowlist("codex"))
        self.assertTrue(egress_policy.allowlist("grok"))

    def test_dial_refuses_a_private_answer(self):
        answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with unittest.mock.patch("egress_proxy.socket.getaddrinfo", return_value=answer):
            with self.assertRaises(PermissionError):
                egress_proxy.public_dial("api.anthropic.com", 443)


class ProxyTests(unittest.TestCase):
    def test_connect_forwards_only_an_allowlisted_name_and_does_not_log_secrets(self):
        echo = socket.socket()
        echo.bind(("127.0.0.1", 0))
        echo.listen(1)
        port = echo.getsockname()[1]
        accepted = []

        def serve():
            conn, _ = echo.accept()
            accepted.append(conn.recv(64))
            conn.sendall(b"pong")
            conn.close()

        threading.Thread(target=serve, daemon=True).start()

        def dialer(host, _port):
            self.assertEqual(host, "api.anthropic.com")
            stream = socket.create_connection(("127.0.0.1", port), timeout=2)
            return stream

        proxy = egress_proxy.EgressProxy(egress_policy.allowlist("claude"), dialer=dialer)
        with tempfile.TemporaryDirectory() as folder:
            path = proxy.start(Path(folder))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            try:
                self.assertEqual(self.connect(path, "evil.example", 443, b""), "403")
                self.assertEqual(self.connect(path, "127.0.0.1", 443, b""), "403")
                self.assertEqual(self.connect(path, "api.anthropic.com", 22, b""), "403")
                status, payload = self.connect(path, "api.anthropic.com", 443, b"ping", body=True)
            finally:
                proxy.stop()
            echo.close()
        self.assertEqual(status, "200")
        self.assertEqual(payload, b"pong")
        self.assertEqual(accepted, [b"ping"])
        recorded = " ".join(f"{host}:{decision}" for host, _port, decision in proxy.events)
        self.assertNotIn(SECRET, recorded)
        self.assertIn("api.anthropic.com:allow", recorded)
        self.assertIn("evil.example:deny", recorded)

    def connect(self, path, host, port, payload, body=False):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.connect(str(path))
        request = (
            f"CONNECT {host}:{port} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Proxy-Authorization: Bearer {SECRET}\r\n\r\n"
        ).encode()
        client.sendall(request + payload)
        data = b""
        client.settimeout(2)
        while b"\r\n\r\n" not in data:
            data += client.recv(256)
        status = data.split(b" ", 2)[1].decode()
        if not body:
            client.close()
            return status
        rest = data.split(b"\r\n\r\n", 1)[1]
        while len(rest) < 4:
            rest += client.recv(64)
        client.close()
        return status, rest


@unittest.skipUnless(shutil.which("bwrap"), "bubblewrap unavailable")
class SandboxEgressTests(unittest.TestCase):
    def test_namespace_reaches_the_provider_name_and_not_the_host(self):
        echo = socket.socket()
        echo.bind(("127.0.0.1", 0))
        echo.listen(1)
        host_port = echo.getsockname()[1]
        accepted = []

        def serve():
            try:
                conn, _ = echo.accept()
            except OSError:
                return
            accepted.append(conn.recv(64))
            conn.sendall(b"pong")
            conn.close()

        threading.Thread(target=serve, daemon=True).start()

        def dialer(host, _port):
            self.assertEqual(host, "api.anthropic.com")
            return socket.create_connection(("127.0.0.1", host_port), timeout=2)

        proxy = egress_proxy.EgressProxy(egress_policy.allowlist("claude"), dialer=dialer)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            home, work, job = root / "home", root / "work", root / "job"
            (home / ".claude").mkdir(parents=True)
            work.mkdir()
            job.mkdir()
            (home / ".claude" / ".credentials.json").write_text("subscription-secret-marker")
            socket_path = proxy.start(job)
            probe = textwrap.dedent(f"""
                import json, os, socket, sys
                proxy = os.environ["HTTPS_PROXY"]
                host, port = proxy.removeprefix("http://").split(":")
                def connect(target):
                    s = socket.create_connection((host, int(port)), timeout=2)
                    s.sendall(f"CONNECT {{target}} HTTP/1.1\\r\\nProxy-Authorization: Bearer {SECRET}\\r\\n\\r\\n".encode())
                    data = b""
                    while b"\\r\\n\\r\\n" not in data:
                        data += s.recv(256)
                    status = data.split(b" ", 2)[1].decode()
                    if status == "200":
                        s.sendall(b"ping")
                        data = s.recv(16)
                    s.close()
                    return status, data
                direct = "open"
                try:
                    socket.create_connection(("127.0.0.1", {host_port}), timeout=2).close()
                except OSError:
                    direct = "blocked"
                allowed, payload = connect("api.anthropic.com:443")
                denied, _ = connect("evil.example:443")
                print(json.dumps({{"proxy": proxy, "direct": direct, "allowed": allowed,
                    "payload": payload.decode(), "denied": denied}}))
            """)
            try:
                args = command(["/usr/bin/python3", "-c", probe], provider="claude", home=home,
                               job_dir=job, workdir=work, writable=True, egress_socket=socket_path)
                self.assertIn("--unshare-net", args)
                self.assertNotIn("subscription-secret-marker", args)
                env = dict(os.environ, HOME=str(home), ANTHROPIC_API_KEY=SECRET)
                result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=15)
            finally:
                proxy.stop()
                echo.close()
        if result.returncode and result.stderr.startswith("bwrap:") and "namespace" in result.stderr:
            self.skipTest("the test host disallows user namespaces")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        report = json.loads(result.stdout)
        self.assertTrue(report["proxy"].startswith("http://127.0.0.1:"))
        self.assertEqual(report["direct"], "blocked")
        self.assertEqual(report["allowed"], "200")
        self.assertEqual(report["payload"], "pong")
        self.assertEqual(report["denied"], "403")
        self.assertEqual(accepted, [b"ping"])
        self.assertNotIn(SECRET, " ".join(str(item) for item in proxy.events))


class IsolatedRunnerTests(unittest.TestCase):
    def test_scoped_runner_keeps_raw_evidence_and_controller_files_out_of_results(self):
        import mission_github
        from scripts import agent_runner

        token = "ghs_fixture_repository_credential"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home, job, checkout = (root / name for name in ("home", "job", "checkout"))
            (home / ".codex").mkdir(parents=True)
            (home / ".codex" / "auth.json").write_text("{}")
            job.mkdir()
            checkout.mkdir()
            payload = job / "payload.json"
            payload.write_text(json.dumps({"instruction": "Write", "repository": "a/b", "role": "worker"}))
            binary = checkout / "fake-codex"
            binary.write_text(textwrap.dedent("""\
                #!/usr/bin/python3
                import base64, os, sys
                from pathlib import Path
                if "--version" in sys.argv:
                    print("fake codex")
                    raise SystemExit
                assert "FORGE_JOB_GITHUB_WRITE" not in os.environ
                out = Path(sys.argv[sys.argv.index("-o") + 1])
                assert not out.parent.parent.joinpath("payload.json").exists()
                token = os.environ["GH_TOKEN"]
                basic = base64.b64encode(("x-access-token:" + token).encode()).decode()
                out.write_text("answer " + token + " " + basic)
            """))
            binary.chmod(0o755)
            env = {"FORGE_JOB_DIR": str(job), "FORGE_PAYLOAD_PATH": str(payload), "FORGE_JOB_GITHUB_WRITE": "1",
                   "HOME": str(home), "PATH": "/usr/bin:/bin"}
            with patch.dict(os.environ, env, clear=True), \
                    patch.object(agent_runner, "project_workdir", return_value=checkout), \
                    patch.object(mission_github, "read_env", return_value={"GH_TOKEN": token}) as mint, \
                    patch.object(mission_github, "build_opener") as opener, redirect_stderr(io.StringIO()) as warnings:
                delete = opener.return_value.open
                delete.side_effect = BadStatusLine(token)
                status = agent_runner.main(["codex", "--isolate", "--access", "full", "--bin", str(binary),
                                            "--projects-root", str(checkout), "--allowed-repos", "a/b",
                                            "--github-read-config", str(root / "config.json")])
                self.assertEqual(status, 0, (job / "result.json").read_text())
                self.assertNotIn("access", mint.call_args.kwargs)
                self.assertEqual(delete.call_args.args[0].get_method(), "DELETE")
                self.assertIn("revocation could not be confirmed", warnings.getvalue())
                self.assertNotIn(token, warnings.getvalue())
            self.assertEqual(json.loads((job / "result.json").read_text())["text"], "answer [redacted] [redacted]")
            self.assertEqual(sorted(path.name for path in job.iterdir()), ["payload.json", "result.json"])

    def test_scoped_runner_cleans_up_after_unexpected_exception_and_worker_sigterm(self):
        from forge_link import Worker

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "runner_fixture.py"
            fixture.write_text(textwrap.dedent(f"""\
                import os, sys, time
                from pathlib import Path
                from unittest.mock import patch
                sys.path.insert(0, {str(SCRIPTS)!r})
                import agent_runner
                import mission_github

                job = Path(os.environ["FORGE_JOB_DIR"])
                mode = sys.argv[1]
                token = "ghs_fixture_repository_credential"

                def provider(*args, **kwargs):
                    agent_runner._ensure_egress()
                    (job / "socket").write_text(str(agent_runner.EGRESS_PROXY.path))
                    (kwargs["job_dir"] / "artifact").write_text("temporary")
                    (job / "ready").touch()
                    if mode == "error":
                        raise RuntimeError("unexpected provider failure")
                    time.sleep(30)

                def revoke(credential):
                    assert credential == token
                    if mode == "cancel":
                        time.sleep(2.5)  # The worker must allow more than its usual SIGTERM grace.
                    (job / "revoked").touch()

                with (
                    patch.object(agent_runner, "project_workdir", return_value=job.parent),
                    patch.dict(agent_runner.PROVIDERS, {{"codex": (provider, "/usr/bin/true")}}),
                    patch.object(mission_github, "read_env", return_value={{"GH_TOKEN": token}}),
                    patch.object(mission_github, "revoke_token", side_effect=revoke),
                ):
                    raise SystemExit(agent_runner.main(["codex", "--bin", "/usr/bin/true", "--access", "full",
                        "--projects-root", str(job.parent), "--allowed-repos", "a/b", *sys.argv[2:]]))
            """))
            for mode, expected in (("error", "failed"), ("cancel", "cancelled")):
                with self.subTest(mode=mode):
                    argv = [sys.executable, str(fixture), mode, "--isolate",
                            "--github-read-config", str(root / "github.json")]
                    worker = Worker({"url": "http://127.0.0.1:8787", "node_id": "fixture", "work_dir": mode,
                                     "profiles": {"agent.codex": {"argv": argv}}}, root)
                    job_id = f"scoped-{mode}"
                    folder = worker.work / job_id
                    job = {"id": job_id, "type": "profile:agent.codex", "lease": "fixture", "timeout": 30,
                           "github_write": 1, "payload": {"instruction": "Write", "repository": "a/b", "role": "worker"}}
                    if mode == "cancel":
                        thread = threading.Thread(target=worker.execute, args=(job,), daemon=True)
                        thread.start()
                        try:
                            deadline = time.monotonic() + 10
                            while not (folder / "ready").exists() and thread.is_alive() and time.monotonic() < deadline:
                                time.sleep(0.05)
                            self.assertTrue((folder / "ready").exists())
                        finally:
                            worker.cancel.set()
                            thread.join(timeout=15)
                        self.assertFalse(thread.is_alive())
                    else:
                        worker.execute(job)
                    receipt = json.loads((worker.work / f"{job_id}.outbox.json").read_text())
                    self.assertEqual(receipt["status"], expected)
                    self.assertTrue((folder / "revoked").exists())
                    self.assertFalse(list(folder.glob("provider-*")))
                    socket_path = Path((folder / "socket").read_text())
                    self.assertFalse(socket_path.parent.exists())

    def test_isolated_runner_points_claude_at_loopback_without_passing_secrets(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            home, job = root / "home", root / "job"
            (home / ".claude").mkdir(parents=True)
            job.mkdir()
            (home / ".claude" / ".credentials.json").write_text("subscription-secret-marker")
            (job / "payload.json").write_text(json.dumps({"instruction": "Say hi", "mission_id": "m-1"}))
            binary = job / "fake-claude"
            binary.write_text(textwrap.dedent("""\
                #!/usr/bin/env python3
                import json, os, sys
                if "--version" in sys.argv:
                    print("fake-claude 0")
                    raise SystemExit(0)
                report = {"proxy": os.environ.get("HTTPS_PROXY", ""),
                          "secret": "ANTHROPIC_API_KEY" in os.environ}
                print(json.dumps({"result": json.dumps(report), "is_error": False}))
            """))
            binary.chmod(0o755)
            env = dict(os.environ, HOME=str(home), FORGE_JOB_DIR=str(job),
                       FORGE_PAYLOAD_PATH=str(job / "payload.json"), ANTHROPIC_API_KEY=SECRET)
            done = subprocess.run([sys.executable, str(RUNNER), "claude", "--isolate", "--bin", str(binary)],
                                  env=env, capture_output=True, text=True, timeout=20)
            result = json.loads((job / "result.json").read_text())
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        report = json.loads(result["text"])
        self.assertTrue(report["proxy"].startswith("http://127.0.0.1:"), result["text"])
        self.assertFalse(report["secret"])
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertNotIn("subscription-secret-marker", json.dumps(result))
        self.assertFalse((job / ".forge-egress.sock").exists())
