"""Notification outbox, configuration and transport tests. No network, no real
provider: SMTP is exercised against local sockets and push through an in-process
requests adapter. Tests needing the optional Web Push dependencies are skipped when
they are not installed (run them with the project .venv)."""
import functools
import importlib.util
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import agent_events  # noqa: E402
import notifications as n  # noqa: E402

HAS_PUSH = all(importlib.util.find_spec(m) for m in ("pywebpush", "py_vapid", "requests", "cryptography"))
GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5
POINT = bytes([4]) + GX.to_bytes(32, "big") + GY.to_bytes(32, "big")
P256DH = n.b64url(POINT)
AUTH = n.b64url(bytes(range(16)))
ENDPOINT = "https://web.push.apple.com/QGuQyavXutnMH7Ilz2secret-token"
FAKE_PUBLIC = "fake-public-key"
PASSWORD = "re_test_password_never_sent"


def event(number=1, kind="mission.failed", message="TEXTO-PRIVADO del evento"):
    return {"id": f"run-001-event-{number:03d}", "mission_id": "run-001", "project": "client",
            "agent": "claude", "kind": kind, "message": message}


def subscription(endpoint=ENDPOINT, p256dh=P256DH, auth=AUTH, name="iPhone"):
    return {"name": name, "subscription": {"endpoint": endpoint, "expirationTime": None,
                                           "keys": {"p256dh": p256dh, "auth": auth}}}


class FakeEmail:
    def __init__(self, errors=(), delay=0.0):
        self.sent, self.errors, self.delay, self.lock = [], list(errors), delay, threading.Lock()

    def send(self, message):
        time.sleep(self.delay)
        with self.lock:
            if self.errors:
                raise self.errors.pop(0)
            self.sent.append(message)


class FakePush:
    def __init__(self, errors=()):
        self.sent, self.errors = [], list(errors)

    def send(self, sub, payload, topic, urgency):
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append((sub, payload, topic, urgency))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        os.chmod(self.dir, 0o700)
        self.db_path = self.dir / "forge.sqlite3"
        self.db = functools.partial(n.connect, self.db_path)
        with self.db() as c:
            c.execute("PRAGMA journal_mode=WAL")
            agent_events.create_schema(c)
            n.create_schema(c)
        self.now = [1_800_000_000.0]
        self.config_path = self.dir / "notifications.json"
        self.password_file = self.dir / "resend-api-key"

    def tearDown(self):
        self.tmp.cleanup()

    def clock(self):
        return self.now[0]

    def write_private(self, path, text, mode=0o600):
        path.write_text(text)
        os.chmod(path, mode)

    def configure(self, email=None, push=None, recipient="owner@example.net"):
        self.write_private(self.password_file, PASSWORD + "\n")
        config = {"base_url": "https://forge.example.com",
                  "email": {"enabled": True, "host": "smtp.resend.com", "port": 465, "security": "ssl",
                            "username": "resend", "password_file": str(self.password_file),
                            "sender": "notifications@example.com", "recipient": recipient}}
        config["email"].update(email or {})
        if push is not None:
            config["push"] = push
        self.write_private(self.config_path, json.dumps(config))
        return n.load_config(self.config_path)

    def prefs(self, **channels):
        with self.db() as c:
            n.set_preferences(c, channels, now=self.now[0])

    def enqueue(self, item):
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            return n.enqueue(c, item, now=self.now[0])

    def rows(self):
        with self.db() as c:
            return [dict(r) for r in c.execute("SELECT * FROM notification_outbox ORDER BY id")]

    def add_subscription(self, **kwargs):
        with self.db() as c:
            return n.register_subscription(c, subscription(**kwargs), FAKE_PUBLIC, now=self.now[0])["id"]

    def push_dispatcher(self, transport, email=None):
        """Push needs optional dependencies and a VAPID key; for queue logic tests the
        dispatcher's push channel is replaced by a fake after construction."""
        d = n.Dispatcher(self.db, n.load_config(self.config_path), email_transport=email, clock=self.clock)
        d.push_reason, d.push_transport, d.push_key_id = None, transport, n.key_id(FAKE_PUBLIC)
        return d


class EnqueueTests(Base):
    def test_only_opted_in_kinds_and_no_duplicates(self):
        self.assertEqual(self.enqueue(event()), 0)  # Everything is off by default.
        self.prefs(email={"mission.failed": True})
        self.assertEqual(self.enqueue(event()), 1)
        self.assertEqual(self.enqueue(event()), 0)  # Same event ID: nothing extra.
        self.assertEqual(self.enqueue(event(2, kind="mission.progress")), 0)
        self.assertEqual(self.enqueue(event(3, kind="mission.completed")), 0)  # Not opted in.
        self.prefs(email={"mission.failed": False})
        self.assertEqual(self.enqueue(event(4)), 0)
        row = self.rows()[0]
        self.assertEqual((row["channel"], row["device"], row["status"]), ("email", "primary", "cancelled"))
        self.assertEqual(row["error_code"], "preference_disabled")
        self.assertEqual(row["attempts"], 0)
        self.prefs(email={"mission.failed": True})
        self.assertEqual(self.enqueue(event()), 0)
        self.assertEqual(self.rows()[0]["status"], "cancelled")
        self.assertNotIn("message", row)

    def test_push_rows_per_active_device(self):
        first = self.add_subscription()
        second = self.add_subscription(endpoint="https://fcm.googleapis.com/fcm/send/abc:def")
        with self.db() as c:
            n.revoke_subscription(c, second)
        self.prefs(push={"mission.approval_required": True}, email={"mission.approval_required": True})
        self.assertEqual(self.enqueue(event(kind="mission.approval_required")), 2)
        self.assertEqual({(r["channel"], r["device"]) for r in self.rows()}, {("email", "primary"), ("push", first)})

    def test_failure_never_rolls_back_the_event(self):
        self.prefs(email={"mission.failed": True})
        with self.db() as c:
            c.execute("DROP TABLE notification_outbox")
        item = event()
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT INTO agent_events (id,mission_id,project,agent,kind,message,occurred_at,received_at) "
                      "VALUES (?,?,?,?,?,?,?,?)", (item["id"], item["mission_id"], item["project"], item["agent"],
                                                   item["kind"], item["message"], self.now[0], self.now[0]))
            with mock.patch("sys.stderr"):
                self.assertEqual(n.enqueue(c, item, now=self.now[0]), 0)
        with self.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM agent_events").fetchone()[0], 1)

    def test_enqueue_is_atomic_with_the_event_transaction(self):
        self.prefs(email={"mission.failed": True})
        with self.assertRaises(RuntimeError):
            with self.db() as c:
                c.execute("BEGIN IMMEDIATE")
                n.enqueue(c, event(), now=self.now[0])
                raise RuntimeError("the event insert failed afterwards")
        self.assertEqual(self.rows(), [])

    def test_malformed_identifiers_are_not_queued(self):
        self.prefs(email={"mission.failed": True})
        self.assertEqual(self.enqueue(dict(event(), project="bad project\r\nBcc: x")), 0)

    def test_preferences_validation(self):
        with self.db() as c:
            for bad in ({}, {"sms": {}}, {"email": {"mission.progress": True}}, {"email": {"mission.failed": 1}},
                        {"email": []}, []):
                with self.assertRaises(n.NotificationInvalid):
                    n.set_preferences(c, bad)
            prefs = n.set_preferences(c, {"push": {"agent.rate_limited": True}})
        self.assertTrue(prefs["push"]["agent.rate_limited"])
        self.assertFalse(prefs["email"]["agent.rate_limited"])


class SubscriptionTests(Base):
    def test_endpoint_allowlist(self):
        for good in (ENDPOINT, "https://fcm.googleapis.com/fcm/send/abc:APA91bH-xyz_1",
                     "https://updates.push.services.mozilla.com/wpush/v2/gAAAAABk",
                     "https://wns2-par02p.notify.windows.com/w/?token=BQYAAAB%2bXyz",
                     "https://api.push.apple.com/3/device/abc", "https://web.push.apple.com:443/abc"):
            n.validate_endpoint(good)
        for bad in ("http://web.push.apple.com/x", "https://user@web.push.apple.com/x",
                    "https://user:pw@web.push.apple.com/x", "https://web.push.apple.com:8443/x",
                    "https://evil.example/x", "https://web.push.apple.com.evil.example/x",
                    "https://a.b.push.apple.com/x", "https://push.apple.com/x", "https://127.0.0.1/x",
                    "https://localhost/x", "https://[::1]/x", "https://WEB.PUSH.APPLE.COM/x",
                    "https://web.push.apple.com./x", "https://web.push.apple.com/x#frag",
                    "https://web.push.apple.com/", "https://web.push.apple.com", "https://web.push.apple.com/x y",
                    "https://web.push.apple.com\\@evil.example/x", "https://web.push.apple.com/" + "a" * 2100,
                    "https://fcm.googleapis.com/x?next=https://evil.example", "https://wеb.push.apple.com/x",
                    "https://web.push.apple.com/x\r\nHost: evil", 123, None, ""):
            with self.assertRaises(n.NotificationInvalid, msg=repr(bad)):
                n.validate_endpoint(bad)

    def test_key_validation(self):
        n.validate_subscription(subscription())
        off_curve = n.b64url(POINT[:-1] + bytes([POINT[-1] ^ 1]))
        compressed = n.b64url(bytes([2]) + POINT[1:33])
        cases = [dict(p256dh=off_curve), dict(p256dh=compressed), dict(p256dh=n.b64url(POINT[:64])),
                 dict(p256dh=P256DH + "A"), dict(p256dh="!!" + P256DH),
                 dict(p256dh=P256DH[:-1] + ("B" if P256DH[-1] != "B" else "C")),
                 dict(auth=n.b64url(bytes(15))), dict(auth=n.b64url(bytes(17))), dict(auth=""),
                 dict(auth="AAAA AAAA"), dict(name="a\nb"), dict(name=""), dict(name="x" * 61)]
        for case in cases:
            with self.assertRaises(n.NotificationInvalid, msg=repr(case)):
                n.validate_subscription(subscription(**case))
        for bad in ({"subscription": {"endpoint": ENDPOINT}},
                    {"subscription": {"endpoint": ENDPOINT, "keys": {"p256dh": P256DH}}},
                    {"subscription": subscription()["subscription"], "extra": 1}, "x"):
            with self.assertRaises(n.NotificationInvalid):
                n.validate_subscription(bad)

    def test_register_list_revoke_without_exposing_secrets(self):
        sid = self.add_subscription()
        self.assertEqual(self.add_subscription(name="iPhone nuevo"), sid)  # Same endpoint: same device.
        listed = json.dumps(self.list())
        for secret in (ENDPOINT, "secret-token", P256DH, AUTH):
            self.assertNotIn(secret, listed)
        self.assertIn("iPhone nuevo", listed)
        self.prefs(push={"mission.failed": True})
        self.enqueue(event())
        with self.db() as c:
            n.revoke_subscription(c, sid)
            stored = dict(c.execute("SELECT * FROM push_subscriptions WHERE id=?", (sid,)).fetchone())
        self.assertEqual((stored["p256dh"], stored["auth"]), ("", ""))
        self.assertNotIn("secret-token", stored["endpoint"])
        self.assertEqual(self.rows()[0]["status"], "cancelled")  # Disabled immediately.
        self.assertEqual(self.enqueue(event(2)), 0)
        with self.db() as c:
            for bad in ("unknown", "0" * 32, None):
                with self.assertRaises(n.NotificationNotFound):
                    n.revoke_subscription(c, bad)

    def list(self):
        with self.db() as c:
            return n.list_subscriptions(c)

    def test_subscription_limit(self):
        for i in range(n.MAX_SUBSCRIPTIONS):
            self.add_subscription(endpoint=ENDPOINT + str(i))
        with self.assertRaises(n.NotificationInvalid):
            self.add_subscription(endpoint=ENDPOINT + "x")


class ConfigTests(Base):
    def test_missing_config_blocks_every_channel(self):
        status = n.channel_status(n.load_config(self.config_path))
        self.assertFalse(status["email"]["available"])
        self.assertEqual(status["email"]["reason"], "config_missing")
        self.assertFalse(status["push"]["available"])
        self.assertIsNone(status["push"]["vapid_public_key"])

    def test_email_available_only_with_protected_secret_and_recipient(self):
        self.assertIsNone(n.channel_status(self.configure())["email"]["reason"])
        self.assertEqual(n.channel_status(self.configure(recipient=None))["email"]["reason"], "recipient_missing")
        self.configure()
        os.chmod(self.password_file, 0o644)
        self.assertEqual(n.email_status(n.load_config(self.config_path))[0], "password_unprotected")
        os.unlink(self.password_file)
        self.assertEqual(n.email_status(n.load_config(self.config_path))[0], "password_missing")
        target = self.dir / "real-key"
        self.write_private(target, PASSWORD)
        os.symlink(target, self.password_file)
        self.assertEqual(n.email_status(n.load_config(self.config_path))[0], "password_unprotected")

    def test_config_file_must_not_be_writable_by_others(self):
        self.configure()
        os.chmod(self.config_path, 0o666)
        self.assertEqual(n.load_config(self.config_path)["error"], "config_invalid")

    def test_header_injection_and_plaintext_are_rejected(self):
        for change in ({"sender": "a@b.com\r\nBcc: x@y.com"}, {"recipient": "x@y.com, z@w.com"},
                       {"recipient": "x@y.com\nSubject: hi"}, {"sender_name": "Forge\r\nBcc: x@y.com"},
                       {"sender_name": "\"Forge\" <a@b.com>"}, {"security": "none"}, {"security": "plain"},
                       {"host": "smtp.resend.com\r\n"}, {"port": "465"}, {"password_file": "relative/key"},
                       {"unexpected": True}):
            config = self.configure(email=change)
            self.assertEqual(config["error"], "config_invalid", change)
            self.assertFalse(n.channel_status(config)["email"]["available"])

    def test_status_never_exposes_credentials(self):
        self.configure()
        sid = self.add_subscription()
        self.prefs(push={"mission.failed": True}, email={"mission.failed": True})
        self.enqueue(event())
        state = n.NotificationStore(self.db, self.config_path).state()
        text = json.dumps(state)
        for secret in (PASSWORD, str(self.password_file), "smtp.resend.com", "owner@example.net",
                       ENDPOINT, "secret-token", P256DH, AUTH):
            self.assertNotIn(secret, text)
        self.assertEqual(state["channels"]["email"]["recipient"], "o***@example.net")
        self.assertEqual(state["subscriptions"][0]["id"], sid)
        self.assertNotIn("TEXTO-PRIVADO", text)

    def test_register_requires_configured_push(self):
        store = n.NotificationStore(self.db, self.config_path)
        with self.assertRaises(n.ChannelUnavailable):
            store.register_subscription(subscription())


class DispatchTests(Base):
    def test_email_template_and_stable_message_id(self):
        config = self.configure()
        self.prefs(email={"mission.failed": True})
        self.enqueue(event())
        fake = FakeEmail()
        d = n.Dispatcher(self.db, config, email_transport=fake, clock=self.clock)
        self.assertEqual(d.run_once(), {"accepted": 1})
        msg = fake.sent[0]
        self.assertEqual(msg["To"], "owner@example.net")
        self.assertIn("notifications@example.com", msg["From"])
        self.assertEqual(msg["Subject"], "[Forge Link] Misión con error: client/run-001")
        self.assertEqual(msg["Auto-Submitted"], "auto-generated")
        body = msg.get_content()
        self.assertIn("https://forge.example.com/#mision=client/run-001", body)
        self.assertNotIn("TEXTO-PRIVADO", msg.as_string())
        row = self.rows()[0]
        self.assertEqual((row["status"], row["attempts"], row["error_code"]), ("accepted", 1, None))
        rebuilt = n.build_email(row, config["email"], config["base_url"], self.now[0] + 99)
        self.assertEqual(rebuilt["Message-ID"], msg["Message-ID"])

    def test_retries_with_backoff_then_exhausted(self):
        config = self.configure()
        self.prefs(email={"mission.failed": True})
        self.enqueue(event())
        fake = FakeEmail([n.DeliveryError("smtp_timeout")] * 3)
        d = n.Dispatcher(self.db, config, email_transport=fake, clock=self.clock)
        self.assertEqual(d.run_once(), {"retry": 1})
        self.assertEqual(self.rows()[0]["next_attempt_at"], self.now[0] + 60)
        self.assertEqual(d.run_once(), {})  # Not due yet.
        self.now[0] += 60
        self.assertEqual(d.run_once(), {"retry": 1})
        self.assertEqual(self.rows()[0]["next_attempt_at"], self.now[0] + 300)
        self.now[0] += 300
        self.assertEqual(d.run_once(), {"failed": 1})
        self.now[0] += 3600
        self.assertEqual(d.run_once(), {})
        row = self.rows()[0]
        self.assertEqual((row["status"], row["attempts"], row["error_code"]), ("failed", 3, "smtp_timeout"))
        self.assertEqual(fake.sent, [])

    def test_permanent_error_is_not_retried(self):
        config = self.configure()
        self.prefs(email={"mission.failed": True})
        self.enqueue(event())
        fake = FakeEmail([n.DeliveryError("smtp_auth", permanent=True)])
        self.assertEqual(n.Dispatcher(self.db, config, email_transport=fake, clock=self.clock).run_once(), {"failed": 1})
        self.assertEqual(self.rows()[0]["attempts"], 1)

    def test_unexpected_exception_is_sanitized(self):
        config = self.configure()
        self.prefs(email={"mission.failed": True})
        self.enqueue(event())
        fake = FakeEmail([RuntimeError("smtp.resend.com said " + PASSWORD)])
        n.Dispatcher(self.db, config, email_transport=fake, clock=self.clock).run_once()
        self.assertEqual(self.rows()[0]["error_code"], "internal_RuntimeError")

    def test_restart_recovery_after_crash(self):
        config = self.configure()
        self.prefs(email={"mission.failed": True})
        self.enqueue(event())
        crashed = n.Dispatcher(self.db, config, email_transport=FakeEmail(), clock=self.clock)
        self.assertIsNotNone(crashed.claim())  # Claimed, then the process "dies".
        fake = FakeEmail()
        restarted = n.Dispatcher(self.db, config, email_transport=fake, clock=self.clock)
        self.now[0] += 10
        self.assertEqual(restarted.run_once(), {})  # Lease still held.
        self.now[0] += n.LEASE_SECONDS
        self.assertEqual(restarted.run_once(), {"accepted": 1})
        self.assertEqual(self.rows()[0]["attempts"], 2)
        # A late report from the crashed holder cannot overwrite the outcome.
        self.assertEqual(crashed.finish({"id": 1, "lease_token": "old", "attempts": 1, "channel": "email"}, None), "stale")

    def test_expired_lease_at_max_attempts_fails(self):
        config = self.configure()
        self.prefs(email={"mission.failed": True})
        self.enqueue(event())
        with self.db() as c:
            c.execute("UPDATE notification_outbox SET status='sending', attempts=3, lease_token='x', lease_until=?",
                      (self.now[0] - 1,))
        fake = FakeEmail()
        n.Dispatcher(self.db, config, email_transport=fake, clock=self.clock).run_once()
        self.assertEqual((self.rows()[0]["status"], self.rows()[0]["error_code"]), ("failed", "lease_expired"))
        self.assertEqual(fake.sent, [])

    def test_concurrent_dispatchers_never_double_send(self):
        config = self.configure()
        self.prefs(email={"mission.failed": True})
        for i in range(30):
            self.enqueue(event(i))
        fake = FakeEmail(delay=0.005)
        threads = [threading.Thread(target=n.Dispatcher(self.db, config, email_transport=fake,
                                                         clock=self.clock).run_once) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        ids = [m["Message-ID"] for m in fake.sent]
        self.assertEqual(len(ids), 30)
        self.assertEqual(len(set(ids)), 30)
        self.assertTrue(all(r["status"] == "accepted" and r["attempts"] == 1 for r in self.rows()))

    def test_unconfigured_channel_is_blocked_not_sent(self):
        self.prefs(email={"mission.failed": True})
        self.enqueue(event())
        fake = FakeEmail()
        d = n.Dispatcher(self.db, n.load_config(self.config_path), email_transport=fake, clock=self.clock)
        self.assertEqual(d.run_once(), {})
        self.assertEqual((self.rows()[0]["status"], self.rows()[0]["error_code"]), ("blocked", "channel_config_missing"))
        self.assertEqual(fake.sent, [])

    def test_channel_restored_resumes_without_spending_attempts(self):
        self.configure()
        self.password_file.unlink()
        self.prefs(email={"mission.failed": True})
        self.enqueue(event())
        fake = FakeEmail()
        blocked = n.Dispatcher(self.db, n.load_config(self.config_path), email_transport=fake, clock=self.clock)
        self.assertEqual(blocked.run_once(), {})
        self.assertEqual((self.rows()[0]["status"], self.rows()[0]["attempts"]), ("blocked", 0))
        self.now[0] += 60
        self.write_private(self.password_file, PASSWORD)
        restored = n.Dispatcher(self.db, n.load_config(self.config_path), email_transport=fake, clock=self.clock)
        self.assertEqual(restored.run_once(), {"accepted": 1})
        self.assertEqual(len(fake.sent), 1)
        self.assertEqual(self.rows()[0]["attempts"], 1)

    def test_disable_after_claim_suppresses_transport(self):
        config = self.configure()
        self.prefs(email={"mission.failed": True})
        self.enqueue(event())
        fake = FakeEmail()
        dispatcher = n.Dispatcher(self.db, config, email_transport=fake, clock=self.clock)
        job = dispatcher.claim()
        self.assertIsNotNone(job)
        self.prefs(email={"mission.failed": False})
        self.assertFalse(dispatcher.deliver(job))
        self.assertEqual(fake.sent, [])
        self.prefs(email={"mission.failed": True})
        self.assertEqual(dispatcher.run_once(), {})
        self.assertEqual(self.rows()[0]["status"], "cancelled")

    def test_revoke_after_claim_suppresses_transport(self):
        self.configure()
        sid = self.add_subscription()
        self.prefs(push={"mission.failed": True})
        self.enqueue(event())
        fake = FakePush()
        dispatcher = self.push_dispatcher(fake)
        job = dispatcher.claim()
        self.assertIsNotNone(job)
        with self.db() as conn:
            n.revoke_subscription(conn, sid, now=self.clock())
        self.assertFalse(dispatcher.deliver(job))
        self.assertEqual(fake.sent, [])
        self.assertEqual(self.rows()[0]["status"], "cancelled")

    def test_reclaimed_lease_prevents_old_transport(self):
        config = self.configure()
        self.prefs(email={"mission.failed": True})
        self.enqueue(event())
        old_transport, new_transport = FakeEmail(), FakeEmail()
        old = n.Dispatcher(self.db, config, email_transport=old_transport, clock=self.clock)
        old_job = old.claim()
        self.now[0] += n.LEASE_SECONDS + 1
        current = n.Dispatcher(self.db, config, email_transport=new_transport, clock=self.clock)
        current_job = current.claim()
        self.assertNotEqual(old_job["lease_token"], current_job["lease_token"])
        self.assertFalse(old.deliver(old_job))
        self.assertTrue(current.deliver(current_job))
        self.assertEqual(current.finish(current_job, None), "accepted")
        self.assertEqual(old_transport.sent, [])
        self.assertEqual(len(new_transport.sent), 1)

    def test_old_pending_rows_expire(self):
        config = self.configure()
        self.prefs(email={"mission.failed": True})
        self.enqueue(event())
        self.now[0] += n.MAX_AGE + 1
        fake = FakeEmail()
        n.Dispatcher(self.db, config, email_transport=fake, clock=self.clock).run_once()
        self.assertEqual(self.rows()[0]["status"], "expired")
        self.assertEqual(fake.sent, [])

    def test_push_payload_and_gone_revokes_device(self):
        self.configure()
        sid = self.add_subscription()
        self.prefs(push={"mission.failed": True, "mission.approval_required": True})
        self.enqueue(event(1, kind="mission.approval_required"))
        fake = FakePush()
        self.assertEqual(self.push_dispatcher(fake).run_once(), {"accepted": 1})
        sub, payload, topic, urgency = fake.sent[0]
        self.assertEqual(sub["endpoint"], ENDPOINT)
        self.assertEqual(payload["url"], "/#mision=client/run-001")
        self.assertEqual((len(topic), urgency), (32, "high"))
        self.assertNotIn("TEXTO-PRIVADO", json.dumps(payload))
        self.enqueue(event(2))
        self.enqueue(event(3))
        gone = FakePush([n.DeliveryError("push_gone", permanent=True, gone=True)])
        self.assertEqual(self.push_dispatcher(gone).run_once(), {"failed": 1})
        statuses = [(r["status"], r["error_code"]) for r in self.rows()]
        self.assertEqual(statuses, [("accepted", None), ("failed", "push_gone"), ("cancelled", "subscription_revoked")])
        self.assertEqual(self.list_reason(sid), "expired")

    def list_reason(self, sid):
        with self.db() as c:
            return c.execute("SELECT revoked_reason FROM push_subscriptions WHERE id=?", (sid,)).fetchone()[0]

    def test_revocation_during_send_wins(self):
        self.configure()
        sid = self.add_subscription()
        self.prefs(push={"mission.failed": True})
        self.enqueue(event())
        d = self.push_dispatcher(FakePush())
        job = d.claim()
        with self.db() as c:
            n.revoke_subscription(c, sid)
        self.assertEqual(d.finish(job, None), "stale")
        self.assertEqual(self.rows()[0]["status"], "cancelled")

    def test_vapid_key_change_revokes_old_subscriptions(self):
        self.configure()
        sid = self.add_subscription()
        self.prefs(push={"mission.failed": True})
        self.enqueue(event())
        d = self.push_dispatcher(FakePush())
        d.push_key_id = n.key_id("another-key")
        self.assertEqual(d.run_once(), {})
        self.assertEqual(self.list_reason(sid), "vapid_key_changed")
        self.assertEqual(self.rows()[0]["status"], "cancelled")

    def test_push_error_mapping(self):
        self.assertTrue(n.push_error(410).gone)
        self.assertTrue(n.push_error(404).gone)
        self.assertTrue(n.push_error(302).permanent)
        self.assertTrue(n.push_error(400).permanent)
        retry = n.push_error(429, "120")
        self.assertEqual((retry.permanent, retry.retry_after, retry.code), (False, 120, "push_http_429"))
        self.assertEqual(n.push_error(503, "999999").retry_after, n.MAX_RETRY_AFTER)
        self.assertFalse(n.push_error(None).permanent)


class FakeSMTPServer(threading.Thread):
    """Single-connection local server. It never offers STARTTLS and never speaks TLS,
    so any credential reaching it would be a downgrade."""

    def __init__(self):
        super().__init__(daemon=True)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.received = b""

    def run(self):
        conn, _ = self.sock.accept()
        conn.settimeout(5)
        with conn:
            conn.sendall(b"220 local test\r\n")
            try:
                while True:
                    data = conn.recv(4096)
                    if not data:
                        break
                    self.received += data
                    line = data.strip().upper()
                    if line.startswith(b"EHLO"):
                        conn.sendall(b"250-local\r\n250 AUTH PLAIN LOGIN\r\n")
                    elif line.startswith(b"QUIT"):
                        conn.sendall(b"221 bye\r\n")
                        break
                    else:
                        conn.sendall(b"502 no\r\n")
            except OSError:
                pass
        self.sock.close()


class SMTPTransportTests(Base):
    def transport(self, security, port):
        self.write_private(self.password_file, PASSWORD)
        return n.SMTPTransport({"host": "127.0.0.1", "port": port, "security": security, "username": "resend",
                                "password_file": str(self.password_file), "sender": "notifications@example.com",
                                "sender_name": "Forge Link", "recipient": "owner@example.net", "timeout_seconds": 5})

    def message(self):
        row = dict(event(), event_id="run-001-event-001", channel="email", device="primary")
        return n.build_email(row, {"sender": "notifications@example.com", "sender_name": "Forge Link",
                                   "recipient": "owner@example.net"}, None, self.now[0])

    def test_starttls_is_mandatory(self):
        server = FakeSMTPServer()
        server.start()
        with self.assertRaises(n.DeliveryError) as caught:
            self.transport("starttls", server.port).send(self.message())
        server.join(timeout=5)
        self.assertEqual(caught.exception.code, "smtp_starttls_unavailable")
        self.assertNotIn(b"AUTH", server.received)
        self.assertNotIn(PASSWORD.encode(), server.received)

    def test_implicit_tls_never_falls_back_to_plaintext(self):
        server = FakeSMTPServer()
        server.start()
        with self.assertRaises(n.DeliveryError) as caught:
            self.transport("ssl", server.port).send(self.message())
        server.join(timeout=5)
        self.assertIn(caught.exception.code, ("smtp_tls", "smtp_connect"))
        self.assertNotIn(PASSWORD.encode(), server.received)
        self.assertNotIn(b"EHLO", server.received)

    def test_verified_context(self):
        context = self.transport("ssl", 465).context()
        self.assertEqual(context.verify_mode, n.ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_missing_password_is_permanent(self):
        transport = self.transport("ssl", 465)
        os.unlink(self.password_file)
        with self.assertRaises(n.DeliveryError) as caught:
            transport.send(self.message())
        self.assertEqual((caught.exception.code, caught.exception.permanent), ("smtp_password_unavailable", True))


@unittest.skipUnless(HAS_PUSH, "Web Push dependencies not installed (use the project .venv)")
class PushTransportTests(Base):
    def setUp(self):
        super().setUp()
        from cryptography.hazmat.primitives.asymmetric import ec
        self.key = ec.generate_private_key(ec.SECP256R1())

    def adapter(self, status, headers=None):
        import requests
        from requests.adapters import BaseAdapter

        class Adapter(BaseAdapter):
            calls = []

            def send(self, request, **kwargs):
                self.calls.append((request, kwargs))
                response = requests.Response()
                response.status_code, response.reason, response.url = status, "X", request.url
                response.headers.update(headers or {})
                response.request, response._content = request, b"provider body with details"
                return response

            def close(self):
                pass

        return Adapter()

    def send(self, status, headers=None):
        adapter = self.adapter(status, headers)
        session = n.no_redirect_session()
        session.mount("https://", adapter)
        transport = n.PushTransport({"contact": "mailto:notifications@example.com", "ttl_seconds": 86400,
                                     "timeout_seconds": 10}, self.key, session=session)
        sub = {"endpoint": ENDPOINT, "p256dh": P256DH, "auth": AUTH}
        error = None
        try:
            transport.send(sub, {"title": "Forge Link · Prueba", "body": "x", "tag": "t", "url": "/"}, "a" * 32, "high")
        except n.DeliveryError as exc:
            error = exc
        return adapter.calls, error

    def test_encrypted_request_with_vapid_and_ttl(self):
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9"}):
            calls, error = self.send(201)
        self.assertIsNone(error)
        self.assertEqual(len(calls), 1)
        request, kwargs = calls[0]
        self.assertEqual(request.url, ENDPOINT)
        self.assertTrue(request.headers["Authorization"].startswith("vapid t="))
        self.assertIn("k=" + n.public_key_b64(self.key), request.headers["Authorization"])
        self.assertEqual((request.headers["TTL"], request.headers["Topic"], request.headers["Urgency"]),
                         ("86400", "a" * 32, "high"))
        self.assertEqual(request.headers["Content-Encoding"], "aes128gcm")
        self.assertNotIn(b"Prueba", request.body)
        self.assertEqual(kwargs["timeout"], (5, 10))
        self.assertFalse(kwargs.get("proxies"))  # Proxy environment ignored.

    def test_redirect_is_never_followed(self):
        calls, error = self.send(302, {"Location": "https://evil.example/collect"})
        self.assertEqual(len(calls), 1)
        self.assertEqual((error.code, error.permanent), ("push_redirect", True))

    def test_gone_and_retry_after(self):
        self.assertTrue(self.send(410)[1].gone)
        error = self.send(429, {"Retry-After": "30"})[1]
        self.assertEqual((error.code, error.retry_after, error.permanent), ("push_http_429", 30, False))
        self.assertNotIn("provider body", str(error))

    def test_session_policy(self):
        session = n.no_redirect_session()
        self.assertFalse(session.trust_env)
        self.assertEqual(session.max_redirects, 0)

    def test_generator_and_status(self):
        secrets_dir = self.dir / "secrets"
        secrets_dir.mkdir(mode=0o700)
        key_file = secrets_dir / "vapid.pem"
        script = str(ROOT / "scripts" / "generate_vapid.py")
        result = subprocess.run([sys.executable, script, "--output", str(key_file)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(key_file).st_mode), 0o600)
        self.assertNotIn("PRIVATE", result.stdout)
        before = key_file.read_bytes()
        again = subprocess.run([sys.executable, script, "--output", str(key_file)], capture_output=True, text=True)
        self.assertNotEqual(again.returncode, 0)
        self.assertEqual(key_file.read_bytes(), before)
        shared = self.dir / "shared"
        shared.mkdir(mode=0o755)
        os.chmod(shared, 0o755)
        refused = subprocess.run([sys.executable, script, "--output", str(shared / "k.pem")], capture_output=True)
        self.assertNotEqual(refused.returncode, 0)
        self.assertFalse((shared / "k.pem").exists())

        self.configure(push={"enabled": True, "vapid_private_key_file": str(key_file),
                             "contact": "mailto:notifications@example.com"})
        store = n.NotificationStore(self.db, self.config_path)
        status = store.state()["channels"]["push"]
        self.assertTrue(status["available"])
        self.assertIn(status["vapid_public_key"], result.stdout)
        sid = store.register_subscription(subscription())["id"]
        d = n.Dispatcher(self.db, n.load_config(self.config_path), clock=self.clock)
        self.assertIsNone(d.push_reason)
        with self.db() as c:
            stored = c.execute("SELECT vapid_key_id FROM push_subscriptions WHERE id=?", (sid,)).fetchone()[0]
        self.assertEqual(stored, d.push_key_id)
        os.chmod(key_file, 0o644)
        self.assertEqual(n.push_status(n.load_config(self.config_path))[0], "vapid_key_unprotected")

    def test_pure_python_point_check_matches_cryptography(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        for _ in range(5):
            raw = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
                serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
            self.assertTrue(n.p256_point(raw))


class CLITests(Base):
    def test_dispatch_once_reports_blocked_channels(self):
        self.prefs(email={"mission.failed": True})
        self.enqueue(event())
        result = subprocess.run([sys.executable, str(ROOT / "scripts" / "dispatch_notifications.py"),
                                 "--data", str(self.dir), "--once"], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("email:bloqueado(config_missing)", result.stdout)
        self.assertEqual(self.rows()[0]["status"], "blocked")

    def test_dispatch_refuses_shared_directory(self):
        os.chmod(self.dir, 0o755)
        result = subprocess.run([sys.executable, str(ROOT / "scripts" / "dispatch_notifications.py"),
                                 "--data", str(self.dir), "--once"], capture_output=True, text=True, timeout=60)
        os.chmod(self.dir, 0o700)
        self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
