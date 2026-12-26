import json
import urllib.request
import threading
from http.server import ThreadingHTTPServer

from wish_test.extensions import ExtensionTestCase
from wish_test.image import B64, PNG, ImageUpstream


class ImageGenerationTests(ExtensionTestCase):
    def test_codex_reference_edits_upload_actual_image_bytes(self):
        server=ThreadingHTTPServer(('127.0.0.1',0),ImageUpstream);server.seen=[]
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        settings=self.api('GET','/api/config')
        settings['config']['accounts']={'subscription':{'name':'Subscription','preset':'openai_codex','api_key':'synthetic-token','credentials':{'account_id':'synthetic-account'}}}
        settings['config']['image_generation']={'order':['codex_images'],'providers':{'codex_images':{'preset':'codex_images','credential_id':'subscription','model':'gpt-image-2','base_url':f'http://127.0.0.1:{server.server_port}/codex_images','proxy_enabled':False}}}
        self.api('PUT','/api/config',settings)
        sid=self.create(model='run-command',shell=True)
        self.api('PUT',f'/api/sessions/{sid}/tools',{'image_generate':True})
        request = self.operator_request('POST', f'/api/sessions/{sid}/resources', PNG,
                                        {'Authorization': 'Bearer test-secret'})
        with urllib.request.urlopen(request) as response: resource=json.load(response)['id']
        for images in [[],[resource],[resource,resource],['$WISH_RESOURCE_ID_0']]:
            args={'prompt':'Keep $WISH_RESOURCE_ID_0 literal in the scene','reference_images':images}
            code,text=self.run_command(sid,"wish image_generate call chatgpt_image --json '"+json.dumps(args)+"'")
            self.assertEqual(code,0,text)
            post=next(r for r in reversed(server.seen) if r[0]=='POST')
            self.assertTrue(post[1].endswith('/images/edits' if images else '/images/generations'),post)
            self.assertEqual(post[2]['authorization'],'Bearer synthetic-token')
            self.assertEqual(post[2]['chatgpt-account-id'],'synthetic-account')
            self.assertEqual(post[3]['prompt'], args['prompt'])
            self.assertEqual(post[3].get('images',[]),[{'image_url':'data:image/png;base64,'+B64} for _ in images])
        code,text=self.run_command(sid,'wish image_generate inspect chatgpt_image')
        self.assertEqual(code,0,text)
        self.assertIn('model',json.loads(text)['tool']['input_schema']['properties'])
        for override in ['gpt-image-2.6', 'custom-image-alias', None]:
            args={'prompt':'Per-call override','reference_images':[resource]}
            if override is not None: args['model']=override
            code,text=self.run_command(sid,"wish image_generate call chatgpt_image --json '"+json.dumps(args)+"'")
            self.assertEqual(code,0,text)
            post=next(r for r in reversed(server.seen) if r[0]=='POST')
            self.assertEqual(post[3]['model'],override or 'gpt-image-2')
            self.assertEqual(json.loads(text)['model'],override or 'gpt-image-2')
            self.assertEqual(self.api('GET','/api/config')['config']['image_generation']['providers']['codex_images']['model'],'gpt-image-2')
        before_rejected=len(server.seen)
        code,text=self.run_command(sid,"wish image_generate call chatgpt_image --json '"+json.dumps({'prompt':'test rejection','model':'rejected-image-alias','reference_images':[resource]})+"'")
        self.assertNotEqual(code,0,text)
        self.assertEqual(len(server.seen),before_rejected+1,'upstream rejection must not cause retries or fallback')
        self.assertEqual(server.seen[-1][3]['model'],'rejected-image-alias')
        before_invalid=len(server.seen)
        for invalid in ['', '   ', None, 42, {}, 'x'*257, 'bad\nmodel']:
            code,text=self.run_command(sid,"wish image_generate call chatgpt_image --json '"+json.dumps({'prompt':'invalid','model':invalid})+"'")
            self.assertNotEqual(code,0,text)
        self.assertEqual(len(server.seen),before_invalid)
        # A configured model alias must reach the subscription endpoint unchanged.
        for model in ['gpt-image-2.6', 'custom-image-alias']:
            settings=self.api('GET','/api/config')
            settings['config']['image_generation']['providers']['codex_images']['model']=model
            self.api('PUT','/api/config',settings)
            code,text=self.run_command(sid,"wish image_generate call chatgpt_image --json '"+json.dumps({'prompt':'edit','reference_images':[resource]})+"'")
            self.assertEqual(code,0,text)
            post=next(r for r in reversed(server.seen) if r[0]=='POST')
            self.assertTrue(post[1].endswith('/images/edits'))
            self.assertEqual(post[3]['model'],model)
            self.assertEqual(post[3]['images'],[{'image_url':'data:image/png;base64,'+B64}])
        before=len(server.seen)
        for images in [['https://example.com/photo.png'],['/tmp/photo.png'],['0'*64],[resource]*15]:
            code,text=self.run_command(sid,"wish image_generate call chatgpt_image --json '"+json.dumps({'service':'codex_images','prompt':'edit','reference_images':images})+"'")
            self.assertNotEqual(code,0,text)
            if images[0].startswith('https:'):
                self.assertIn('codex_images',text)
                self.assertIn('session-owned image resource IDs',text)
        other=self.create(model='run-command',shell=True)
        self.api('PUT',f'/api/sessions/{other}/tools',{'image_generate':True})
        code,text=self.run_command(other,"wish image_generate call chatgpt_image --json '"+json.dumps({'prompt':'edit','reference_images':[resource]})+"'")
        self.assertNotEqual(code,0,text)
        self.assertEqual(len(server.seen),before,'invalid and foreign images must fail before submission')
        preset=next(p for p in self.api('GET','/api/image-presets')['presets'] if p['id']=='codex_images')
        self.assertTrue(preset['reference_images'])
        self.assertEqual(preset['reference_image_limit'],14)

    def test_google_extension_preserves_protocol_user_agent(self):
        class GoogleUpstream(ImageUpstream):
            def do_POST(self):
                body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                self.server.seen.append((self.path,self.headers.get_all('User-Agent'),body))
                self.reply({'response':{'candidates':[{'content':{'parts':[
                    {'inlineData':{'mimeType':'image/png','data':B64}}]}}]}})
        server=ThreadingHTTPServer(('127.0.0.1',0),GoogleUpstream);server.seen=[]
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        settings=self.api('GET','/api/config')
        settings['config']['accounts']={'google':{'preset':'google_antigravity','api_key':'synthetic-token','credentials':{'project':'synthetic-project'}}}
        settings['config']['image_generation']={'order':['google'],'providers':{'google':{
            'preset':'google_antigravity_images','credential_id':'google','model':'gemini-3.1-flash-image',
            'base_url':f'http://127.0.0.1:{server.server_port}','proxy_enabled':False}}}
        self.api('PUT','/api/config',settings)
        sid=self.create(model='run-command',shell=True)
        self.api('PUT',f'/api/sessions/{sid}/tools',{'image_generate':True})
        code,text=self.run_command(sid,"wish image_generate call google_image --json '{\"prompt\":\"a red cup\"}'")
        self.assertEqual(code,0,text)
        self.assertEqual(len(server.seen),1)
        path,user_agents,body=server.seen[0]
        self.assertEqual(path,'/v1internal:generateContent')
        self.assertEqual(len(user_agents), 1)
        self.assertTrue(user_agents[0].startswith('antigravity/cli/1.5.17 (aidev_client;'))
        self.assertEqual(body['project'],'synthetic-project')
        self.assertEqual(body['requestType'],'image_gen')

    def test_image_service_base_rejects_query_and_fragment(self):
        settings = self.api('GET', '/api/config')
        saved = settings['config']['image_generation']
        settings['config']['accounts']['images'] = {'api_key': 'synthetic-key'}
        base = f'http://127.0.0.1:{self.upstream.server_port}'
        provider = {'preset': 'openai_images', 'credential_id': 'images', 'model': 'gpt-image-1'}
        settings['config']['image_generation'] = {'order': ['test'], 'providers': {'test': provider}}
        for suffix in ('?token=not-a-base', '#fragment'):
            with self.subTest(suffix=suffix):
                provider['base_url'] = base + suffix
                self.api('PUT', '/api/config', settings, expected=400)
                self.assertEqual(self.api('GET', '/api/config')['config']['image_generation'], saved)
        provider['base_url'] = base
        self.api('PUT', '/api/config', settings)
        self.assertEqual(self.api('GET', '/api/config')['config']['image_generation']['providers']['test']['base_url'], base)

    def test_image_artifact_redirects_are_bounded_and_credential_free(self):
        class RedirectUpstream(ImageUpstream):
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.server.seen.append(('POST', self.path, dict(self.headers)))
                self.reply({'data': [{'url': f'http://127.0.0.1:{self.server.server_port}/artifact'}]})

            def do_GET(self):
                if self.path == '/artifact':
                    self.server.seen.append(('GET', self.path, dict(self.headers)))
                    self.send_response(302)
                    self.send_header('Location', self.server.redirect)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                else:
                    self.server.unexpected.append(self.path)
                    self.reply({}, 404)

        def listen():
            server = ThreadingHTTPServer(('127.0.0.1', 0), RedirectUpstream)
            server.seen = []
            server.unexpected = []
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            return server

        server, other_origin = listen(), listen()
        settings = self.api('GET', '/api/config')
        settings['config']['accounts']['images'] = {'api_key': 'synthetic-key'}
        settings['config']['image_generation'] = {'order': ['test'], 'providers': {'test': {
            'preset': 'openai_images', 'credential_id': 'images', 'model': 'gpt-image-1',
            'base_url': f'http://127.0.0.1:{server.server_port}', 'proxy_enabled': False,
        }}}
        self.api('PUT', '/api/config', settings)
        sid = self.create(model='run-command', shell=True)
        path = f'/api/sessions/{sid}'
        self.api('PUT', path + '/tools', {'image_generate': True})
        for destination, attempts in [('/artifact', 5), (f'http://127.0.0.1:{other_origin.server_port}/private', 1)]:
            with self.subTest(destination=destination):
                server.redirect = destination
                server.seen.clear()
                self.command(sid, 'openai_image', {'prompt': 'A quiet lake'}, False, failure_code=3)
                self.assertEqual([method for method, *_ in server.seen], ['POST'] + ['GET'] * attempts)
                self.assertEqual(server.seen[0][2].get('authorization'), 'Bearer synthetic-key')
                for _, _, headers in server.seen[1:]:
                    self.assertTrue({'authorization', 'x-api-key'}.isdisjoint(key.lower() for key in headers))
        self.assertEqual(other_origin.unexpected, [], 'private redirect target was contacted')
        self.assertEqual(self.api('GET', path + '/resources')['items'], [])
