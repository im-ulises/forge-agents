"""Fixture-only lifecycle, PID identity, quota and actual HTTP dispatch gates."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import native_signals as ns
import forge_autonomy as fa
import missions
from test_autonomy import Base, ACT, SUP


def event(kind, at, turn='t1', root='root1'):
    return {'type': 'event_msg', 'timestamp': at,
            'payload': {'type': kind, 'turn_id': turn, 'root_turn_id': root}}


def journal(root, events, session='s1'):
    path = root / (session + '.jsonl')
    records = [{'type': 'session_meta', 'payload': {'id': session}}, *events]
    path.write_text(''.join(json.dumps(v) + '\n' for v in records))
    return path


def process(pid=10, ppid=1, start='123', name='claude', namespace='pid:[42]', kind='session'):
    return {'pid': pid, 'ppid': ppid, 'start': start, 'name': name,
            'namespace': namespace, 'domain': 'linux:boot:' + namespace,
            'inner_pid': pid, 'kind': kind}


def registry(root, state='idle', at=1000, pid=10, start='123', session='abcd-1234'):
    value = {'pid': pid, 'procStart': start, 'pidDomain': 'linux:boot:pid:[42]',
             'sessionId': session, 'status': state, 'statusUpdatedAt': at * 1000}
    (root / (str(pid) + '.json')).write_text(json.dumps(value))


def quota(now):
    return {p: {'status': 'ok', 'observed_at': now, 'checked_at': now,
                'windows': [{'id': w, 'used_percent': 35, 'resets_at': now + 3600}
                            for w in ('primary', 'secondary')]} for p in ('claude', 'codex')}


class SignalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
    def tearDown(self):
        self.temp.cleanup()

    def test_silent_unfinished_turn_and_other_completion_cannot_clear_it(self):
        journal(self.root, [event('task_started', 1000),
                            event('task_started', 1001, 't2', 'r2'),
                            event('task_complete', 1002, 't2', 'r2')])
        found = ns.codex_activity(self.root, 100000)
        self.assertEqual(found['state'], 'busy')
        self.assertEqual(found['open_turns'], ['s1:t1'])
        journal(self.root, [event('task_complete', 999)], session='other')
        self.assertEqual(ns.codex_activity(self.root, 100000)['state'], 'busy')

    def test_root_completion_is_bound_to_explicit_root_not_other_turn(self):
        journal(self.root, [event('task_started', 1000), event('task_complete', 1001, 'root1', 'root1')])
        self.assertEqual(ns.codex_activity(self.root, 2000)['state'], 'idle')
        journal(self.root, [event('task_started', 1000), event('task_complete', 1001, 'other', 'other')])
        self.assertEqual(ns.codex_activity(self.root, 2000)['state'], 'busy')

    def test_abort_finishes_only_its_turn_and_disappearance_stays_unknown(self):
        path = journal(self.root, [event('task_started', 1000), event('turn_aborted', 1001)])
        self.assertEqual(ns.codex_activity(self.root, 2000)['state'], 'idle')
        path.unlink()
        with self.assertRaises(ns.Unknown):
            ns.codex_activity(self.root, 2000, {'last_active_at': 1000, 'open_turns': ['s1:t1']})

    def test_missing_empty_corrupt_partial_symlink_and_future_sources_refuse(self):
        with self.assertRaises(ns.Unknown):ns.codex_activity(self.root/'missing', 2000)
        with self.assertRaises(ns.Unknown):ns.codex_activity(self.root, 2000)
        path = journal(self.root, [event('task_complete', 1000)])
        for value in ('{bad}\n', path.read_text().rstrip('\n'),
                      json.dumps({'type': 'session_meta', 'payload': {}})+'\n'):
            path.write_text(value)
            with self.assertRaises((ns.Unknown, ValueError)):ns.codex_activity(self.root, 2000)
        journal(self.root, [event('task_started', 3000)])
        with self.assertRaises(ns.Unknown):ns.codex_activity(self.root, 2000)
        path.unlink();path.symlink_to('/etc/passwd')
        with self.assertRaises(OSError):ns.codex_activity(self.root, 2000)

    def test_persisted_journals_never_exclude_automatic_or_resumed_manual_turns(self):
        journal(self.root, [event('task_started', 1000)])
        self.assertEqual(ns.codex_activity(self.root, 2000)['state'], 'busy')
        prior=ns.codex_activity(self.root,2000)
        self.assertEqual(ns.codex_activity(self.root,2000,prior)['state'],'busy')
        journal(self.root,[event('task_started',1000),event('task_complete',1001),
                           event('task_started',1002,'manual','manual-root')])
        self.assertEqual(ns.codex_activity(self.root,2000,prior)['open_turns'],['s1:manual'])

    def test_process_ancestry_identity_never_comes_from_path_or_env(self):
        ps = {1: process(1, 0), 2: process(2, 1)}
        identity = {'pid': 1, 'start': '123', 'namespace': 'pid:[42]', 'boot': 'boot'}
        self.assertEqual(ns.descendants(ps, identity, 'boot'), {1, 2})
        for key, value in [('start', 'reused'), ('boot', 'old'), ('namespace', 'pid:[99]')]:
            self.assertEqual(ns.descendants(ps, dict(identity, **{key: value}), 'boot'), set())
        self.assertEqual(ns.descendants(ps, {'workspace': str(self.root)}, 'boot'), set())

    def test_runtime_preflight_pins_readonly_binaries_and_effective_allowlisted_arguments(self):
        import copy
        native=self.root/'native';native.mkdir(mode=0o700)
        pins={}
        for name in ('claude','codex'):
            path=native/name;path.write_bytes(b'fixture-native-'+name.encode());path.chmod(0o500)
            pins[name]={'source':str(path),'argv0':'/home/agent/bin/'+name,'sha256':ns.file_sha(path)}
        def role(provider):
            argv=([pins['claude']['argv0'],'-p','--safe-mode','--strict-mcp-config',
                   '--disable-slash-commands','--no-chrome','--verbose','--model','{model}',
                   '--effort','{effort}','--setting-sources','','--permission-mode','dontAsk',
                   '--output-format','stream-json','--mcp-config','{"mcpServers":{}}']
                  if provider=='claude' else [pins['codex']['argv0'],'exec','--json','--model','{model}',
                                            '-c','model_reasoning_effort="{effort}"'])
            return {'provider':provider,'argv':argv,'model':'fixture-model','effort':'high',
                    'runtime_mounts':[{'source':pins[provider]['source'],'target':pins[provider]['argv0'],'write':False}]}
        plan={'blocks':[{'profiles':[{'developer':role('claude'),'reviewer':role('codex')}]}],
              'integration':{'reviewer':role('codex')}}
        ns.check_runtime_isolation(plan,pins,home=self.root)
        def dev(value):return value['blocks'][0]['profiles'][0]['developer']
        for source in (self.root,self.root/'.claude',self.root/'.codex/sessions',self.root/'.codex/sessions/file'):
            changed=copy.deepcopy(plan);dev(changed)['runtime_mounts'].append({'source':str(source),'target':'/home/agent/state','write':False})
            with self.assertRaises(fa.Refused):ns.check_runtime_isolation(changed,pins,home=self.root)
        changed=copy.deepcopy(plan)
        dev(changed)['runtime_mounts'].append({'source':str(self.root/'.claude/.credentials.json'),'target':'/home/agent/.claude/.credentials.json','write':False})
        ns.check_runtime_isolation(changed,pins,home=self.root)
        for extra in (['-r','manual-id'],['--rc'],['--teleport','manual-id'],['--input-format=stream-json'],['--resume','id']):
            changed=copy.deepcopy(plan);dev(changed)['argv']+=extra
            with self.assertRaises(fa.Refused):ns.check_runtime_isolation(changed,pins,home=self.root)
        for exe in ('./claude','claude','/home/agent/mutable/claude'):
            changed=copy.deepcopy(plan);dev(changed)['argv'][0]=exe
            with self.assertRaises(fa.Refused):ns.check_runtime_isolation(changed,pins,home=self.root)
        changed=copy.deepcopy(plan);dev(changed)['runtime_mounts'][0]['write']=True
        with self.assertRaises(fa.Refused):ns.check_runtime_isolation(changed,pins,home=self.root)
        changed=copy.deepcopy(plan);dev(changed)['runtime_mounts'].append({'source':str(native),'target':'/home/agent/writable','write':True})
        with self.assertRaises(fa.Refused):ns.check_runtime_isolation(changed,pins,home=self.root)
        changed=copy.deepcopy(plan);dev(changed)['runtime_mounts'].append({'source':str(self.root/'other'),'target':'/home/agent/bin','write':True})
        with self.assertRaises(fa.Refused):ns.check_runtime_isolation(changed,pins,home=self.root)
        for key,value in [('model','--rc'),('effort','high"\\nother=true')]:
            changed=copy.deepcopy(plan);dev(changed)[key]=value
            with self.assertRaises(fa.Refused):ns.check_runtime_isolation(changed,pins,home=self.root)
        changed=copy.deepcopy(plan);changed['integration']['reviewer']['argv']+=['resume','id']
        with self.assertRaises(fa.Refused):ns.check_runtime_isolation(changed,pins,home=self.root)
        altered=copy.deepcopy(pins);altered['claude']['sha256']='0'*64
        with self.assertRaises(fa.Refused):ns.check_runtime_isolation(plan,altered,home=self.root)

    def test_current_signal_refresh_failure_never_polls_or_dispatches_cached_permission(self):
        signals=self.root/'signals.json';fa.write_private_json(signals,{})
        identity=self.root/'identity.json';me=process(os.getpid(),namespace='pid:[42]')
        with patch.object(fa,'load_supervisor_config',return_value={'signals_config':str(signals)}), \
                patch.object(ns,'process_table',return_value=('boot',{os.getpid():me})), \
                patch.object(ns,'collect',side_effect=fa.Offline('fixture')), \
                patch.object(ns,'IsolatedSupervisor') as runner:
            with self.assertRaises(fa.Offline):ns.supervise('fixture',identity)
            runner.assert_not_called()
        self.assertFalse(identity.exists())

    def test_claude_long_idle_is_freshly_read_but_busy_waiting_shell_never_idle(self):
        for state in ('idle', 'busy', 'waiting', 'shell'):
            registry(self.root, state=state)
            got = ns.claude_activity(self.root, 100000, {10: process()})
            self.assertEqual(got['state'], 'idle' if state=='idle' else 'busy')
            self.assertEqual(got['last_active_at'], 1000)

    def test_claude_pid_reuse_unknown_state_unregistered_and_other_session(self):
        registry(self.root)
        with self.assertRaises(ns.Unknown):ns.claude_activity(self.root, 2000, {10:process(start='124')})
        with self.assertRaises(ns.Unknown):ns.claude_activity(self.root, 2000, {10:process(),11:process(11)})
        registry(self.root, state='unsupported')
        with self.assertRaises(ns.Unknown):ns.claude_activity(self.root, 2000, {10:process()})
        registry(self.root);registry(self.root,state='busy',pid=11,session='aaaa-2222')
        self.assertEqual(ns.claude_activity(self.root, 2000, {10:process(),11:process(11)})['state'],'busy')

    def test_remote_broker_requires_registered_child_and_matching_kernel_identity(self):
        registry(self.root)
        ps={10:process(ppid=9),9:process(9,1,kind='remote-control')}
        self.assertEqual(ns.claude_activity(self.root,2000,ps)['state'],'idle')
        ps[9]['kind']='session'
        with self.assertRaises(ns.Unknown):ns.claude_activity(self.root,2000,ps)
        ps={10:process(namespace='pid:[99]')}
        with self.assertRaises(ns.Unknown):ns.claude_activity(self.root,2000,ps)

    def test_disappeared_busy_claude_requires_explicit_transcript_end(self):
        registry(self.root,state='busy')
        prior=ns.claude_activity(self.root,2000,{10:process()})
        (self.root/'10.json').unlink()
        projects=self.root/'projects';projects.mkdir()
        with self.assertRaises(ns.Unknown):ns.claude_activity(self.root,2000,{},previous=prior,projects=projects)
        path=projects/'abcd-1234.jsonl'
        path.write_text(json.dumps({'type':'assistant','timestamp':1001,'message':{'stop_reason':'end_turn'}})+'\n')
        self.assertEqual(ns.claude_activity(self.root,2000,{},previous=prior,projects=projects)['state'],'idle')
        with path.open('a') as f:f.write(json.dumps({'type':'user','timestamp':1002,'message':{'role':'user'}})+'\n')
        with self.assertRaises(ns.Unknown):ns.claude_activity(self.root,2000,{},previous=prior,projects=projects)

    def test_capacity_complement_exact_reset_and_stable_replay(self):
        data=quota(1000)
        reports,why=ns.capacity_reports(data,1100)
        self.assertFalse(why)
        self.assertEqual(reports[0]['windows'][0]['remaining_percent'],65)
        self.assertEqual(reports[0]['windows'][0]['resets_at'],4600)
        self.assertEqual(reports,ns.capacity_reports(data,1200)[0])
        data['claude']['windows'][0]['used_percent']=100
        self.assertEqual(ns.capacity_reports(data,1100)[0][0]['windows'][0]['status'],'rejected')

    def test_capacity_unknown_stale_future_boolean_and_missing_never_positive(self):
        for key,value in [('status','unavailable'),('observed_at',None),('observed_at',1500),
                          ('observed_at',1),('stale',True)]:
            data=quota(1000);data['claude'][key]=value
            reports,why=ns.capacity_reports(data,1100)
            self.assertIn('claude',why)
            self.assertNotIn('claude',[r['provider'] for r in reports])
        for pct in (None,True,-1,101,float('nan')):
            data=quota(1000);data['claude']['windows'][0]['used_percent']=pct
            self.assertIn('claude',ns.capacity_reports(data,1100)[1])
        for missing in ('primary','secondary'):
            data=quota(1000);data['claude']['windows']=[w for w in data['claude']['windows'] if w['id']!=missing]
            self.assertIn('claude',ns.capacity_reports(data,1100)[1])


class NativeHTTPTests(Base):
    def test_isolation_refusal_releases_claim_before_any_controller_dispatch(self):
        self.ready()
        root=Path(self.temp.name);state=root/'supervisor';state.mkdir(mode=0o700)
        token=root/'supervisor.token';token.write_text(SUP['Authorization'].split(' ',1)[1]);token.chmod(0o600)
        policy=root/'policy.json'
        fa.write_private_json(policy,{'projects':{'proj':{'source':str(root/'source'),
            'run_root':str(root/'runs'),'approved_plan_hashes':[]}}})
        config={'state_dir':str(state),'url':self.url,'token_file':str(token),
                'policy_file':str(policy),'executor':'native-test','heartbeat_seconds':1,'native_profiles_file':str(root/'pins.json')}
        fa.write_private_json(root/'pins.json',{})
        with patch.object(fa.Supervisor,'run',side_effect=AssertionError('must refuse before controller')):
            result=ns.IsolatedSupervisor(config).tick(False)
        self.assertEqual(result['status'],'policy_rejected')
        self.assertEqual(self.dispatch_count(),0)
        self.assertEqual(self.row()['status'],'blocked')

    def test_unknown_quota_withdraws_permission_without_fabricated_rejection(self):
        root=Path(self.temp.name);codex=root/'codex';claude=root/'claude'
        codex.mkdir();claude.mkdir();now=time.time()
        journal(codex,[event('task_started',now-4000),event('task_complete',now-3990)])
        registry(claude,at=now-4000)
        usage=root/'usage.json';fa.write_private_json(usage,quota(now))
        state=root/'signals';state.mkdir(mode=0o700)
        sup=root/'supervisor';sup.mkdir();(sup/'claims').mkdir()
        config={'state_dir':str(state),'url':self.url,'token_file':'unused',
                'identity_file':str(root/'identity.json'),'supervisor_state_dir':str(sup),
                'codex_root':str(codex),'claude_root':str(claude),'usage_file':str(usage),
                'collectors':{'codex':'native-codex','claude':'native-claude'}}
        for agent,cid in config['collectors'].items():
            self.ok(self.admin('collectors',{'id':cid,'agent':agent,'description':'fixture'}))
        self.mission()
        client=fa.Client(self.url,ACT['Authorization'].split(' ',1)[1])
        with patch.object(ns,'process_table',return_value=('boot',{10:process()})):
            ns.collect(config,client,now)
            with self.store.db() as c:self.assertTrue(self.store.authority.activity_gate(c,now,self.store.authority.settings(c))[0])
            snapshot=quota(now);snapshot['claude']['windows']=snapshot['claude']['windows'][1:]
            fa.write_private_json(usage,snapshot)
            result=ns.collect(config,client,now+1)
            self.assertEqual(result['activity']['claude']['state'],'unknown')
            self.assertIsNone(self.claim().get('mission'))
            with self.store.db() as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM capacity_reports WHERE status='rejected'").fetchone()[0],0)

    def test_real_bridge_blocks_busy_and_replays_receipt_without_new_evidence(self):
        root=Path(self.temp.name);codex=root/'codex';claude=root/'claude'
        codex.mkdir();claude.mkdir();now=time.time()
        journal(codex,[event('task_started',now-4000)])
        registry(claude,at=now-4000)
        usage=root/'usage.json';fa.write_private_json(usage,quota(now))
        state=root/'signals';state.mkdir(mode=0o700)
        sup=root/'supervisor';sup.mkdir();(sup/'claims').mkdir()
        config={'state_dir':str(state),'url':self.url,'token_file':'unused',
                'identity_file':str(root/'identity.json'),'supervisor_state_dir':str(sup),
                'codex_root':str(codex),'claude_root':str(claude),'usage_file':str(usage),
                'collectors':{'codex':'native-codex','claude':'native-claude'}}
        for agent,cid in config['collectors'].items():
            self.ok(self.admin('collectors',{'id':cid,'agent':agent,'description':'native fixture'}))
        self.mission()
        client=fa.Client(self.url,ACT['Authorization'].split(' ',1)[1])
        with patch.object(ns,'process_table',return_value=('boot',{10:process()})):
            first=ns.collect(config,client,now)
            self.assertEqual(first['activity']['codex']['state'],'busy')
            self.assertIsNone(self.claim().get('mission'))
            with self.store.db() as c:
                before=[tuple(r) for r in c.execute('SELECT report_key,received_at FROM capacity_receipts ORDER BY report_key')]
            ns.collect(config,client,now+1)
            with self.store.db() as c:
                after=[tuple(r) for r in c.execute('SELECT report_key,received_at FROM capacity_receipts ORDER BY report_key')]
            self.assertEqual(before,after)
            journal(codex,[event('task_started',now-4000),event('task_complete',now+2)])
            future=now+2800
            fa.write_private_json(usage,quota(future))
            with patch.object(missions.time,'time',return_value=future):
                ns.collect(config,client,future)
                self.assertIsNotNone(self.claim().get('mission'))
