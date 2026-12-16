"""Durable notification outbox for Forge Link agent events: email (SMTP) and Web Push.

Design limits, stated honestly:
- Delivery is at-least-once, never exactly-once. If the provider accepts a message
  and the dispatcher dies before recording it, the lease expires and the message is
  sent again. A stable Message-ID (email) and Topic/tag (push) let clients collapse
  the duplicate; nothing here can guarantee they will.
- "accepted" means the SMTP server or push service accepted the message. It does not
  mean the mail reached a mailbox or the notification was shown on a device.
- Notifications carry fixed Spanish templates and safe identifiers only, never the
  event's free-text message, logs or payloads.

Only the standard library is needed to enqueue, configure and send email. Web Push
needs the optional pinned dependencies in requirements-notifications.txt; without
them the push channel reports itself blocked and nothing is sent.
"""
from __future__ import annotations

import base64
import datetime
import email.policy
import hashlib
import importlib.util
import json
import os
import re
import secrets
import smtplib
import socket
import sqlite3
import ssl
import stat
import sys
import time
import urllib.parse

import deployment_maintenance
from contextlib import contextmanager
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import format_datetime

CHANNELS = ("email", "push")
# Fixed templates: (label, sentence). The event's own message is never included.
TEMPLATES = {
    "mission.approval_required": ("Aprobación requerida", "La misión espera tu aprobación."),
    "mission.failed": ("Misión con error", "La misión informó un error."),
    "agent.rate_limited": ("Límite de uso alcanzado", "El agente espera a que se restablezca su cuota."),
    "mission.completed": ("Misión completada", "La misión informó que terminó."),
    "subscription.reset": ("Cuota restablecida", "El proveedor confirmó el restablecimiento de una ventana de uso."),
}
AGENT_LABELS = {"claude": "Claude", "codex": "Codex", "grok": "Grok", "system": "Sistema"}
URGENCY = {"mission.approval_required": "high", "mission.failed": "high"}

EMAIL_DEVICE = "primary"
MAX_ATTEMPTS = 3
BACKOFF = (60, 300)          # Seconds before the 2nd and 3rd attempts.
MAX_RETRY_AFTER = 3600       # Cap for a provider's Retry-After.
LEASE_SECONDS = 120          # A claim older than this is presumed crashed and reclaimed.
MAX_AGE = 86400              # Pending or blocked deliveries older than this expire unsent.
RETENTION = 30 * 86400       # Finished delivery rows are pruned after this.
MAX_SUBSCRIPTIONS = 20
MAX_ENDPOINT = 2048
DEFAULT_TTL = 86400
# "blocked" is not final: it resumes when its channel returns, or expires after MAX_AGE.
TERMINAL = ("accepted", "failed", "cancelled", "expired")
# Work not yet handed to a transport; cancelling it guarantees it is never sent.
QUEUED = ("pending", "sending", "blocked")

IDENTIFIER = re.compile(r"[a-zA-Z0-9._:-]{1,100}")
SUBSCRIPTION_ID = re.compile(r"[a-f0-9]{32}")
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

# Web Push endpoints may only point at these provider hosts (no DNS-based checks are
# needed: the names belong to the providers). Suffixes allow exactly one extra label.
PUSH_HOSTS = {
    "web.push.apple.com": "apple",
    "fcm.googleapis.com": "google",
    "updates.push.services.mozilla.com": "mozilla",
}
PUSH_SUFFIXES = {".push.apple.com": "apple", ".notify.windows.com": "microsoft"}
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
ENDPOINT_PATH = re.compile(r"/[A-Za-z0-9._~%:+=/-]{1,1900}")
ENDPOINT_QUERY = re.compile(r"[A-Za-z0-9._~%+=&/-]{1,1500}")
B64URL = re.compile(r"[A-Za-z0-9_-]+={0,2}")

# Conservative addr-spec: no quoting, comments, whitespace or line breaks can pass.
EMAIL_LOCAL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*")
SMTP_HOST = re.compile(r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")

# P-256 domain parameters, to check that a subscription key is a real curve point
# without requiring the optional cryptography package.
P256_P = 2**256 - 2**224 + 2**192 + 2**96 - 1
P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B

REASONS = {
    "config_missing": "Falta notifications.json en el directorio de datos.",
    "config_invalid": "notifications.json no es válido o no está protegido.",
    "disabled": "Canal desactivado en la configuración.",
    "password_missing": "Falta el fichero con la clave SMTP del servidor.",
    "password_unprotected": "El fichero de la clave SMTP no es un fichero privado (0600) de este usuario.",
    "password_invalid": "El fichero de la clave SMTP está vacío o contiene caracteres no válidos.",
    "recipient_missing":"Falta un destinatario autorizado.",
    "dependency_missing": "Faltan las dependencias opcionales de Web Push (requirements-notifications.txt).",
    "vapid_key_missing": "Falta la clave VAPID privada; genérala con scripts/generate_vapid.py.",
    "vapid_key_unprotected": "La clave VAPID no es un fichero privado (0600) de este usuario.",
    "vapid_key_invalid": "La clave VAPID no es una clave P-256 válida.",
}


class NotificationInvalid(ValueError):
    """Rejected input; the message is safe to return to an administrator."""


class NotificationNotFound(LookupError):
    """Unknown subscription."""


class ChannelUnavailable(RuntimeError):
    """The channel is not configured; the message is safe to show."""


class UnsafeSecret(OSError):
    """A secret file is a link, special file, foreign-owned or readable by others."""


class DeliveryError(Exception):
    """A sanitized delivery failure: `code` is a fixed identifier, never provider text."""

    def __init__(self, code, permanent=False, gone=False, retry_after=None):
        super().__init__(code)
        self.code, self.permanent, self.gone, self.retry_after = code, permanent, gone, retry_after


# --- Storage -----------------------------------------------------------------------

def create_schema(conn: sqlite3.Connection) -> None:
    from subscription_alerts import create_schema as create_reset_schema
    create_reset_schema(conn)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS notification_preferences (
            channel TEXT NOT NULL,
            kind TEXT NOT NULL,
            enabled INTEGER NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (channel, kind)
        );
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            provider TEXT NOT NULL,
            endpoint TEXT NOT NULL UNIQUE,
            p256dh TEXT NOT NULL,
            auth TEXT NOT NULL,
            vapid_key_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            revoked_at REAL,
            revoked_reason TEXT,
            last_accepted_at REAL
        );
        CREATE TABLE IF NOT EXISTS notification_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL,
            channel TEXT NOT NULL,
            device TEXT NOT NULL,
            kind TEXT NOT NULL,
            project TEXT NOT NULL,
            mission_id TEXT NOT NULL,
            agent TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at REAL NOT NULL,
            lease_token TEXT,
            lease_until REAL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            accepted_at REAL,
            error_code TEXT,
            UNIQUE (event_id, channel, device)
        );
        CREATE INDEX IF NOT EXISTS notification_outbox_due
            ON notification_outbox(status, next_attempt_at);
        CREATE INDEX IF NOT EXISTS notification_outbox_device
            ON notification_outbox(device, status);
    """)


@contextmanager
def connect(path):
    """Same transaction semantics as forge_link.Store.db()."""
    conn = sqlite3.connect(str(path), timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        deployment_maintenance.protect_schema(conn)
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def begin(conn):
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def snapshot_targets(conn: sqlite3.Connection, event: dict, now: float | None = None) -> list:
    """Capture consent and exact devices at event ingestion, inside the event's
    BEGIN IMMEDIATE transaction. Failure to read this snapshot must abort ingestion
    rather than silently acknowledge an event whose notification intent is unknown.
    """
    kind = event.get("kind")
    if kind not in TEMPLATES:
        return []
    now = time.time() if now is None else now
    if event.get("occurred_at") is not None and event["occurred_at"] < now - MAX_AGE:
        return []
    enabled = {row[0] for row in conn.execute(
        "SELECT channel FROM notification_preferences WHERE kind=? AND enabled=1", (kind,))}
    targets = [["email", EMAIL_DEVICE]] if "email" in enabled else []
    if "push" in enabled:
        targets.extend([["push", row[0]] for row in conn.execute(
            "SELECT id FROM push_subscriptions WHERE revoked_at IS NULL ORDER BY created_at")])
    return targets


def enqueue(conn: sqlite3.Connection, event: dict, now: float | None = None,
            targets=None, strict: bool = False) -> int:
    """Queue deliveries for a *newly inserted* event, inside the caller's transaction.

    Never raises: the work runs in a SAVEPOINT that is rolled back on any error, so a
    notification problem can never undo the accepted event. Re-running it for the
    same event adds nothing (UNIQUE(event_id, channel, device)). Events that occurred
    more than MAX_AGE ago (imported history) are stored but never notified.
    Returns rows added.
    """
    try:
        kind = event.get("kind")
        if kind not in TEMPLATES:
            return 0
        values = [event.get(key) for key in ("id", "project", "mission_id", "agent")]
        if not all(isinstance(v, str) and IDENTIFIER.fullmatch(v) for v in values):
            return 0
        now = time.time() if now is None else now
        occurred = event.get("occurred_at")
        if isinstance(occurred, (int, float)) and not isinstance(occurred, bool) and occurred < now - MAX_AGE:
            return 0
        conn.execute("SAVEPOINT notification_enqueue")
        try:
            chosen = snapshot_targets(conn, event, now=now) if targets is None else targets
            added = 0
            for channel, device in chosen:
                # Consent can be revoked after the original snapshot was written.
                # A later opt-in never adds new targets to an old event.
                if not preference_enabled(conn, channel, kind):
                    continue
                if channel == "push" and conn.execute(
                        "SELECT 1 FROM push_subscriptions WHERE id=? AND revoked_at IS NULL",
                        (device,)).fetchone() is None:
                    continue
                added += conn.execute(
                    "INSERT OR IGNORE INTO notification_outbox (event_id,channel,device,kind,project,"
                    "mission_id,agent,status,next_attempt_at,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,'pending',?,?,?)",
                    (values[0], channel, device, kind, values[1], values[2], values[3], now, now, now)).rowcount
            conn.execute("RELEASE notification_enqueue")
            return added
        except BaseException:
            conn.execute("ROLLBACK TO notification_enqueue")
            conn.execute("RELEASE notification_enqueue")
            raise
    except Exception as exc:
        print("Aviso: no se encolaron notificaciones:", type(exc).__name__, file=sys.stderr)
        if strict:
            raise
        return 0


def recover_pending(conn: sqlite3.Connection, now: float | None = None,
                    limit: int = 100) -> int:
    """Rebuild only missing rows whose consent snapshot existed at event time.
    The caller owns BEGIN IMMEDIATE. Unique(event_id,channel,device) and the
    pending marker make this safe under duplicate events, crashes and restarts.
    """
    now = time.time() if now is None else now
    rows = conn.execute(
        "SELECT id,project,mission_id,agent,kind,occurred_at,received_at,"
        "notification_targets FROM agent_events WHERE notification_pending=1 "
        "ORDER BY received_at, id LIMIT ?", (limit,)).fetchall()
    completed = 0
    for row in rows:
        # Expired intents are retired, never delivered late after a long outage.
        if row["received_at"] < now - MAX_AGE or row["occurred_at"] < now - MAX_AGE:
            conn.execute("UPDATE agent_events SET notification_pending=0 WHERE id=?", (row["id"],))
            continue
        try:
            targets = json.loads(row["notification_targets"])
            enqueue(conn, dict(row), now=now, targets=targets, strict=True)
        except Exception as exc:
            print("Aviso pendiente de recuperación:", type(exc).__name__, file=sys.stderr)
            continue
        conn.execute("UPDATE agent_events SET notification_pending=0 WHERE id=?", (row["id"],))
        completed += 1
    from subscription_alerts import recover_pending as recover_resets
    return completed + recover_resets(conn, now=now, limit=limit)


def get_preferences(conn) -> dict:
    prefs = {channel: {kind: False for kind in TEMPLATES} for channel in CHANNELS}
    for row in conn.execute("SELECT channel, kind, enabled FROM notification_preferences"):
        if row[0] in prefs and row[1] in TEMPLATES:
            prefs[row[0]][row[1]] = bool(row[2])
    return prefs


def preference_enabled(conn, channel, kind) -> bool:
    return conn.execute("SELECT 1 FROM notification_preferences WHERE channel=? AND kind=? AND enabled=1",
                        (channel, kind)).fetchone() is not None


def set_preferences(conn, data, now: float | None = None) -> dict:
    """Partial update: {"email": {"mission.failed": true}, "push": {...}}.

    Turning a kind off cancels its queued work on that channel (pending, blocked, and
    claimed but not yet handed to a transport). Turning it back on only affects new
    events: cancelled deliveries are never resent."""
    if not isinstance(data, dict) or not data or set(data) - set(CHANNELS):
        raise NotificationInvalid("Canal de notificación desconocido")
    for channel, kinds in data.items():
        if not isinstance(kinds, dict) or set(kinds) - set(TEMPLATES):
            raise NotificationInvalid("Tipo de aviso no admitido")
        if any(type(v) is not bool for v in kinds.values()):
            raise NotificationInvalid("Cada preferencia debe ser true o false")
    now = time.time() if now is None else now
    begin(conn)
    for channel, kinds in data.items():
        for kind, enabled in kinds.items():
            conn.execute(
                "INSERT INTO notification_preferences (channel,kind,enabled,updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(channel,kind) DO UPDATE SET enabled=excluded.enabled, updated_at=excluded.updated_at",
                (channel, kind, int(enabled), now))
            if not enabled:
                if kind == "subscription.reset":
                    from subscription_alerts import remove_targets
                    remove_targets(conn, channel)
                # Even when the outbox is damaged, removing original pending
                # recipients must be durable. Turning the preference back on
                # never resurrects these older notification intents.
                rows = conn.execute(
                    "SELECT id, notification_targets FROM agent_events "
                    "WHERE notification_pending=1 AND kind=?", (kind,)).fetchall()
                for row in rows:
                    old = json.loads(row["notification_targets"])
                    remaining = [target for target in old if target[0] != channel]
                    if len(remaining) != len(old):
                        conn.execute(
                            "UPDATE agent_events SET notification_targets=?, notification_pending=? WHERE id=?",
                            (json.dumps(remaining, separators=(",", ":")), int(bool(remaining)), row["id"]))
                conn.execute("SAVEPOINT cancel_delivery")
                try:
                    conn.execute(
                        "UPDATE notification_outbox SET status='cancelled', error_code='preference_disabled', "
                        "lease_token=NULL, lease_until=NULL, updated_at=? "
                        f"WHERE channel=? AND kind=? AND status IN ({','.join('?' * len(QUEUED))})",
                        (now, channel, kind, *QUEUED))
                    conn.execute("RELEASE cancel_delivery")
                except sqlite3.DatabaseError as exc:
                    conn.execute("ROLLBACK TO cancel_delivery")
                    conn.execute("RELEASE cancel_delivery")
                    # The disabled preference is still authoritative: confirm()
                    # never hands disabled notifications to a transport.
                    print("Aviso: cancelación física de outbox pendiente:",
                          type(exc).__name__, file=sys.stderr)
    return get_preferences(conn)


# --- Push subscriptions ------------------------------------------------------------

def push_provider(host: str) -> str | None:
    labels = host.split(".")
    if not 2 <= len(labels) <= 10 or not all(HOST_LABEL.fullmatch(label) for label in labels):
        return None
    if host in PUSH_HOSTS:
        return PUSH_HOSTS[host]
    for suffix, provider in PUSH_SUFFIXES.items():
        if host.endswith(suffix) and "." not in host[:-len(suffix)]:
            return provider
    return None


def validate_endpoint(value) -> tuple[str, str]:
    """Return (endpoint, provider) for an HTTPS URL on a trusted push service, or raise."""
    bad = NotificationInvalid("Destino de push no admitido")
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_ENDPOINT or not value.isascii():
        raise bad
    if any(ch.isspace() or ch in "\\#@" or ord(ch) < 33 for ch in value):
        raise bad
    parts = urllib.parse.urlsplit(value)
    if parts.scheme != "https" or parts.fragment:
        raise bad
    host, sep, port = parts.netloc.partition(":")
    if (sep and port != "443") or host != host.lower():
        raise bad
    provider = push_provider(host)
    if provider is None or not ENDPOINT_PATH.fullmatch(parts.path):
        raise bad
    if parts.query and not ENDPOINT_QUERY.fullmatch(parts.query):
        raise bad
    return value, provider


def b64url_bytes(value, limit: int) -> bytes:
    if not isinstance(value, str) or not 1 <= len(value) <= limit or not B64URL.fullmatch(value):
        raise NotificationInvalid("Clave de suscripción inválida")
    text = value.rstrip("=")
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError:
        raise NotificationInvalid("Clave de suscripción inválida") from None
    # Canonical encoding only: stray trailing bits would let two strings share a key.
    if base64.urlsafe_b64encode(raw).decode().rstrip("=") != text:
        raise NotificationInvalid("Clave de suscripción inválida")
    return raw


def p256_point(raw: bytes) -> bool:
    if len(raw) != 65 or raw[0] != 4:
        return False
    x, y = int.from_bytes(raw[1:33], "big"), int.from_bytes(raw[33:], "big")
    if x >= P256_P or y >= P256_P:
        return False
    return (y * y - (x * x * x - 3 * x + P256_B)) % P256_P == 0


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def validate_subscription(data) -> dict:
    """Validates {"name": str, "subscription": PushSubscription.toJSON()}."""
    if not isinstance(data, dict) or set(data) - {"name", "subscription"}:
        raise NotificationInvalid("Campos de suscripción no permitidos")
    name = data.get("name", "Dispositivo")
    if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 60
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)):
        raise NotificationInvalid("Nombre de dispositivo inválido")
    sub = data.get("subscription")
    # expirationTime is part of PushSubscription.toJSON(); it is accepted and ignored.
    if not isinstance(sub, dict) or set(sub) - {"endpoint", "keys", "expirationTime"}:
        raise NotificationInvalid("Suscripción inválida")
    endpoint, provider = validate_endpoint(sub.get("endpoint"))
    keys = sub.get("keys")
    if not isinstance(keys, dict) or set(keys) != {"p256dh", "auth"}:
        raise NotificationInvalid("Claves de suscripción incompletas")
    p256dh = b64url_bytes(keys["p256dh"], 100)
    if not p256_point(p256dh):
        raise NotificationInvalid("La clave p256dh no es un punto P-256 sin comprimir")
    auth = b64url_bytes(keys["auth"], 32)
    if len(auth) != 16:
        raise NotificationInvalid("El secreto auth debe tener 16 bytes")
    return {"name": name.strip(), "endpoint": endpoint, "provider": provider,
            "p256dh": b64url(p256dh), "auth": b64url(auth)}


def key_id(public_key: str) -> str:
    return hashlib.sha256(public_key.encode()).hexdigest()[:16]


def register_subscription(conn, data, vapid_public_key: str, now: float | None = None) -> dict:
    """Store a browser subscription bound to the current VAPID key. Re-registering the
    same endpoint refreshes its keys and name and keeps its ID."""
    item = validate_subscription(data)
    now = time.time() if now is None else now
    begin(conn)
    row = conn.execute("SELECT id FROM push_subscriptions WHERE endpoint=? AND revoked_at IS NULL",
                       (item["endpoint"],)).fetchone()
    if row:
        sid = row[0]
        conn.execute("UPDATE push_subscriptions SET name=?, p256dh=?, auth=?, vapid_key_id=? WHERE id=?",
                     (item["name"], item["p256dh"], item["auth"], key_id(vapid_public_key), sid))
    else:
        active = conn.execute("SELECT COUNT(*) FROM push_subscriptions WHERE revoked_at IS NULL").fetchone()[0]
        if active >= MAX_SUBSCRIPTIONS:
            raise NotificationInvalid("Demasiados dispositivos; revoca alguno antes de añadir otro")
        sid = secrets.token_hex(16)
        conn.execute(
            "INSERT INTO push_subscriptions (id,name,provider,endpoint,p256dh,auth,vapid_key_id,created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (sid, item["name"], item["provider"], item["endpoint"], item["p256dh"], item["auth"],
             key_id(vapid_public_key), now))
    return {"id": sid, "name": item["name"], "provider": item["provider"]}


def list_subscriptions(conn) -> list:
    """IDs, names and provider labels only: never endpoints or keys."""
    return [dict(row) for row in conn.execute(
        "SELECT id, name, provider, created_at, revoked_at, revoked_reason, last_accepted_at "
        "FROM push_subscriptions ORDER BY created_at DESC LIMIT 100")]


def revoke_subscription(conn, sid, reason: str = "revoked_by_admin", now: float | None = None) -> dict:
    """Disable a device at once: its queued deliveries (pending, blocked, or claimed
    but not yet handed to the push service) are cancelled, and the endpoint and keys
    are erased (re-subscribing creates a new device)."""
    if not isinstance(sid, str) or not SUBSCRIPTION_ID.fullmatch(sid):
        raise NotificationNotFound("Dispositivo no encontrado")
    now = time.time() if now is None else now
    begin(conn)
    row = conn.execute("SELECT revoked_at FROM push_subscriptions WHERE id=?", (sid,)).fetchone()
    if not row:
        raise NotificationNotFound("Dispositivo no encontrado")
    if row[0] is None:
        from subscription_alerts import remove_targets
        remove_targets(conn, "push", sid)
        conn.execute(
            "UPDATE push_subscriptions SET revoked_at=?, revoked_reason=?, endpoint=?, p256dh='', auth='' "
            "WHERE id=?", (now, reason, "revoked:" + sid, sid))
    conn.execute(
        "UPDATE notification_outbox SET status='cancelled', error_code='subscription_revoked', "
        "lease_token=NULL, lease_until=NULL, updated_at=? "
        f"WHERE channel='push' AND device=? AND status IN ({','.join('?' * len(QUEUED))})", (now, sid, *QUEUED))
    return {"ok": True}


def delivery_summary(conn, limit: int = 50) -> dict:
    counts = {}
    for row in conn.execute("SELECT channel, status, COUNT(*) FROM notification_outbox GROUP BY channel, status"):
        counts.setdefault(row[0], {})[row[1]] = row[2]
    recent = [dict(row) for row in conn.execute(
        "SELECT id, event_id, channel, device, kind, project, mission_id, status, attempts, error_code, "
        "created_at, updated_at, accepted_at FROM notification_outbox ORDER BY id DESC LIMIT ?", (limit,))]
    return {"counts": counts, "recent": recent}


# --- Configuration -----------------------------------------------------------------

def open_private(path, secret: bool):
    """Open a regular file owned by this user without following a final symlink.
    Secrets must not be readable by group/others; config must not be writable by them."""
    fd = os.open(path, os.O_RDONLY | NOFOLLOW | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeSecret(str(path))
        if os.name != "nt":
            mask = 0o077 if secret else 0o022
            if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) & mask:
                raise UnsafeSecret(str(path))
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_private(path, secret: bool, limit: int = 65536) -> bytes:
    fd = open_private(path, secret)
    with os.fdopen(fd, "rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Fichero demasiado grande")
    return data


def valid_address(value) -> bool:
    if not isinstance(value, str) or len(value) > 254 or value.count("@") != 1:
        return False
    local, domain = value.split("@")
    return (len(local) <= 64 and EMAIL_LOCAL.fullmatch(local) is not None
            and SMTP_HOST.fullmatch(domain.lower()) is not None)


def check_base_url(value) -> str:
    parts = urllib.parse.urlsplit(value) if isinstance(value, str) and len(value) <= 200 else None
    if (not parts or parts.scheme != "https" or not parts.hostname or "@" in parts.netloc
            or parts.query or parts.fragment or parts.path not in ("", "/")
            or not re.fullmatch(r"[a-z0-9.-]+(:[0-9]{1,5})?", parts.netloc)):
        raise NotificationInvalid("base_url debe ser una URL HTTPS sin ruta, credenciales ni parámetros")
    return value.rstrip("/")


EMAIL_FIELDS = {"enabled", "host", "port", "security", "username", "password_file",
                "sender", "sender_name", "recipient", "timeout_seconds"}
PUSH_FIELDS = {"enabled", "vapid_private_key_file", "contact", "ttl_seconds", "timeout_seconds"}


def parse_email(raw) -> dict:
    if not isinstance(raw, dict) or set(raw) - EMAIL_FIELDS:
        raise NotificationInvalid("Sección email inválida")
    out = {"enabled": raw.get("enabled", False)}
    if type(out["enabled"]) is not bool:
        raise NotificationInvalid("email.enabled debe ser true o false")
    host = raw.get("host")
    if not isinstance(host, str) or not SMTP_HOST.fullmatch(host):
        raise NotificationInvalid("email.host inválido")
    security = raw.get("security", "ssl")
    if security not in ("ssl", "starttls"):  # There is no plaintext mode.
        raise NotificationInvalid("email.security debe ser ssl o starttls")
    port = raw.get("port", 465 if security == "ssl" else 587)
    if type(port) is not int or not 1 <= port <= 65535:
        raise NotificationInvalid("email.port inválido")
    username = raw.get("username")
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9._@+-]{1,200}", username):
        raise NotificationInvalid("email.username inválido")
    password_file = raw.get("password_file")
    if not isinstance(password_file, str) or not os.path.isabs(password_file):
        raise NotificationInvalid("email.password_file debe ser una ruta absoluta")
    sender = raw.get("sender")
    if not valid_address(sender):
        raise NotificationInvalid("email.sender inválido")
    sender_name = raw.get("sender_name", "Forge Link")
    if (not isinstance(sender_name, str) or not re.fullmatch(r"[A-Za-z0-9 ÁÉÍÓÚáéíóúÑñ._-]{1,60}", sender_name)):
        raise NotificationInvalid("email.sender_name inválido")
    recipient = raw.get("recipient")
    if recipient is not None and not valid_address(recipient):
        raise NotificationInvalid("email.recipient inválido")
    timeout = raw.get("timeout_seconds", 20)
    if type(timeout) is not int or not 5 <= timeout <= 120:
        raise NotificationInvalid("email.timeout_seconds debe estar entre 5 y 120")
    out.update(host=host, port=port, security=security, username=username, password_file=password_file,
               sender=sender, sender_name=sender_name, recipient=recipient, timeout_seconds=timeout)
    return out


def parse_push(raw) -> dict:
    if not isinstance(raw, dict) or set(raw) - PUSH_FIELDS:
        raise NotificationInvalid("Sección push inválida")
    enabled = raw.get("enabled", False)
    if type(enabled) is not bool:
        raise NotificationInvalid("push.enabled debe ser true o false")
    key_file = raw.get("vapid_private_key_file")
    if not isinstance(key_file, str) or not os.path.isabs(key_file):
        raise NotificationInvalid("push.vapid_private_key_file debe ser una ruta absoluta")
    contact = raw.get("contact")
    if not ((isinstance(contact, str) and contact.startswith("mailto:") and valid_address(contact[7:]))
            or (isinstance(contact, str) and contact.startswith("https://") and len(contact) <= 200
                and re.fullmatch(r"https://[a-z0-9.-]+(/[A-Za-z0-9._~/-]*)?", contact))):
        raise NotificationInvalid("push.contact debe ser mailto: o una URL https")
    ttl = raw.get("ttl_seconds", DEFAULT_TTL)
    if type(ttl) is not int or not 60 <= ttl <= 28 * 86400:
        raise NotificationInvalid("push.ttl_seconds debe estar entre 60 y 2419200")
    timeout = raw.get("timeout_seconds", 10)
    if type(timeout) is not int or not 3 <= timeout <= 60:
        raise NotificationInvalid("push.timeout_seconds debe estar entre 3 y 60")
    return {"enabled": enabled, "vapid_private_key_file": key_file, "contact": contact,
            "ttl_seconds": ttl, "timeout_seconds": timeout}


def load_config(path) -> dict:
    """Never raises. A missing or invalid file blocks every channel with a reason code;
    `problem` holds a safe administrator-facing message for invalid content."""
    config = {"base_url": None, "email": None, "push": None, "error": None, "problem": None}
    try:
        raw = json.loads(read_private(path, secret=False).decode("utf-8"))
    except FileNotFoundError:
        config["error"] = "config_missing"
        return config
    except (OSError, ValueError, UnicodeError, RecursionError):
        config["error"] = "config_invalid"
        return config
    try:
        if not isinstance(raw, dict) or set(raw) - {"base_url", "email", "push"}:
            raise NotificationInvalid("notifications.json solo admite base_url, email y push")
        if raw.get("base_url") is not None:
            config["base_url"] = check_base_url(raw["base_url"])
        if raw.get("email") is not None:
            config["email"] = parse_email(raw["email"])
        if raw.get("push") is not None:
            config["push"] = parse_push(raw["push"])
    except NotificationInvalid as exc:
        config.update(email=None, push=None, base_url=None, error="config_invalid", problem=str(exc))
    return config


def read_password(path) -> str:
    raw = read_private(path, secret=True, limit=4096).decode("utf-8").strip()
    if not raw or not re.fullmatch(r"[\x21-\x7e]{1,1024}", raw):
        raise ValueError("Clave SMTP vacía o con caracteres no válidos")
    return raw


def load_vapid_key(path):
    """Returns a cryptography P-256 private key. Raises ImportError, OSError or ValueError."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = serialization.load_pem_private_key(read_private(path, secret=True, limit=8192), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise ValueError("La clave VAPID debe ser P-256")
    return key


def public_key_b64(key) -> str:
    from cryptography.hazmat.primitives import serialization
    return b64url(key.public_key().public_bytes(serialization.Encoding.X962,
                                                 serialization.PublicFormat.UncompressedPoint))


def email_status(config) -> tuple[str | None, dict | None]:
    """(reason, settings): reason None means the channel can send."""
    if config["error"]:
        return config["error"], None
    settings = config["email"]
    if not settings or not settings["enabled"]:
        return "disabled", settings
    try:
        read_password(settings["password_file"])
    except FileNotFoundError:
        return "password_missing", settings
    except OSError:
        return "password_unprotected", settings
    except (ValueError, UnicodeError):
        return "password_invalid", settings
    if not settings["recipient"]:
        return "recipient_missing", settings
    return None, settings


def push_status(config) -> tuple[str | None, dict | None, object]:
    """(reason, settings, private key)."""
    if config["error"]:
        return config["error"], None, None
    settings = config["push"]
    if not settings or not settings["enabled"]:
        return "disabled", settings, None
    if any(importlib.util.find_spec(name) is None
           for name in ("pywebpush", "py_vapid", "requests", "cryptography")):
        return "dependency_missing", settings, None
    try:
        key = load_vapid_key(settings["vapid_private_key_file"])
    except ImportError:
        return "dependency_missing", settings, None
    except FileNotFoundError:
        return "vapid_key_missing", settings, None
    except OSError:
        return "vapid_key_unprotected", settings, None
    except (ValueError, TypeError):
        return "vapid_key_invalid", settings, None
    return None, settings, key


def mask_address(value):
    if not value:
        return None
    local, domain = value.split("@")
    return local[:1] + "***@" + domain


def channel_status(config) -> dict:
    """Administrator-facing status. Contains no credentials, secret paths, SMTP host,
    subscription endpoints or keys; the VAPID public key is public by design."""
    email_reason, email_settings = email_status(config)
    push_reason, _, key = push_status(config)
    return {
        "email": {"available": email_reason is None, "reason": email_reason,
                  "detail": REASONS.get(email_reason), "provider_acceptance_only": True,
                  "sender": email_settings["sender"] if email_settings else None,
                  "recipient": mask_address(email_settings["recipient"]) if email_settings else None},
        "push": {"available": push_reason is None, "reason": push_reason,
                 "detail": REASONS.get(push_reason), "provider_acceptance_only": True,
                 "vapid_public_key": public_key_b64(key) if key is not None else None},
        "problem": config["problem"],
    }


class NotificationStore:
    """Thin wrapper the HTTP layer can call. `db` is a context-manager factory such as
    forge_link.Store.db; the notification tables are created on construction."""

    def __init__(self, db, config_path):
        self.db, self.config_path = db, config_path
        with self.db() as conn:
            create_schema(conn)

    def state(self) -> dict:
        status = channel_status(load_config(self.config_path))
        with self.db() as conn:
            return {"channels": status, "kinds": list(TEMPLATES), "preferences": get_preferences(conn),
                    "subscriptions": list_subscriptions(conn), "deliveries": delivery_summary(conn)}

    def set_preferences(self, data) -> dict:
        with self.db() as conn:
            return {"preferences": set_preferences(conn, data)}

    def register_subscription(self, data) -> dict:
        reason, _, key = push_status(load_config(self.config_path))
        if reason:
            raise ChannelUnavailable(REASONS.get(reason, "Push no está configurado"))
        with self.db() as conn:
            return register_subscription(conn, data, public_key_b64(key))

    def revoke_subscription(self, sid) -> dict:
        with self.db() as conn:
            return revoke_subscription(conn, sid)


# --- Rendering ---------------------------------------------------------------------

def stable_id(row) -> str:
    return hashlib.sha256("\0".join((row["event_id"], row["channel"], row["device"])).encode()).hexdigest()[:32]


def link_path(row) -> str:
    if row["kind"] == "subscription.reset":
        return "/#suscripciones"
    return "/#mision=" + urllib.parse.quote(row["project"] + "/" + row["mission_id"], safe="/._:-")


def render(row) -> dict:
    """Fixed template. Identifiers are re-validated so a corrupted row cannot inject text."""
    for key in ("project", "mission_id", "event_id"):
        if not IDENTIFIER.fullmatch(row[key]):
            raise DeliveryError("render_invalid", permanent=True)
    label, sentence = TEMPLATES[row["kind"]]
    agent = AGENT_LABELS.get(row["agent"], "Agente")
    if row["kind"] == "subscription.reset":
        window = row["mission_id"].removeprefix(row["agent"] + "-")
        window_label = {"five_hour": "de 5 horas", "primary": "principal", "seven_day": "semanal",
                        "secondary": "secundaria", "seven_day_opus": "semanal de Opus",
                        "seven_day_sonnet": "semanal de Sonnet"}.get(window, "de uso")
        body = f"{agent}: se ha restablecido tu cuota {window_label}. Abre Suscripciones para ver el uso actual."
        return {"title": "Forge Link · Cuota restablecida", "body": body,
                "subject": f"[Forge Link] Cuota restablecida: {agent}",
                "lines": [body], "path": link_path(row), "tag": "forge-" + stable_id(row)}
    return {"title": "Forge Link · " + label,
            "body": f"{sentence} Proyecto {row['project']} · misión {row['mission_id']} · {agent}.",
            "subject": f"[Forge Link] {label}: {row['project']}/{row['mission_id']}",
            "lines": [sentence, "", "Proyecto: " + row["project"], "Misión: " + row["mission_id"],
                      "Agente: " + agent, "Tipo: " + row["kind"]],
            "path": link_path(row), "tag": "forge-" + stable_id(row)}


def build_email(row, settings, base_url, now: float) -> EmailMessage:
    content = render(row)
    msg = EmailMessage(policy=email.policy.SMTP)
    msg["From"] = Address(display_name=settings["sender_name"], addr_spec=settings["sender"])
    msg["To"] = Address(addr_spec=settings["recipient"])
    msg["Subject"] = content["subject"]
    msg["Date"] = format_datetime(datetime.datetime.fromtimestamp(now, datetime.timezone.utc))
    msg["Message-ID"] = "<" + stable_id(row) + "." + "forge-link@" + settings["sender"].split("@")[1] + ">"
    msg["Auto-Submitted"] = "auto-generated"
    msg["X-Auto-Response-Suppress"] = "All"
    lines = list(content["lines"])
    if base_url:
        lines += ["", "Abrir Forge Link: " + base_url + content["path"]]
    lines += ["", "Aviso automático de Forge Link. No incluye el texto del evento; consulta el panel."]
    msg.set_content("\n".join(lines) + "\n")
    return msg


# --- Transports --------------------------------------------------------------------

class SMTPTransport:
    """Verified TLS only: implicit TLS ("ssl") or mandatory STARTTLS. There is no
    plaintext or unverified mode, and no switch to add one."""

    def __init__(self, settings):
        self.settings = settings

    def context(self):
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        return context

    def send(self, message: EmailMessage) -> None:
        s = self.settings
        try:
            password = read_password(s["password_file"])
        except (OSError, ValueError, UnicodeError):
            raise DeliveryError("smtp_password_unavailable", permanent=True) from None
        client = None
        try:
            if s["security"] == "ssl":
                client = smtplib.SMTP_SSL(s["host"], s["port"], timeout=s["timeout_seconds"], context=self.context())
            else:
                client = smtplib.SMTP(s["host"], s["port"], timeout=s["timeout_seconds"])
                client.ehlo()
                if not client.has_extn("starttls"):
                    raise DeliveryError("smtp_starttls_unavailable")
                client.starttls(context=self.context())
                client.ehlo()
            client.login(s["username"], password)
            client.send_message(message, from_addr=s["sender"], to_addrs=[s["recipient"]])
        except DeliveryError:
            raise
        except smtplib.SMTPAuthenticationError:
            raise DeliveryError("smtp_auth", permanent=True) from None
        except smtplib.SMTPSenderRefused:
            raise DeliveryError("smtp_sender_refused", permanent=True) from None
        except smtplib.SMTPRecipientsRefused:
            raise DeliveryError("smtp_recipient_refused", permanent=True) from None
        except smtplib.SMTPResponseException as exc:
            raise DeliveryError("smtp_" + str(int(exc.smtp_code)), permanent=500 <= exc.smtp_code < 600) from None
        except (ssl.SSLError, ssl.CertificateError):
            raise DeliveryError("smtp_tls") from None
        except (socket.timeout, TimeoutError):
            raise DeliveryError("smtp_timeout") from None
        except (smtplib.SMTPException, OSError):
            raise DeliveryError("smtp_connect") from None
        finally:
            if client is not None:
                try:
                    client.quit()  # The message is already accepted; QUIT failures don't matter.
                except (smtplib.SMTPException, OSError):
                    client.close()


def no_redirect_session():
    """requests.Session that never follows redirects and ignores proxy/netrc/CA
    environment variables, so the VAPID Authorization header only goes to the
    validated endpoint."""
    import requests

    class NoRedirectSession(requests.Session):
        def __init__(self):
            super().__init__()
            self.trust_env = False
            self.max_redirects = 0

        def request(self, method, url, **kwargs):
            kwargs["allow_redirects"] = False
            return super().request(method, url, **kwargs)

        def get_redirect_target(self, response):
            return None

    return NoRedirectSession()


def push_error(status, retry_after=None) -> DeliveryError:
    if status in (404, 410):
        return DeliveryError("push_gone", permanent=True, gone=True)
    if status is None:
        return DeliveryError("push_error")
    if 300 <= status < 400:
        return DeliveryError("push_redirect", permanent=True)
    if status == 429 or status >= 500:
        delay = None
        if isinstance(retry_after, str) and retry_after.strip().isdigit():
            delay = min(int(retry_after.strip()), MAX_RETRY_AFTER)
        return DeliveryError("push_http_" + str(status), retry_after=delay)
    return DeliveryError("push_http_" + str(status), permanent=True)


class PushTransport:
    def __init__(self, settings, private_key, session=None):
        from py_vapid import Vapid
        self.settings = settings
        self.vapid = Vapid(private_key)
        self.session = session if session is not None else no_redirect_session()

    def send(self, subscription: dict, payload: dict, topic: str, urgency: str) -> None:
        import requests
        from pywebpush import WebPushException, webpush
        endpoint, _ = validate_endpoint(subscription["endpoint"])  # Re-checked at send time.
        host = urllib.parse.urlsplit(endpoint).hostname
        try:
            response = webpush(
                {"endpoint": endpoint, "keys": {"p256dh": subscription["p256dh"], "auth": subscription["auth"]}},
                data=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                vapid_private_key=self.vapid,
                vapid_claims={"sub": self.settings["contact"], "aud": "https://" + host},
                timeout=(5, self.settings["timeout_seconds"]),
                ttl=self.settings["ttl_seconds"],
                headers={"Topic": topic, "Urgency": urgency},
                requests_session=self.session,
                verbose=False)
        except WebPushException as exc:
            raise push_error(exc.status_code, exc.retry_after) from None
        except requests.exceptions.SSLError:
            raise DeliveryError("push_tls") from None
        except requests.exceptions.Timeout:
            raise DeliveryError("push_timeout") from None
        except requests.exceptions.TooManyRedirects:
            raise DeliveryError("push_redirect", permanent=True) from None
        except requests.exceptions.RequestException:
            raise DeliveryError("push_connect") from None
        if not 200 <= response.status_code < 300:
            raise push_error(response.status_code)


# --- Dispatcher --------------------------------------------------------------------

class Dispatcher:
    """Claims due deliveries under a lease and sends them. Safe to run as several
    processes: a row is claimed inside BEGIN IMMEDIATE and only the holder of the
    current lease token can record its outcome.

    Right before each send, `confirm` rechecks the lease, the preference and the device
    in a short write transaction that commits before any network I/O. Revoking a device
    or disabling a kind therefore stops every delivery not yet handed to a transport.
    A message already handed to the SMTP server or push service cannot be recalled:
    that in-flight window (the duration of one send) is inherent and is not hidden."""

    def __init__(self, db, config, email_transport=None, push_transport=None,
                 clock=time.time, lease_seconds=LEASE_SECONDS):
        self.db, self.config, self.clock, self.lease_seconds = db, config, clock, lease_seconds
        self.email_reason, self.email_settings = email_status(config)
        self.push_reason, self.push_settings, key = push_status(config)
        self.push_key_id = key_id(public_key_b64(key)) if key is not None else None
        if self.email_reason is None and email_transport is None:
            email_transport = SMTPTransport(self.email_settings)
        if self.push_reason is None and push_transport is None:
            push_transport = PushTransport(self.push_settings, key)
        self.email_transport = email_transport if self.email_reason is None else None
        self.push_transport = push_transport if self.push_reason is None else None

    def available(self) -> list:
        return [c for c, t in (("email", self.email_transport), ("push", self.push_transport)) if t is not None]

    def housekeeping(self) -> None:
        now = self.clock()
        with self.db() as conn:
            begin(conn)
            recover_pending(conn, now=now)
            # Expiry is final, whether the row was waiting or blocked.
            conn.execute("UPDATE notification_outbox SET status='expired', error_code='too_old', updated_at=? "
                         "WHERE status IN ('pending','blocked') AND created_at < ?", (now, now - MAX_AGE))
            for channel, reason in (("email", self.email_reason), ("push", self.push_reason)):
                if reason is not None:
                    # Never pretend a channel is active: its queued rows show the reason
                    # instead of waiting silently. No attempt is spent. A crashed send
                    # whose lease ran out is parked too, keeping its attempt count.
                    conn.execute("UPDATE notification_outbox SET status='blocked', error_code=?, lease_token=NULL, "
                                 "lease_until=NULL, updated_at=? "
                                 "WHERE channel=? AND (status='pending' OR (status='sending' AND lease_until<=?))",
                                 ("channel_" + reason, now, channel, now))
                else:
                    # The channel is back: resume blocked rows that are still wanted.
                    # Attempts are kept, so a configuration gap never resets the cap.
                    conn.execute(
                        "UPDATE notification_outbox SET status='pending', error_code=NULL, updated_at=? "
                        "WHERE channel=? AND status='blocked' AND error_code LIKE 'channel!_%' ESCAPE '!' "
                        "AND created_at >= ? AND EXISTS (SELECT 1 FROM notification_preferences p "
                        "WHERE p.channel=notification_outbox.channel AND p.kind=notification_outbox.kind "
                        "AND p.enabled=1) AND (channel='email' OR EXISTS (SELECT 1 FROM push_subscriptions s "
                        "WHERE s.id=notification_outbox.device AND s.revoked_at IS NULL))",
                        (now, channel, now - MAX_AGE))
            placeholders = ",".join("?" * len(TERMINAL))
            conn.execute(f"DELETE FROM notification_outbox WHERE status IN ({placeholders}) AND updated_at < ?",
                         (*TERMINAL, now - RETENTION))

    def claim(self):
        channels = self.available()
        if not channels:
            return None
        with self.db() as conn:
            begin(conn)
            while True:
                now = self.clock()
                row = conn.execute(
                    f"SELECT * FROM notification_outbox WHERE channel IN ({','.join('?' * len(channels))}) AND "
                    "((status='pending' AND next_attempt_at<=?) OR (status='sending' AND lease_until<=?)) "
                    "ORDER BY next_attempt_at, id LIMIT 1", (*channels, now, now)).fetchone()
                if row is None:
                    return None
                job = dict(row)
                if job["attempts"] >= MAX_ATTEMPTS:
                    # A crashed last attempt, possibly parked while its channel was blocked.
                    self.close(conn, job["id"], "failed",
                               "lease_expired" if job["status"] == "sending" else "attempts_exhausted", now)
                    continue
                if not preference_enabled(conn, job["channel"], job["kind"]):
                    self.close(conn, job["id"], "cancelled", "preference_disabled", now)
                    continue
                if job["channel"] == "push":
                    sub = conn.execute("SELECT revoked_at, vapid_key_id FROM push_subscriptions WHERE id=?",
                                       (job["device"],)).fetchone()
                    if sub is None or sub["revoked_at"] is not None:
                        self.close(conn, job["id"], "cancelled", "subscription_revoked", now)
                        continue
                    if sub["vapid_key_id"] != self.push_key_id:
                        # The browser subscribed with another VAPID key; it can never succeed.
                        revoke_subscription(conn, job["device"], "vapid_key_changed", now)
                        continue
                # Endpoint and keys are not copied here: confirm() reads them at send time.
                token = secrets.token_hex(16)
                conn.execute("UPDATE notification_outbox SET status='sending', attempts=attempts+1, lease_token=?, "
                             "lease_until=?, updated_at=? WHERE id=?", (token, now + self.lease_seconds, now, job["id"]))
                job.update(lease_token=token, attempts=job["attempts"] + 1)
                return job

    @staticmethod
    def close(conn, rid, status, code, now):
        conn.execute("UPDATE notification_outbox SET status=?, error_code=?, lease_token=NULL, lease_until=NULL, "
                     "updated_at=? WHERE id=?", (status, code, now, rid))

    def confirm(self, job):
        """Last check before network I/O. Returns the send target ({} for email, the
        live subscription for push) or None when the delivery must not be sent: the
        lease was lost or reclaimed, the kind was disabled or the device revoked. The
        lease is renewed so the send gets a full lease; the transaction commits on
        return, so no database lock is held during the send."""
        with self.db() as conn:
            begin(conn)
            now = self.clock()
            row = conn.execute("SELECT status, lease_token, lease_until FROM notification_outbox WHERE id=?",
                               (job["id"],)).fetchone()
            if (row is None or row["status"] != "sending" or row["lease_token"] != job["lease_token"]
                    or row["lease_until"] <= now):
                return None  # Another dispatcher, a revocation or a preference change owns it now.
            if not preference_enabled(conn, job["channel"], job["kind"]):
                self.close(conn, job["id"], "cancelled", "preference_disabled", now)
                return None
            target = {}
            if job["channel"] == "push":
                sub = conn.execute("SELECT * FROM push_subscriptions WHERE id=?", (job["device"],)).fetchone()
                if sub is None or sub["revoked_at"] is not None or sub["vapid_key_id"] != self.push_key_id:
                    self.close(conn, job["id"], "cancelled", "subscription_revoked", now)
                    return None
                target = {"endpoint": sub["endpoint"], "p256dh": sub["p256dh"], "auth": sub["auth"]}
            conn.execute("UPDATE notification_outbox SET lease_until=? WHERE id=?",
                         (now + self.lease_seconds, job["id"]))
            return target

    def deliver(self, job) -> bool:
        """Hand the job to its transport. Returns False, without any network I/O, when
        confirm() suppresses it; raises DeliveryError when the transport fails."""
        target = self.confirm(job)
        if target is None:
            return False
        if job["channel"] == "email":
            message = build_email(job, self.email_settings, self.config["base_url"], self.clock())
            self.email_transport.send(message)
        else:
            content = render(job)
            payload = {"title": content["title"][:80], "body": content["body"][:200],
                       "tag": content["tag"], "url": content["path"]}
            self.push_transport.send(target, payload, stable_id(job), URGENCY.get(job["kind"], "normal"))
        return True

    def finish(self, job, error: DeliveryError | None) -> str:
        with self.db() as conn:
            begin(conn)
            now = self.clock()
            current = conn.execute("SELECT status, lease_token FROM notification_outbox WHERE id=?",
                                   (job["id"],)).fetchone()
            if current is None or current["status"] != "sending" or current["lease_token"] != job["lease_token"]:
                return "stale"  # Revoked or reclaimed meanwhile: that decision stands.
            if error is None:
                conn.execute("UPDATE notification_outbox SET status='accepted', accepted_at=?, error_code=NULL, "
                             "lease_token=NULL, lease_until=NULL, updated_at=? WHERE id=?", (now, now, job["id"]))
                if job["channel"] == "push":
                    conn.execute("UPDATE push_subscriptions SET last_accepted_at=? WHERE id=?", (now, job["device"]))
                return "accepted"
            if error.gone and job["channel"] == "push":
                self.close(conn, job["id"], "failed", error.code, now)
                revoke_subscription(conn, job["device"], "expired", now)
                return "failed"
            if error.permanent or job["attempts"] >= MAX_ATTEMPTS:
                self.close(conn, job["id"], "failed", error.code, now)
                return "failed"
            delay = max(BACKOFF[min(job["attempts"], len(BACKOFF)) - 1], error.retry_after or 0)
            conn.execute("UPDATE notification_outbox SET status='pending', next_attempt_at=?, error_code=?, "
                         "lease_token=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                         (now + delay, error.code, now, job["id"]))
            return "retry"

    def run_once(self, limit: int = 100) -> dict:
        self.housekeeping()
        counts = {}
        for _ in range(limit):
            job = self.claim()
            if job is None:
                break
            try:
                if not self.deliver(job):
                    counts["suppressed"] = counts.get("suppressed", 0) + 1
                    continue  # Its new state was already recorded, or belongs to someone else.
                error = None
            except DeliveryError as exc:
                error = exc
            except Exception as exc:  # Never let one delivery stop the dispatcher.
                error = DeliveryError("internal_" + type(exc).__name__[:40])
            outcome = self.finish(job, error)
            counts[outcome] = counts.get(outcome, 0) + 1
        return counts
