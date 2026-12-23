"""Extension CLI process/HTTP regressions; all provider traffic uses local fixtures."""
import json
import shlex
import subprocess

from wish_test.extensions import service_command
from wish_test.server import ServerTestCase

class ExtensionCliTests(ServerTestCase):
    def invoke(self, sid, tool, arguments, ok=True, stdin=False):
        data = shlex.quote(json.dumps(arguments))
        command = f'wish {service_command(tool)} call {tool} --json {data}'
        if stdin:
            command = f"printf '%s' {data} | wish {service_command(tool)} call {tool} --stdin"
        code, text = self.run_command(sid, command)
        if ok:
            self.assertEqual(code, 0, text)
            return json.loads(text)
        self.assertNotEqual(code, 0, text)
        return text

    def test_cli_help_and_invalid_commands(self):
        for args in [['web_search'], ['web_fetch'], ['image_generate']]:
            result = subprocess.run([str(self.binary), *args, '--help'], text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('wish ' + ' '.join(args), result.stdout)
            for action in ('list', 'inspect', 'call'):
                self.assertIn(f'wish {args[0]} {action}', result.stdout)
            self.assertNotIn('wish extension', result.stdout)
        for args in [['extension','--help'], ['extension'], ['extension','search','image'],
                     ['image_generate','call','missing','--json','{}'], ['image_generate','inspect'],
                     ['web_search','test'], ['extension_tools','--help']]:
            result = subprocess.run([str(self.binary), *args], text=True, capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0, result.stdout)

    def test_openai_fetch_uses_command_scoped_response_length(self):
        base = f'http://127.0.0.1:{self.upstream.server_port}'
        config = self.api('GET', '/api/config')
        config['config']['accounts'] = {'reader': {'preset':'openai_codex', 'api_key':'codex-token', 'credentials': {'account_id':'account-1'}}}
        config['config']['fetch'] = {'order':['reader'], 'providers':{'reader':{'preset':'codex_fetch','credential_id':'reader','base_url':base+'/codex'}}}
        self.api('PUT', '/api/config', config)
        sid = self.create(model='run-command', shell=True)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'web_fetch':True})
        page = self.invoke(sid, 'openai_fetch', {'url':'https://example.com/'})
        self.assertIn('digest for GPT', page['content'])
        path, headers, body = self.upstream.searches[-1]
        self.assertEqual(path, '/codex/alpha/search')
        self.assertNotIn('response_length', body)
        self.assertEqual(body['commands']['response_length'], 'long')
        self.assertEqual(body['commands']['open'], [{'ref_id':'https://example.com/'}])

    def test_search_model_override_reaches_upstream(self):
        base = f'http://127.0.0.1:{self.upstream.server_port}'
        config = self.api('GET', '/api/config')
        config['config']['accounts'] = {'reader': {'preset':'openai_codex', 'api_key':'codex-token', 'credentials': {'account_id':'account-1'}}}
        config['config']['search'] = {'order':['search'], 'providers':{'search':{'preset':'openai_codex_search','credential_id':'reader','base_url':base+'/codex'}}}
        self.api('PUT', '/api/config', config)
        sid = self.create(model='run-command', shell=True)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'web_search':True})
        self.invoke(sid,'openai_search',{'query':'Rust','model':'custom-search-alias'})
        self.assertEqual(self.upstream.searches[-1][2]['model'],'custom-search-alias')
        self.invoke(sid,'openai_search',{'query':'Rust default'})
        self.assertNotEqual(self.upstream.searches[-1][2]['model'],'custom-search-alias')

    def test_search_and_fetch_extensions_use_their_own_services(self):
        base = f'http://127.0.0.1:{self.upstream.server_port}'
        config = self.api('GET', '/api/config')
        config['config']['accounts'] = {'reader': {'api_key': 'reader-secret'}}
        config['config']['search'] = {'order': ['zai'], 'providers': {'zai': {'preset':'zai_search','credential_id':'reader','base_url':base}}}
        config['config']['fetch'] = {'order': ['deepseek','deepseek_second','jina'], 'providers': {
            'deepseek': {'preset':'deepseek_fetch','credential_id':'reader','base_url':base},
            'deepseek_second': {'preset':'deepseek_fetch','credential_id':'reader','base_url':base},
            'jina': {'preset':'jina_reader','base_url':base+'/jina'}}}
        self.api('PUT', '/api/config', config)
        sid = self.create(model='run-command', shell=True)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'web_search':True, 'web_fetch':True})
        code, text = self.run_command(sid, 'wish web_search list')
        self.assertEqual(code, 0, text)
        self.assertEqual([t['tool'] for t in json.loads(text)['tools']], ['zai_search'])
        code, text = self.run_command(sid, 'wish web_fetch list')
        self.assertEqual(code, 0, text)
        self.assertEqual({t['tool'] for t in json.loads(text)['tools']}, {'deepseek_fetch', 'jina_fetch'})
        for command, tool in [('web_search', 'zai_search'), ('web_fetch', 'deepseek_fetch')]:
            code, text = self.run_command(sid, f'wish {command} inspect {tool}')
            self.assertEqual(code, 0, text)
            self.assertEqual(json.loads(text)['tool']['name'], tool)
        for bad in ['web_search inspect deepseek_fetch', 'web_fetch inspect zai_search',
                    'web_fetch call zai_search --json \'{"query":"wrong"}\'']:
            self.assertNotEqual(self.run_command(sid, 'wish ' + bad)[0], 0)
        self.assertEqual(self.upstream.searches, [])
        result = self.invoke(sid, 'zai_search', {'query':'Rust documentation'})
        self.assertIn('https://example.com/zai', result)
        page = self.invoke(sid, 'deepseek_fetch', {'url':'https://example.com/article'})
        self.assertEqual(page['title'], 'Reader fixture')
        count = len(self.upstream.searches)
        self.invoke(sid, 'deepseek_fetch', {'url':'https://example.com/article','service':'jina'}, ok=False)
        self.invoke(sid, 'zai_search', {'query':'test','max_results':1000}, ok=False)
        self.assertEqual(len(self.upstream.searches), count)
        cursor = page['next_cursor']
        self.assertTrue(cursor)
        more = self.invoke(sid, 'deepseek_fetch', {'cursor':cursor})
        self.assertEqual(more['start'], len(page['content']))
        self.assertEqual(more['provider'], 'deepseek')
        self.invoke(sid, 'jina_fetch', {'cursor':cursor}, ok=False)
        self.invoke(sid, 'deepseek_fetch', {'url':123}, ok=False)
        self.assertEqual(len(self.upstream.searches), count)
        second = self.invoke(sid, 'deepseek_fetch', {'url':'https://example.com/second','service':'deepseek_second'})
        count = len(self.upstream.searches)
        continued = self.invoke(sid, 'deepseek_fetch', {'cursor':second['next_cursor']})
        self.assertEqual(continued['provider'], 'deepseek_second', 'continuation must not select the first configured service')
        self.invoke(sid, 'deepseek_fetch', {'cursor':second['next_cursor'],'service':'deepseek'}, ok=False)
        self.assertEqual(len(self.upstream.searches), count)
        code, text = self.run_command(sid, "wish web_search 'Rust documentation'")
        self.assertEqual(code, 0, text)
        self.assertIn('https://example.com/zai', text)
        code, text = self.run_command(sid, 'wish web_fetch https://example.com/page')
        self.assertEqual(code, 0, text)
        self.assertIn('Reader fixture', text)
        self.assertIn('Next cursor:', text)
        count = len(self.upstream.searches)
        code, text = self.run_command(sid, 'wish web_fetch --cursor ' + shlex.quote(second['next_cursor']) + ' --service deepseek_second')
        self.assertEqual(code, 0, text)
        self.assertEqual(len(self.upstream.searches), count)
        changed = self.api('GET', '/api/config')
        changed['config']['fetch']['providers']['deepseek_second'] = {'preset':'jina_reader','base_url':base+'/jina'}
        self.api('PUT', '/api/config', changed)
        self.invoke(sid, 'jina_fetch', {'cursor':second['next_cursor'],'service':'deepseek_second'}, ok=False)
        self.assertEqual(len(self.upstream.searches), count, 'reusing a service ID must not transfer snapshot ownership')

    def test_image_extension_stores_resource_and_rejects_cross_service(self):
        import threading
        from http.server import ThreadingHTTPServer
        from wish_test.image import ImageUpstream, PNG
        server = ThreadingHTTPServer(('127.0.0.1', 0), ImageUpstream)
        server.seen = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        presets = {p['id']:p for p in self.api('GET', '/api/image-presets')['presets']}
        config = self.api('GET', '/api/config')
        config['config']['accounts'] = {'images': {'name':'Images','preset':'custom','api_key':'synthetic-secret'}}
        config['config']['image_generation'] = {'order':['openai','seedream'], 'providers':{
            name:{'preset':preset, 'credential_id':'images', 'model':presets[preset]['model'],
                  'base_url':f'http://127.0.0.1:{server.server_port}/{name}', 'proxy_enabled':False}
            for name,preset in [('openai','openai_images'),('seedream','seedream_ark_images')]}}
        self.api('PUT','/api/config',config)
        sid = self.create(model='run-command',shell=True)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'image_generate':True})
        code, text = self.run_command(sid, 'wish image_generate list')
        self.assertEqual(code, 0, text)
        self.assertEqual({row['tool'] for row in json.loads(text)['tools']}, {'openai_image', 'seedream_image'})
        code, text = self.run_command(sid, 'wish image_generate inspect openai_image')
        self.assertEqual(code, 0, text)
        detail = json.loads(text)
        self.assertEqual(detail['tool']['name'], 'openai_image')
        self.assertEqual([row['id'] for row in detail['services']], ['openai'])
        self.assertIn('model', detail['tool']['input_schema']['properties'])
        self.assertEqual(server.seen, [], 'discovery must not call image providers')
        code, text = self.run_command(sid, "wish image_generate 'A paper crane'")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.model_path(sid, json.loads(text)['images'][0]['path']).read_bytes(), PNG)
        self.assertEqual(len(server.seen), 1)
        self.assertIn('/openai/', server.seen[0][1])
        for tool,service in [('openai_image','openai'),('seedream_image','seedream')]:
            output = self.invoke(sid,tool,{'prompt':'A watercolor mountain','service':service}, stdin=True)
            self.assertEqual(self.model_path(sid, output['images'][0]['path']).read_bytes(),PNG)
            self.assertEqual(output['images'][0]['mime_type'],'image/png')
        count = len(server.seen)
        self.invoke(sid,'openai_image',{'prompt':'wrong service','service':'seedream'},ok=False)
        self.assertEqual(len(server.seen),count)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'image_generate':False})
        code, text = self.run_command(sid, 'wish image_generate list')
        self.assertNotEqual(code, 0, text)
        self.assertIn('extension_tools is disabled', text)
        self.invoke(sid, 'openai_image', {'prompt':'blocked'}, ok=False)
        self.assertNotEqual(self.run_command(sid, "wish image_generate 'blocked'")[0], 0)
        self.assertEqual(len(server.seen), count)

    def test_google_interactions_image_wire(self):
        import threading
        from http.server import ThreadingHTTPServer
        from wish_test.image import ImageUpstream
        server=ThreadingHTTPServer(('127.0.0.1',0),ImageUpstream)
        server.seen=[]
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        config=self.api('GET','/api/config')
        config['config']['accounts']={'images':{'name':'Images','preset':'custom','api_key':'synthetic-secret'}}
        config['config']['image_generation']={'order':['gemini_images'],'providers':{'gemini_images':{
            'preset':'gemini_interactions_images','credential_id':'images','model':'gemini-nano-banana-3',
            'base_url':f'http://127.0.0.1:{server.server_port}/interactions','proxy_enabled':False}}}
        self.api('PUT','/api/config',config)
        sid=self.create(model='run-command',shell=True)
        self.api('PUT',f'/api/sessions/{sid}/tools',{'image_generate':True})
        args={'prompt':'test','service':'gemini_images'}
        self.assertTrue(self.invoke(sid,'google_interactions_image',args)['images'])
        _,path,headers,body=server.seen[-1]
        self.assertEqual(path,'/interactions/interactions')
        self.assertEqual({k.lower():v for k,v in headers.items()}['api-revision'],'2026-05-20')
        self.assertEqual(body,{'model':'gemini-nano-banana-3','input':[{'type':'text','text':'test'}]})
        self.invoke(sid,'google_interactions_image',{**args,'parameters':{'aspect_ratio':'16:9','image_size':'2K'}})
        self.assertEqual(server.seen[-1][3]['response_format'],{'type':'image','aspect_ratio':'16:9','image_size':'2K'})
        for model,expected,reason in [('gemini-nano-banana-3',2,'Free Tier allows 0 input tokens per minute'),
                                       ('throttled-interactions',2,'HTTP 429 too_many_requests; check rate limits'),
                                       ('invalid-interactions',2,'HTTP 400 invalid_request'),
                                       ('rejected-interactions',2,'HTTP 400 INVALID_ARGUMENT'),
                                       ('uncertain-interactions',3,'Inspect the state')]:
            before=len(server.seen)
            code,text=self.run_command(sid,'wish image_generate call google_interactions_image --json '+shlex.quote(json.dumps({**args,'model':model,'prompt':'zero-tier'})))
            self.assertEqual(code,expected,text)
            self.assertIn(reason,text)
            self.assertNotIn('sensitive mock upstream detail',text)
            self.assertEqual(len(server.seen),before+1)

    def test_independent_image_wire_families(self):
        import threading
        from http.server import ThreadingHTTPServer
        from wish_test.image import ImageUpstream
        server=ThreadingHTTPServer(('127.0.0.1',0),ImageUpstream)
        server.seen=[]
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        presets={p['id']:p for p in self.api('GET','/api/image-presets')['presets']}
        tools={'openai_image':'openai_images','google_image':'gemini_images',
            'google_interactions_image':'gemini_interactions_images','together_image':'together_images',
            'siliconflow_image':'siliconflow_images','seedream_image':'seedream_ark_images',
            'fal_image':'fal_images','replicate_image':'replicate_images','wan_image':'wan_images_27',
            'stability_image':'stability_images','novelai_generate':'novelai_images',
            'jimeng_image':'jimeng_images','runninghub_image':'runninghub_images','bfl_generate':'bfl_images','xai_image':'xai_images'}
        # Resource IDs are part of the public configured-service catalog, not inferred URLs.
        wan=next((key for key in presets if key.startswith('wan_images_')),None)
        if wan:tools['wan_image']=wan
        config=self.api('GET','/api/config')
        config['config']['accounts']={'images':{'name':'Images','preset':'custom','api_key':'synthetic-secret','credentials':{'access_key_id':'visual-ak','secret_access_key':'visual-secret'}}}
        prefixes={'gemini_images':'gemini','gemini_interactions_images':'interactions','bfl_images':'bfl','fal_images':'fal','replicate_images':'replicate','stability_images':'stability','siliconflow_images':'siliconflow'}
        config['config']['image_generation']={'order':list(tools.values()),'providers':{
            preset:{'preset':preset,'credential_id':'images','model':presets[preset]['model'],
                    'base_url':f'http://127.0.0.1:{server.server_port}/{prefixes.get(preset,preset)}','proxy_enabled':False}
            for preset in tools.values()}}
        self.api('PUT','/api/config',config)
        saved=self.api('GET','/api/config')['config']['image_generation']
        sid=self.create(model='run-command',shell=True)
        self.api('PUT',f'/api/sessions/{sid}/tools',{'image_generate':True})
        image_id=None
        for tool,preset in tools.items():
            with self.subTest(tool=tool):
                result=self.invoke(sid,tool,{'prompt':'A quiet lake','service':preset})
                self.assertTrue(result['images'])
                self.assertEqual(result['images'][0]['mime_type'],'image/png')
                image_id=result['images'][0]['id']
        # Unknown IDs pass through the same adapter; no bundled catalog is authoritative.
        for tool,preset in tools.items():
            with self.subTest(custom_model=tool):
                before=len(server.seen)
                result=self.invoke(sid,tool,{'prompt':'A quiet lake','service':preset,'model':'custom-image-alias'})
                self.assertEqual(result['model'],'custom-image-alias')
                posts=[row for row in server.seen[before:] if row[0]=='POST']
                self.assertTrue(any('custom-image-alias' in row[1]+json.dumps(row[3]) for row in posts))
        self.assertEqual(self.api('GET','/api/config')['config']['image_generation'],saved)
        for tool in ['google_image','google_interactions_image','seedream_image','openai_image','runninghub_image']:
            with self.subTest(edit=tool):
                result=self.invoke(sid,tool,{'prompt':'Add a cloud','service':tools[tool],'reference_images':[image_id]})
                self.assertTrue(result['images'])
                result=self.invoke(sid,tool,{'prompt':'Add a cloud','service':tools[tool],'model':'custom-image-alias','reference_images':[image_id]})
                self.assertEqual(result['model'],'custom-image-alias')

    def test_fill_service_alias_keeps_masked_edit_wire(self):
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer
        from wish_test.image import ImageUpstream, solid_png
        server=ThreadingHTTPServer(('127.0.0.1',0),ImageUpstream);server.seen=[]
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        config=self.api('GET','/api/config')
        config['config']['accounts']={'images':{'api_key':'synthetic-secret'}}
        config['config']['image_generation']={'order':['fill'],'providers':{'fill':{
            'preset':'bfl_fill_images','credential_id':'images','model':'my-fill-alias',
            'base_url':f'http://127.0.0.1:{server.server_port}/bfl','proxy_enabled':False}}}
        self.api('PUT','/api/config',config)
        sid=self.create(model='run-command',shell=True)
        self.api('PUT',f'/api/sessions/{sid}/tools',{'image_generate':True})
        pixels=solid_png(color=bytes([10,20,30,0]))
        req = self.operator_request('POST', f'/api/sessions/{sid}/resources', pixels,
                                    {'Authorization': 'Bearer test-secret'})
        with urllib.request.urlopen(req) as response:resource=json.load(response)['id']
        for model in [None,'other-fill-alias']:
            args={'prompt':'Fill transparent area','source_image':resource}
            if model:args['model']=model
            result=self.invoke(sid,'bfl_fill',args)
            self.assertEqual(result['model'],model or 'my-fill-alias')
            post=next(r for r in reversed(server.seen) if r[0]=='POST')
            self.assertEqual(post[1],'/bfl/'+(model or 'my-fill-alias'))
            self.assertIn('image',post[3]);self.assertNotIn('input_image',post[3])
        self.assertEqual(self.api('GET','/api/config')['config']['image_generation']['providers']['fill']['model'],'my-fill-alias')
