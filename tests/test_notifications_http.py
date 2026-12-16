"""HTTP regression tests for notification routes and atomic outbox, with no outbound sends."""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from forge_link import Controller, Store, digest


class NotificationHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "forge.sqlite3")
        self.server = Controller(("127.0.0.1", 0), self.store, {
            "url": "", "admin_hash": digest("admin-notifications"),
            "reporter_hash": digest("reporter-notifications"),
        })
        self.url = "http://127.0.0.1:" + str(self.server.server_port)
        self.server.config["url"] = self.url
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp.cleanup()

    def request(self, path, payload=None, token="admin-notifications", origin=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        if origin:
            headers["Origin"] = origin
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.url + path, data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, json.load(response)

    def code(self, path, payload=None, token="admin-notifications", origin=None):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.request(path, payload=payload, token=token, origin=origin)
        return caught.exception.code

    def event(self, suffix="001", **kwargs):
        payload = {"id": "notify-" + suffix, "mission_id": "mission-notifications",
                   "project": "forge", "agent": "claude", "kind": "mission.failed",
                   "message": "No incluir este texto en un correo.",
                   "occurred_at": time.time()}
        payload.update(kwargs)
        return payload

    def deliveries(self):
        with self.store.db() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT event_id,channel,device,status FROM notification_outbox ORDER BY id")]

    def test_admin_only_defaults_and_error_codes(self):
        status, state = self.request("/api/notifications")
        self.assertEqual(status, 200)
        self.assertFalse(state["preferences"]["email"]["mission.failed"])
        self.assertFalse(state["preferences"]["push"]["mission.failed"])
        self.assertFalse(state["channels"]["email"]["available"])
        self.assertNotIn("password_file", json.dumps(state))
        self.assertEqual(self.code("/api/notifications", token="reporter-notifications"), 401)
        self.assertEqual(self.code("/api/notifications/preferences",
                                   {"email": {"mission.failed": True}},
                                   token="reporter-notifications"), 401)
        self.assertEqual(self.code("/api/notifications/preferences",
                                   {"email": {"mission.progress": True}}), 400)
        self.assertEqual(self.code("/api/notifications/preferences",
                                   {"email": {"mission.failed": True}},
                                   origin="https://evil.example"), 403)
        self.assertEqual(self.code("/api/notifications/push/subscriptions",
                                   {"name": "Mi iPhone", "subscription": {}}), 409)
        self.assertEqual(self.code(
            "/api/notifications/push/subscriptions/" + "0" * 32 + "/revoke", {}), 404)

    def test_new_event_enqueued_once_after_opt_in_and_duplicate_skipped(self):
        # Before opt-in, received events do not create notifications retroactively.
        first = self.event("001")
        self.request("/api/agent-events", first, token="reporter-notifications")
        self.assertEqual(self.deliveries(), [])
        status, updated = self.request(
            "/api/notifications/preferences", {"email": {"mission.failed": True}})
        self.assertEqual(status, 200)
        self.assertTrue(updated["preferences"]["email"]["mission.failed"])
        second = self.event("002")
        status, result = self.request("/api/agent-events", second, token="reporter-notifications")
        self.assertEqual(status, 201)
        self.assertFalse(result["duplicate"])
        self.assertTrue(self.request("/api/agent-events", second,
                                     token="reporter-notifications")[1]["duplicate"])
        self.assertEqual(self.code("/api/agent-events",
                                   dict(second, message="conflict"),
                                   token="reporter-notifications"), 409)
        rows = self.deliveries()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["event_id"], rows[0]["channel"], rows[0]["status"]),
                         ("notify-002", "email", "pending"))
        self.assertEqual(len(self.request("/api/state")[1]["agent_events"]), 2)
        # No transport or credentials have been activated merely by changing preferences.
        self.assertFalse(self.request("/api/notifications")[1]["channels"]["email"]["available"])
        self.request("/api/notifications/preferences", {"email": {"mission.failed": False}})
        self.assertEqual(self.deliveries()[0]["status"], "cancelled")
        self.request("/api/agent-events", self.event("003"), token="reporter-notifications")
        self.assertEqual(len(self.deliveries()), 1)

    def test_outbox_failure_does_not_rollback_valid_event(self):
        self.request("/api/notifications/preferences", {"email": {"mission.failed": True}})
        with self.store.db() as conn:
            conn.execute("DROP TABLE notification_outbox")
        status, outcome = self.request("/api/agent-events",
                                       self.event("safe"), token="reporter-notifications")
        self.assertEqual((status, outcome["duplicate"]), (201, False))
        with self.store.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM agent_events WHERE id='notify-safe'").fetchone()[0], 1)


    def test_missing_outbox_repaired_on_exact_duplicate(self):
        from notifications import create_schema
        self.request("/api/notifications/preferences", {"email": {"mission.failed": True}})
        ev = self.event("replay")
        with self.store.db() as conn:
            conn.execute("DROP TABLE notification_outbox")
        status, value = self.request("/api/agent-events", ev, token="reporter-notifications")
        self.assertEqual((status, value["duplicate"]), (201, False))
        with self.store.db() as conn:
            row = conn.execute("SELECT notification_pending, notification_targets FROM agent_events "
                               "WHERE id=?", (ev["id"],)).fetchone()
            self.assertEqual(row["notification_pending"], 1)
            self.assertEqual(json.loads(row["notification_targets"]), [["email", "primary"]])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM agent_events").fetchone()[0], 1)
            create_schema(conn)
        self.assertTrue(self.request("/api/agent-events", ev,
                                     token="reporter-notifications")[1]["duplicate"])
        self.assertEqual([(x["event_id"], x["status"]) for x in self.deliveries()],
                         [(ev["id"], "pending")])
        self.assertTrue(self.request("/api/agent-events", ev,
                                     token="reporter-notifications")[1]["duplicate"])
        self.assertEqual(len(self.deliveries()), 1)
        with self.store.db() as conn:
            self.assertEqual(conn.execute("SELECT notification_pending FROM agent_events "
                                          "WHERE id=?", (ev["id"],)).fetchone()[0], 0)
        self.assertNotIn("notification_targets", json.dumps(self.request("/api/state")[1]))

    def test_dispatcher_recovers_after_table_repair_without_reporter_retry(self):
        from notifications import create_schema, Dispatcher, load_config
        self.request("/api/notifications/preferences", {"email": {"mission.failed": True}})
        ev = self.event("dispatcher")
        with self.store.db() as conn:
            conn.execute("DROP TABLE notification_outbox")
        self.request("/api/agent-events", ev, token="reporter-notifications")
        with self.store.db() as conn:
            create_schema(conn)
        # No SMTP credentials: the recovered row will be explicitly blocked, not sent.
        dispatcher = Dispatcher(self.store.db, load_config(Path(self.temp.name) / "notifications.json"))
        self.assertEqual(dispatcher.run_once(), {})
        self.assertEqual([(x["event_id"], x["status"]) for x in self.deliveries()],
                         [(ev["id"], "blocked")])
        with self.store.db() as conn:
            self.assertEqual(conn.execute("SELECT notification_pending FROM agent_events "
                                          "WHERE id=?", (ev["id"],)).fetchone()[0], 0)

    def test_new_opt_in_does_not_backfill_old_unconsented_event(self):
        first = self.event("unconsented")
        self.request("/api/agent-events", first, token="reporter-notifications")
        self.request("/api/notifications/preferences", {"email": {"mission.failed": True}})
        self.request("/api/agent-events", first, token="reporter-notifications")
        from notifications import Dispatcher, load_config
        Dispatcher(self.store.db, load_config(Path(self.temp.name) / "notifications.json")).run_once()
        self.assertEqual(self.deliveries(), [])

    def test_opt_out_suppresses_recovery(self):
        from notifications import create_schema, Dispatcher, load_config
        self.request("/api/notifications/preferences", {"email": {"mission.failed": True}})
        ev = self.event("optout")
        with self.store.db() as conn:
            conn.execute("DROP TABLE notification_outbox")
        self.request("/api/agent-events", ev, token="reporter-notifications")
        with self.store.db() as conn:
            create_schema(conn)
        self.request("/api/notifications/preferences", {"email": {"mission.failed": False}})
        Dispatcher(self.store.db, load_config(Path(self.temp.name) / "notifications.json")).run_once()
        self.assertEqual(self.deliveries(), [])

    def test_opt_out_then_back_in_does_not_resurrect_damaged_outbox_intent(self):
        from notifications import create_schema, Dispatcher, load_config
        self.request("/api/notifications/preferences", {"email": {"mission.failed": True}})
        ev = self.event("withdraw")
        with self.store.db() as conn:
            conn.execute("DROP TABLE notification_outbox")
        self.request("/api/agent-events", ev, token="reporter-notifications")
        # Revocation must persist even while the outbox table does not exist.
        self.request("/api/notifications/preferences", {"email": {"mission.failed": False}})
        with self.store.db() as conn:
            row = conn.execute("SELECT notification_pending, notification_targets "
                               "FROM agent_events WHERE id=?", (ev["id"],)).fetchone()
            self.assertEqual(row["notification_pending"], 0)
            self.assertEqual(json.loads(row["notification_targets"]), [])
            create_schema(conn)
        self.request("/api/notifications/preferences", {"email": {"mission.failed": True}})
        self.request("/api/agent-events", ev, token="reporter-notifications")
        Dispatcher(self.store.db, load_config(Path(self.temp.name) / "notifications.json")).run_once()
        self.assertEqual(self.deliveries(), [])

    def test_mission_deep_link_fetches_exact_mission_even_if_list_is_limited(self):
        self.request("/api/agent-events", self.event("deep"), token="reporter-notifications")
        status, response = self.request("/api/missions/forge/mission-notifications")
        self.assertEqual(status, 200)
        self.assertEqual(response["mission"]["mission_id"], "mission-notifications")
        self.assertEqual(response["events"][0]["id"], "notify-deep")
        self.assertNotIn("notification_targets", json.dumps(response))
        self.assertEqual(self.code("/api/missions/forge/mission-notifications",
                                   token="reporter-notifications"), 401)
        self.assertEqual(self.code("/api/missions/forge/not-present"), 404)
        self.assertEqual(self.code("/api/missions/%2e%2e/not-present"), 400)

    def test_subscription_routes_are_wired_to_notification_store(self):
        item = {"name": "iPhone", "subscription": {"endpoint": "https://example.invalid"}}
        with mock.patch.object(self.server.notifications, "register_subscription",
                               return_value={"id": "1" * 32, "name": "iPhone", "provider": "apple"}) as registered:
            status, output = self.request("/api/notifications/push/subscriptions", item)
        self.assertEqual((status, output["id"]), (201, "1" * 32))
        registered.assert_called_once_with(item)
        with mock.patch.object(self.server.notifications, "revoke_subscription",
                               return_value={"ok": True}) as revoked:
            status, output = self.request(
                "/api/notifications/push/subscriptions/" + "1" * 32 + "/revoke", {})
        self.assertEqual((status, output), (200, {"ok": True}))
        revoked.assert_called_once_with("1" * 32)


if __name__ == "__main__":
    unittest.main()
