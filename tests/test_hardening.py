"""Regression tests for block A (security/correctness). Each test targets a defect
demonstrated in an earlier internal security audit."""
import concurrent.futures
import http.client
import http.server
import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / 'scripts'))
from agent_events import EventConflict, EventInvalid, MAX_EVENTS, validate
from emit_agent_event import strict_loads
from forge_link import (EXIT_UNAUTHORIZED, Controller, Fault, Store, UnsafeData, Worker, check_url, clean_info,
                        digest, lock_instance, machine_info, strict_json)

POSIX = os.name != 'nt'


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'forge.sqlite3')
        self.server = Controller(('127.0.0.1', 0), self.store, {
            'url': '', 'admin_hash': digest('admin-test'), 'reporter_hash': digest('reporter-test')})
        self.port = self.server.server_port
        self.url = 'http://127.0.0.1:%d' % self.port
        self.server.config['url'] = self.url
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp.cleanup()

    def call(self, method, path, body=None, headers=None, raw=None):
        """Returns (status, headers, decoded JSON or None) without raising on HTTP errors."""
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        h = {'Content-Type': 'application/json'} if data is not None else {}
        h.update(headers or {})
        conn.request(method, path, data, h)
        r = conn.getresponse()
        text = r.read()
        conn.close()
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        return r.status, r.headers, parsed

    def event(self, **fields):
        e = {'id': 'run-001-event-001', 'mission_id': 'run-001', 'project': 'client', 'agent': 'claude',
             'kind': 'mission.started', 'message': 'ok', 'occurred_at': int(time.time())}
        e.update(fields)
        return e

    def post_event(self, **fields):
        return self.call('POST', '/api/agent-events', self.event(**fields), {'Authorization': 'Bearer reporter-test'})

    def missions(self):
        return {m['mission_id']: m for m in self.store.snapshot()['missions']}


class EventIntegrityTests(Base):
    def race(self, payloads):
        barrier = threading.Barrier(len(payloads))
        def send(item):
            barrier.wait()
            try:
                return self.store.record_agent_event(item)
            except Exception as exc:  # noqa: BLE001 - classified by the test
                return exc
        with concurrent.futures.ThreadPoolExecutor(len(payloads)) as pool:
            return list(pool.map(send, payloads))

    def test_racing_identical_event_ids_are_all_idempotent(self):
        results = self.race([self.event() for _ in range(12)])
        errors = [r for r in results if isinstance(r, Exception)]
        self.assertEqual(errors, [], 'identical retries must never fail: %r' % errors)
        self.assertEqual(sorted(r['duplicate'] for r in results), [False] + [True] * 11)
        self.assertEqual(len(self.store.snapshot()['agent_events']), 1)

    def test_racing_conflicting_event_ids_store_exactly_one(self):
        results = self.race([self.event(message='A' if i % 2 else 'B') for i in range(12)])
        unexpected = [r for r in results if isinstance(r, Exception) and not isinstance(r, EventConflict)]
        self.assertEqual(unexpected, [])
        stored = self.store.snapshot()['agent_events']
        self.assertEqual(len(stored), 1)
        winners = [r for r in results if isinstance(r, dict) and not r['duplicate']]
        self.assertEqual(len(winners), 1)
        conflicts = [r for r in results if isinstance(r, EventConflict)]
        self.assertEqual(len(conflicts), 6, 'every payload differing from the stored one is a conflict')

    def test_old_event_after_completion_keeps_completed(self):
        t = int(time.time())
        self.assertEqual(self.post_event(id='e-complete', kind='mission.completed', occurred_at=t)[0], 201)
        self.assertEqual(self.post_event(id='e-progress', kind='mission.progress', occurred_at=t - 60)[0], 201)
        status, _, state = self.call('GET', '/api/state', headers={'Authorization': 'Bearer admin-test'})
        self.assertEqual(state['missions'][0]['status'], 'completed')
        self.assertEqual([e['id'] for e in state['agent_events']], ['e-complete', 'e-progress'])

    def test_newer_progress_does_not_reopen_finished_but_restart_does(self):
        t = int(time.time()) - 100
        self.post_event(id='e-done-0001', kind='mission.failed', occurred_at=t)
        self.post_event(id='e-late-0001', kind='mission.progress', occurred_at=t + 10)
        self.post_event(id='e-late-0002', kind='agent.resumed', occurred_at=t + 11)
        self.assertEqual(self.missions()['run-001']['status'], 'failed')
        self.post_event(id='e-restart-1', kind='mission.started', occurred_at=t + 20)
        self.assertEqual(self.missions()['run-001']['status'], 'working')

    def test_informational_events_never_erase_approval_or_quota(self):
        t = int(time.time()) - 100
        self.post_event(id='a-approval1', mission_id='m-a', kind='mission.approval_required', occurred_at=t)
        self.post_event(id='a-review-01', mission_id='m-a', kind='agent.review_completed', occurred_at=t + 5)
        self.post_event(id='a-handoff-1', mission_id='m-a', kind='agent.context_handoff', occurred_at=t + 6)
        self.post_event(id='q-limited-1', mission_id='m-q', kind='agent.rate_limited', occurred_at=t, retry_at=t + 3600)
        self.post_event(id='q-review-01', mission_id='m-q', kind='agent.review_requested', occurred_at=t + 5)
        m = self.missions()
        self.assertEqual(m['m-a']['status'], 'approval')
        self.assertEqual(m['m-q']['status'], 'waiting_quota')
        self.assertEqual(m['m-q']['retry_at'], t + 3600)
        self.assertEqual(m['m-a']['updated_at'], t + 6, 'activity time still advances')

    def test_same_timestamp_tie_is_independent_of_arrival_order(self):
        t = int(time.time())
        events = [self.event(id='tie-start-1', kind='mission.started', occurred_at=t),
                  self.event(id='tie-done-01', kind='mission.completed', occurred_at=t),
                  self.event(id='tie-review1', kind='agent.review_completed', occurred_at=t)]
        results = []
        for order in (events, events[::-1]):
            store = Store(Path(self.temp.name) / ('tie-%d.sqlite3' % len(results)))
            for e in order:
                store.record_agent_event(e)
            snap = store.snapshot()
            results.append((snap['missions'][0]['status'], [e['id'] for e in snap['agent_events']]))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0][0], 'completed')

    def test_explicit_approval_after_completion_stays_visible(self):
        t = int(time.time()) - 100
        self.post_event(id='c-done-0001', mission_id='m-c', kind='mission.completed', occurred_at=t)
        self.post_event(id='c-appr-0001', mission_id='m-c', kind='mission.approval_required', occurred_at=t + 1)
        m = self.missions()['m-c']
        self.assertEqual((m['status'], m['kind']), ('approval', 'mission.approval_required'))
        # Informational and ordinary activity reports still never reopen a finished mission.
        for i, kind in enumerate(('mission.progress', 'agent.resumed', 'mission.paused', 'agent.rate_limited',
                                  'agent.review_completed', 'agent.context_handoff')):
            mission = 'm-i%d' % i
            self.post_event(id=mission + '-done', mission_id=mission, kind='mission.completed', occurred_at=t)
            self.post_event(id=mission + '-next', mission_id=mission, kind=kind, occurred_at=t + 1)
            self.assertEqual(self.missions()[mission]['status'], 'completed', kind)
        # A later final report resolves the approval; a later restart reopens it.
        self.post_event(id='c-done-0002', mission_id='m-c', kind='mission.completed', occurred_at=t + 2)
        self.assertEqual(self.missions()['m-c']['status'], 'completed')
        self.post_event(id='c-start-001', mission_id='m-c', kind='mission.started', occurred_at=t + 3)
        self.assertEqual(self.missions()['m-c']['status'], 'working')

    def test_approval_and_completion_at_same_instant_is_approval_in_any_order(self):
        t = int(time.time())
        events = [self.event(id='same-done-01', kind='mission.completed', occurred_at=t),
                  self.event(id='same-appr-01', kind='mission.approval_required', occurred_at=t),
                  self.event(id='same-fail-01', kind='mission.failed', occurred_at=t)]
        for n, order in enumerate((events[:2], events[1::-1], events, events[::-1])):
            with self.subTest(order=[e['id'] for e in order]):
                store = Store(Path(self.temp.name) / ('same-%d.sqlite3' % n))
                for e in order:
                    store.record_agent_event(e)
                snap = store.snapshot()
                self.assertEqual(snap['missions'][0]['status'], 'approval')

    def test_mission_summary_survives_more_than_feed_cap(self):
        t = int(time.time()) - 1000
        self.store.record_agent_event(self.event(id='old-approval', mission_id='m-old', kind='mission.approval_required', occurred_at=t))
        for i in range(MAX_EVENTS + 50):
            self.store.record_agent_event(self.event(id='busy-%06d' % i, mission_id='m-busy', kind='mission.progress', occurred_at=t + 1 + i))
        snap = self.store.snapshot()
        self.assertEqual(len(snap['agent_events']), MAX_EVENTS)
        self.assertNotIn('old-approval', [e['id'] for e in snap['agent_events']])
        self.assertEqual(self.missions()['m-old']['status'], 'approval')
        self.assertEqual(snap['mission_count'], 2)

    def test_duplicate_accepted_after_time_windows_expire(self):
        now = time.time()
        first = self.event(kind='agent.rate_limited', occurred_at=now, retry_at=now + 60)
        self.assertFalse(self.store.record_agent_event(first)['duplicate'])
        for later in (now + 3600, now + 40 * 86400):
            with patch('agent_events.time') as clock:
                clock.time.return_value = later
                self.assertTrue(self.store.record_agent_event(first)['duplicate'])
                with self.assertRaises(EventConflict):
                    self.store.record_agent_event({**first, 'message': 'changed'})
        with patch('agent_events.time') as clock:
            clock.time.return_value = now + 40 * 86400
            with self.assertRaises(EventInvalid):  # A *new* stale event is still rejected.
                self.store.record_agent_event({**first, 'id': 'another-stale-event'})

    def test_omitted_occurred_at_resolves_consistently(self):
        first = self.event()
        del first['occurred_at']
        self.assertFalse(self.store.record_agent_event(first)['duplicate'])
        stored = self.store.snapshot()['agent_events'][0]['occurred_at']
        with patch('agent_events.time') as clock:
            clock.time.return_value = stored + 3600
            self.assertTrue(self.store.record_agent_event(first)['duplicate'])
        self.assertTrue(self.store.record_agent_event({**first, 'occurred_at': stored})['duplicate'])
        with self.assertRaises(EventConflict):
            self.store.record_agent_event({**first, 'occurred_at': stored - 5})
        explicit = self.event(id='explicit-time-1', occurred_at=int(stored) - 10)
        self.store.record_agent_event(explicit)
        omitted = dict(explicit)
        del omitted['occurred_at']
        self.assertTrue(self.store.record_agent_event(omitted)['duplicate'])

    def test_historical_retry_at_import(self):
        occurred = time.time() - 10 * 86400
        result = self.store.record_agent_event(self.event(kind='agent.rate_limited', occurred_at=occurred, retry_at=occurred + 3600))
        self.assertFalse(result['duplicate'])
        with self.assertRaises(EventInvalid):
            self.store.record_agent_event(self.event(id='retry-before-event', kind='agent.rate_limited',
                                                     occurred_at=occurred, retry_at=occurred - 3600))

    def test_malformed_event_objects_are_400_not_500(self):
        cases = [{'kind': []}, {'kind': {}}, {'agent': []}, {'agent': {'a': 1}}, {'id': ['x' * 10]},
                 {'occurred_at': 'yesterday'}, {'occurred_at': True}, {'retry_at': [], 'kind': 'agent.rate_limited'},
                 {'review_round': True}, {'message': 5}, {'message': 'token Bearer abcdefghijklmnopqrstuvwxyz'},
                 {'message': 'ghp_' + 'a' * 36}]
        for fields in cases:
            with self.subTest(fields=fields):
                self.assertEqual(self.post_event(**fields)[0], 400)
        auth = {'Authorization': 'Bearer reporter-test'}
        for raw in (b'[]', b'"x"', b'{"id": NaN}', b'{"occurred_at": Infinity}', b'\xff\xfe{}', b'{' * 5000):
            with self.subTest(raw=raw[:20]):
                self.assertEqual(self.call('POST', '/api/agent-events', raw=raw, headers=auth)[0], 400)
        self.assertEqual(self.store.snapshot()['agent_events'], [])

    def test_upgrade_builds_projection_and_node_revocation_column(self):
        path = Path(self.temp.name) / 'v03.sqlite3'
        t = time.time()
        with sqlite3.connect(path) as c:
            c.executescript('''
              CREATE TABLE nodes (id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
                token_hash TEXT NOT NULL, grants TEXT NOT NULL, capabilities TEXT NOT NULL DEFAULT '[]',
                paused INTEGER NOT NULL DEFAULT 0, last_seen REAL NOT NULL DEFAULT 0, info TEXT NOT NULL DEFAULT '{}');
              CREATE TABLE agent_events (id TEXT PRIMARY KEY, mission_id TEXT NOT NULL, project TEXT NOT NULL,
                agent TEXT NOT NULL, kind TEXT NOT NULL, message TEXT NOT NULL, occurred_at REAL NOT NULL,
                received_at REAL NOT NULL, retry_at REAL, review_round INTEGER);''')
            c.execute("INSERT INTO nodes(id,name,kind,token_hash,grants,info) VALUES('n1','PC','pc',?,'[\"system.info\"]',?)",
                      (digest('node-token'), json.dumps({'gpus': 5, 'compute_modes': {'python.run': 5}})))
            c.execute("INSERT INTO agent_events VALUES('e-done','m1','p','codex','mission.completed','',?,?,NULL,NULL)", (t, t))
            c.execute("INSERT INTO agent_events VALUES('e-late','m1','p','codex','mission.progress','',?,?,NULL,NULL)", (t - 60, t + 5))
        store = Store(path)
        snap = store.snapshot()
        self.assertEqual(snap['missions'][0]['status'], 'completed')
        self.assertEqual(snap['nodes'][0]['info'], {}, 'malformed legacy info is not served to the browser')
        self.assertIsNone(snap['nodes'][0]['revoked_at'])
        store.authenticate_node('n1', 'node-token')


class HttpSecurityTests(Base):
    def login_cookie(self):
        status, headers, _ = self.call('POST', '/api/login', {'token': 'admin-test'}, {'Origin': self.url})
        self.assertEqual(status, 200)
        return headers['Set-Cookie'].split(';')[0]

    def node(self, grants=('system.info', 'python.run')):
        n = self.store.add_node({'name': 'PC', 'kind': 'pc', 'grants': list(grants)})
        self.store.heartbeat(n['id'], {'capabilities': list(grants), 'info': {}})
        return n

    def test_cookie_mutation_requires_exact_origin(self):
        cookie = self.login_cookie()
        n = self.node()
        path, body = '/api/nodes/%s/pause' % n['id'], {'paused': True}
        self.assertEqual(self.call('POST', path, body, {'Cookie': cookie})[0], 403, 'cookie without Origin')
        for bad in ('null', 'http://127.0.0.1:%d.evil.example' % self.port, 'https://127.0.0.1:%d' % self.port):
            self.assertEqual(self.call('POST', path, body, {'Cookie': cookie, 'Origin': bad})[0], 403, bad)
        self.assertEqual(self.call('POST', path, body, {'Cookie': cookie, 'Origin': self.url})[0], 200)
        self.assertEqual(self.call('POST', '/api/logout', {}, {'Cookie': cookie})[0], 403)
        # Bearer API clients (CLI, Beta) need no Origin at all.
        self.assertEqual(self.call('POST', path, {'paused': False}, {'Authorization': 'Bearer admin-test'})[0], 200)

    def test_https_config_drops_localhost_origin_exception(self):
        self.server.config['url'] = 'https://forge.example.com'
        self.server.sessions['sid-test'] = time.time() + 600
        n = self.node()
        path, body = '/api/nodes/%s/pause' % n['id'], {'paused': True}
        for origin in ('http://127.0.0.1:%d' % self.port, 'http://localhost:%d' % self.port):
            self.assertEqual(self.call('POST', path, body, {'Cookie': 'forge_session=sid-test', 'Origin': origin})[0], 403)
        status, headers, _ = self.call('POST', path, body, {'Cookie': 'forge_session=sid-test', 'Origin': 'https://forge.example.com'})
        self.assertEqual(status, 200)
        self.assertIn('max-age', headers['Strict-Transport-Security'])

    def test_fetch_metadata_blocks_cross_site_api_requests(self):
        bearer = {'Authorization': 'Bearer admin-test'}
        for site in ('cross-site', 'same-site'):
            self.assertEqual(self.call('GET', '/api/state', headers={**bearer, 'Sec-Fetch-Site': site})[0], 403)
        self.assertEqual(self.call('GET', '/api/state', headers={**bearer, 'Sec-Fetch-Site': 'same-origin'})[0], 200)
        self.assertEqual(self.call('GET', '/', headers={'Sec-Fetch-Site': 'cross-site'})[0], 200, 'navigation to the app still works')

    def test_login_origin_rules_keep_cli_compatibility(self):
        self.assertEqual(self.call('POST', '/api/login', {'token': 'admin-test'})[0], 200, 'CLI login without Origin')
        self.assertEqual(self.call('POST', '/api/login', {'token': 'admin-test'}, {'Cookie': 'forge_session=old'})[0], 403)
        self.assertEqual(self.call('POST', '/api/login', {'token': 'admin-test'}, {'Origin': 'https://evil.example'})[0], 403)
        self.assertEqual(self.call('POST', '/api/login', {'token': ['admin-test']})[0], 400)

    def test_logout_and_session_expiry(self):
        cookie = self.login_cookie()
        self.assertEqual(self.call('GET', '/api/state', headers={'Cookie': cookie})[0], 200)
        status, headers, _ = self.call('POST', '/api/logout', {}, {'Cookie': cookie, 'Origin': self.url})
        self.assertEqual(status, 200)
        self.assertIn('Max-Age=0', headers['Set-Cookie'])
        self.assertEqual(self.call('GET', '/api/state', headers={'Cookie': cookie})[0], 401)
        cookie = self.login_cookie()
        sid = cookie.split('=', 1)[1]
        self.server.sessions[sid] = time.time() - 1
        self.assertEqual(self.call('GET', '/api/state', headers={'Cookie': cookie})[0], 401)
        self.assertEqual(self.call('GET', '/api/state', headers={'Cookie': 'forge_session="unterminated'})[0], 401)

    def test_security_headers(self):
        _, headers, _ = self.call('GET', '/')
        for name in ('Content-Security-Policy', 'X-Content-Type-Options', 'X-Frame-Options', 'Referrer-Policy',
                     'Cross-Origin-Resource-Policy'):
            self.assertIn(name, headers)
        self.assertEqual(headers['Cache-Control'], 'no-store')

    def raw_status(self, head):
        with socket.create_connection(('127.0.0.1', self.port), timeout=10) as s:
            s.sendall(head)
            return int(s.recv(4096).split(b' ', 2)[1])

    def test_authentication_precedes_body_reading(self):
        big = b'Content-Type: application/json\r\nContent-Length: 5000000\r\n\r\n'
        self.assertEqual(self.raw_status(b'POST /api/jobs HTTP/1.1\r\nHost: x\r\n' + big), 401)
        self.assertEqual(self.raw_status(b'POST /api/agent-events HTTP/1.1\r\nHost: x\r\n' + big), 401)
        self.assertEqual(self.raw_status(b'POST /api/worker/nope/heartbeat HTTP/1.1\r\nHost: x\r\n' + big), 401)
        self.assertEqual(self.raw_status(b'POST /api/jobs HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer admin-test\r\n' + big), 413)
        self.assertEqual(self.call('POST', '/api/jobs', raw=b'{not json')[0], 401)

    def test_non_finite_json_rejected(self):
        n = self.node()
        auth = {'Authorization': 'Bearer ' + n['token']}
        raw = b'{"capabilities": [], "info": {"ram_gb": NaN}}'
        self.assertEqual(self.call('POST', '/api/worker/%s/heartbeat' % n['id'], raw=raw, headers=auth)[0], 400)
        status, _, state = self.call('GET', '/api/state', headers={'Authorization': 'Bearer admin-test'})
        self.assertEqual(status, 200)
        with self.assertRaises(Fault):
            self.store.heartbeat(n['id'], {'info': {'ram_gb': float('inf')}})

    def test_malformed_worker_data_is_400_and_routing_survives(self):
        n = self.node()
        url, auth = '/api/worker/%s/heartbeat' % n['id'], {'Authorization': 'Bearer ' + n['token']}
        for body in ({'info': {'compute_modes': {'python.run': 5}}}, {'info': {'compute_modes': {'python.run': ['tpu']}}},
                     {'info': {'gpus': 5}}, {'info': {'gpus': [{'index': 0}]}}, {'info': {'cpu_count': 'many'}},
                     {'info': {'compute_modes': []}}, {'active': []}, {'active': {'id': 1, 'lease': 'x'}},
                     {'capabilities': [1]}, {'capabilities': 'python.run'}):
            with self.subTest(body=body):
                self.assertEqual(self.call('POST', url, body, auth)[0], 400)
        self.assertEqual(self.call('POST', '/api/worker/%s/complete/x' % n['id'], {'status': ['succeeded'], 'lease': 'x'}, auth)[0], 400)
        # A legacy row that bypassed validation must not break job creation or the UI.
        with self.store.db() as c:
            c.execute('UPDATE nodes SET info=? WHERE id=?', (json.dumps({'compute_modes': {'python.run': 5}, 'gpus': 5}), n['id']))
        admin = {'Authorization': 'Bearer admin-test'}
        status, _, _ = self.call('POST', '/api/jobs', {'type': 'python.run', 'compute': 'cpu', 'payload': {'code': 'pass'}}, admin)
        self.assertEqual(status, 400)
        status, _, state = self.call('GET', '/api/state', headers=admin)
        self.assertEqual((status, state['nodes'][0]['info']), (200, {}))
        for target in ([], {'id': 1}, '../x'):
            self.assertEqual(self.call('POST', '/api/jobs', {'type': 'system.info', 'target': target}, admin)[0], 400)

    def test_current_worker_info_is_accepted_and_unknown_keys_dropped(self):
        n = self.node()
        info = machine_info()
        info.update(compute_modes={'system.info': ['cpu']}, worker_version='0.3.0', future_field={'x': 1})
        self.assertEqual(self.store.heartbeat(n['id'], {'capabilities': ['system.info'], 'info': info}), {'cancel': False})
        stored = self.store.snapshot()['nodes'][0]['info']
        self.assertNotIn('future_field', stored)
        self.assertEqual(stored['hostname'], info['hostname'])
        self.store.heartbeat(n['id'], {'capabilities': ['system.info'], 'info': {'gpu': 'Some GPU'}})  # v0.1-style info

    def test_login_attempts_do_not_grow_without_bound(self):
        stale = time.time() - 120
        self.server.login_attempts.update({'198.51.100.%d:%d' % (i % 250, i): [stale] for i in range(5000)})
        self.call('POST', '/api/login', {'token': 'wrong'})
        self.assertLess(len(self.server.login_attempts), 10)

    def test_check_url_rejects_empty_userinfo(self):
        for url in ('https://:@example.com', 'https://@example.com', 'http://localhost:@evil.example', 'https://exa mple.com'):
            with self.assertRaises(ValueError):
                check_url(url)

    def test_new_nodes_default_to_system_info_only(self):
        status, _, reply = self.call('POST', '/api/nodes', {'name': 'New', 'kind': 'pc'}, {'Authorization': 'Bearer admin-test'})
        self.assertEqual(status, 201)
        self.assertEqual(reply['node']['grants'], ['system.info'])
        self.assertFalse(reply['config']['allow_python'])
        html = (ROOT / 'static' / 'index.html').read_text(encoding='utf-8')
        self.assertNotRegex(html, r'id="node-python"[^>]*checked')


class NumericOverflowTests(Base):
    """Block A round 3: numbers that are valid JSON but outside the float range.
    Before the fix, math.isfinite(10**400) raised OverflowError (HTTP 500) and
    json.loads turned 1e400 into infinity without calling parse_constant."""
    def node(self):
        n = self.store.add_node({'name': 'PC', 'kind': 'pc', 'grants': ['system.info']})
        self.store.heartbeat(n['id'], {'capabilities': ['system.info'], 'info': {}})
        return n

    def test_huge_integer_event_times_are_400_not_500(self):
        cases = [{'occurred_at': 10**400}, {'occurred_at': -10**400}, {'occurred_at': 10**20},
                 {'kind': 'agent.rate_limited', 'retry_at': 10**400},
                 {'kind': 'agent.waiting_reset', 'retry_at': -10**400}]
        for fields in cases:
            with self.subTest(fields=fields):
                self.assertEqual(self.post_event(**fields)[0], 400)
                with self.assertRaises(EventInvalid):
                    validate(self.event(**fields))
        self.assertEqual(self.store.snapshot()['agent_events'], [])
        self.assertEqual(self.post_event()[0], 201, 'ordinary integer timestamps still accepted')

    def test_float_overflow_literals_are_invalid_json_at_any_depth(self):
        for raw in ('{"payload":{"value":1e400}}', '[1e400]', '{"a":[{"b":-1e400}]}', '{"x":1.5e309}'):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    strict_json(raw)
                with self.assertRaises(ValueError):
                    strict_loads(raw)
        big = '9' * 400
        self.assertEqual(strict_json('{"v":1e308,"n":%s}' % big), {'v': 1e308, 'n': int(big)}, 'huge ints stay exact')
        auth = {'Authorization': 'Bearer reporter-test'}
        self.assertEqual(self.call('POST', '/api/agent-events', raw=b'{"occurred_at": 1e400}', headers=auth)[0], 400)
        admin = {'Authorization': 'Bearer admin-test'}
        self.node()
        status, _, reply = self.call('POST', '/api/jobs', raw=b'{"type":"system.info","payload":{"deep":[{"v":1e400}]}}',
                                     headers=admin)
        self.assertEqual((status, reply), (400, {'error': 'JSON inválido'}))
        self.assertEqual(self.store.snapshot()['jobs'], [])

    def test_huge_numbers_in_worker_info_are_400_and_state_survives(self):
        n = self.node()
        url, auth = '/api/worker/%s/heartbeat' % n['id'], {'Authorization': 'Bearer ' + n['token']}
        gpu = {'index': 0, 'uuid': 'GPU-1', 'name': 'GPU'}
        for info in ({'ram_gb': 10**400}, {'disk_free_gb': -10**400}, {'cpu_count': 10**400},
                     {'gpus': [dict(gpu, index=10**400)]}, {'gpus': [dict(gpu, memory_mb=10**400)]},
                     {'gpus': [dict(gpu, free_mb=-10**400)]}, {'gpus': [dict(gpu, utilization=10**400)]}):
            with self.subTest(info=info):
                status, _, reply = self.call('POST', url, {'capabilities': [], 'info': info}, auth)
                self.assertEqual((status, reply), (400, {'error': 'Datos de equipo inválidos'}))
                with self.assertRaises(Fault):
                    clean_info(info)
        raw = b'{"capabilities": [], "info": {"gpus": [{"index": 0, "uuid": "u", "name": "n", "memory_mb": 1e400}]}}'
        self.assertEqual(self.call('POST', url, raw=raw, headers=auth)[0], 400)
        self.assertEqual(self.call('POST', '/api/jobs', {'type': 'system.info', 'timeout': 10**400},
                                   {'Authorization': 'Bearer admin-test'})[0], 400)
        status, _, state = self.call('GET', '/api/state', headers={'Authorization': 'Bearer admin-test'})
        self.assertEqual((status, state['nodes'][0]['info']), (200, {}))


class WorkerRobustnessTests(Base):
    def setUp(self):
        super().setUp()
        self.n = self.store.add_node({'name': 'PC', 'kind': 'pc', 'grants': ['system.info', 'python.run']})
        self.store.heartbeat(self.n['id'], {'capabilities': ['system.info', 'python.run'], 'info': {}})
        self.w = Worker({'url': self.url, 'node_id': self.n['id'], 'token': self.n['token'], 'name': 'PC',
                         'work_dir': 'work', 'allow_python': True, 'profiles': {}}, self.temp.name)

    def test_job_id_cannot_escape_work_dir(self):
        for bad in ('../escape', '..', 'a/b', 'a\\b', '', 'x' * 65, None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.w.execute({'id': bad, 'lease': 'l', 'type': 'system.info', 'payload': {}, 'timeout': 5})
        self.assertFalse((Path(self.temp.name) / 'escape').exists())
        self.assertFalse((Path(self.temp.name) / 'escape.outbox.json').exists())

    def test_corrupt_outbox_is_quarantined_and_others_delivered(self):
        self.store.enqueue({'type': 'system.info', 'target': self.n['id']})
        job = self.store.claim(self.n['id'])['job']
        (self.w.work / 'aaaa.outbox.json').write_text('{"lease": "trunc', encoding='utf-8')
        (self.w.work / (job['id'] + '.outbox.json')).write_text(json.dumps(
            {'lease': job['lease'], 'status': 'succeeded', 'result': None, 'error': None, 'output': 'ok'}), encoding='utf-8')
        self.w.flush_outbox()
        self.assertTrue((self.w.work / 'aaaa.corrupt-outbox.json').is_file())
        self.assertTrue((self.w.work / (job['id'] + '.receipt.json')).is_file())
        self.assertEqual(list(self.w.work.glob('*.outbox.json')), [])

    def test_permanently_rejected_result_is_set_aside(self):
        self.store.enqueue({'type': 'system.info', 'target': self.n['id']})
        job = self.store.claim(self.n['id'])['job']
        (self.w.work / (job['id'] + '.outbox.json')).write_text(json.dumps(
            {'lease': job['lease'], 'status': 'succeeded', 'result': 'x' * 70000, 'error': None, 'output': ''}), encoding='utf-8')
        self.w.flush_outbox()
        self.assertTrue((self.w.work / (job['id'] + '.rejected-result.json')).is_file())

    def test_revoked_worker_stops_visibly_and_keeps_receipts(self):
        self.store.enqueue({'type': 'system.info', 'target': self.n['id']})
        running = self.store.claim(self.n['id'])['job']
        queued = self.store.enqueue({'type': 'system.info', 'target': self.n['id']})['id']
        pending = self.w.work / (running['id'] + '.outbox.json')
        pending.write_text(json.dumps({'lease': running['lease'], 'status': 'succeeded', 'result': None,
                                       'error': None, 'output': ''}), encoding='utf-8')
        status, _, _ = self.call('POST', '/api/nodes/%s/revoke' % self.n['id'], {}, {'Authorization': 'Bearer admin-test'})
        self.assertEqual(status, 200)
        jobs = {j['id']: j['status'] for j in self.store.snapshot()['jobs']}
        self.assertEqual((jobs[running['id']], jobs[queued]), ('interrupted', 'cancelled'))
        with self.assertRaises(Fault) as caught:
            self.store.enqueue({'type': 'system.info', 'target': self.n['id']})
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(Fault):
            self.store.enqueue({'type': 'system.info'})  # no other eligible node
        result = []
        t = threading.Thread(target=lambda: result.append(self.w.run()), daemon=True)
        t.start()
        t.join(timeout=15)
        alive = t.is_alive()
        self.w.stop.set()
        t.join(timeout=15)
        self.assertFalse(alive, 'a revoked worker must stop instead of retrying silently')
        self.assertEqual(result, [EXIT_UNAUTHORIZED])
        self.assertTrue(pending.is_file(), 'undelivered receipt is preserved')
        self.assertEqual(self.store.revoke_node(self.n['id']), {'ok': True})
        with self.assertRaises(Fault):
            self.store.revoke_node('missing')

    def test_claim_rejects_revocation_committed_after_authentication(self):
        nid, token = self.n['id'], self.n['token']
        jid = self.store.enqueue({'type': 'system.info'})['id']  # untargeted: survives the revocation
        original = Store.authenticate_node

        def authenticate_then_revoke(store, node_id, presented):
            row = original(store, node_id, presented)  # authentication succeeds...
            store.revoke_node(node_id)  # ...then the admin's revocation commits.
            # Clearing the pause flag (the panel allows it) proves claim does not
            # rely on the side effect of revoke_node pausing the node.
            with store.db() as c:
                c.execute('UPDATE nodes SET paused=0, last_seen=? WHERE id=?', (time.time(), node_id))
            return row

        with patch.object(Store, 'authenticate_node', authenticate_then_revoke):
            status, _, body = self.call('POST', '/api/worker/%s/claim' % nid, {}, {'Authorization': 'Bearer ' + token})
        self.assertEqual((status, body), (200, {'job': None}))
        with self.store.db() as c:
            row = c.execute('SELECT status, assigned FROM jobs WHERE id=?', (jid,)).fetchone()
        self.assertEqual((row['status'], row['assigned']), ('queued', None))
        self.assertEqual(self.store.claim(nid), {'job': None})
        status, _, _ = self.call('POST', '/api/worker/%s/claim' % nid, {}, {'Authorization': 'Bearer ' + token})
        self.assertEqual(status, 401)


class Recorder(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.handle_any()

    def do_POST(self):
        self.handle_any()

    def handle_any(self):
        length = int(self.headers.get('Content-Length', '0') or 0)
        if length:
            self.rfile.read(length)
        self.server.seen.append((self.command, self.path, self.headers.get('Authorization')))
        if self.server.redirect:
            self.send_response(self.server.redirect)
            self.send_header('Location', self.server.location)
        else:
            self.send_response(201)
            self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', '2' if not self.server.redirect else '0')
        self.end_headers()
        if not self.server.redirect:
            self.wfile.write(b'{}')


class ReporterTests(unittest.TestCase):
    def serve(self, redirect=None, location=None):
        s = http.server.HTTPServer(('127.0.0.1', 0), Recorder)
        s.seen, s.redirect, s.location = [], redirect, location
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        return s

    def emit(self, url):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'e.json'
            path.write_text(json.dumps({'id': 'reporter-test-1'}), encoding='utf-8')
            env = {k: v for k, v in os.environ.items() if 'proxy' not in k.lower()}
            env.update(FORGE_LINK_URL=url, FORGE_LINK_REPORTER_TOKEN='secret-reporter')
            return subprocess.run([sys.executable, str(ROOT / 'scripts' / 'emit_agent_event.py'), str(path)],
                                  env=env, capture_output=True, text=True, timeout=30)

    def test_reporter_never_follows_any_redirect(self):
        sink = self.serve()
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                origin = self.serve(code, 'http://localhost:%d/api/agent-events' % sink.server_port)
                proc = self.emit('http://127.0.0.1:%d' % origin.server_port)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertEqual(len(origin.seen), 1)
                self.assertEqual(sink.seen, [], 'credential forwarded after HTTP %d' % code)
                self.assertNotIn('secret-reporter', proc.stdout + proc.stderr)

    def test_reporter_rejects_non_base_urls_before_sending(self):
        target = self.serve()
        port = target.server_port
        for url in ('http://localhost:@127.0.0.1:%d' % port, 'http://:@127.0.0.1:%d' % port,
                    'http://127.0.0.1:%d/prefix' % port, 'http://127.0.0.1:%d?x=1' % port,
                    'http://127.0.0.1:%d#f' % port, 'http://192.0.2.1:%d' % port, 'ftp://127.0.0.1:%d' % port):
            with self.subTest(url=url):
                self.assertEqual(self.emit(url).returncode, 1)
        self.assertEqual(target.seen, [])
        ok = self.emit('http://127.0.0.1:%d/' % port)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(target.seen, [('POST', '/api/agent-events', 'Bearer secret-reporter')])


@unittest.skipUnless(POSIX, 'POSIX permissions and flock')
class DataProtectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.parent = Path(self.temp.name) / 'shared'
        self.parent.mkdir()
        os.chmod(self.parent, 0o755)
        self.data = self.parent / 'forge-data'

    def cli(self, *args, timeout=30):
        return subprocess.run([sys.executable, str(ROOT / 'forge_link.py'), *args], capture_output=True, text=True,
                              timeout=timeout, preexec_fn=lambda: os.umask(0o022))

    def mode(self, path):
        return stat.S_IMODE(path.stat().st_mode)

    def test_init_creates_private_directory_without_touching_parent(self):
        proc = self.cli('init', '--data', str(self.data), '--url', 'https://forge.example.com')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.mode(self.data), 0o700)
        self.assertEqual(self.mode(self.data / 'controller.json'), 0o600)
        self.assertEqual(self.mode(self.parent), 0o755)
        again = self.cli('init', '--data', str(self.data), '--url', 'https://forge.example.com')
        self.assertNotEqual(again.returncode, 0)
        self.assertNotIn('Traceback', again.stderr)

    def test_store_database_and_wal_are_owner_only(self):
        old = os.umask(0o022)
        try:
            db = Path(self.temp.name) / 'forge.sqlite3'
            store = Store(db)
            store.add_node({'name': 'PC', 'kind': 'pc'})
            for item in (db, Path(str(db) + '-wal'), Path(str(db) + '-shm')):
                if item.exists():
                    self.assertEqual(self.mode(item), 0o600, item.name)
            legacy = Path(self.temp.name) / 'legacy.sqlite3'
            sqlite3.connect(legacy).close()
            os.chmod(legacy, 0o644)
            Store(legacy)
            self.assertEqual(self.mode(legacy), 0o600)
        finally:
            os.umask(old)

    def test_second_server_refuses_before_recover(self):
        self.assertEqual(self.cli('init', '--data', str(self.data)).returncode, 0)
        store = Store(self.data / 'forge.sqlite3')
        n = store.add_node({'name': 'PC', 'kind': 'pc'})
        store.heartbeat(n['id'], {'capabilities': ['system.info'], 'info': {}})
        jid = store.enqueue({'type': 'system.info', 'target': n['id']})['id']
        store.claim(n['id'])
        held = lock_instance(self.data)  # Stands in for a running controller.
        try:
            try:
                proc = self.cli('server', '--data', str(self.data), '--port', '0', timeout=20)
            except subprocess.TimeoutExpired:
                self.fail('second controller started instead of refusing')
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('Otro controlador', proc.stderr)
            with store.db() as c:
                self.assertEqual(c.execute('SELECT status FROM jobs WHERE id=?', (jid,)).fetchone()[0], 'running')
        finally:
            os.close(held)

    def victim(self, name='victim'):
        """A file outside the data paths that a link must never let SQLite touch."""
        path = Path(self.temp.name) / name
        path.write_bytes(b'')
        os.chmod(path, 0o644)
        return path

    def assert_untouched(self, victim):
        self.assertEqual((victim.stat().st_size, self.mode(victim)), (0, 0o644))

    def test_store_refuses_linked_database_and_sidecars(self):
        victim = self.victim()
        db = Path(self.temp.name) / 'db.sqlite3'
        cases = [('symlink to empty file', lambda: db.symlink_to(victim)),
                 ('dangling symlink', lambda: db.symlink_to(Path(self.temp.name) / 'absent')),
                 ('hard link', lambda: os.link(victim, db))]
        for suffix in ('-wal', '-shm', '-journal'):
            cases.append(('symlinked ' + suffix, lambda s=suffix: Path(str(db) + s).symlink_to(victim)))
        for label, make in cases:
            with self.subTest(label):
                for leftover in Path(self.temp.name).glob('db.sqlite3*'):
                    leftover.unlink()
                make()
                with self.assertRaises(UnsafeData):
                    Store(db)
                self.assert_untouched(victim)
                self.assertFalse((Path(self.temp.name) / 'absent').exists())
        self.assertEqual(victim.read_bytes(), b'')

    def test_server_and_init_refuse_shared_data_directory_without_chmod(self):
        self.assertEqual(self.cli('init', '--data', str(self.data)).returncode, 0)
        os.chmod(self.data, 0o750)
        proc = self.cli('server', '--data', str(self.data), '--port', '0', timeout=20)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('chmod 700', proc.stderr)
        self.assertNotIn('Traceback', proc.stderr)
        self.assertEqual(self.mode(self.data), 0o750, 'an existing directory is never chmod-ed')
        self.assertFalse((self.data / 'forge.sqlite3').exists())
        self.assertNotEqual(self.cli('admin-token', '--data', str(self.data), '--rotate').returncode, 0)
        shared = self.parent / 'existing'
        shared.mkdir()
        os.chmod(shared, 0o755)
        proc = self.cli('init', '--data', str(shared))
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual((self.mode(shared), list(shared.iterdir())), (0o755, []))

    def test_server_refuses_linked_config_lock_and_database(self):
        self.assertEqual(self.cli('init', '--data', str(self.data)).returncode, 0)
        config = self.data / 'controller.json'
        real_config = config.read_bytes()
        victim = self.victim()
        outside = Path(self.temp.name) / 'outside.json'
        outside.write_bytes(real_config)

        def link_lock():
            (self.data / 'controller.lock').symlink_to(victim)

        def link_config():
            config.unlink()
            config.symlink_to(outside)

        def link_database():
            (self.data / 'forge.sqlite3').symlink_to(victim)

        for label, make in (('lock', link_lock), ('config', link_config), ('database', link_database)):
            with self.subTest(label):
                for name in ('controller.lock', 'forge.sqlite3'):
                    if os.path.lexists(self.data / name):
                        (self.data / name).unlink()
                if config.is_symlink():
                    config.unlink()
                    config.write_bytes(real_config)
                    os.chmod(config, 0o600)
                make()
                try:
                    proc = self.cli('server', '--data', str(self.data), '--port', '0', timeout=20)
                except subprocess.TimeoutExpired:
                    self.fail('server started through a linked ' + label)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('No se modificó nada', proc.stderr)
                self.assertNotIn('Traceback', proc.stderr)
                self.assert_untouched(victim)

    def test_admin_token_rotation(self):
        self.assertEqual(self.cli('init', '--data', str(self.data)).returncode, 0)
        old_hash = json.loads((self.data / 'controller.json').read_text())['admin_hash']
        self.assertEqual(self.cli('reporter-token', '--data', str(self.data)).returncode, 0)
        refused = self.cli('admin-token', '--data', str(self.data))
        self.assertNotEqual(refused.returncode, 0)
        proc = self.cli('admin-token', '--data', str(self.data), '--rotate')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        token = proc.stdout.strip().splitlines()[1]
        config = json.loads((self.data / 'controller.json').read_text())
        self.assertEqual(config['admin_hash'], digest(token))
        self.assertNotEqual(config['admin_hash'], old_hash)
        self.assertIn('reporter_hash', config)
        self.assertEqual(self.mode(self.data / 'controller.json'), 0o600)
        self.assertEqual([p.name for p in self.data.glob('.controller-*')], [])


if __name__ == '__main__':
    unittest.main()
