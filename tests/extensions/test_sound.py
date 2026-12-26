"""Synthetic Sound connector: no generation, sign-in or traffic outside loopback."""
import base64
import json
import os
from pathlib import Path
import unittest
from wish_test.server import ServerTestCase
from wish_test.upstream import Upstream
from wish_test.media import WAV

TASK = 'ag_' + 'f' * 32

class Sound(Upstream):
    def do_POST(self):
        if self.path != '/backend-api/ps/mcp':
            return super().do_POST()
        req = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.headers.get('Authorization') != 'Bearer codex-token' or self.headers.get('ChatGPT-Account-Id') != 'account-1' or self.headers.get('X-OpenAI-Product-Sku') != 'codex':
            return self.reply({}, 401)
        method = req['method']
        if method == 'initialize':
            result = {'protocolVersion': '2025-03-26', 'capabilities': {'tools': {}}}
        elif method == 'notifications/initialized':
            self.send_response(204); self.end_headers(); return
        elif method == 'tools/list':
            result = {'tools': [{'name': 'sound.'+name, '_meta': {'connector_id': self.server.connector},
                       'inputSchema': {'properties': {key: {} for key in fields.split()}}}
                       for name, fields in [('generate_audio', 'caption seconds'), ('get_audio_result', 'task_id'),
                           ('list_voices', 'source'), ('get_voice', 'voice_id include_preview'),
                           ('extend_audio', 'voice_id transcript caption seconds')]]}
        else:
            self.server.sound_calls.append(req['params'])
            name = req['params']['name']
            if self.server.fail_sound:
                self.close_connection = True
                return
            if name == 'sound.list_voices':
                result = {'structuredContent': {'voices': [{'voice_id':'voice_test','description':'Mandarin'}]}}
            elif name in ['sound.get_voice','sound.get_audio_result']:
                result = {'content':[{'type':'audio', 'mimeType':'audio/wav','data':base64.b64encode(WAV).decode()}]}
            else:
                result = {'content':[{'type':'text','text':json.dumps({'status':'pending','task_id':TASK,'retry_after_seconds':7,'url':'sensitive-link'})}]}
        data = json.dumps({'jsonrpc':'2.0','id':req['id'],'result':result}).encode()
        if method=='tools/call':
            data = b'event: message\ndata: '+data+b'\n\n'
        self.send_response(200)
        self.send_header('Content-Type','text/event-stream' if method=='tools/call' else 'application/json')
        self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)

@unittest.skipUnless(os.environ.get('WISH_MCP_READ_TEST_BIN'), 'requires mcp-read-test-fixtures Rust binary')
class SoundTests(ServerTestCase):
    upstream_handler = Sound
    @classmethod
    def setUpClass(cls):
        cls.binary = Path(os.environ['WISH_MCP_READ_TEST_BIN']).resolve(strict=True)

    def start(self, extra_env=None):
        super().start({'WISH_TEST_SOUND_LOOPBACK':f'http://127.0.0.1:{self.upstream.server_port}'})

    def setUp(self):
        super().setUp()
        self.upstream.connector='connector_openai_audiogen'
        self.upstream.sound_calls=[]
        self.upstream.fail_sound=False
        settings=self.api('GET','/api/config')
        settings['config']['providers']['chatgpt']=self.codex_provider()
        settings = self.api('PUT','/api/config',settings)
        settings['config']['sound'] = {'order':['model-chatgpt'], 'providers':{
            'model-chatgpt':{'credential_id':'model-chatgpt','enabled':True,'proxy_enabled':False}}}
        self.api('PUT','/api/config',settings)
        self.sid=self.create(model='run-command',shell=True)

    def invoke(self, args, expected=0, sid=None):
        code, result=self.run_command(sid or self.sid, 'wish audio_generate '+args)
        self.assertEqual(code,expected,result)
        for private in [TASK,'sensitive-link','codex-token','account-1','UklGR']:
            self.assertNotIn(private,result)
        if not code: return json.loads(result)

    def test_receipt_scope_voice_and_single_submission(self):
        self.invoke('voices',2)
        self.api('PUT', f'/api/sessions/{self.sid}/tools', {'sound':True})
        self.assertEqual(self.invoke('list')['tools'][0]['tool'],'chatgpt_sound')
        self.assertEqual(self.invoke('inspect chatgpt_sound')['services'][0]['id'],'model-chatgpt')
        for invalid in ['test --seconds 0.01','test --seconds 181','test --seconds 1 --voice voice_test','test --seconds 1 --reference abc','call openai_image --json \'{}\'']:
            self.invoke(invalid,2)
        self.assertEqual(self.upstream.sound_calls,[])
        voice=self.invoke('voices --filter mandarin')['items'][0]['voice_id']
        preview=self.invoke('preview '+voice)
        self.assertEqual(self.model_path(self.sid,preview['audio']['path']).read_bytes(),WAV)
        job=self.invoke("'rain on a roof' --seconds 4.5")
        self.assertEqual(job['wait_seconds'],7)
        self.assertEqual(self.upstream.sound_calls[-1],{'name':'sound.generate_audio','arguments':{'caption':{'description':'rain on a roof'},'seconds':4.5}})
        other=self.create(model='run-command',shell=True)
        self.api('PUT',f'/api/sessions/{other}/tools',{'sound':True})
        self.invoke('status '+job['receipt'],2,other)
        out=self.invoke('status '+job['receipt'])
        self.assertEqual(out['audio']['mime_type'],'audio/wav')
        self.assertEqual(self.upstream.sound_calls[-1],{'name':'sound.get_audio_result','arguments':{'task_id':TASK}})
        self.invoke("'quiet studio' --voice voice_test --text 'Hello.' --seconds 1")
        self.assertEqual(self.upstream.sound_calls[-1]['name'],'sound.extend_audio')
        self.assertEqual(len(self.upstream.sound_calls),5)

    def test_wrong_connector_and_uncertainty_never_retry(self):
        self.api('PUT',f'/api/sessions/{self.sid}/tools',{'sound':True})
        self.upstream.connector='unrelated'
        self.invoke('rain --seconds 4',2)
        self.assertFalse(self.upstream.sound_calls)
        self.upstream.connector='connector_openai_audiogen'
        self.upstream.fail_sound=True
        self.invoke('rain --seconds 4',3)
        self.assertEqual(len(self.upstream.sound_calls),1)

    def test_live_service_priority_and_removal(self):
        self.api('PUT', f'/api/sessions/{self.sid}/tools', {'sound':True})
        state = self.api('GET','/api/config')
        config = state['config']
        config['providers']['chatgpt']['enabled'] = False
        config['accounts']['other'] = {'name':'Other','preset':'openai_codex','api_key':'second-token'}
        sound = config['sound']
        sound['providers']['second']={'credential_id':'other','enabled':True,'proxy_enabled':False}
        sound['order']=['second','model-chatgpt']
        state=self.api('PUT','/api/config',state)
        self.assertEqual(self.invoke('list')['tools'][0]['services'],['second','model-chatgpt'])
        self.invoke('voices --service model-chatgpt')
        state['config']['sound']['providers']['second']['enabled']=False
        state=self.api('PUT','/api/config',state)
        self.invoke('voices --service second',2)
        self.assertEqual(self.invoke('voices')['provider'],'model-chatgpt')
        job=self.invoke('rain --seconds 2')
        state['config']['sound']={'order':['model-chatgpt'], 'providers':{
            'model-chatgpt':{'credential_id':'other','enabled':True,'proxy_enabled':False}}}
        state=self.api('PUT','/api/config',state)
        self.invoke('status '+job['receipt'],2)
        state['config']['sound']={'order':[],'providers':{}}
        state=self.api('PUT','/api/config',state)
        self.assertEqual(self.invoke('list')['tools'],[])
        self.invoke('voices',2)
        self.assertIn('model-chatgpt',state['config']['accounts'])
        self.assertEqual(len(self.upstream.sound_calls),3)
