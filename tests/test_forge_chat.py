"""Forge Chat gateway: authentication, CSRF, throttling, whitelist proxy and secret hygiene."""
import http.cookiejar
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import forge_chat

ADMIN = "admin-token-that-must-never-reach-a-browser"
PASSWORD = "correct horse battery staple"


class FakeController(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        self.calls = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def handle_any(self):
                size = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(size)) if size else None
                outer.calls.append((self.command, self.path, self.headers.get("Authorization"), body))
                answers = {"/api/multi-agent/director": {"director": "claude", "revision": 3},
                           "/api/multi-agent/overview": {"director": "claude", "revision": 3, "agents": []},
                           "/api/multi-agent/owner-command": {"queued": 1}}
                path = self.path.split("?")[0]
                if path == "/api/multi-agent/missions/missing":
                    self.send_response(404)
                    out = b'{"error":"Misi\\u00f3n no encontrada"}'
                else:
                    self.send_response(200)
                    out = json.dumps(answers.get(path, {"missions": []})).encode()
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            do_GET = do_POST = handle_any

        super().__init__(("127.0.0.1", 0), H)


class GatewayCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        self.controller = FakeController()
        threading.Thread(target=self.controller.serve_forever, daemon=True).start()
        self.start_gateway()

    def start_gateway(self):
        base = "http://127.0.0.1:" + str(self.controller.server_port)
        self.gateway = forge_chat.Gateway(("127.0.0.1", 0), forge_chat.Controller(base, ADMIN),
                                          forge_chat.hash_password(PASSWORD), forge_chat.Sessions(self.data / "s.json"))
        self.url = "http://127.0.0.1:" + str(self.gateway.server_port)
        threading.Thread(target=self.gateway.serve_forever, daemon=True).start()

    def stop_gateway(self):
        self.gateway.shutdown()
        self.gateway.server_close()

    def tearDown(self):
        self.stop_gateway()
        self.controller.shutdown()
        self.controller.server_close()
        self.temp.cleanup()

    def opener(self):
        return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, path, data=None, opener=None, headers=None, method=None):
        h = {"Content-Type": "application/json", **(headers or {})}
        request = urllib.request.Request(self.url + path, None if data is None else json.dumps(data).encode(), h, method=method)
        try:
            with (opener or urllib.request.build_opener()).open(request, timeout=5) as response:
                return response.status, json.load(response) if response.headers.get_content_type() == "application/json" else response.read(), response
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc), exc

    def login(self, password=PASSWORD):
        opener = self.opener()
        status, body, response = self.call("/api/chat/login", {"password": password}, opener)
        return status, opener, response

    @staticmethod
    def stamp(delta=0):
        return (datetime.now(timezone.utc) + timedelta(seconds=delta)).isoformat().replace("+00:00", "Z")


class StaticIconTests(GatewayCase):
    def test_flame_icon_served_for_iphone_and_manifest(self):
        status, icon, response = self.call("/apple-touch-icon.png")
        self.assertEqual(status, 200)
        self.assertEqual(response.headers.get_content_type(), "image/png")
        self.assertEqual(icon[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual((int.from_bytes(icon[16:20], "big"), int.from_bytes(icon[20:24], "big")), (180, 180))
        self.assertEqual(len(icon), int(response.headers["Content-Length"]))
        self.assertEqual(self.call("/apple-touch-icon.png", method="HEAD")[1], b"")
        self.assertIn('href="/apple-touch-icon.png"', self.call("/")[1].decode())
        self.assertIn(b'#7A1F2B', self.call("/icon.svg")[1])
        manifest = json.loads(self.call("/manifest.webmanifest")[1])
        self.assertIn({"src": "/apple-touch-icon.png", "sizes": "180x180",
                       "type": "image/png", "purpose": "any"}, manifest["icons"])


class AuthTests(GatewayCase):
    def test_every_api_route_needs_a_session(self):
        for path, data in (("/api/chat/state", None), ("/api/chat/missions", None), ("/api/chat/missions/m-1", None),
                           ("/api/chat/missions", {"text": "x"}), ("/api/chat/missions/m-1/messages", {"text": "x"}),
                           ("/api/chat/missions/m-1/halt", {}), ("/api/chat/director", {"director": "codex", "expected_revision": 0})):
            self.assertEqual(self.call(path, data)[0], 401, path)
        self.assertEqual(self.controller.calls, [])          # nothing reached the controller

    def test_session_probe_needs_no_login_and_reports_the_truth(self):
        self.assertEqual(self.call("/api/chat/session")[1], {"authenticated": False})
        _, opener, _ = self.login()
        self.assertEqual(self.call("/api/chat/session", opener=opener)[1], {"authenticated": True})

    def test_wrong_password_and_garbage_are_rejected(self):
        for payload in ({"password": "nope"}, {"password": ""}, {"password": 5}, {}, {"password": "x" * 500}):
            self.assertEqual(self.call("/api/chat/login", payload)[0], 401)

    def test_login_sets_a_hardened_cookie_and_the_session_works(self):
        status, opener, response = self.login()
        self.assertEqual(status, 200)
        cookie = response.headers["Set-Cookie"]
        for flag in ("HttpOnly", "SameSite=Strict", "Path=/", "Max-Age="):
            self.assertIn(flag, cookie)
        self.assertNotIn("Secure", cookie)                   # plain loopback HTTP
        self.assertEqual(self.call("/api/chat/state", opener=opener)[0], 200)
        # behind the HTTPS tunnel the cookie becomes Secure
        _, _, secure = self.call("/api/chat/login", {"password": PASSWORD}, headers={"X-Forwarded-Proto": "https"})
        self.assertIn("; Secure", secure.headers["Set-Cookie"])
        self.assertTrue(secure.headers["Set-Cookie"].startswith("__Host-forge_chat_session="))   # pinned to this host
        self.assertIn("Strict-Transport-Security", secure.headers)

    def test_repeated_failures_are_throttled_then_a_good_password_still_works_later(self):
        for _ in range(5):
            self.assertEqual(self.call("/api/chat/login", {"password": "bad"})[0], 401)
        self.assertEqual(self.call("/api/chat/login", {"password": "bad"})[0], 401)   # the 6th sets the delay
        status, body, _ = self.call("/api/chat/login", {"password": PASSWORD})
        self.assertEqual(status, 429)                         # even the right password waits
        self.assertIn("Espera", body["error"])
        self.gateway.throttle.state.clear()
        self.assertEqual(self.call("/api/chat/login", {"password": PASSWORD})[0], 200)

    def test_throttle_is_per_client_address_behind_the_tunnel(self):
        for _ in range(7):
            self.call("/api/chat/login", {"password": "bad"}, headers={"CF-Connecting-IP": "203.0.113.9"})
        self.assertEqual(self.call("/api/chat/login", {"password": PASSWORD}, headers={"CF-Connecting-IP": "203.0.113.9"})[0], 429)
        self.assertEqual(self.call("/api/chat/login", {"password": PASSWORD}, headers={"CF-Connecting-IP": "198.51.100.7"})[0], 200)

    def test_a_forged_forwarded_for_header_does_not_buy_more_attempts(self):
        for n in range(7):
            self.call("/api/chat/login", {"password": "bad"}, headers={"X-Forwarded-For": f"203.0.113.{n}"})
        self.assertEqual(self.call("/api/chat/login", {"password": PASSWORD}, headers={"X-Forwarded-For": "198.51.100.1"})[0], 429)

    def test_rotating_addresses_hits_the_global_brake(self):
        for n in range(forge_chat.Throttle.GLOBAL_LIMIT):
            self.call("/api/chat/login", {"password": "bad"}, headers={"CF-Connecting-IP": f"10.{n // 250}.{n % 250}.1"})
        status, body, _ = self.call("/api/chat/login", {"password": PASSWORD}, headers={"CF-Connecting-IP": "172.16.0.1"})
        self.assertEqual(status, 429)

    def test_secure_cookie_is_accepted_back_over_https(self):
        status, _, response = self.call("/api/chat/login", {"password": PASSWORD}, headers={"X-Forwarded-Proto": "https"})
        cookie = response.headers["Set-Cookie"].split(";")[0]
        self.assertEqual(self.call("/api/chat/state", headers={"Cookie": cookie})[0], 200)

    def test_rotating_the_password_revokes_existing_sessions(self):
        (self.data / "chat-sessions.json").write_text("{}")
        forge_chat.main(["set-password", "--data", str(self.data), "--generate"])
        self.assertFalse((self.data / "chat-sessions.json").exists())
        self.assertTrue(forge_chat.check_password("x", json.loads((self.data / "chat-auth.json").read_text())["password_hash"]) is False)

    def test_cross_origin_posts_are_refused_even_with_a_valid_session(self):
        _, opener, _ = self.login()
        status, _, _ = self.call("/api/chat/missions/m-1/halt", {}, opener, {"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        status, _, _ = self.call("/api/chat/state", None, opener, {"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)
        self.assertEqual([c for c in self.controller.calls if "halt" in c[1]], [])

    def test_sessions_survive_a_restart_and_logout_revokes_them(self):
        _, opener, _ = self.login()
        self.stop_gateway()
        self.start_gateway()
        # same cookie, new gateway process (session file reloaded); port differs, so rebuild the opener URL
        self.assertEqual(self.call("/api/chat/state", opener=opener)[0], 200)
        self.assertEqual(self.call("/api/chat/logout", {}, opener)[0], 200)
        self.assertEqual(self.call("/api/chat/state", opener=opener)[0], 401)

    def test_session_file_stores_only_hashes(self):
        _, opener, _ = self.login()
        raw = (self.data / "s.json").read_text()
        sid = [c.value for c in opener.handlers[-1].cookiejar][0] if hasattr(opener.handlers[-1], "cookiejar") else None
        for handler in opener.handlers:
            jar = getattr(handler, "cookiejar", None)
            if jar:
                sid = [c.value for c in jar][0]
        self.assertTrue(sid)
        self.assertNotIn(sid, raw)
        self.assertEqual(oct((self.data / "s.json").stat().st_mode & 0o777), "0o600")

    def test_password_hash_roundtrip_and_tampering(self):
        stored = forge_chat.hash_password("s3cret-s3cret")
        self.assertTrue(forge_chat.check_password("s3cret-s3cret", stored))
        self.assertFalse(forge_chat.check_password("s3cret-s3cret!", stored))
        for bad in ("", "scrypt$zz$zz", "plain", "scrypt$00$00"):
            self.assertFalse(forge_chat.check_password("x", bad))


class ProxyTests(GatewayCase):
    def setUp(self):
        super().setUp()
        _, self.opener, _ = self.login()

    def sent(self):
        return [c for c in self.controller.calls]

    def test_the_admin_token_is_used_server_side_and_never_returned_or_served(self):
        self.call("/api/chat/state", opener=self.opener)
        self.assertEqual(self.sent()[-1][2], "Bearer " + ADMIN)
        pages = [self.call(p, opener=self.opener)[2] for p in ("/", "/app.js", "/style.css")]
        for response in pages:
            self.assertNotIn(ADMIN, str(dict(response.headers)))
        for name in ("index.html", "app.js", "markdown.js", "style.css"):
            self.assertNotIn(ADMIN, (forge_chat.ROOT / name).read_text())
            self.assertNotIn("localStorage", (forge_chat.ROOT / name).read_text())

    def test_only_whitelisted_routes_are_forwarded(self):
        for path in ("/api/chat/admin", "/api/chat/missions/m-1/delete", "/api/chat/jobs", "/api/chat/../api/state"):
            self.assertIn(self.call(path, opener=self.opener)[0], (404, 400), path)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.call("/api/state", opener=self.opener)[0], 404)       # not an API of the gateway
        self.assertEqual(self.call("/api/multi-agent/status", opener=self.opener)[0], 404)

    def test_a_new_conversation_becomes_a_real_owner_command_for_the_current_director(self):
        body = {"text": "  Build a landing page  ", "client_id": "client-abc12345", "client_at": self.stamp()}
        status, reply, _ = self.call("/api/chat/missions", body, self.opener)
        self.assertEqual(status, 200)
        command = [c for c in self.sent() if c[1] == "/api/multi-agent/owner-command"][0][3]["message"]
        self.assertEqual((command["author"], command["to"], command["kind"], command["text"]),
                         ("owner", ["claude"], "command", "  Build a landing page  "))
        self.assertEqual(reply["mission_id"], command["mission_id"])
        self.assertTrue(command["mission_id"].startswith("chat-"))
        # a retry with the same client_id is byte-identical (so the controller treats it as a repeat)
        self.call("/api/chat/missions", body, self.opener)
        again = [c for c in self.sent() if c[1] == "/api/multi-agent/owner-command"][1][3]["message"]
        self.assertEqual(command, again)

    def test_roadmap_preview_and_manual_sync_are_forwarded_with_a_minimal_body(self):
        self.assertEqual(self.call("/api/chat/missions/chat-m4/roadmap", opener=self.opener)[0], 200)
        self.assertEqual(self.sent()[-1][:3], ("GET", "/api/multi-agent/missions/chat-m4/roadmap", "Bearer " + ADMIN))
        status, _, _ = self.call("/api/chat/missions/chat-m4/roadmap/sync",
                                 {"numbers": [11], "milestone": 3, "repository": "evil/repo", "authorize": True,
                                  "token": "ghp_x" * 8}, self.opener)
        self.assertEqual(status, 200)
        self.assertEqual(self.sent()[-1][1], "/api/multi-agent/missions/chat-m4/roadmap/sync")
        self.assertEqual(self.sent()[-1][3], {"numbers": [11], "milestone": 3})

    def test_link_routes_forward_only_the_pinned_fields(self):
        self.assertEqual(self.call("/api/chat/missions/chat-m4/roadmap/link-options", opener=self.opener)[0], 200)
        self.assertEqual(self.sent()[-1][:2], ("GET", "/api/multi-agent/missions/chat-m4/roadmap/link-options"))
        body = {"chat_mission_id": "chat-m4", "authority_mission_id": "m4", "snapshot_hash": "a" * 64, "version": 2, "plan_hash": "b" * 64,
                "scope_key": None, "acknowledge_declared_only": True, "repository": "evil/repo",
                "authorize": True}
        self.assertEqual(self.call("/api/chat/missions/chat-m4/roadmap/link", body, self.opener)[0], 200)
        self.assertEqual(self.sent()[-1][1], "/api/multi-agent/missions/chat-m4/roadmap/link")
        self.assertEqual(self.sent()[-1][3], {k: v for k, v in body.items() if k not in ("repository", "authorize")})
        calls = len(self.sent())
        self.assertEqual(self.call("/api/chat/missions/chat-m4/roadmap/link", body)[0], 401)
        status, _, _ = self.call("/api/chat/missions/chat-m4/roadmap/link", body, self.opener, {"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.call("/api/chat/missions/chat-m4/roadmap/link", opener=self.opener)[0], 404)  # GET
        self.assertEqual(len(self.sent()), calls)

        revalidate = "/api/chat/missions/chat-m4/roadmap/revalidate"
        body["confirm_revalidation"] = True
        self.assertEqual(self.call(revalidate, body, self.opener)[0], 200)
        self.assertEqual(self.sent()[-1][1], "/api/multi-agent/missions/chat-m4/roadmap/revalidate")
        self.assertEqual(self.sent()[-1][3],
                         {key: value for key, value in body.items()
                          if key not in ("repository", "authorize", "acknowledge_declared_only")})
        self.assertEqual(self.call(revalidate, body)[0], 401)

    def test_manual_sync_gets_a_longer_controller_timeout_than_ordinary_calls(self):
        from unittest import mock
        seen = []

        class Reply:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return b"{}"
        with mock.patch.object(forge_chat.urllib.request, "urlopen",
                               lambda request, timeout: seen.append(timeout) or Reply()):
            controller = forge_chat.Controller("http://127.0.0.1:1", ADMIN)
            controller.call("GET", "/x")
            controller.call("POST", "/y", {}, timeout=forge_chat.SYNC_TIMEOUT)
        self.assertEqual(seen, [15, forge_chat.SYNC_TIMEOUT])
        self.assertGreater(forge_chat.SYNC_TIMEOUT, 60)

    def test_roadmap_routes_need_a_session_a_same_origin_post_and_a_valid_mission(self):
        anonymous = "/api/chat/missions/chat-m4/roadmap"
        self.assertEqual(self.call(anonymous)[0], 401)
        self.assertEqual(self.call(anonymous + "/sync", {})[0], 401)
        status, _, _ = self.call(anonymous + "/sync", {}, self.opener, {"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.call("/api/chat/missions/bad%20id/roadmap", opener=self.opener)[0], 400)
        self.assertEqual(self.call(anonymous, {}, self.opener)[0], 404)             # POST to the preview route
        self.assertEqual(self.call(anonymous + "/sync", opener=self.opener)[0], 404)  # GET to the sync route
        self.assertEqual(self.sent(), [])

    def test_new_mission_passes_owner_selected_repository_to_controller(self):
        body = {"text": "Fix issue 12", "repository": "example-org/client-ops",
                "client_id": "client-repo12345", "client_at": self.stamp()}
        status, _, _ = self.call("/api/chat/missions", body, self.opener)
        self.assertEqual(status, 200)
        sent = [c for c in self.sent() if c[1] == "/api/multi-agent/owner-command"]
        self.assertEqual(sent[0][3]["repository"], "example-org/client-ops")
        self.assertEqual(sent[0][3]["message"]["text"], "Fix issue 12")

    def test_continuing_a_conversation_keeps_its_mission_id(self):
        body = {"text": "Now make it darker", "client_id": "client-def67890", "client_at": self.stamp()}
        self.call("/api/chat/missions/chat-abc/messages", body, self.opener)
        command = [c for c in self.sent() if c[1] == "/api/multi-agent/owner-command"][0][3]["message"]
        self.assertEqual(command["mission_id"], "chat-abc")

    def test_continuation_never_forwards_a_repository_and_new_missions_without_one_omit_the_key(self):
        body = {"text": "again", "client_id": "client-cont12345", "client_at": self.stamp(),
                "repository": "example-org/beta-chief"}
        self.call("/api/chat/missions/chat-abc/messages", body, self.opener)
        self.call("/api/chat/missions", {k: v for k, v in body.items() if k != "repository"} | {"client_id": "client-new123456"}, self.opener)
        sent = [c[3] for c in self.sent() if c[1] == "/api/multi-agent/owner-command"]
        self.assertEqual(len(sent), 2)
        self.assertTrue(all("repository" not in payload for payload in sent), sent)

    def test_long_multiline_unicode_mission_reaches_controller_intact(self):
        for n, size in enumerate((6001, 20000, 100000)):
            prefix = "🎬 Acción\n**Brief:** mañana\n"
            text = prefix + "x" * (size - len(prefix))
            body = {"text": text, "client_id": f"long-client-{n}-12345678", "client_at": self.stamp()}
            status, _, _ = self.call("/api/chat/missions", body, self.opener)
            self.assertEqual(status, 200, size)
            command = [c for c in self.sent() if c[1] == "/api/multi-agent/owner-command"][-1][3]["message"]
            self.assertEqual(command["text"], text)
            self.assertEqual(len(command["text"]), size)

    def test_message_validation(self):
        good = {"text": "hi", "client_id": "client-abc12345", "client_at": self.stamp()}
        for change in ({"text": ""}, {"text": "   "}, {"text": "x" * (forge_chat.MAX_MESSAGE + 1)},
                       {"text": "🎬" * 70_000},  # 70k characters but 280 KB of UTF-8: over the explicit byte bound
                       {"text": 5}, {"client_id": "x"},
                       {"client_id": "bad id!"}, {"client_at": "yesterday"}, {"client_at": self.stamp(-3600)},
                       {"client_at": self.stamp(3600)}, {"client_at": "2026-11-17T10:00:00"}):
            status, body, _ = self.call("/api/chat/missions", {**good, **change}, self.opener)
            self.assertEqual(status, 400, change)
        self.assertEqual([c for c in self.sent() if "owner-command" in c[1]], [])
        self.assertEqual(self.call("/api/chat/missions/bad%20id!/messages", good, self.opener)[0], 400)

    def test_director_change_goes_through_with_the_revision_and_is_validated(self):
        status, _, _ = self.call("/api/chat/director", {"director": "codex", "expected_revision": 3}, self.opener)
        self.assertEqual(status, 200)
        sent = [c for c in self.sent() if c[1] == "/api/multi-agent/director" and c[0] == "POST"][0]
        self.assertEqual(sent[3], {"director": "codex", "expected_revision": 3})
        for bad in ({"director": "owner", "expected_revision": 3}, {"director": "codex"}, {"director": "codex", "expected_revision": "3"},
                    {"director": "codex", "expected_revision": True}, {"director": ["codex"], "expected_revision": 1}):
            self.assertEqual(self.call("/api/chat/director", bad, self.opener)[0], 400, bad)

    def test_controller_errors_are_passed_through_without_internals(self):
        status, body, _ = self.call("/api/chat/missions/missing", None, self.opener)
        self.assertEqual((status, body["error"]), (404, "Misión no encontrada"))

    def test_unreachable_controller_is_a_clean_502(self):
        self.gateway.controller.base = "http://127.0.0.1:1"
        status, body, _ = self.call("/api/chat/state", None, self.opener)
        self.assertEqual((status, body), (502, {"error": "El controlador no responde"}))

    def test_head_requests_get_headers_and_no_body(self):
        request = urllib.request.Request(self.url + "/", method="HEAD")
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), b"")
            self.assertIn("Content-Security-Policy", response.headers)

    def test_static_files_carry_strict_headers_and_no_inline_script(self):
        status, page, response = self.call("/", opener=self.opener)
        self.assertEqual(status, 200)
        self.assertIn("script-src 'self'", response.headers["Content-Security-Policy"])
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertNotRegex(page.decode(), r"<script(?![^>]*\bsrc=)")
        self.assertNotRegex(page.decode(), r"\son[a-z]+\s*=")


if __name__ == "__main__":
    unittest.main()
