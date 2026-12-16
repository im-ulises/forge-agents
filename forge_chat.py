#!/usr/bin/env python3
"""Forge Chat gateway: the owner's web chat in front of the multi-agent controller.

This is the ONLY process meant to be reachable from outside (through HTTPS in front of
it). It serves the chat UI, authenticates the owner with its own password, and talks to
the controller on loopback with the admin credential, which never reaches the browser.
Only the routes listed in ``ROUTES`` are forwarded; there is no generic proxy.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from forge_chat_deploy_health import PATH as DEPLOY_HEALTH_PATH, health_token, valid_password_hash

ROOT = Path(__file__).resolve().parent / "chat"
SESSION_DAYS = 30
MAX_BODY = 1_000_000  # controller's HTTP bound; reject explicitly, never cut
SYNC_TIMEOUT = 120  # a manual roadmap read may mint a token and fetch up to 50 issues
MAX_MESSAGE = 100_000  # Unicode code points
MAX_MESSAGE_BYTES = 250_000  # UTF-8: keeps the director frame (new message + original brief + context) inside the 1 MB job bound
FONT = re.compile(r"/fonts/(ibm-plex-(?:sans|mono)-latin-(?:400|500|600)-normal\.woff2)")
MISSION = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,99}$")
AGENTS = ("claude", "codex", "grok", "glm")
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/markdown.js": ("markdown.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8"), "/icon.svg": ("icon.svg", "image/svg+xml"),
          "/apple-touch-icon.png": ("apple-touch-icon.png.b64", "image/png"),
          "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json; charset=utf-8")}


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, salt, digest = stored.split("$")
        expected = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(expected.hex(), digest)
    except (ValueError, TypeError):
        return False


class Sessions:
    """Opaque random session IDs; only their SHA-256 is stored, so a leaked file is useless."""

    def __init__(self, path: Path | None):
        self.path, self.lock, self.items = path, threading.Lock(), {}
        if path and path.exists():
            try:
                self.items = {k: float(v) for k, v in json.loads(path.read_text()).items()}
            except (ValueError, OSError):
                self.items = {}

    @staticmethod
    def _key(sid: str) -> str:
        return hashlib.sha256(sid.encode()).hexdigest()

    def _save(self):
        if self.path:
            temporary = self.path.with_suffix(".tmp")
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump(self.items, handle)
            os.replace(temporary, self.path)

    def create(self) -> str:
        sid = secrets.token_urlsafe(32)
        with self.lock:
            now = time.time()
            self.items = {k: v for k, v in self.items.items() if v > now}
            self.items[self._key(sid)] = now + SESSION_DAYS * 86400
            self._save()
        return sid

    def valid(self, sid: str | None) -> bool:
        if not sid:
            return False
        with self.lock:
            return self.items.get(self._key(sid), 0) > time.time()

    def drop(self, sid: str | None) -> None:
        if sid:
            with self.lock:
                if self.items.pop(self._key(sid), None) is not None:
                    self._save()


class Throttle:
    """Failed logins per client (5 free attempts, then a growing delay), plus a global
    brake so rotating addresses does not buy unlimited guesses."""

    GLOBAL_LIMIT, GLOBAL_WINDOW, GLOBAL_DELAY = 40, 600, 30

    def __init__(self):
        self.lock, self.state, self.recent = threading.Lock(), {}, []

    def wait(self, client: str) -> float:
        with self.lock:
            now = time.time()
            failures, until = self.state.get(client, (0, 0.0))
            recent = [t for t in self.recent if now - t < self.GLOBAL_WINDOW]
            brake = (recent[-1] + self.GLOBAL_DELAY - now) if len(recent) >= self.GLOBAL_LIMIT else 0.0
            return max(0.0, until - now, brake)

    def failed(self, client: str) -> None:
        with self.lock:
            self.recent = [t for t in self.recent if time.time() - t < self.GLOBAL_WINDOW] + [time.time()]
            failures = self.state.get(client, (0, 0.0))[0] + 1
            delay = 0 if failures <= 5 else min(2 ** (failures - 5), 900)
            self.state[client] = (failures, time.time() + delay)
            if len(self.state) > 2048:
                self.state = {k: v for k, v in self.state.items() if v[1] > time.time()}

    def ok(self, client: str) -> None:
        with self.lock:
            self.state.pop(client, None)


class Controller:
    """Loopback client of the multi-agent controller. Holds the admin credential."""

    def __init__(self, base: str, token: str, timeout: float = 15):
        self.base, self.token, self.timeout = base.rstrip("/"), token, timeout

    def call(self, method: str, path: str, data=None, timeout: float | None = None):
        request = urllib.request.Request(
            self.base + path, data=None if data is None else json.dumps(data).encode(), method=method,
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                detail = json.load(exc).get("error", "")
            except ValueError:
                detail = ""
            raise Refused(exc.code if exc.code in (400, 404, 409, 429) else 502, detail or "El controlador rechazó la solicitud")
        except (urllib.error.URLError, TimeoutError, ValueError):
            raise Refused(502, "El controlador no responde")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def build_owner_message(body: dict) -> dict:
    """Validate what the browser sent and build the owner command.

    ``client_id`` + ``client_at`` come from the browser and make a retry byte-identical, so a
    double tap or a lost response never creates a second message or mission."""
    text = body.get("text")
    client_id = body.get("client_id")
    client_at = body.get("client_at")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_MESSAGE:
        raise Refused(400, f"Escribe un mensaje (máximo {MAX_MESSAGE} caracteres)")
    if len(text.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise Refused(400, f"El mensaje supera el límite técnico de {MAX_MESSAGE_BYTES // 1000} KB; redúcelo o divídelo")
    if not isinstance(client_id, str) or not re.fullmatch(r"[A-Za-z0-9-]{8,64}", client_id):
        raise Refused(400, "Solicitud inválida")
    try:
        at = datetime.fromisoformat(str(client_at).replace("Z", "+00:00"))
        if at.tzinfo is None or abs(datetime.now(timezone.utc) - at) > timedelta(minutes=10):
            raise ValueError
    except ValueError:
        raise Refused(400, "Reloj del navegador fuera de rango")
    return {"text": text, "at": at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "digest": hashlib.sha256(client_id.encode()).hexdigest()[:24]}


class Handler(BaseHTTPRequestHandler):
    server_version = "ForgeChat"

    def setup(self):
        super().setup()
        self.connection.settimeout(20)

    def log_message(self, *args):
        pass  # no tokens, cookies or message text in logs

    # --- plumbing -----------------------------------------------------------------
    def client(self) -> str:
        # The tunnel connects from loopback; only then is its forwarded address believable.
        if self.client_address[0] in ("127.0.0.1", "::1"):
            # Cloudflare always sets this header itself; X-Forwarded-For can carry client-supplied entries.
            return self.headers.get("CF-Connecting-IP", "").strip()[:64] or "local"
        return self.client_address[0]

    def https(self) -> bool:
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https" or self.server.force_secure

    def send_json(self, status, data, headers=None):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.reply(status, body, "application/json; charset=utf-8", headers)

    def reply(self, status, body: bytes, content_type: str, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if not (headers and "Cache-Control" in headers):
            self.send_header("Cache-Control", "no-store" if content_type.startswith("application/json") else "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        if self.https():
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def session_cookie(self):
        for part in self.headers.get("Cookie", "").split(";"):
            key, _, value = part.strip().partition("=")
            if key in ("__Host-forge_chat_session", "forge_chat_session"):
                return value
        return None

    def read_json(self) -> dict:
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise Refused(400, "Solicitud inválida")
        if size < 0 or size > MAX_BODY:
            raise Refused(413, "Solicitud demasiado grande")
        if self.headers.get_content_type() != "application/json":
            raise Refused(415, "Se requiere application/json")
        try:
            data = json.loads(self.rfile.read(size) or b"{}")
        except (ValueError, UnicodeError):
            raise Refused(400, "JSON inválido")
        if not isinstance(data, dict):
            raise Refused(400, "Se esperaba un objeto JSON")
        return data

    def same_origin(self):
        origin = self.headers.get("Origin")
        if origin is None:
            return
        host = self.headers.get("Host", "")
        if urllib.parse.urlsplit(origin).netloc != host:
            raise Refused(403, "Origen no permitido")

    # --- routing --------------------------------------------------------------------
    def do_GET(self):
        self.route(False)

    def do_HEAD(self):
        self.route(False)  # same headers as GET; reply() sends no body for HEAD

    def do_POST(self):
        self.route(True)

    def route(self, post: bool):
        try:
            parts = urllib.parse.urlsplit(self.path)
            path = parts.path
            if not post and path in STATIC:
                name, kind = STATIC[path]
                asset = (ROOT / name).read_bytes()
                if kind == "image/png":  # PNG stored as base64 for the text-only GitHub file API
                    asset = base64.b64decode(asset.strip(), validate=True)
                return self.reply(200, asset, kind)
            font = FONT.fullmatch(path)
            if not post and font:
                return self.reply(200, (ROOT / "fonts" / font.group(1)).read_bytes(), "font/woff2",
                                  {"Cache-Control": "public, max-age=31536000, immutable"})
            if not post and path == "/health":
                return self.send_json(200, {"ok": True})
            if not path.startswith("/api/chat/"):
                raise Refused(404, "No encontrado")
            if self.headers.get("Sec-Fetch-Site", "").lower() in ("cross-site", "same-site"):
                raise Refused(403, "Solicitud entre sitios no permitida")
            if post:
                self.same_origin()
            if path == DEPLOY_HEALTH_PATH and self.command == "GET":
                return self.deploy_health()
            if path == "/api/chat/login" and post:
                return self.login()
            if path == "/api/chat/session" and not post:
                return self.send_json(200, {"authenticated": self.server.sessions.valid(self.session_cookie())})
            if not self.server.sessions.valid(self.session_cookie()):
                raise Refused(401, "Inicia sesión")
            if path == "/api/chat/logout" and post:
                self.server.sessions.drop(self.session_cookie())
                return self.send_json(200, {"ok": True}, {"Set-Cookie": self.set_cookie("", 0)})
            result = self.api(path, parts.query, post)
            return self.send_json(200, result)
        except Refused as exc:
            self.send_json(exc.status, {"error": exc.message})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception as exc:  # never echo internals
            print("Forge Chat error:", type(exc).__name__, file=sys.stderr, flush=True)
            try:
                self.send_json(500, {"error": "Error interno"})
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass

    def set_cookie(self, sid: str, max_age: int) -> str:
        if self.https():  # the __Host- prefix pins the cookie to this exact host, Secure, Path=/
            return f"__Host-forge_chat_session={sid}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}; Secure"
        return f"forge_chat_session={sid}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"

    def login(self):
        client = self.client()
        delay = self.server.throttle.wait(client)
        if delay > 0:
            raise Refused(429, f"Demasiados intentos. Espera {int(delay) + 1} s")
        password = self.read_json().get("password")
        if not isinstance(password, str) or not password or len(password) > 200 \
                or not check_password(password, self.server.password_hash):
            self.server.throttle.failed(client)
            raise Refused(401, "Contraseña incorrecta")
        self.server.throttle.ok(client)
        sid = self.server.sessions.create()
        self.send_json(200, {"ok": True}, {"Set-Cookie": self.set_cookie(sid, SESSION_DAYS * 86400)})

    def deploy_health(self):
        port = self.server.server_port
        local_hosts = {f"127.0.0.1:{port}", f"[::1]:{port}", f"localhost:{port}"}
        forwarded = ("CF-Connecting-IP", "CF-Ray", "Forwarded", "X-Forwarded-For", "X-Forwarded-Proto")
        if (self.client_address[0] not in ("127.0.0.1", "::1")
                or self.headers.get("Host") not in local_hosts
                or any(header in self.headers for header in (*forwarded, "Origin", "Cookie"))):
            raise Refused(404, "No encontrado")
        token = self.server.controller.token
        verifier = self.server.password_hash
        if not token or not valid_password_hash(verifier):
            raise Refused(503, "Autenticación no disponible")
        expected = "Bearer " + health_token(token, verifier)
        supplied = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(supplied, expected.encode()):
            raise Refused(401, "Credencial de comprobación inválida")
        overview = self.api("/api/chat/state", "", False)
        if not overview.get("autonomous") or overview.get("problem") or not overview.get("agents"):
            raise Refused(503, "Cola de Forge Chat no disponible")
        return self.send_json(200, {"ok": True})

    def api(self, path: str, query: str, post: bool):
        c = self.server.controller
        parts = path.strip("/").split("/")[2:]  # after api/chat
        if parts == ["state"] and not post:
            return c.call("GET", "/api/multi-agent/overview")
        if parts == ["missions"] and not post:
            q = (urllib.parse.parse_qs(query).get("q") or [""])[0][:100]
            return c.call("GET", "/api/multi-agent/missions?" + urllib.parse.urlencode({"q": q}))
        if parts == ["missions"] and post:
            body = self.read_json()
            message = build_owner_message(body)
            # the conversation ID is derived from the client's ID: a retry lands on the same one
            return self.send_owner(message, "chat-" + message["digest"], c, body.get("repository"))
        if len(parts) >= 2 and parts[0] == "missions":
            mission = urllib.parse.unquote(parts[1])
            if not MISSION.fullmatch(mission):
                raise Refused(400, "Misión inválida")
            if len(parts) == 2 and not post:
                return c.call("GET", "/api/multi-agent/missions/" + urllib.parse.quote(mission, safe=""))
            if parts[2:] == ["messages"] and post:
                message = build_owner_message(self.read_json())
                return self.send_owner(message, mission, c)
            if parts[2:] == ["halt"] and post:
                self.read_json()
                return c.call("POST", "/api/multi-agent/missions/" + urllib.parse.quote(mission, safe="") + "/halt", {})
            if parts[2:] == ["retry-delegation"] and post:
                body = self.read_json()
                return c.call("POST", "/api/multi-agent/missions/" + urllib.parse.quote(mission, safe="") + "/retry-delegation",
                              {key: body.get(key) for key in ("job_id", "slot", "to", "text")})
            if parts[2:] == ["roadmap"] and not post:
                return c.call("GET", "/api/multi-agent/missions/" + urllib.parse.quote(mission, safe="") + "/roadmap")
            if parts[2:] == ["roadmap", "link-options"] and not post:
                return c.call("GET", "/api/multi-agent/missions/" + urllib.parse.quote(mission, safe="") + "/roadmap/link-options")
            if post and parts[2:] in (["roadmap", "link"], ["roadmap", "revalidate"]):
                body = self.read_json()
                action = parts[3]
                confirmation = "confirm_revalidation" if action == "revalidate" else "acknowledge_declared_only"
                fields = ("chat_mission_id", "authority_mission_id", "snapshot_hash", "version",
                          "plan_hash", "scope_key", confirmation)
                return c.call("POST", "/api/multi-agent/missions/" + urllib.parse.quote(mission, safe="") + "/roadmap/" + action,
                              {key: body.get(key) for key in fields})
            if parts[2:] == ["roadmap", "sync"] and post:
                body = self.read_json()
                return c.call("POST", "/api/multi-agent/missions/" + urllib.parse.quote(mission, safe="") + "/roadmap/sync",
                              {key: body.get(key) for key in ("numbers", "milestone")}, timeout=SYNC_TIMEOUT)
            if parts[2:] == ["reconcile"] and post:
                body = self.read_json()
                return c.call("POST", "/api/multi-agent/missions/" + urllib.parse.quote(mission, safe="") + "/reconcile",
                              {"job_id": body.get("job_id")})
        if parts == ["agent-config"] and not post:
            return c.call("GET", "/api/multi-agent/agent-config")
        if parts == ["agent-config"] and post:
            body = self.read_json()
            fields = {"model": ("action", "provider", "model", "effort"), "skills": ("action", "provider", "repository", "skills")}
            action = body.get("action")
            if not isinstance(action, str) or action not in fields:
                raise Refused(400, "Acción inválida")
            return c.call("POST", "/api/multi-agent/agent-config", {k: body.get(k) for k in fields[action]})
        if parts == ["director"] and post:
            body = self.read_json()
            if body.get("director") not in AGENTS or type(body.get("expected_revision")) is not int:
                raise Refused(400, "Director o revisión inválidos")
            return c.call("POST", "/api/multi-agent/director",
                          {"director": body["director"], "expected_revision": body["expected_revision"]})
        raise Refused(404, "No encontrado")

    def send_owner(self, message: dict, mission_id: str, controller: Controller, repository=None):
        director = controller.call("GET", "/api/multi-agent/director")["director"]
        command = {"id": "owner-" + message["digest"], "at": message["at"], "author": "owner", "to": [director],
                   "mission_id": mission_id, "kind": "command", "text": message["text"]}
        payload = {"message": command}
        if repository is not None:
            payload["repository"] = repository
        reply = controller.call("POST", "/api/multi-agent/owner-command", payload)
        return {"mission_id": mission_id, "message_id": command["id"], "queued": reply.get("queued", 0), "director": director}


class Gateway(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, controller: Controller, password_hash: str, sessions: Sessions, force_secure=False):
        self.controller, self.password_hash, self.sessions = controller, password_hash, sessions
        self.throttle, self.force_secure = Throttle(), force_secure
        super().__init__(address, Handler)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("set-password", help="Set (or rotate) the owner's chat password")
    init.add_argument("--data", required=True)
    init.add_argument("--generate", action="store_true", help="Generate a strong password and print it once")
    serve = sub.add_parser("serve")
    serve.add_argument("--data", required=True)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=18791)
    serve.add_argument("--controller", default=os.environ.get("FORGE_CHAT_CONTROLLER", "http://127.0.0.1:18790"))
    serve.add_argument("--admin-token-file", required=True)
    args = parser.parse_args(argv)
    data = Path(args.data)
    data.mkdir(parents=True, exist_ok=True, mode=0o700)
    auth = data / "chat-auth.json"
    if args.command == "set-password":
        password = secrets.token_urlsafe(18) if args.generate else getpass.getpass("New password: ")
        if len(password) < 12:
            raise SystemExit("Use at least 12 characters")
        fd = os.open(auth, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump({"password_hash": hash_password(password)}, handle)
        (data / "chat-sessions.json").unlink(missing_ok=True)  # a stolen cookie must not outlive the old password
        print("Existing sessions revoked. Restart the gateway to apply: systemctl --user restart forge-chat", file=sys.stderr)
        if args.generate:
            print("Chat password (shown once):\n" + password)
        return 0
    if not auth.exists():
        raise SystemExit("Run set-password first")
    token = Path(args.admin_token_file).read_text().strip()
    if args.host not in ("127.0.0.1", "::1", "localhost"):
        raise SystemExit("The gateway only binds to loopback; put the HTTPS tunnel in front of it")
    server = Gateway((args.host, args.port), Controller(args.controller, token),
                     json.loads(auth.read_text())["password_hash"], Sessions(data / "chat-sessions.json"),
                     force_secure=os.environ.get("FORGE_CHAT_FORCE_SECURE") == "1")
    print(f"Forge Chat · http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
