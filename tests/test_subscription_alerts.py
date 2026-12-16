import functools
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_events
import notifications as n
import subscription_alerts as alerts
import subscription_usage as usage


class SubscriptionResetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'forge.sqlite3'
        self.db = functools.partial(n.connect, self.path)
        with self.db() as conn:
            agent_events.create_schema(conn)
            n.create_schema(conn)
            n.set_preferences(conn, {'email': {alerts.KIND: True}}, now=1000)

    def tearDown(self):
        self.temp.cleanup()

    def snapshot(self, observed, used=80, reset=1100, provider='codex', status='ok'):
        return {provider: {'observed_at': observed, 'checked_at': observed, 'status': status,
                           'windows': [usage.window('primary', '5 horas', used, reset, 300)]}}

    def observe(self, snapshot, now=None):
        if now is None:
            now = next(iter(snapshot.values()))['observed_at']
        with self.db() as conn:
            return alerts.observe(conn, snapshot, now=now)

    def rows(self, table):
        with self.db() as conn:
            return [dict(row) for row in conn.execute('SELECT * FROM ' + table)]

    def test_seed_then_confirm_rollover_once_across_restarts(self):
        self.assertEqual(self.observe(self.snapshot(1000)), 0)
        self.assertEqual(self.observe(self.snapshot(1101, used=2, reset=19100)), 1)
        self.assertEqual(self.observe(self.snapshot(1102, used=3, reset=19100)), 0)
        self.assertEqual(self.observe(self.snapshot(1101, used=2, reset=19100)), 0)
        self.assertEqual(len(self.rows('subscription_resets')), 1)
        self.assertEqual(len(self.rows('notification_outbox')), 1)
        row = self.rows('notification_outbox')[0]
        self.assertEqual(row['kind'], alerts.KIND)
        self.assertEqual(n.render(row)['path'], '/#suscripciones')
        self.assertIn('Codex', n.render(row)['body'])
        self.assertEqual(self.rows('agent_missions'), [], 'quotas never create fake working missions')

    def test_countdown_expired_without_provider_confirmation_never_notifies(self):
        self.observe(self.snapshot(1000))
        self.assertEqual(self.observe(self.snapshot(1101)), 0)
        self.assertEqual(self.observe(self.snapshot(1102, used=0)), 0)
        self.assertEqual(self.rows('notification_outbox'), [])
        self.assertEqual(self.observe(self.snapshot(1103, used=0, reset=None)), 1)

    def test_fresh_inactive_zero_window_confirms_reset_without_next_deadline(self):
        self.observe(self.snapshot(1000))
        self.assertEqual(self.observe(self.snapshot(1101, used=0, reset=None)), 1)

    def test_unknown_stale_failed_and_early_changes_do_not_confirm(self):
        for data, now in ((self.snapshot(1101, used=None, reset=19100), 1101),
                          (self.snapshot(1001, used=2, reset=19100), 2000),
                          (self.snapshot(1101, used=2, reset=19100, status='unavailable'), 1101),
                          (self.snapshot(1050, used=2, reset=19100), 1050)):
            with self.subTest(data=data):
                with self.db() as conn:
                    conn.execute('DELETE FROM subscription_windows')
                self.observe(self.snapshot(1000))
                self.assertEqual(self.observe(data, now), 0)
        self.assertEqual(self.rows('notification_outbox'), [])

    def test_window_timestamp_jitter_and_first_expired_read_do_not_notify(self):
        self.observe(self.snapshot(1000))
        self.assertEqual(self.observe(self.snapshot(1101, used=2, reset=1130)), 0)
        with self.db() as conn:
            conn.execute('DELETE FROM subscription_windows')
        self.observe(self.snapshot(1200))
        self.assertEqual(self.observe(self.snapshot(1201, used=2, reset=19100)), 0)

    def test_no_retroactive_delivery_to_later_opt_in(self):
        with self.db() as conn:
            n.set_preferences(conn, {'email': {alerts.KIND: False}}, now=1000)
        self.observe(self.snapshot(1000))
        self.observe(self.snapshot(1101, used=2, reset=19100))
        with self.db() as conn:
            n.set_preferences(conn, {'email': {alerts.KIND: True}}, now=1102)
            n.begin(conn)
            alerts.recover_pending(conn, now=1102)
        self.assertEqual(self.rows('notification_outbox'), [])
        self.assertEqual(len(self.rows('subscription_resets')), 1)

    def test_outbox_failure_is_durable_and_recovered_idempotently(self):
        self.observe(self.snapshot(1000))
        with mock.patch.object(n, 'enqueue', side_effect=sqlite3.OperationalError('test')):
            self.observe(self.snapshot(1101, used=2, reset=19100))
        self.assertEqual(self.rows('subscription_resets')[0]['notification_pending'], 1)
        with self.db() as conn:
            n.begin(conn)
            n.recover_pending(conn, now=1102)
            n.recover_pending(conn, now=1102)
        self.assertEqual(len(self.rows('notification_outbox')), 1)
        self.assertEqual(self.rows('subscription_resets')[0]['notification_pending'], 0)

    def test_opt_out_cancels_pending_intent_even_after_reconsent(self):
        self.observe(self.snapshot(1000))
        with mock.patch.object(n, 'enqueue', side_effect=sqlite3.OperationalError('test')):
            self.observe(self.snapshot(1101, used=2, reset=19100))
        with self.db() as conn:
            n.set_preferences(conn, {'email': {alerts.KIND: False}}, now=1102)
            n.set_preferences(conn, {'email': {alerts.KIND: True}}, now=1103)
            alerts.recover_pending(conn, now=1104)
        self.assertEqual(self.rows('notification_outbox'), [])

    def test_long_outage_records_history_without_stale_push(self):
        self.observe(self.snapshot(1000))
        self.observe(self.snapshot(100000, used=2, reset=110000))
        self.assertEqual(len(self.rows('subscription_resets')), 1)
        self.assertEqual(self.rows('notification_outbox'), [])

    def test_grok_session_alone_never_seeds_or_confirms_a_reset(self):
        for connection in ('connected', 'auth_required', 'unknown'):
            for observed in (1000, 1101, 20000):
                snapshot = {'grok': {'connection': connection, 'connection_checked_at': observed,
                                     'checked_at': observed, 'status': 'unsupported'}}
                self.assertEqual(self.observe(snapshot, observed), 0)
        self.assertEqual(self.rows('subscription_windows'), [])
        self.assertEqual(self.rows('subscription_resets'), [])
        self.assertEqual(self.rows('notification_outbox'), [])

    def test_authentic_grok_window_rollover_is_labelled_grok(self):
        self.observe(self.snapshot(1000, provider='grok'))
        self.assertEqual(self.observe(self.snapshot(1101, used=2, reset=19100, provider='grok')), 1)
        row = self.rows('notification_outbox')[0]
        self.assertEqual(row['agent'], 'grok')
        self.assertIn('Grok', n.render(row)['body'])
        self.assertNotIn('Codex', n.render(row)['body'])

    @unittest.skipUnless(importlib.util.find_spec('pywebpush'), 'optional push environment required')
    def test_confirmed_reset_reaches_push_dispatcher_and_revoked_device_stays_cancelled(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key = ec.generate_private_key(ec.SECP256R1())
        key_path = Path(self.temp.name) / 'vapid.pem'
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        key_path.chmod(0o600)
        config_path = Path(self.temp.name) / 'notifications.json'
        config_path.write_text(json.dumps({'base_url': 'https://forge.example.net', 'push': {
            'enabled': True, 'vapid_private_key_file': str(key_path), 'contact': 'mailto:test@example.net'}}))
        config_path.chmod(0o600)
        subscription = {'name': 'Test device', 'subscription': {'endpoint': 'https://fcm.googleapis.com/fcm/send/test-only',
                        'keys': {'p256dh': n.public_key_b64(key), 'auth': n.b64url(bytes(range(16)))}}}
        with self.db() as conn:
            device = n.register_subscription(conn, subscription, n.public_key_b64(key), now=1000)['id']
            n.set_preferences(conn, {'email': {alerts.KIND: False}, 'push': {alerts.KIND: True}}, now=1000)
        sent = []
        class FakePush:
            def send(self, sub, payload, topic, urgency):
                sent.append(payload)
        self.observe(self.snapshot(1000))
        self.observe(self.snapshot(1101, used=2, reset=19100))
        dispatcher = n.Dispatcher(self.db, n.load_config(config_path), push_transport=FakePush(), clock=lambda: 1102)
        self.assertEqual(dispatcher.run_once().get('accepted'), 1)
        self.assertEqual(sent[0]['url'], '/#suscripciones')
        self.assertIn('Codex', sent[0]['body'])
        self.assertEqual(dispatcher.run_once(), {})
        with mock.patch.object(n, 'enqueue', side_effect=sqlite3.OperationalError('test')):
            self.observe(self.snapshot(19101, used=1, reset=37100))
        with self.db() as conn:
            n.revoke_subscription(conn, device, now=19102)
            alerts.recover_pending(conn, now=19103)
        self.assertEqual(len(self.rows('notification_outbox')), 1)
        self.assertEqual(self.rows('subscription_resets')[-1]['notification_pending'], 0)


if __name__ == '__main__':
    unittest.main()
