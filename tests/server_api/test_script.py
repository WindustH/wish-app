"""Exercise real script workers against isolated data and the local model fixture."""
from contextlib import closing
import json
import os
import sqlite3
import urllib.request
from wish_test.server import ServerTestCase


class ScriptTests(ServerTestCase):
    def request_tool(self, sid, name, **args):
        self.preempt_calls(sid, [{'name': name, 'arguments': args}])
        result = self.wait_finished(sid, drain_queue=True, timeout=15)
        self.assertEqual(result['status']['last_operation']['outcome'], 'Completed')
        return next(m['content'] for m in reversed(self.upstream.requests[-1]['messages']) if m['role']=='tool')

    def script(self, sid, code, **args):
        output = self.request_tool(sid, 'script', code=code, **args)
        self.assertTrue(output.startswith('{'), output[:600])
        return json.loads(output)

    def test_service_neutral_script_commands_follow_delivery(self):
        config = self.api('GET', '/api/config')
        config['config']['accounts']['fixture'] = {'api_key': 'offline-key'}
        config['config']['search'] = {'order': ['zai'], 'providers': {'zai': {
            'preset': 'zai_search', 'credential_id': 'fixture',
            'base_url': f'http://127.0.0.1:{self.upstream.server_port}', 'proxy_enabled': False,
        }}}
        self.api('PUT', '/api/config', config)
        sid = self.create(model='preempt-tools')
        path = '/api/sessions/' + sid + '/tools'
        self.api('PUT', path, {'web_search': True, 'web_search_delivery': 'command'})
        rejected = self.script(sid, """
            assert(wish.commands().includes('web_search'));
            assert(!wish.commands().includes('websearch'));
            try { await wish.call('websearch', {query:'old spelling'}); }
            catch (e) { return String(e); }
            return 'accepted';
        """)
        self.assertIn('not enabled', rejected['result'])
        self.assertEqual(self.upstream.searches, [])
        result = self.script(sid, "return await wish.call('web_search', {query:'Rust documentation'})")
        self.assertIn('https://example.com/zai', result['result'])
        self.api('PUT', path, {'web_search_delivery': 'tool'})
        self.assertNotIn('web_search', self.script(sid, 'return wish.commands()')['result'])

    def test_workspace_overlay_search_commands_and_commit(self):
        sid = self.create(model='preempt-tools')
        path = '/api/sessions/'+sid
        info = self.api('GET', path)
        names = {t['name'] for t in info['status']['config']['tools']}
        self.assertIn('script', names)
        self.assertFalse(names & {'shell','library','task'})
        root = self.root/'data'/'workspaces'/sid
        result = self.script(sid, '''
            assert(typeof process === 'undefined' && typeof fetch === 'undefined');
            assert(wish.commands().includes('library') && !wish.commands().includes('shell'));
            const list = await wish.load('library')({action:'list'});
            console.log(list.total);
            fs.mkdir('src/inner'); fs.write('src/a.txt','one\\ntwo\\n');
            fs.append('src/a.txt','three');
            fs.writeBytes('raw',new Uint8Array([0,255]));
            assert(fs.readBytes('raw')[1] === 255);
            assert(fs.tail('src/a.txt',1)[0] === 'three');
            assert(fs.glob('*.txt').length === 1);
            return rg('TWO',{ignoreCase:true,glob:'*.txt'});
        ''',check_diff=True)
        self.assertEqual(result['result'],[{'path':'/workspace/src/a.txt','line':2,'text':'two'}])
        self.assertEqual(result['logs'], [[0]])
        self.assertIn('+two',str(result['edits']))
        self.assertEqual((root/'raw').read_bytes(), b'\x00\xff')
        self.assertEqual((root/'src/a.txt').read_text(),'one\ntwo\nthree')
        self.assertFalse((self.root/'src/a.txt').exists())
        self.script(sid,"fs.move('raw','renamed'); fs.remove('src/a.txt');")
        self.assertFalse((root/'raw').exists())
        self.assertEqual((root/'renamed').read_bytes(), b'\x00\xff')
        self.assertFalse((root/'src/a.txt').exists())
        info=self.api('PUT',path+'/tools',{'shell':True})
        names={t['name'] for t in info['status']['config']['tools']}
        self.assertIn('shell',names); self.assertNotIn('script',names)
        info=self.api('PUT',path+'/tools',{'shell':False,'library_delivery':'tool'})
        self.assertIn('library',{t['name'] for t in info['status']['config']['tools']})
        self.assertNotIn('library', self.script(sid,'return wish.commands()')['result'])

    def test_explicit_mcp_and_skill_grants_without_shell(self):
        self.configure_mcp({'fake': self.stdio_mcp(), 'off': self.stdio_mcp(enabled=False)})
        self.write_skill(self.root / 'skills' / 'manual', 'name: manual\ndescription: Formatting notes.', 'Example rules.', ['notes.txt'])
        sid = self.create(model='preempt-tools')
        path = '/api/sessions/' + sid + '/tools'
        perms = dict(resources=0, shell=7, workspace=0, directories=[])
        def grant(**changes):
            perms.update(changes)
            self.api('PUT', path, {'script_permissions': perms})
        grant()  # legacy permissions have no bridge authority
        names = self.script(sid, 'return wish.commands()')['result']
        self.assertFalse(set(names) & {'shell', 'task', 'mcp', 'skill'})
        call = "return await wish.call('mcp',{action:'list'})"
        self.assertIn('not enabled', self.request_tool(sid, 'script', code=call))
        self.assertFalse(self.mcp_events())
        grant(skills=True)
        result = self.script(sid, '''
          const skill = await wish.load('skill');
          assert(!wish.commands().includes('mcp'));
          assert((await skill({action:'list'})).skills.some(x=>x.name==='manual'));
          assert((await skill({action:'find',query:'Formatting'})).skills[0].name==='manual');
          return await skill({action:'show',name:'manual'});
        ''')['result']
        self.assertEqual(result['body'], 'Example rules.')
        self.assertNotIn('dir', result)
        self.assertIn('permission denied', self.request_tool(sid, 'script', code=f"fs.read('{self.root}/skills/manual/notes.txt')"))
        self.assertIn('Invalid skill', self.request_tool(sid, 'script', code="await wish.call('skill',{action:'show',name:'manual',dir:'/tmp'})"))
        grant(mcp=True, skills=False)
        self.api('PUT', path, {'mcp':False, 'skills':False})  # independent Shell switches
        self.stop(); self.start()
        result = self.script(sid, '''
          const mcp = await wish.load('mcp');
          assert(!wish.commands().includes('skill') && !wish.commands().includes('task'));
          const list=await mcp({action:'list'});
          assert(list.length===1 && list[0].server==='fake');
          const spec=await mcp({action:'describe',server:'fake',tool:'echo'});
          assert(spec.inputSchema && spec.name==='echo');
          const image=await mcp({action:'call',server:'fake',tool:'image'});
          const path=image.content[0].path;
          assert(path.startsWith('/shell/mcp/') && fs.readBytes(path)[0]===137);
          return (await mcp({action:'call',server:'fake',tool:'echo',arguments:{text:'hello'}})).content[0].text;
        ''')['result']
        self.assertEqual(result,'echo: hello')
        self.assertIn('Invalid mcp', self.request_tool(sid,'script',code="await wish.call('mcp',{action:'list',session:'other'})"))
        self.assertIn('discarded', self.request_tool(sid,'script',code="await wish.call('mcp',{action:'call',server:'off',tool:'echo'})"))
        grant(mcp=False)
        self.assertIn('not enabled',self.request_tool(sid,'script',code=call))

    def test_no_builtin_shared_notes_or_implicit_grant(self):
        root = self.root / 'data' / 'memory'
        self.assertFalse(root.exists())
        root.mkdir()
        (root / 'notes.md').write_text('NO_IMPLICIT_NOTES_8746')
        self.stop(); self.start()
        shell = self.create(model='simple-command', shell=True)
        self.assertNotIn('WISH_MEMORY', self.api('GET', f'/api/sessions/{shell}/environment'))
        self.assertEqual(self.run_command(shell, 'printenv WISH_MEMORY'), (1, ''))
        self.assertNotIn('WISH_MEMORY', self.system_prompt(self.upstream.requests[-1]))
        sid = self.create(model='preempt-tools')
        path = '/api/sessions/' + sid
        perms = self.api('GET', path)['session']['tools']['script_permissions']
        self.assertNotIn('memory', perms)
        self.api('PUT', path + '/tools', {'script_permissions': dict(perms, memory=63)})
        self.assertNotIn('memory', self.api('GET', path)['session']['tools']['script_permissions'])
        self.assertFalse(self.script(sid, "return fs.mounts().some(m => m.path === '/memory')")['result'])
        for name in ('/memory', str(root), '/allowed/1'):
            self.assertIn('permission denied', self.request_tool(sid, 'script', code=f"fs.read('{name}/notes.md')"))
        self.assertNotIn('NO_IMPLICIT_NOTES_8746', json.dumps(self.upstream.requests))
        self.assertEqual((root / 'notes.md').read_text(), 'NO_IMPLICIT_NOTES_8746')
        for blocked in (root, root.parent, root.parent / 'workspaces'):
            perms['directories'] = [{'path': str(blocked), 'permissions': 7}]
            self.api('PUT', path + '/tools', {'script_permissions': perms}, expected=400)

    def test_global_grants_snapshot_and_session_override(self):
        before=self.create(model='preempt-tools')
        host=self.root/'granted';host.mkdir(); (host/'ok').write_text('good')
        settings=self.api('GET','/api/config')
        perms=settings['config']['defaults']['tools']['script_permissions']
        self.assertEqual(perms,dict(resources=7,shell=7,workspace=63,mcp=False,skills=False,directories=[]))
        perms['directories'].append({'path':str(host),'permissions':7})
        self.api('PUT','/api/config',settings)
        sid=self.create(model='preempt-tools')
        for owner in (before,sid):
            saved=self.api('GET','/api/sessions/'+owner)['session']['tools']['script_permissions']
            self.assertEqual(saved['workspace'],63)
            self.assertNotIn('memory',saved)
        read="return fs.read('/allowed/1/ok')"
        self.assertIn('permission denied',self.request_tool(before,'script',code=read))
        self.assertEqual(self.script(sid,read)['result'],'good')
        self.assertIn('permission denied',self.request_tool(sid,'script',code="fs.write('/allowed/1/ok','no')"))
        perms['directories'][0]['permissions']=63
        perms['workspace']=7
        self.api('PUT','/api/sessions/'+sid+'/tools',{'script_permissions':perms})
        self.stop();self.start()
        self.script(sid,"fs.write('/allowed/1/ok','changed')")
        self.assertEqual((host/'ok').read_text(),'changed')
        self.assertIn('permission denied',self.request_tool(sid,'script',code="fs.write('no','bad')"))
        self.assertEqual(self.api('GET','/api/defaults')['defaults']['tools']['script_permissions']['directories'][0]['permissions'],7)
        perms['directories'][0]['path']=str(self.root/'data')
        self.api('PUT','/api/sessions/'+sid+'/tools',{'script_permissions':perms},expected=400)

    def test_worker_errors_discard_writes_and_deny_escape(self):
        sid=self.create(model='preempt-tools');root=self.root/'data'/'workspaces'/sid
        secret=self.root/'private';secret.write_text('PRIVATE_SENTINEL')
        (root/'link').symlink_to(secret);os.link(secret,root/'hard')
        for op in ["fs.read('link')", "fs.read('hard')", "fs.read('../other')", "fs.read('/etc/passwd')",
                   "fs.write('/shell/log','bad')", "await wish.call('shell',{})", "await import('file:///etc/passwd')", "throw Error('stop')"]:
            message=self.request_tool(sid,'script',code="fs.write('lost','pending'); "+op)
            self.assertIn('staged files discarded', message, op)
            self.assertNotIn('PRIVATE_SENTINEL',message)
            self.assertFalse((root/'lost').exists())
        message=self.request_tool(sid,'script',timeout=0.1,code="fs.write('lost','pending'); while(true){}")
        self.assertIn('staged files discarded',message);self.assertFalse((root/'lost').exists())
        self.assertEqual(self.script(sid,'return 2+3')['result'],5)
        self.assertIn('permission denied',self.request_tool(sid,'perceive',path=str(secret)))

    def test_read_only_resources_and_grant_masks(self):
        sid=self.create(model='preempt-tools');path='/api/sessions/'+sid
        req=self.operator_request('POST',path+'/resources',b'payload',{'Content-Type':'application/octet-stream','Authorization':'Bearer test-secret'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as response:
            key=json.load(response)['id']
        # Peer/fork publication shares the immutable blob with another directory.
        blob=self.root/'data'/'resources'/sid/key
        os.link(blob,self.root/'peer-copy')
        result=self.script(sid,"const b=fs.list('/resources'); return [b.length,fs.readText(b[0].path)]")
        self.assertEqual(result['result'],[1,'payload'])
        code="fs.remove('/resources/"+key+"')"
        self.assertIn('permission denied',self.request_tool(sid,'script',code=code))
        self.assertIn('permission denied',self.request_tool(sid,'script',code="await wish.call('library',{action:'add',path:'/etc/passwd'})"))
        self.assertIn('permission denied',self.request_tool(sid,'script',code="await wish.call('library',{action:'link',path:'/etc/passwd'})"))
        perms=dict(resources=3,shell=0,workspace=8,directories=[])
        self.api('PUT',path+'/tools',{'script_permissions':perms})
        self.script(sid,"fs.writeText('x','okay')")
        for op in ["fs.read('x')", "fs.write('x','no')", "fs.remove('x')", "fs.list('.')", "rg('payload','/resources')", "fs.list('/shell')"]:
            self.assertIn('permission denied',self.request_tool(sid,'script',code=op),op)
        perms.update(workspace=63)
        self.api('PUT',path+'/tools',{'script_permissions':perms})
        self.assertEqual(self.script(sid,"fs.edit('x',{old:'okay',new:'done'}); return fs.read('x')")['result'],'done')

    def test_upgrade_rebinds_deferred_tools_before_activation(self):
        created = self.api('POST', '/api/sessions', {
            'cwd': str(self.root), 'provider':'responses', 'tools': {'shell':True},
            'config': {'model':'test','stream':False,'tools':[], 'run':{'tools':'Serial'},
                       'compaction':{'trigger_tokens':10000,'target_tokens':5000,'segment_tokens':100000}}
        }, 201)
        sid=created['session']['id'];path='/api/sessions/'+sid
        self.api('PUT',path+'/tools',{'history_search_delivery':'tool'})
        self.api('POST',path+'/input',{'text':'before upgrade'},expected=202)
        self.wait_finished(sid,drain_queue=True)
        self.stop()
        with closing(sqlite3.connect(self.root/'data'/'wish.sqlite')) as db, db:
            key='session/'+sid.encode().hex()
            record=json.loads(db.execute('SELECT value FROM wish_objects WHERE name=?',(key,)).fetchone()[0])
            for tool in record['next_generation_tools']:
                if tool['name']=='perceive': tool['name']='view_image'
            self.assertIn('view_image', str(record['next_generation_tools']))
            db.execute('UPDATE wish_objects SET value=? WHERE name=?',(json.dumps(record).encode(),key))
        self.start()
        for i in range(2):
            previous=self.api('GET',path)['status']['active_generation']
            self.api('POST',path+'/compact',expected=202)
            result=self.wait_finished(sid,drain_queue=True)
            self.assertEqual(result['status']['last_operation']['outcome'],'Completed')
            self.assertNotEqual(result['status']['active_generation'],previous)
            active=next(g for g in self.api('GET',path+'/generations')['items'] if g['status']=='Active')
            self.api('POST',path+'/input',{'text':str(i)},expected=202)
            self.wait_finished(sid,drain_queue=True)
            for names in [{t['name'] for t in active['config']['tools']},
                          {t['name'] for t in self.upstream.requests[-1]['tools']}]:
                self.assertIn('perceive',names);self.assertNotIn('view_image',names)
