"""Block B/D: read-only pilot importer (scripts/import_pilot.py), on fixtures shaped
like runs/controlled-001. The real pilot is never read by these tests."""
import collections
import datetime
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / 'scripts'))
import import_pilot as ip  # noqa: E402
from forge_link import Controller, Store, digest  # noqa: E402

TOKEN = 'reporter-test-token-0123456789'
S1, S2, S3 = ('317a8867-e272-40b4-a7cd-d627af3ea6c3', '2dab6466-2ae9-4b71-b8cd-d0a4e42979be',
              'cd07b1b5-fbee-4bfd-bca0-74d161378ee0')
SHA1, SHA2 = 'c3eed32f818fdabb51503f9fa0604b828cac19bd', 'a4beb3714f5a7c72485651ef7a5110346fcb2575'
# Text that exists only inside the sources and must never be published or recorded.
MARKERS = ('SECRET-ERROR-TEXT', 'TRACEBACK-MARKER', 'INFRA-FINDING', 'DIRECTOR-FINDING', 'ARGV-MARKER',
           'REASON-MARKER', 'STDOUT-MARKER', 'PROMPT-MARKER', 'sk-live', 'bwrap', 'SUMMARY-MARKER')
POSIX = os.name == 'posix'


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat()


def write(path, data):
    Path(path).write_text(data if isinstance(data, str) else json.dumps(data, indent=2), encoding='utf-8')


class Pilot:
    """A run directory mirroring the pilot's file layout and its history."""
    REVIEW1 = {'verdict': 'changes_requested', 'findings': ['INFRA-FINDING bwrap namespace'], 'summary': 'SUMMARY-MARKER'}
    DIRECTOR = {'verdict': 'changes_requested', 'findings': ['DIRECTOR-FINDING strengthen test'], 'summary': 'x'}
    REVIEW2 = {'verdict': 'approve', 'findings': [], 'summary': 'SUMMARY-MARKER approved'}

    def __init__(self, root, t0=None):
        self.dir = Path(root) / 'controlled-001'
        self.dir.mkdir()
        self.t = t0 or (int(time.time()) - 3600)

    def state(self, offset, **fields):
        s = {'round': 1, 'stage': 'new', 'base': SHA1, 'status': 'running', 'updated_at': iso(self.t + offset)}
        s.update(fields)
        return s

    def history(self):
        t = self.state
        review_r1 = dict(round=2, stage='develop', review=self.REVIEW1, baseline={'tests': 0})
        return [
            t(0, status='failed', error='Baseline failed: SECRET-ERROR-TEXT sk-live-abcdefghijklmnopqrstuvwxyz'),
            'Traceback (most recent call last):', '  RuntimeError: TRACEBACK-MARKER',
            t(20, status='failed', error='Codex inference authentication check failed SECRET-ERROR-TEXT'),
            t(40, stage='develop', error='left over SECRET-ERROR-TEXT'),
            t(40.001, stage='develop', claude_session=S1),
            t(100, stage='review', claude_session=S1, checkpoint=SHA1),
            t(120, claude_session=S1, checkpoint=SHA1, **review_r1),
            t(120.001, claude_session=S2, checkpoint=SHA1, **review_r1),
            'KeyboardInterrupt TRACEBACK-MARKER',
            t(160, round=2, stage='develop', claude_session=S3, checkpoint=SHA1, review=self.DIRECTOR),
            t(190, round=2, stage='review', claude_session=S3, checkpoint=SHA2, review=self.DIRECTOR),
            t(210, round=2, stage='done', status='approved', claude_session=S3, checkpoint=SHA2,
              review=self.REVIEW2, checks={'tests': 0}),
        ]

    def write_log(self, entries):
        write(self.dir / 'controller.log',
              ''.join((json.dumps(e) if isinstance(e, dict) else e) + '\n' for e in entries))
        last = [e for e in entries if isinstance(e, dict)][-1]
        write(self.dir / 'state.json', last)

    def meta(self, name, start, status='finished', end=None, code=0, **extra):
        m = {'argv': ['bwrap', '--bind', '/home/user/.claude', 'claude', '--session-id', S1, 'ARGV-MARKER'],
             'started_at': iso(self.t + start), 'status': status}
        if end is not None:
            m.update(exit_code=code, ended_at=iso(self.t + end))
        m.update(extra)
        write(self.dir / (name + '.meta.json'), m)

    def build(self, entries=None):
        self.write_log(entries or self.history())
        self.meta('round-1-claude.1', 40.002, end=99)
        self.meta('round-1-codex-review.1', 101, end=119)
        # Interrupted: no ended_at, no exit_code, although stdout reports success.
        self.meta('round-2-claude.1', 120.002, status='interrupted', reason='REASON-MARKER director stopped')
        write(self.dir / 'round-2-claude.1.stdout.log',
              '{"type":"result","subtype":"success","is_error":false,"result":"STDOUT-MARKER"}\n')
        self.meta('round-2-claude.2', 160.002, end=189)
        self.meta('round-2-codex-review.1', 191, end=209)
        write(self.dir / 'round-1-review.json', self.REVIEW1)
        write(self.dir / 'round-1-feedback.json', self.DIRECTOR)
        write(self.dir / 'round-2-review.json', self.REVIEW2)
        write(self.dir / 'round-2-feedback.json', self.REVIEW2)
        write(self.dir / 'round-1-mission.md', 'PROMPT-MARKER')
        write(self.dir / '.env', 'ANTHROPIC_API_KEY=sk-live-abcdefghijklmnopqrstuvwxyz')
        write(self.dir / 'token', 'sk-live-abcdefghijklmnopqrstuvwxyz')
        return self


EXPECTED = collections.Counter({
    'mission.failed': 2, 'mission.started': 1, 'mission.round_started': 2, 'mission.checkpoint': 2,
    'mission.corrections_requested': 2, 'mission.completed': 1, 'agent.context_handoff': 2,
    'agent.working': 5, 'agent.available': 4, 'agent.review_completed': 2})


class ImporterBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pilot = Pilot(self.root).build()
        self.evidence = self.root / 'private' / 'evidence.json'

    def serve(self):
        self.store = Store(self.root / 'forge.sqlite3')
        server = Controller(('127.0.0.1', 0), self.store, {'url': '', 'admin_hash': digest('admin-test'),
                                                          'reporter_hash': digest(TOKEN)})
        server.config['url'] = self.url = 'http://127.0.0.1:%d' % server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.addCleanup(stop)

    def derive(self, **kw):
        return ip.derive(str(self.pilot.dir), 'client', 'controlled-001', **kw)

    def run_import(self, mission='controlled-001', **kw):
        return ip.import_once(str(self.pilot.dir), 'client', mission, str(self.evidence), self.url, TOKEN, **kw)

    def events(self, d):
        return [item['event'] for item in d.ordered()]


class DerivationTests(ImporterBase):
    def test_pilot_timeline_and_observed_start(self):
        events = self.events(self.derive())
        self.assertEqual(collections.Counter(e['kind'] for e in events), EXPECTED)
        started = [e for e in events if e['kind'] == 'mission.started']
        # The failed preparation states are not a start; the first running state is,
        # labelled as observed, at that state's own updated_at.
        self.assertEqual(started[0]['occurred_at'], self.pilot.t + 40)
        self.assertIn('Inicio observado', started[0]['message'])
        failed = [e for e in events if e['kind'] == 'mission.failed']
        self.assertTrue(all(e['occurred_at'] < started[0]['occurred_at'] for e in failed))
        checkpoints = [e['message'] for e in events if e['kind'] == 'mission.checkpoint']
        self.assertEqual(checkpoints, ['Checkpoint registrado por el controlador: commit %s.' % s[:12] for s in (SHA1, SHA2)])
        rounds = [(e['review_round'], e['occurred_at']) for e in events if e['kind'] == 'mission.round_started']
        self.assertEqual(rounds, [(1, self.pilot.t + 40), (2, self.pilot.t + 120)])
        corrections = [e for e in events if e['kind'] == 'mission.corrections_requested']
        self.assertEqual([c['review_round'] for c in corrections], [1, 1], 'director update is a new event')
        self.assertIn('actualizaron', corrections[1]['message'])
        reviews = [(e['review_round'], e['occurred_at'], e['agent']) for e in events if e['kind'] == 'agent.review_completed']
        self.assertEqual(reviews, [(1, self.pilot.t + 119, 'codex'), (2, self.pilot.t + 209, 'codex')])
        self.assertEqual({e['agent'] for e in events if e['kind'].startswith('agent.')}, {'claude', 'codex'})
        self.assertNotIn('mission.approval_required', {e['kind'] for e in events})

    def attempt_events(self, d, name):
        return [i['event'] for i in d.ordered() if any(ev['file'] == name + '.meta.json' for ev in i['evidence'])]

    def test_untimed_interruption_is_not_plotted(self):
        d = self.derive()
        # Pilot round-2 attempt 1: interrupted, no ended_at/exit_code, stdout says success.
        attempt = self.attempt_events(d, 'round-2-claude.1')
        self.assertEqual([(e['kind'], e['occurred_at']) for e in attempt], [('agent.working', self.pilot.t + 120.002)])
        self.assertIn({'file': 'round-2-claude.1.meta.json', 'pointer': '/ended_at', 'reason': 'interrupcion_sin_hora'},
                      d.notes)
        self.assertNotIn('agent.attempt_interrupted', {e['kind'] for e in self.events(d)})
        self.assertNotIn('round-2-claude.1.stdout.log', d.sources, 'stdout is never opened')
        # The real handoff that followed is still published, at its own time.
        handoffs = [e['occurred_at'] for e in self.events(d) if e['kind'] == 'agent.context_handoff']
        self.assertEqual(handoffs, [self.pilot.t + 120.001, self.pilot.t + 160])

    def test_interruption_and_finish_use_only_valid_end_times(self):
        self.pilot.meta('round-3-claude.1', 300, status='interrupted', end=320, code=None)
        self.pilot.meta('round-3-claude.2', 400, status='interrupted', end=399)  # Ends before it starts.
        self.pilot.meta('round-3-claude.3', 500, status='finished', end=499)
        self.pilot.meta('round-3-claude.4', 600, status='finished', exit_code=0)  # No ended_at: not an exit.
        d = self.derive()
        self.assertEqual([(e['kind'], e['occurred_at']) for e in self.attempt_events(d, 'round-3-claude.1')],
                         [('agent.working', self.pilot.t + 300), ('agent.attempt_interrupted', self.pilot.t + 320)])
        for k in (2, 3, 4):
            self.assertEqual([e['kind'] for e in self.attempt_events(d, 'round-3-claude.%d' % k)], ['agent.working'])
        reasons = {n['file']: n['reason'] for n in d.notes if n['file'].startswith('round-3-')}
        self.assertEqual(reasons, {'round-3-claude.2.meta.json': 'fin_anterior_al_inicio',
                                   'round-3-claude.3.meta.json': 'fin_anterior_al_inicio',
                                   'round-3-claude.4.meta.json': 'fin_no_registrado'})

    def test_malformed_enums_are_notes_not_crashes(self):
        base = self.pilot.history()[-1]
        bad_states = [dict(base, stage=[]), dict(base, stage={}), dict(base, stage=3), dict(base, status=['running']),
                      dict(base, status={'a': 1}), dict(base, status=1.5), dict(base, review={'verdict': []}),
                      dict(base, review={'verdict': {}}), dict(base, review={'verdict': 7}), dict(base, round=True)]
        for i, bad in enumerate(bad_states):
            bad['updated_at'] = iso(self.pilot.t + 1000 + i)
        self.pilot.write_log(self.pilot.history() + bad_states)
        write(self.pilot.dir / 'state.json', dict(base, stage=['done'], updated_at=iso(self.pilot.t + 2000)))
        for k, status in enumerate(([], {}, 0, None, True), 1):
            write(self.pilot.dir / ('round-4-claude.%d.meta.json' % k),
                  {'started_at': iso(self.pilot.t + 900), 'status': status})
        write(self.pilot.dir / 'round-4-review.json', {'verdict': ['approve'], 'findings': []})
        write(self.pilot.dir / 'round-5-review.json', {'verdict': {'x': 1}, 'findings': []})
        lines = [{'provider': p, 'state': s, 'occurred_at': iso(self.pilot.t + 950)}
                 for p, s in ((['claude'], 'working'), ({'c': 1}, 'working'), (1, 'working'), ('claude', ['working']),
                              ('claude', {'w': 1}), ('claude', 2), ('claude', None))]
        write(self.pilot.dir / 'agent-status.jsonl', ''.join(json.dumps(x) + '\n' for x in lines))
        d = self.derive()
        self.assertEqual(collections.Counter(e['kind'] for e in self.events(d)), EXPECTED)
        log_notes = [n for n in d.notes if n['file'] == 'controller.log']
        self.assertEqual(len(log_notes), len(bad_states))
        self.assertIn({'file': 'state.json', 'pointer': '', 'reason': 'estado_no_reconocido'}, d.notes)
        self.assertEqual(sum(1 for n in d.notes if n['reason'] == 'intento_no_reconocido'), 5)
        self.assertEqual(sum(1 for n in d.notes if n['reason'] == 'revision_no_reconocida'), 2)
        self.assertEqual([n['reason'] for n in d.notes if n['file'] == 'agent-status.jsonl'],
                         ['proveedor_o_estado_desconocido'] * len(lines))

    def test_ids_are_stable_and_state_json_mirrors_the_log(self):
        first, second = self.derive(), self.derive()
        self.assertEqual(self.events(first), self.events(second))
        completed = [i for i in first.ordered() if i['event']['kind'] == 'mission.completed'][0]
        self.assertEqual({e['file'] for e in completed['evidence']}, {'controller.log', 'state.json'})
        self.assertEqual(completed['source_time'], iso(self.pilot.t + 210))
        for e in self.events(first):
            self.assertRegex(e['id'], r'^pilot-[0-9a-f]{32}$')

    def test_state_change_adds_event_and_repeats_do_not(self):
        history = self.pilot.history()
        partial = history[:7]  # Up to the round-1 review stage.
        self.pilot.write_log(partial)
        before = {e['id'] for e in self.events(self.derive())}
        # Repeated and stale snapshots (same updated_at, same content) add nothing.
        self.pilot.write_log(partial + [history[6], history[4], history[6]])
        self.assertEqual({e['id'] for e in self.events(self.derive())}, before)
        # A different snapshot claiming an existing updated_at is noted, not imported.
        forged = dict(history[6], checkpoint='f' * 40)
        self.pilot.write_log(partial + [forged])
        d = self.derive()
        self.assertEqual({e['id'] for e in self.events(d)}, before)
        self.assertTrue(any(n['reason'] == 'estado_distinto_con_la_misma_hora' for n in d.notes))
        # A genuinely new state produces new events and keeps the old IDs.
        self.pilot.write_log(history[:8])
        after = {e['id']: e for e in self.events(self.derive())}
        self.assertTrue(before < set(after))
        self.assertEqual({after[i]['kind'] for i in set(after) - before},
                         {'mission.corrections_requested', 'mission.round_started'})

    def test_messages_are_allowlisted_and_nothing_private_leaks(self):
        d = self.derive()
        for e in self.events(d):
            self.assertTrue(any(p.fullmatch(e['message']) for p in ip.ALLOWED), e['message'])
        blob = json.dumps([self.events(d), ip.manifest(d, {})], ensure_ascii=False)
        for marker in MARKERS + (S1, S2, S3, S1[:8], S2[:8], S3[:8], str(self.pilot.dir), '/home/'):
            self.assertNotIn(marker, blob)
        handoffs = [e['message'] for e in self.events(d) if e['kind'] == 'agent.context_handoff']
        self.assertEqual(handoffs, ['Nueva sesión de Claude (huella %s); la conversación anterior no se reanudó.'
                                    % ip.fingerprint(s) for s in (S2, S3)])
        self.assertEqual(d.ignored_names, 4, '.env, token, mission prompt and stdout are ignored by name')

    def test_feedback_correlation_records_director_edit(self):
        corr = {c['round']: c for c in self.derive().correlation}
        self.assertFalse(corr[1]['matches_review'], 'round-1 feedback was edited after the review')
        self.assertTrue(corr[1]['matches_controller_state'])
        self.assertTrue(corr[2]['matches_review'])

    def test_integration_gate_is_explicit_and_labelled(self):
        plain = self.events(self.derive())
        self.assertNotIn('mission.approval_required', {e['kind'] for e in plain})
        d = self.derive(gate=True)
        gate = [i for i in d.ordered() if i['event']['kind'] == 'mission.approval_required']
        self.assertEqual(len(gate), 1)
        self.assertEqual(gate[0]['origin'], 'forge_link_integration_gate')
        self.assertIn('No es un estado del controlador original', gate[0]['event']['message'])
        self.assertEqual(gate[0]['event']['occurred_at'], self.pilot.t + 210)


@unittest.skipUnless(POSIX, 'O_NOFOLLOW, dir_fd and FIFOs')
class UntrustedSourceTests(ImporterBase):
    def test_symlinks_special_files_and_oversize_are_refused(self):
        outside = self.root / 'outside.json'
        write(outside, {'started_at': iso(self.pilot.t + 500), 'status': 'running'})
        os.symlink(outside, self.pilot.dir / 'round-3-claude.1.meta.json')
        os.mkfifo(self.pilot.dir / 'round-3-codex-review.1.meta.json')  # Would block a naive open().
        (self.pilot.dir / 'round-4-claude.1.meta.json').mkdir()
        write(self.pilot.dir / 'round-5-claude.1.meta.json', '{"started_at": 1e400}')
        d = self.derive()
        rejected = {r['file']: r['reason'] for r in d.rejected}
        self.assertEqual(rejected, {'round-3-claude.1.meta.json': 'enlace_simbolico_o_ilegible',
                                    'round-3-codex-review.1.meta.json': 'no_es_fichero_normal',
                                    'round-4-claude.1.meta.json': 'no_es_fichero_normal',
                                    'round-5-claude.1.meta.json': 'json_invalido'})
        self.assertEqual(collections.Counter(e['kind'] for e in self.events(d)), EXPECTED)
        with patch.object(ip, 'MAX_LOG', 100):
            d = self.derive()
        self.assertIn({'file': 'controller.log', 'reason': 'demasiado_grande'}, d.rejected)
        self.assertNotIn('mission.started', {e['kind'] for e in self.events(d)})

    def test_symlinked_log_and_run_root_are_refused(self):
        real = self.root / 'real.log'
        os.replace(self.pilot.dir / 'controller.log', real)
        os.symlink(real, self.pilot.dir / 'controller.log')
        os.remove(self.pilot.dir / 'state.json')
        d = self.derive()
        self.assertIn({'file': 'controller.log', 'reason': 'enlace_simbolico_o_ilegible'}, d.rejected)
        self.assertFalse(any(e['kind'].startswith('mission.') for e in self.events(d)))
        link = self.root / 'link-run'
        os.symlink(self.pilot.dir, link)
        with self.assertRaises(ip.Refused):
            ip.derive(str(link), 'client', 'controlled-001')

    def test_names_outside_the_allowlist_are_never_opened(self):
        for name in ('../round-1-claude.1.meta.json', 'round-1-claude.1.meta.json/x', '.round-1-review.json',
                     'round-01-review.json', 'round-1-claude.1.meta.json.bak', 'round-1-claude.0.meta.json'):
            self.assertFalse(ip.ATTEMPT.fullmatch(name) or ip.REVIEW.fullmatch(name) or ip.FEEDBACK.fullmatch(name), name)
        self.assertEqual(set(self.derive().sources) & {'.env', 'token', 'round-1-mission.md'}, set())
        for bad in ('../x', 'a/b', ''):
            with self.assertRaises(ip.Refused):
                ip.derive(str(self.pilot.dir), bad or 'x' * 101, 'controlled-001')

    def test_sources_are_never_modified(self):
        def snapshot():
            return {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
                    for p in self.pilot.dir.iterdir() if p.is_file()}
        before = snapshot()
        self.serve()
        self.run_import()
        ip.verify(str(self.pilot.dir), 'client', 'controlled-001', str(self.evidence))
        self.assertEqual(snapshot(), before)
        self.assertEqual(sorted(p.name for p in self.pilot.dir.iterdir()), sorted(before))


@unittest.skipUnless(POSIX, 'POSIX permissions')
class PublishingTests(ImporterBase):
    def setUp(self):
        super().setUp()
        self.serve()

    def stored(self):
        with self.store.db() as c:
            return c.execute('SELECT COUNT(*) FROM agent_events').fetchone()[0]

    def test_reimport_publishes_nothing_twice(self):
        counts, d = self.run_import()
        total = sum(EXPECTED.values())
        self.assertEqual((counts['status'], counts['published'], counts['derived']), (0, total, total))
        sent = []
        def spy(*args):
            sent.append(args)
            return ip.post_event(*args)
        counts, _ = self.run_import(sender=spy)
        self.assertEqual((counts['already'], counts['published'], sent), (total, 0, []), 'acknowledged events are skipped')
        os.remove(self.evidence)  # Lost manifest: the controller's idempotency still holds.
        counts, _ = self.run_import()
        self.assertEqual((counts['duplicates'], counts['published']), (total, 0))
        self.assertEqual(self.stored(), total)
        mission = self.store.snapshot()['missions'][0]
        self.assertEqual((mission['status'], mission['technical']), ('completed', 'completed'))

    def test_api_state_reports_each_agent_and_disabled_controls(self):
        status = self.call_state()
        self.assertEqual({k: v['state'] for k, v in status['agents'].items()}, {'claude': 'unknown', 'codex': 'unknown'})
        self.assertEqual(status['agent_controls']['pause'], False)
        self.assertIn('API de control', status['agent_controls']['reason'])
        self.run_import()
        agents = self.call_state()['agents']
        for name in ('claude', 'codex'):
            self.assertEqual((agents[name]['state'], agents[name]['quota'], agents[name]['retry_at']),
                             ('available', 'unknown', None), 'no quota is inferred from the pilot')
        self.assertEqual(agents['claude']['session_changed_at'], self.pilot.t + 160)
        self.assertIsNone(agents['codex']['session_changed_at'])

    def call_state(self):
        import urllib.request
        req = urllib.request.Request(self.url + '/api/state', headers={'Authorization': 'Bearer admin-test'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as r:
            return json.load(r)

    def test_structured_status_exact_reset_or_unknown(self):
        t = self.pilot.t
        lines = [
            {'provider': 'claude', 'state': 'waiting_reset', 'occurred_at': iso(t + 300), 'retry_at': iso(t + 3900)},
            {'provider': 'codex', 'state': 'waiting_reset', 'occurred_at': iso(t + 301)},
            {'provider': 'claude', 'state': 'available', 'occurred_at': iso(t + 302), 'note': 'extra'},
            {'provider': 'claude', 'state': 'available', 'occurred_at': iso(t + 303), 'retry_at': iso(t + 900)},
            {'provider': 'gemini', 'state': 'available', 'occurred_at': iso(t + 304)},
            {'provider': 'codex', 'state': 'sk-live-abcdefghijklmnopqrstuvwxyz', 'occurred_at': iso(t + 305)},
            {'provider': 'codex', 'state': 'available', 'occurred_at': '2026-11-02T19:11:03'},
            {'provider': 'codex', 'state': ['available'], 'occurred_at': iso(t + 306)},
        ]
        text = ''.join(json.dumps(x) + '\n' for x in lines) + '{"provider": "codex", "occurred_at": 1e400}\n'
        write(self.pilot.dir / 'agent-status.jsonl', text)
        d = self.derive()
        reasons = [n['reason'] for n in d.notes if n['file'] == 'agent-status.jsonl']
        self.assertEqual(reasons, ['campos_no_permitidos', 'retry_at_invalido', 'proveedor_o_estado_desconocido',
                                   'posible_credencial', 'hora_invalida', 'proveedor_o_estado_desconocido',
                                   'json_invalido'])
        status = [e for e in self.events(d) if e['id'] in {
            i['event']['id'] for i in d.ordered() if i['evidence'][0]['file'] == 'agent-status.jsonl'}]
        self.assertEqual([(e['agent'], e['kind'], e.get('retry_at')) for e in status],
                         [('claude', 'agent.waiting_reset', t + 3900), ('codex', 'agent.waiting_reset', None)])
        self.assertIn('hora de restablecimiento desconocida', status[1]['message'])
        self.assertEqual(self.run_import()[0]['status'], 0)
        agents = self.call_state()['agents']
        self.assertEqual((agents['claude']['quota'], agents['claude']['retry_at']), ('waiting_reset', t + 3900))
        self.assertEqual((agents['codex']['quota'], agents['codex']['retry_at']), ('waiting_reset', None))
        mission = self.store.snapshot()['missions'][0]
        self.assertEqual((mission['status'], mission['technical']), ('completed', 'completed'),
                         'a later quota wait does not reopen a finished mission')

    def test_integration_gate_keeps_technical_completion(self):
        self.run_import(mission='gated-001', gate=True)
        mission = self.store.snapshot()['missions'][0]
        self.assertEqual((mission['mission_id'], mission['status'], mission['technical']),
                         ('gated-001', 'approval', 'completed'))
        data = json.loads(self.evidence.read_text())
        origins = {e['kind']: e['origin'] for e in data['events']}
        self.assertEqual(origins['mission.approval_required'], 'forge_link_integration_gate')
        self.assertIsNone(origins['mission.completed'])

    def test_manifest_is_private_and_verifiable(self):
        self.run_import()
        self.assertEqual(stat.S_IMODE(self.evidence.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.evidence.parent.stat().st_mode), 0o700)
        data = json.loads(self.evidence.read_text())
        text = json.dumps(data)
        for marker in MARKERS + (S1, S2, S3, str(self.root)):
            self.assertNotIn(marker, text)
        self.assertNotIn('argv', text)
        for e in data['events']:
            self.assertTrue(e['acknowledged'])
            self.assertTrue(e['evidence'] and all(len(x['sha256']) == 64 and ('line' in x or 'pointer' in x)
                                                  for x in e['evidence']))
            self.assertRegex(e['original_time'], r'^\d{4}-\d{2}-\d{2}T')
        line15 = next(e for e in data['events'] if e['kind'] == 'mission.started')['evidence'][0]
        raw = (self.pilot.dir / 'controller.log').read_bytes().split(b'\n')[line15['line'] - 1]
        self.assertEqual(line15['sha256'], hashlib.sha256(raw).hexdigest())
        verify = lambda: ip.verify(str(self.pilot.dir), 'client', 'controlled-001', str(self.evidence))
        self.assertEqual(verify(), {'verified': len(data['events']), 'mismatched': 0, 'new': 0})
        write(self.pilot.dir / 'round-2-review.json', dict(Pilot.REVIEW2, summary='changed'))
        self.assertGreater(verify()['mismatched'], 0)
        for bad in (self.pilot.dir / 'evidence.json', ROOT / 'static' / 'evidence.json'):
            with self.assertRaises(ip.Refused):
                ip.import_once(str(self.pilot.dir), 'client', 'controlled-001', str(bad), self.url, TOKEN)
        self.assertFalse((ROOT / 'static' / 'evidence.json').exists())

    def cli(self, *args, env=None, token_env=True):
        base = {k: v for k, v in os.environ.items() if 'proxy' not in k.lower() and not k.startswith('FORGE_LINK')}
        if token_env:
            base['FORGE_LINK_REPORTER_TOKEN'] = TOKEN
        base.update(env or {})
        return subprocess.run([sys.executable, '-I', str(ROOT / 'scripts' / 'import_pilot.py'), '--run-dir',
                               str(self.pilot.dir), '--project', 'client', '--mission-id', 'controlled-001',
                               '--evidence', str(self.evidence), *args],
                              env=base, cwd=self.root, capture_output=True, text=True, timeout=60)

    def test_cli_token_and_url_rules(self):
        for url in (self.url + '/api', self.url.replace('http://', 'http://user:pw@'), self.url + '?x=1',
                    'http://192.0.2.1:%s' % self.url.rsplit(':', 1)[1], 'ftp://127.0.0.1'):
            with self.subTest(url=url):
                self.assertEqual(self.cli('--url', url, '--once').returncode, 1)
        self.assertEqual(self.stored(), 0)
        loose = self.root / 'loose-token'
        loose.write_text(TOKEN)
        loose.chmod(0o644)
        self.assertEqual(self.cli('--url', self.url, '--once', '--token-file', str(loose), token_env=False).returncode, 1)
        tight = self.root / 'tight-token'
        tight.write_text(TOKEN + '\n')
        tight.chmod(0o600)
        link = self.root / 'link-token'
        os.symlink(tight, link)
        self.assertEqual(self.cli('--url', self.url, '--once', '--token-file', str(link), token_env=False).returncode, 1)
        self.assertEqual(self.cli('--url', self.url, '--once', token_env=False).returncode, 1, 'no token at all')
        self.assertEqual(self.stored(), 0)
        proc = self.cli('--url', self.url, '--once', '--token-file', str(tight), token_env=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.stored(), sum(EXPECTED.values()))
        again = self.cli('--url', self.url, '--once')
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn('ya confirmados: %d' % sum(EXPECTED.values()), again.stdout)
        verify = self.cli('--verify', token_env=False)
        self.assertEqual(verify.returncode, 0, verify.stderr)
        dry = self.cli('--dry-run', token_env=False)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        for out in (proc, again, verify, dry):
            for secret in (TOKEN,) + MARKERS + (S1, S2, S3):
                self.assertNotIn(secret, out.stdout + out.stderr)

    def test_wrong_token_is_rejected_not_retried_forever(self):
        counts, _ = ip.import_once(str(self.pilot.dir), 'client', 'controlled-001', str(self.evidence), self.url,
                                   'wrong-token-0123456789abcdef')
        self.assertEqual((counts['status'], counts['published'], counts['rejected']), (2, 0, 1), 'stops at the first 401')
        self.assertEqual(self.stored(), 0)
        self.assertFalse(any(e['acknowledged'] for e in json.loads(self.evidence.read_text())['events']))


if __name__ == '__main__':
    unittest.main()
