"""Host-only, revision-bound deletion; every server and resource in this suite is disposable."""
from concurrent.futures import ThreadPoolExecutor
import json
import shlex
from threading import Barrier
import time
from urllib.parse import urlencode

from wish_test.server import ServerTestCase

CHANGED = 'session subagents changed; review and try again'
BUSY = 'session has running work; stop it before deleting'


class TreeDeletionTests(ServerTestCase):
    def member(self, name, parent=None, shell=False):
        sid = self.create(shell=shell)
        self.api('PATCH', f'/api/sessions/{sid}', {'name': name})
        if parent:
            self.move(sid, parent)
        return sid

    def move(self, sid, parent):
        self.api('POST', f'/api/sessions/{sid}/parent', {'parent':parent})

    def preview(self, sid, **kwargs):
        return self.api('GET', f'/api/sessions/{sid}/delete-preview', **kwargs)

    @staticmethod
    def url(sid, revision):
        return f'/api/sessions/{sid}?' + urlencode({'recursive':'true', 'revision':revision})

    def remove(self, preview, expected=204):
        return self.api('DELETE', self.url(preview['root_id'],preview['revision']), expected=expected)

    def present(self, *ids):
        for sid in ids:
            self.assertEqual(self.api('GET', f'/api/sessions/{sid}')['session']['id'],sid)

    def assert_no_zip(self):
        self.assertEqual(self.api('GET','/api/archives')['total'],0)
        self.assertEqual(list((self.root/'data/archives').glob('*')),[])

    def test_selected_branch_and_root_delete_only_the_confirmed_scope(self):
        p = self.member('Parent')
        a, b = self.member('Branch',p), self.member('Sibling',p)
        c = self.member('Grandchild',a)
        self.enqueue(c)  # Queued, not running; neither hidden nor a reason to interrupt.
        full = self.preview(p)
        branch = self.preview(a)
        self.assertEqual(full['included_sessions'],4)
        self.assertIsInstance(branch['revision'],str)
        self.assertTrue(branch['revision'])
        self.assertEqual(branch, {'root_id':a,'name':'Branch','included_sessions':2,
                                  'revision':branch['revision'],'busy':[], 'busy_omitted':0})
        self.api('PATCH', f'/api/sessions/{c}', {'name':'Renamed'})
        self.assertEqual(self.preview(a)['revision'],branch['revision'])
        with self.sse('/api/events') as stream:
            self.next_frame(stream,'snapshot'); self.remove(branch)
            events=[self.next_frame(stream,'session_deleted') for _ in range(2)]
            self.assertEqual({e['id']:e['parent_id'] for e in events}, {a:p,c:a})
        self.present(p,b)
        self.assertEqual(self.remove(full,409)['error']['message'],CHANGED)
        self.remove(self.preview(p)); self.assert_no_zip()
        for sid in [p,a,b,c]: self.preview(sid,expected=404)
        leaf=self.member('Leaf'); self.remove(self.preview(leaf)); self.assert_no_zip()

    def test_work_started_after_preview_refuses_all_and_keeps_it_running(self):
        p=self.member('P'); a=self.member('A',p); c=self.member('Busy grandchild',a,shell=True)
        before=self.preview(p)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending=pool.submit(self.api,'POST',f'/api/sessions/{c}/tasks',{'action':'execute','operation':{
                'operation':'start','command':'sleep 30','timeout':30}})
            [row]=self.wait_shell_tasks(c)
            busy=[{'kind':'task','id':row['task_id'],'label':'sleep 30','session_id':c,'session_name':'Busy grandchild'}]
            self.assertEqual(self.preview(p)['busy'],busy)
            self.assertEqual(self.remove(before,409)['error'],{'code':'session.running_work','message':BUSY,'details':{'busy':busy,'busy_omitted':0}})
            self.present(p,a,c)
            self.assertEqual(self.api('GET',f'/api/sessions/{c}/tasks')['tasks'][0]['process']['status'],'running')
            self.api('POST',f'/api/sessions/{c}/tasks',{'action':'execute','operation':{
                'operation':'kill','execution_id':row['task_id'],'mode':'force'}})
            pending.result()
        self.remove(self.preview(p)); self.assert_no_zip()

    def test_busy_omitted_counts_only_capped_tasks_across_members(self):
        first, second = [self.preempt_session(mode='Parallel') for _ in range(2)]
        self.move(second, first)

        def wait_questions(sid, count):
            for _ in range(300):
                view = self.api('GET', f'/api/sessions/{sid}')
                if len(view['status']['pending_questions']) == count:
                    return
                time.sleep(.02)
            self.fail(f'{count} mock forms did not open')

        question = {'name': 'ask_user', 'arguments': {'questions': [{'type': 'text', 'question': 'Remain pending'}]}}
        for member in (first, second):
            # Only eight tools run in parallel per turn. A new message transfers them to
            # background owners; after four mock turns the real registry has 32 jobs.
            for turn in range(4):
                self.preempt_calls(member, [question] * 8)
                wait_questions(member, (turn + 1) * 8)
                self.api('POST', f'/api/sessions/{member}/input', {'text': 'detach these mock forms'}, expected=202)
                self.wait_finished(member, drain_queue=True)
        with ThreadPoolExecutor(max_workers=3) as pool:
            def shell(member):
                return self.api('POST', f'/api/sessions/{member}/tasks', {'action': 'execute', 'operation': {
                    'operation': 'start', 'command': 'sleep 30', 'timeout': 30}})
            first_task = pool.submit(shell, first)
            second_tasks = [pool.submit(shell, second) for _ in range(2)]
            self.wait_shell_tasks(first)
            self.wait_shell_tasks(second, count=2)
            leaf = self.preview(second)
            self.assertEqual(leaf['busy_omitted'], 2)
            self.assertEqual(len(leaf['busy']), 32)
            group = self.preview(first)
            self.assertEqual((len(group['busy']), group['busy_omitted']), (64, 3))
            for row in group['busy']:
                self.assertEqual(row['kind'], 'task')
                self.assertIn(row['session_id'], [first, second])
                self.assertIn(row['label'], ['sleep 30', 'ask_user'])
            self.assertEqual(self.remove(group, 409)['error']['details'], {
                'busy': group['busy'], 'busy_omitted': 3})
            self.assertEqual(self.api('DELETE', f'/api/sessions/{second}', expected=409)['error']['details'], {
                'busy': [{k: row[k] for k in ('kind', 'id', 'label')} for row in leaf['busy']], 'busy_omitted': 2})
            self.api('DELETE', f'/api/sessions/{second}?force=true', expected=204)
            self.api('DELETE', f'/api/sessions/{first}?force=true', expected=204)
            for task in [first_task, *second_tasks]:
                self.assertEqual(task.result()['process']['status'], 'killed')

    def test_revision_tracks_same_count_swap_links_root_creator_and_disappearance(self):
        p=self.member('P'); a=self.member('A',p); b=self.member('B'); c=self.member('C',a)
        def stale(before):
            self.assertEqual(self.remove(before,409)['error'], {'code':'session.tree_changed','message':CHANGED,'details':None})
        first=self.preview(a)
        self.move(c,None); self.move(b,a)
        self.assertEqual(self.preview(a)['included_sessions'],first['included_sessions']); stale(first)
        before=self.preview(a); self.move(a,c); stale(before)  # root parent outside the subtree
        self.move(c,p); before=self.preview(p); self.move(b,c); stale(before)  # same IDs, new edge
        before=self.preview(p)
        with self.management() as db,db:
            db.execute("UPDATE sessions SET record=json_set(record,'$.session.created_by',?) WHERE id=?",(a,b))
        stale(before)
        self.present(a,b,c,p)
        leaf=self.preview(b); self.api('DELETE',f'/api/sessions/{b}',expected=204); stale(leaf)
        self.preview(b,expected=404)

    def test_only_host_can_confirm_and_recursive_cannot_force_archive_or_accept_client_members(self):
        actor=self.member('Owner',shell=True); p=self.member('P'); leaf=self.member('Leaf',p)
        base=f'/api/sessions/{p}'; rev=self.preview(p)['revision']; confirm=self.url(p,rev)
        for query,message in [('recursive=true','recursive delete requires a preview revision'),
                              ('recursive=true&revision=%20','recursive delete requires a preview revision'),
                              ('recursive=true&force=true','recursive delete cannot be combined with force or archive'),
                              ('recursive=true&archive=true','recursive delete cannot be combined with force or archive')]:
            self.assertEqual(self.api('DELETE',base+'?'+query,expected=400)['error']['message'],message)
        self.api('DELETE',base+'?revision='+rev,expected=400)
        self.assertEqual(self.api('DELETE', self.url(p,'forged'), {'root_id':p,'ids':[p]}, expected=409)['error']['message'],CHANGED)
        host={'Authorization':'Bearer test-secret'}
        self.assertEqual(self.exchange('DELETE',confirm+'&ids='+p,host)[0],400)
        self.api('GET',base+'/delete-preview',expected=401,auth=False)
        self.api('DELETE',confirm,expected=401,auth=False)
        self.assertEqual(self.exchange('POST','/api/sessions/batch-delete',host,{'ids':[p],'recursive':True})[0],422)
        self.assertEqual(self.api('POST','/api/sessions/batch-delete',{'ids':[p],'force':True})['failed'][0]['status'],409)
        self.without_token()
        # The tokenless host can preview with no credential, but a peer token (even with its
        # sessions switch disabled) must not be interpreted as host access by either route.
        scratch=self.root/'peer-bearer'
        self.api('POST', f'/api/sessions/{actor}/tasks', {'action':'execute','operation':{'operation':'start',
            'command':'umask 077; printf %s "$WISH_SESSION_TOKEN" > '+shlex.quote(str(scratch)),'timeout':3}})
        headers={'Authorization':'Bearer '+scratch.read_text()}; scratch.unlink()
        self.api('PUT', f'/api/sessions/{actor}/tools', {'sessions':False})
        self.assertEqual(self.preview(p,auth=False)['revision'],rev)
        for method,path in [('GET',base+'/delete-preview'),('DELETE',confirm),
                            ('DELETE',self.url('missing','forged'))]:
            status,_,data=self.exchange(method,path,headers)
            self.assertEqual((status,json.loads(data)['error']['message']),(403,'recursive delete requires host management access'))
            self.assertEqual(self.exchange(method,path,{'Authorization':'Bearer forged'})[0],401)
        self.assertEqual(self.exchange('DELETE', f'/api/sessions/{actor}/peers/{p}?recursive=true',headers)[0],400)
        code=self.api('POST',f'/api/sessions/{actor}/tasks',{'action':'execute','operation':{
            'operation':'start','timeout':3,'command':f'wish session delete {p} --recursive'}})
        self.assertEqual(code['process']['exit_code'],2)
        self.present(p,leaf); self.assert_no_zip()

    def test_transaction_rolls_back_rows_and_journals(self):
        p=self.member('P'); child=self.member('Child',p); confirmed=self.preview(p)
        with self.management() as db,db:
            db.execute(f"CREATE TRIGGER blocked BEFORE INSERT ON session_releases WHEN NEW.id='{max(p,child)}' BEGIN SELECT RAISE(ABORT,'fixture refusal'); END")
        self.assertEqual(self.remove(confirmed,500)['error'], {'code':'server.internal','message':'Internal server error','details':None})
        self.present(p,child); self.assert_no_zip()
        with self.management() as db,db:
            self.assertEqual(db.execute('SELECT count(*) FROM session_releases').fetchone()[0],0)
            db.execute('DROP TRIGGER blocked')
        self.remove(confirmed)

    def test_postcommit_failure_is_success_and_cleanup_replays_without_zip(self):
        # Prevent only the first cleanup from clearing its journal. The later member must
        # still finish. Restart replays the retained journal without requiring any archive.
        p=self.member('P'); child=self.member('Child',p); first=min(p,child)
        with self.management() as db,db:
            db.execute(f"CREATE TRIGGER retain_one BEFORE DELETE ON session_releases WHEN OLD.id='{first}' BEGIN SELECT RAISE(ABORT,'fixture retained'); END")
        self.remove(self.preview(p)); self.assert_no_zip()
        for sid in [p,child]: self.api('GET',f'/api/sessions/{sid}',expected=404)
        with self.management() as db,db:
            self.assertEqual(db.execute('SELECT id FROM session_releases').fetchall(),[(first,)])
            db.execute('DROP TRIGGER retain_one')
        self.stop()
        marker=self.root/'data/resources'/first/'interrupted-cleanup'
        marker.parent.mkdir(parents=True,exist_ok=True); marker.write_text('fixture')
        self.start(); self.assertFalse(marker.exists()); self.assert_no_zip()
        with self.management() as db: self.assertEqual(db.execute('SELECT count(*) FROM session_releases').fetchone()[0],0)

    def test_preview_keeps_cold_members_closed_and_overlapping_confirmations_serialize(self):
        p=self.member('P'); a=self.member('A',p); c=self.member('C',a)
        self.stop(); directory=self.root/'data/resources'/c
        catalog=directory/'.library.json'; catalog.unlink(missing_ok=True)
        self.start(); outer=self.preview(p); inner=self.preview(a)
        self.assertFalse(catalog.exists())
        barrier=Barrier(2)
        def run(plan):
            barrier.wait(timeout=3)
            status,_,raw=self.exchange('DELETE',self.url(plan['root_id'],plan['revision']),{'Authorization':'Bearer test-secret'})
            return status,json.loads(raw) if raw else None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(run,[outer,inner]))
        self.assertCountEqual([status for status,_ in results],[204,409])
        [error]=[body['error']['message'] for status,body in results if status==409]
        self.assertEqual(error,CHANGED)
        if results[1][0]==204: self.present(p)
        self.assert_no_zip()
