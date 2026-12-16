import concurrent.futures
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from forge_link import Controller, Fault, Store, Worker, check_url, detect_gpus, digest, read_job_result

GPU = {'index':0,'uuid':'GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee','name':'Test GPU',
       'memory_mb':16384.0,'free_mb':12000.0,'utilization':0.0}


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'db.sqlite')
        self.server = Controller(('127.0.0.1', 0), self.store,
                                 {'url': '', 'admin_hash': digest('test-admin')})
        self.url = 'http://127.0.0.1:' + str(self.server.server_port)
        self.server.config['url'] = self.url
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def request(self, path, data=None, token='test-admin', origin=None):
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        if origin:
            headers['Origin'] = origin
        req = urllib.request.Request(self.url + path,
              json.dumps(data).encode() if data is not None else None, headers)
        with urllib.request.urlopen(req, timeout=5) as response:
            return json.load(response)

    def node(self, name='PC', kind='pc', caps=None):
        caps = caps or ['system.info', 'python.run']
        n = self.store.add_node({'name':name,'kind':kind,'grants':caps})
        self.store.heartbeat(n['id'], {'capabilities':caps,'info':{'os':'test'}})
        return n

    def job(self, target=None, typ='system.info', payload=None, timeout=10):
        return self.store.enqueue({'type':typ, 'title':'test','target':target,
                   'payload':payload or {},'timeout':timeout})['id']

    def test_admin_routes_and_node_scoping(self):
        n = self.node()
        other = self.node('other')
        for path, token in [('/api/state',None),('/api/state',n['token']),
                            ('/api/worker/'+other['id']+'/claim',n['token'])]:
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.request(path, {} if path.endswith('claim') else None, token)
            self.assertEqual(caught.exception.code,401)
        self.assertNotIn('token_hash',json.dumps(self.request('/api/state')))
        self.assertNotIn(n['token'],json.dumps(self.request('/api/state')))

    def test_github_publication_requires_controller_dispatch_for_the_bound_repository(self):
        from job_pool import POOL_GRANT
        from multi_agent_dispatch import Dispatch
        from multi_agent_inbox import enqueue
        from multi_agent_job_bridge import dispatch_one
        from multi_agent_projects import bind_mission, job_context

        profile = "profile:agent.codex"
        node = self.node(caps=[profile, POOL_GRANT])
        self.store.heartbeat(node["id"], {"capabilities": [profile], "info": {"scoped_github_profiles": [profile]}})
        mission = "bound-for-github"
        repo = "fixture/repo"
        with self.store.db() as db:
            bind_mission(db, mission, repo, {"FORGE_GITHUB_REPOSITORY": repo})
            binding = job_context(db, mission)
        payload = {"mission_id": mission, "instruction": "write", "role": "worker", **binding, "github_write": 1}
        self.request("/api/jobs", {"type": profile, "payload": payload, "github_write": 1})

        def claim():
            job = self.request(f"/api/worker/{node['id']}/claim", {}, token=node["token"])["job"]
            self.store.complete(node["id"], job["id"], {"lease": job["lease"], "status": "succeeded"})
            self.assertNotIn("github_write", job)
            return job.get("github_publish", False)

        with patch.dict(os.environ, {"FORGE_GITHUB_REPOSITORY": repo, "FORGE_GITHUB_PUBLISH_CONFIG": "/private/config"}):
            self.request("/api/multi-agent/github-projects/project", {"action": "authorize", "revision": 0,
                         "repositories": [repo], "publish": True, "pull_requests": True, "merge": False,
                         "deploy": False, "max_publications": 5})
            self.assertFalse(claim())
            for index, (context, expected) in enumerate((
                ({"role": "director", **binding}, False),
                ({"role": "reviewer", **binding}, False),
                ({"role": "worker", **binding, "repository": "another/repo"}, False),
                ({"role": "worker", **binding}, True),
            )):
                with self.subTest(context=context), self.store.db() as db:
                    enqueue(db, [Dispatch(mission, f"leased-task-{index}", "codex", "Do work")])
                    dispatch_one(db, agent="codex", store=self.store, profile=profile, target=node["id"],
                                 context=lambda task: context)
                    self.assertIs(claim(), expected)

    def test_login_cookie_and_csrf_origin(self):
        import http.cookiejar
        jar=http.cookiejar.CookieJar()
        client=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        req=urllib.request.Request(self.url+'/api/login',json.dumps({'token':'test-admin'}).encode(),{'Content-Type':'application/json','Origin':self.url})
        with client.open(req) as r:
            self.assertEqual(r.status,200)
            self.assertIn('HttpOnly',r.headers['Set-Cookie'])
        with client.open(self.url+'/api/state') as r:
            self.assertEqual(r.status,200)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.request('/api/jobs',{},origin='https://untrusted.example')
        self.assertEqual(caught.exception.code,403)

    def test_explicit_target_waits_for_correct_worker(self):
        vps, pc = self.node('VPS','vps'), self.node('PC')
        jid = self.job(pc['id'])
        self.assertIsNone(self.store.claim(vps['id'])['job'])
        job = self.store.claim(pc['id'])['job']
        self.assertEqual(job['id'],jid)
        self.assertIsNone(self.store.claim(pc['id'])['job'])

    def test_automatic_matches_capability_and_pause(self):
        vps = self.node('VPS','vps',['system.info'])
        pc = self.node('PC',caps=['system.info','profile:render'])
        jid = self.job(typ='profile:render')
        self.assertIsNone(self.store.claim(vps['id'])['job'])
        with self.store.db() as c:
            c.execute('UPDATE nodes SET paused=1 WHERE id=?',(pc['id'],))
        self.assertIsNone(self.store.claim(pc['id'])['job'])
        with self.store.db() as c:
            c.execute('UPDATE nodes SET paused=0 WHERE id=?',(pc['id'],))
        self.assertEqual(self.store.claim(pc['id'])['job']['id'],jid)

    def test_claim_is_atomic_across_workers(self):
        a,b = self.node('a'),self.node('b')
        jid=self.job()
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results=list(pool.map(self.store.claim,[a['id'],b['id']]))
        claims=[r['job'] for r in results if r['job']]
        self.assertEqual(len(claims),1)
        self.assertEqual(claims[0]['id'],jid)

    def test_disconnect_and_restart_do_not_repeat_job(self):
        n=self.node();jid=self.job();job=self.store.claim(n['id'])['job']
        with self.store.db() as c:
            c.execute('UPDATE jobs SET touched=? WHERE id=?',(time.time()-100,jid))
        state=self.store.snapshot()
        self.assertEqual(state['jobs'][0]['status'],'interrupted')
        self.assertIsNone(self.store.claim(n['id'])['job'])
        reply=self.store.heartbeat(n['id'],{'active':job,'info':{},'capabilities':['system.info']})
        self.assertTrue(reply['cancel'])
        self.job();self.store.claim(n['id']);self.store.recover()
        self.assertFalse(any(j['status']=='running' for j in self.store.snapshot()['jobs']))

    def test_completion_owned_by_worker_and_idempotent(self):
        a,b=self.node('a'),self.node('b');jid=self.job(a['id']);j=self.store.claim(a['id'])['job']
        result={'lease':j['lease'],'status':'succeeded','output':'ok','result':{'x':1}}
        with self.assertRaises(Fault) as e:
            self.store.complete(b['id'],jid,result)
        self.assertEqual(e.exception.status,403)
        self.store.complete(a['id'],jid,result)
        self.store.complete(a['id'],jid,result)
        row=self.request('/api/jobs/'+jid)
        self.assertEqual(row['result'],{'x':1})
        self.assertNotIn('lease',row)

    def test_node_creation_bad_url_has_no_side_effect(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.request('/api/nodes',{'name':'PC','kind':'pc','url':'http://public.example'})
        self.assertEqual(e.exception.code,400)
        self.assertEqual(self.store.snapshot()['nodes'],[])

    def make_worker(self,n):
        return Worker({'url':self.url,'node_id':n['id'],'token':n['token'],'name':n['name'],
                       'work_dir':'work-'+n['id'],'allow_python':True,'profiles':{}},self.temp.name)

    def test_real_workers_execute_different_jobs_on_different_nodes(self):
        vps,pc=self.node('VPS','vps'),self.node('PC')
        vjid=self.job(vps['id'],typ='python.run',payload={'code':'print("VPS_ONLY")'})
        pjid=self.job(pc['id'],typ='python.run',payload={'code':'print("PC_ONLY")'})
        workers=[self.make_worker(vps),self.make_worker(pc)]
        threads=[threading.Thread(target=w.run,daemon=True) for w in workers]
        for t in threads:t.start()
        try:
            deadline=time.monotonic()+18
            while time.monotonic()<deadline:
                jobs=[self.request('/api/jobs/'+j) for j in [vjid,pjid]]
                if all(j['status']=='succeeded' for j in jobs):break
                time.sleep(.1)
            self.assertEqual([j['status'] for j in jobs],['succeeded','succeeded'])
            self.assertEqual([j['assigned'] for j in jobs],[vps['id'],pc['id']])
            self.assertIn('VPS_ONLY',jobs[0]['output']);self.assertNotIn('PC_ONLY',jobs[0]['output'])
            self.assertIn('PC_ONLY',jobs[1]['output'])
        finally:
            for w in workers:w.stop.set()
            for t in threads:t.join(timeout=15)

    def test_timeout_and_cancellation_stop_actual_process(self):
        n=self.node();w=self.make_worker(n)
        jid=self.job(n['id'],typ='python.run',payload={'code':'import time\nprint("START",flush=True)\ntime.sleep(20)\nprint("BAD")'},timeout=1)
        j=self.store.claim(n['id'])['job'];w.execute(j);w.flush_outbox()
        row=self.request('/api/jobs/'+jid)
        self.assertEqual(row['status'],'failed');self.assertNotIn('BAD',row['output'])
        jid2=self.job(n['id'],typ='python.run',payload={'code':'import time\ntime.sleep(20)'})
        j2=self.store.claim(n['id'])['job'];w.cancel.set();w.execute(j2);w.flush_outbox()
        self.assertEqual(self.request('/api/jobs/'+jid2)['status'],'cancelled')

    def test_logs_bounded_and_receipt_retained(self):
        n=self.node();w=self.make_worker(n)
        jid=self.job(n['id'],typ='python.run',payload={'code':'print("á"*100000)'})
        w.execute(self.store.claim(n['id'])['job']);w.flush_outbox()
        j=self.request('/api/jobs/'+jid)
        self.assertEqual(j['status'],'succeeded')
        self.assertLessEqual(len(j['output']),60000)
        self.assertTrue((w.work/(jid+'.receipt.json')).is_file())

    def test_plaintext_remote_urls_rejected(self):
        for url in ['http://198.51.100.3:8787','http://example.com','https://user:pass@example.com','https://example.com/path']:
            with self.assertRaises(ValueError):check_url(url)
        self.assertEqual(check_url('https://vps.example.com/'),'https://vps.example.com')
        self.assertEqual(check_url('http://127.0.0.1:8787'),'http://127.0.0.1:8787')

    def test_configured_profile_receives_json_and_produces_artifact(self):
        n=self.node(caps=['system.info','profile:procesar'])
        example=Path(__file__).resolve().parents[1]/'examples'/'process_payload.py'
        w=Worker({'url':self.url,'node_id':n['id'],'token':n['token'],'name':'Profile test',
                  'work_dir':'profile-work','profiles':{'procesar':{'argv':[sys.executable,str(example)]}}},self.temp.name)
        self.assertNotIn('python.run',w.capabilities)
        jid=self.job(n['id'],typ='profile:procesar',payload={'numbers':[1,2,3,4]})
        w.execute(self.store.claim(n['id'])['job']);w.flush_outbox()
        row=self.request('/api/jobs/'+jid)
        self.assertEqual(row['status'],'succeeded')
        result=json.loads((w.work/jid/'result.json').read_text())
        self.assertEqual(result,{'count':4,'sum':10})
        self.assertEqual(row['result']['data'],result)  # reported to the controller, bounded

    def test_worker_only_passes_publication_capability_to_an_authorized_executor_runner(self):
        variable = "FORGE_JOB_GITHUB_PUBLISH"
        child = ("import json, os; from pathlib import Path; "
                 f"Path('result.json').write_text(json.dumps({{'authorization': os.getenv({variable!r}), "
                 "'old_write_flag': os.getenv('FORGE_JOB_GITHUB_WRITE')}))")
        profiles = {f"agent.{name}": {"argv": [sys.executable, "-c", child]} for name in ("codex", "claude")}
        worker = Worker({"url": self.url, "node_id": "runner", "work_dir": "flag-test", "profiles": profiles},
                        self.temp.name)
        # The controller sets github_publish only for the executor identities (see github_publication
        # .executor_identity); the worker never derives it from the old write flag or from the payload.
        cases = (("codex", {"github_publish": True}, "1"), ("codex", {"github_write": 1}, None),
                 ("codex", {}, None), ("claude", {"github_publish": True}, "1"),
                 ("claude", {"github_write": 1}, None), ("claude", {}, None))
        with patch.dict(os.environ, {variable: "1", "FORGE_JOB_GITHUB_WRITE": "1"}):
            for index, (provider, authority, expected) in enumerate(cases):
                with self.subTest(provider=provider, authority=authority):
                    job_id = f"flag-test-{index}"
                    worker.execute({"id": job_id, "lease": "test", "type": f"profile:agent.{provider}", "timeout": 10,
                                    "payload": {"github_publish": True, variable: "1"}, **authority})
                    receipt = json.loads((worker.work / f"{job_id}.outbox.json").read_text())
                    self.assertEqual(receipt["status"], "succeeded")
                    self.assertEqual(receipt["result"]["data"], {"authorization": expected, "old_write_flag": None})

    def test_profile_result_file_must_be_a_small_regular_json_object(self):
        folder=Path(self.temp.name)/'rf';folder.mkdir()
        self.assertIsNone(read_job_result(folder))
        (folder/'result.json').write_text('[1]');self.assertIn('data_error',read_job_result(folder))
        (folder/'result.json').write_text('{bad');self.assertIn('data_error',read_job_result(folder))
        (folder/'result.json').write_text('{"x":"'+'a'*40000+'"}');self.assertIn('30000',read_job_result(folder)['data_error'])
        (folder/'result.json').unlink();(folder/'real.json').write_text('{"ok":1}')
        (folder/'result.json').symlink_to(folder/'real.json');self.assertIn('data_error',read_job_result(folder))
        (folder/'result.json').unlink();(folder/'result.json').write_text('{"ok":1}')
        self.assertEqual(read_job_result(folder),{'ok':1})

    def compute_node(self,name,gpu=False):
        n=self.node(name)
        self.store.heartbeat(n['id'],{'capabilities':['python.run','system.info'],
            'info':{'gpus':[GPU] if gpu else [],'compute_modes':{
                'system.info':['cpu'],'python.run':['cpu','gpu'] if gpu else ['cpu']}}})
        return n

    def test_gpu_job_never_claimed_by_cpu_only_worker(self):
        cpu=self.compute_node('VPS')
        gpu=self.compute_node('PC',True)
        jid=self.store.enqueue({'type':'python.run','compute':'gpu','payload':{'code':'pass'}})['id']
        self.assertIsNone(self.store.claim(cpu['id'])['job'])
        claimed=self.store.claim(gpu['id'])['job']
        self.assertEqual(claimed['id'],jid)
        self.assertEqual(claimed['compute'],'gpu')
        self.assertEqual(self.request('/api/jobs/'+jid)['compute'],'gpu')

    def test_explicit_gpu_rejects_incompatible_target_and_invalid_mode(self):
        cpu=self.compute_node('VPS')
        for mode in ['gpu','not-a-resource']:
            with self.assertRaises(Fault) as error:
                self.store.enqueue({'target':cpu['id'],'type':'python.run','compute':mode,'payload':{'code':'pass'}})
            self.assertEqual(error.exception.status,400)
        with self.assertRaises(Fault):
            self.store.enqueue({'type':'system.info','compute':'gpu','payload':{}})

    def test_queued_gpu_waits_after_gpu_disappears(self):
        n=self.compute_node('PC',True)
        self.store.enqueue({'target':n['id'],'type':'python.run','compute':'gpu','payload':{'code':'pass'}})
        self.store.heartbeat(n['id'],{'capabilities':['python.run'],'info':{'compute_modes':{'python.run':['cpu']}}})
        self.assertIsNone(self.store.claim(n['id'])['job'])
        self.assertEqual(self.store.snapshot()['jobs'][0]['status'],'queued')

    def test_legacy_worker_never_claims_explicit_compute(self):
        # python.run is opt-in since block A; this test is about legacy compute routing.
        n=self.store.add_node({'name':'Not connected yet','kind':'pc','grants':['system.info','python.run']})
        self.store.enqueue({'target':n['id'],'type':'python.run','compute':'gpu','payload':{'code':'pass'}})
        self.store.heartbeat(n['id'],{'capabilities':['python.run'],'info':{'gpu':'Some GPU'}})
        self.assertIsNone(self.store.claim(n['id'])['job'])

    def test_cpu_process_receives_hidden_cuda_devices(self):
        n=self.compute_node('PC')
        with patch('forge_link.detect_gpus',return_value=[GPU]):
            w=self.make_worker(n)
        jid=self.store.enqueue({'target':n['id'],'type':'python.run','compute':'cpu',
             'payload':{'code':'import os\nprint(os.environ["FORGE_COMPUTE"])\nprint(os.environ["FORGE_DEVICE"])\nprint(os.environ["CUDA_VISIBLE_DEVICES"])'}})['id']
        w.execute(self.store.claim(n['id'])['job']);w.flush_outbox()
        row=self.request('/api/jobs/'+jid)
        self.assertEqual(row['status'],'succeeded')
        self.assertEqual(row['output'].splitlines(),['cpu','cpu','-1'])
        self.assertEqual(row['result']['compute'],'cpu')

    def test_gpu_process_environment_and_no_fallback_when_device_lost(self):
        n=self.compute_node('PC',True)
        with patch('forge_link.detect_gpus',return_value=[GPU]):
            w=self.make_worker(n)
        code='import os\nprint(os.environ["FORGE_COMPUTE"])\nprint(os.environ["FORGE_DEVICE"])\nprint(os.environ["CUDA_VISIBLE_DEVICES"])'
        jid=self.store.enqueue({'target':n['id'],'type':'python.run','compute':'gpu','payload':{'code':code}})['id']
        with patch('forge_link.detect_gpus',return_value=[GPU]):
            w.execute(self.store.claim(n['id'])['job'])
        w.flush_outbox()
        row=self.request('/api/jobs/'+jid)
        self.assertEqual(row['status'],'succeeded')
        self.assertEqual(row['output'].splitlines(),['gpu','cuda:0',GPU['uuid']])
        self.assertEqual(row['result']['gpu'],'Test GPU')
        jid2=self.store.enqueue({'target':n['id'],'type':'python.run','compute':'gpu','payload':{'code':'print("MUST_NOT_RUN")'}})['id']
        with patch('forge_link.detect_gpus',return_value=[]):
            w.execute(self.store.claim(n['id'])['job'])
        w.flush_outbox()
        row=self.request('/api/jobs/'+jid2)
        self.assertEqual(row['status'],'failed')
        self.assertIn('GPU NVIDIA ya no',row['error'])
        self.assertNotIn('MUST_NOT_RUN',row['output'])

    def test_gpu_inventory_parses_csv_and_honors_existing_cuda_mask(self):
        import subprocess
        reply=subprocess.CompletedProcess([],0,'0, '+GPU['uuid']+', "GPU, with comma", 16384, 12000, 3\n1, GPU-ffffffff-1111-2222-3333-444444444444, Other, 8192, 7000, 1\n','')
        with patch('forge_link.subprocess.run',return_value=reply),patch.dict('os.environ',{},clear=True):
            self.assertEqual(len(detect_gpus()),2)
            self.assertEqual(detect_gpus()[0]['name'],'GPU, with comma')
        with patch('forge_link.subprocess.run',return_value=reply),patch.dict('os.environ',{'CUDA_VISIBLE_DEVICES':'1'},clear=True):
            self.assertEqual([g['index'] for g in detect_gpus()],[1])
        for mask in ['', '-1', '42']:
            with patch('forge_link.subprocess.run',return_value=reply),patch.dict('os.environ',{'CUDA_VISIBLE_DEVICES':mask},clear=True):
                self.assertEqual(detect_gpus(),[])

    def test_schema_upgrade_preserves_old_jobs_and_defaults_to_auto(self):
        import sqlite3
        oldpath=Path(self.temp.name)/'old.sqlite'
        with sqlite3.connect(oldpath) as c:
            c.execute('''CREATE TABLE jobs(id TEXT PRIMARY KEY,title TEXT,type TEXT,payload TEXT,target TEXT,assigned TEXT,status TEXT,created REAL,started REAL,finished REAL,lease TEXT,touched REAL,timeout INTEGER,cancel_requested INTEGER DEFAULT 0,output TEXT DEFAULT '',result TEXT,error TEXT)''')
            c.execute("INSERT INTO jobs(id,title,type,payload,status,created,timeout) VALUES('old','old job','system.info','{}','queued',?,600)",(time.time(),))
        upgraded=Store(oldpath)
        jobs=upgraded.snapshot()['jobs']
        self.assertEqual(jobs[0]['id'],'old')
        self.assertEqual(jobs[0]['compute'],'auto')


if __name__=='__main__':unittest.main()
