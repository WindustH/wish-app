"""Loopback wire assertions: count paid submissions separately from preparatory uploads."""
import json
import time
from urllib.request import ProxyHandler, build_opener
from wish_test.extensions import ExtensionTestCase
from wish_test.image import PNG
from wish_test.upstream import Upstream


class PoolWire(Upstream):
    def do_GET(self):
        if self.path == '/asset':
            self.server.artifact_headers.append(dict(self.headers))
            self.send_response(200)
            self.send_header('Content-Type', 'image/png')
            self.send_header('Content-Length', str(len(PNG)))
            self.end_headers()
            self.wfile.write(PNG)
        else:
            super().do_GET()

    def do_POST(self):
        if not self.path.startswith(('/ext/', '/img/')):
            return super().do_POST()
        self.rfile.read(int(self.headers['Content-Length']))
        key = self.headers.get('Authorization', '').removeprefix('Bearer ')
        self.server.hits.append((self.path, key))
        status = self.server.fail(self.path, key)
        if status=='minimax':return self.reply({'base_resp':{'status_code':2056,'status_msg':'fixture window exhausted'}})
        if status == 'reset':
            import socket
            self.connection.shutdown(socket.SHUT_RDWR); self.connection.close(); return
        if status:
            return self.reply({'error': {'status': 'RESOURCE_EXHAUSTED' if status == 429 else 'UNAUTHENTICATED',
                'details': [{'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': self.server.delay}]}}, status)
        if self.path.endswith('/coding_plan/search'):return self.reply({'organic':[]})
        if self.path.endswith('/search'):return self.reply({'results':[]})
        if self.path.endswith('/web_search'):
            return self.reply({'search_result': [{'title': 'ok', 'link': 'https://example.invalid/'}]})
        if self.path.endswith('/fetch'):
            return self.reply({'title': 'ok', 'content': 'fixture only'})
        if self.path.endswith('/binary'):
            return self.reply({'code': 200, 'data': {'download_url': 'https://example.invalid/reference'}})
        if self.path.endswith('/query'):
            return self.reply({'taskId': 't', 'status': 'SUCCESS', 'results': [{'outputType': 'png',
                'url': f'http://127.0.0.1:{self.server.server_port}/asset'}]})
        return self.reply({'taskId': 't', 'status': 'RUNNING'})


class ExtensionPoolTests(ExtensionTestCase):
    upstream_handler = PoolWire

    def setUp(self):
        super().setUp()
        self.upstream.hits = []
        self.upstream.artifact_headers = []
        self.upstream.delay = '600s'
        self.upstream.fail = lambda path, key: 0
        self.base = f'http://127.0.0.1:{self.upstream.server_port}'
        self.settings = self.api('GET', '/api/config')
        self.cfg = self.settings['config']
        self.cfg['accounts'] = {k: {'name': k.upper(), 'api_key': k, 'preset': 'custom'} for k in 'abc'}

    def service(self, group, preset, prefix='/ext', model=None):
        p = dict(preset=preset, credential_ids=['a', 'b'], base_url=self.base + prefix, proxy_enabled=False)
        if model:
            p['model'] = model
        self.cfg[group] = {'order': ['pool'], 'providers': {'pool': p}}
        return p

    def test_validate_and_report_search_fetch_and_image_pools(self):
        for endpoint in ['search', 'fetch', 'image']:
            catalog = self.api('GET', f'/api/{endpoint}-presets')
            self.assertTrue(catalog['presets'])
            self.assertNotIn('extension_account_pools', catalog)
        for group, slug, label, preset, model in [
            ('search', 'search/providers', 'search', 'zai_search', None), ('fetch', 'fetch/providers', 'fetch', 'deepseek_fetch', None),
            ('image_generation', 'image-generation', 'image', 'openai_images', 'gpt-image-1'),
        ]:
            with self.subTest(group=group):
                p = self.service(group, preset, model=model)
                for patch, error in [({'credential_id': 'a'}, f'{label} provider cannot set both credential_id and credential_ids'),
                    ({'credential_ids': ['b','b']}, f'{label} provider credential_ids cannot contain duplicate accounts'),
                    ({'credential_ids': ['a','missing']}, 'unknown account missing')]:
                    original = p.copy(); p.update(patch)
                    self.assertIn(error, self.api('PUT','/api/config',self.settings,expected=400)['error']['message'])
                    p.clear(); p.update(original)
                self.cfg['accounts']['b']['preset'] = 'other'
                self.assertIn(f'{label} provider pooled accounts must share the same preset', self.api('PUT','/api/config',self.settings,expected=400)['error']['message'])
                self.cfg['accounts']['b']['preset'] = 'custom'
                self.api('PUT','/api/config',self.settings)
                row = self.api('GET',f'/api/{slug}')['providers'][0]
                self.assertEqual(row['credential_ids'], ['a','b'])
                self.assertEqual([(a['name'],a['cooldowns']) for a in row['accounts']], [('A',[]),('B',[])])
                self.settings = self.api('GET','/api/config'); self.cfg = self.settings['config']; self.cfg[group]={'order':[], 'providers':{}}

    def test_read_switch_sticky_scope_and_chain(self):
        for group,preset in [('search','zai_search'),('fetch','deepseek_fetch')]:
            p = self.service(group,preset)
            self.cfg[group]['providers']['fallback'] = dict(p, credential_id='c', base_url=self.base+'/ext/backup')
            del self.cfg[group]['providers']['fallback']['credential_ids']
            self.cfg[group]['order'].append('fallback')
        self.api('PUT','/api/config',self.settings)
        sid = self.create(model='run-command',shell=True)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'web_search':True,'web_fetch':True})
        for group,tool,args in [('search','zai_search',{'query':'mock'}), ('fetch','deepseek_fetch',{'url':'https://example.invalid/'})]:
            with self.subTest(group=group):
                self.upstream.delay = '2s'; self.upstream.fail = lambda path,key: 429 if key=='a' else 0
                self.upstream.hits.clear();self.command(sid,tool,args)
                self.assertEqual([key for _,key in self.upstream.hits],['a','b'])
                row = next(p for p in self.api('GET','/api/'+group+'/providers')['providers'] if p['id']=='pool')['accounts'][0]
                self.assertEqual(row['cooldowns'][0]['scope'],group+':'+('zai_search' if group=='search' else 'deepseek_fetch'))
                self.assertEqual(row['cooldowns'][0]['reason'],'quota_exhausted')
                self.assertLessEqual(row['cooldown_until']/1000,time.time()+2.1)
                time.sleep(max(0,row['cooldown_until']/1000-time.time())+.02)
                self.upstream.hits.clear();self.command(sid,tool,args);self.assertEqual([k for _,k in self.upstream.hits],['b'])
                self.upstream.delay='60s';self.upstream.fail=lambda path,key:429 if key!='c' else 0
                self.upstream.hits.clear();self.command(sid,tool,args);self.assertEqual([k for _,k in self.upstream.hits],['b','a','c'])
                self.upstream.hits.clear();self.assertIn(f'all accounts in {group} pool are cooling down',self.command(sid,tool,dict(args,service='pool'),False));self.assertEqual(self.upstream.hits,[])

    def test_fetch_check_hides_provider_diagnostics(self):
        self.service('fetch', 'deepseek_fetch')
        self.api('PUT', '/api/config', self.settings)
        self.upstream.fail = lambda path, key: 403
        failure = self.api('POST', '/api/fetch/providers/pool/check', expected=400)['error']
        self.assertEqual(failure['code'], 'fetch.check_failed')
        self.assertIsNone(failure['details'])
        self.assertEqual(failure['message'], 'The configured fetch provider could not complete the check')
        self.assertEqual([key for _, key in self.upstream.hits], ['a', 'b'])

    def test_supplier_quota_codes_are_account_scoped(self):
        for preset,refusal in [('tavily',432),('minimax_coding_plan_search','minimax')]:
            with self.subTest(preset=preset):
                for key in 'ab':self.cfg['accounts'][key]['preset']='minimax_token_global' if refusal=='minimax' else 'custom'
                self.service('search',preset);g=self.cfg['search'];g['providers'][preset]=g['providers'].pop('pool');g['order']=[preset];self.api('PUT','/api/config',self.settings)
                self.upstream.fail=lambda path,key:refusal if key=='a' else 0
                self.upstream.hits.clear();self.api('POST',f'/api/search/providers/{preset}/check');self.assertEqual([k for _,k in self.upstream.hits],['a','b'])
                self.assertEqual(self.api('GET','/api/search/providers')['providers'][0]['accounts'][0]['cooldowns'][0]['reason'],'quota_exhausted')
                self.settings=self.api('GET','/api/config');self.cfg=self.settings['config']


    def test_transport_and_global_relogin(self):
        self.configure_google_subscription()
        self.settings=self.api('GET','/api/config');self.cfg=self.settings['config']
        account=self.cfg['providers']['google-plan']['credential_id'];self.cfg['accounts'][account]['api_key']='old'
        self.cfg['accounts']['primary']={'api_key':'first','preset':'google_antigravity'}
        for group,preset in [('search','zai_search'),('fetch','deepseek_fetch')]:
            self.service(group,preset)['credential_ids']=['primary',account]
        self.api('PUT','/api/config',self.settings)
        self.upstream.fail=lambda path,key:'reset' if key=='first' else 0
        self.api('POST','/api/fetch/providers/pool/check');self.assertEqual([k for _,k in self.upstream.hits],['first','old'])
        self.assertFalse(any(a['cooldowns'] for a in self.api('GET','/api/fetch/providers')['providers'][0]['accounts']))
        self.upstream.fail=lambda path,key:401 if key=='old' else 0
        self.api('POST','/api/fetch/providers/pool/check');self.assertEqual([k for _,k in self.upstream.hits[-2:]],['old','first'])
        state=lambda:self.api('GET','/api/search/providers')['providers'][0]['accounts'][1]['cooldowns']
        self.assertEqual([(e['scope'],e['reason']) for e in state()],[('global','auth_failed')]);self.google_sign_in();self.assertEqual(state(),[])
        self.upstream.fail=lambda path,key:403 if key=='first' else 0
        self.api('POST','/api/search/providers/pool/check');self.assertEqual([k for _,k in self.upstream.hits[-2:]],['first','google-access'])

    def test_image_paid_submission_pins_preflight_account_and_never_replays(self):
        preset = next(p for p in self.api('GET', '/api/image-presets')['presets'] if p['id'] == 'runninghub_images')
        self.service('image_generation', preset['id'], '/img', preset['model'])
        self.api('PUT', '/api/config', self.settings)
        sid = self.create(model='run-command', shell=True)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'image_generate': True})
        request = self.operator_request('POST', f'/api/sessions/{sid}/resources', PNG,
                                        {'Authorization': 'Bearer test-secret'})
        with build_opener(ProxyHandler({})).open(request, timeout=5) as response:
            resource = json.load(response)['id']
        args = {'prompt': 'mock', 'reference_images': [resource]}
        for model in ['publisher//model', 'model?options', 'bad name']:
            self.command(sid, 'runninghub_image', dict(args, model=model), False)
        self.assertEqual(self.upstream.hits, [], 'malformed models fail before uploading references')

        self.upstream.fail = lambda path, key: 429 if path.endswith('/binary') and key == 'a' else 0
        output = self.command(sid, 'runninghub_image', args)
        self.assertEqual(self.model_path(sid, output['images'][0]['path']).read_bytes(), PNG)
        self.assertEqual([(path.rsplit('/', 1)[-1], key) for path, key in self.upstream.hits],
                         [('binary', 'a'), ('binary', 'b'), ('image-to-image', 'b'), ('query', 'b')])
        self.assertEqual(len(self.upstream.artifact_headers), 1)
        self.assertNotIn('authorization', {key.lower() for key in self.upstream.artifact_headers[0]})

        for failure in (429, 'reset'):
            with self.subTest(failure=failure):
                self.upstream.fail = lambda path, key: failure if path.endswith('/image-to-image') else 0
                self.upstream.hits.clear()
                self.assertIn('Inspect the state before retrying',
                              self.command(sid, 'runninghub_image', args, False, failure_code=3))
                self.assertEqual([(path.rsplit('/', 1)[-1], key) for path, key in self.upstream.hits],
                                 [('binary', 'b'), ('image-to-image', 'b')])
