"""Recording fixtures: inspect the actual requests made by the session, not just tool JSON."""
import base64
import hashlib
import io
import json
import shutil
import subprocess
import uuid
from pathlib import Path
from unittest import skipUnless
from wish_test.server import ServerTestCase
from wish_test.upstream import Upstream


def decode(value):
    return base64.b64decode(value.split(',')[-1], validate=True)


class Recording(Upstream):
    def do_POST(self):
        if self.path == '/codex/responses' and getattr(self.server, 'calls', []):
            self.server.requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            events = []
            for i, args in enumerate(self.server.calls):
                item = {'type': 'function_call', 'id': f'fc_{i}', 'call_id': f'call_{i}', 'name': 'perceive'}
                events.append({'type': 'response.output_item.added', 'item': item})
                events.append({'type': 'response.output_item.done', 'item': dict(item,
                               arguments=json.dumps(args), status='completed')})
            self.server.calls = []
            events.append({'type': 'response.completed', 'response': {'status': 'completed',
                           'usage': {'input_tokens': 17, 'output_tokens': 3}}})
            data = ''.join('event: ' + e['type'] + '\ndata: ' + json.dumps(e) + '\n\n' for e in events).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == '/codex/responses' and getattr(self.server, 'codex_error', None):
            self.server.requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            error, self.server.codex_error = self.server.codex_error, None
            return self.reply({'error': error}, 400)
        if self.path not in ('/native','/agy'):
            return super().do_POST()
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append(body)
        calls = getattr(self.server, 'calls', [])
        self.server.calls = []
        if not calls and getattr(self.server, 'media_error', None):
            error, self.server.media_error = self.server.media_error, None
            return self.reply({'error': {'code': 400, 'status': 'INVALID_ARGUMENT', 'message': error}}, 400)
        if calls:
            parts = [{'functionCall': {'name': 'perceive', 'args': args}} for args in calls]
        else:
            parts = [{'text': 'recorded'}]
        reply={'candidates': [{'content': {'role': 'model', 'parts': parts}, 'finishReason': 'STOP'}]}
        self.reply({'response': reply} if self.path=='/agy' else reply)


def ff(*args):
    return subprocess.check_output(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-filter_threads', '1', *args], timeout=20)


def samples(root):
    audio, video = root/'signal.wav', root/'recording.mp4'
    ff('-f', 'lavfi', '-i', 'sine=f=440:d=1', '-f', 'lavfi', '-i', 'sine=f=880:d=1',
       '-filter_complex', '[0:a][1:a]concat=n=2:v=0:a=1', audio)
    ff('-f', 'lavfi', '-i', 'color=red:s=320x180:d=1:r=24', '-f', 'lavfi', '-i', 'color=blue:s=320x180:d=1:r=24',
       '-i', audio, '-filter_complex', '[0:v][1:v]concat=n=2:v=1:a=0[v]', '-map', '[v]', '-map', '2:a',
       '-c:v', 'libx264', '-threads', '2', '-g', '96', '-c:a', 'aac', video)
    return audio, video


def pdf_bytes():
    from PIL import Image
    file = io.BytesIO()
    Image.new('RGB', (80, 60), 'red').save(file, 'PDF', save_all=True, append_images=[Image.new('RGB', (80, 60), 'blue')])
    return file.getvalue()


@skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires media workers')
class PerceiveTests(ServerTestCase):
    upstream_handler = Recording

    def setUp(self):
        super().setUp()
        self.stop()
        config = json.loads(self.config.read_text())
        enabled = {'test': {'input_modalities': ['text', 'image', 'document', 'video', 'audio']},
                   'incomplete': {'input_modalities': ['text', 'image']}}
        for protocol in ['google_generate_content', 'anthropic_messages', 'openai_responses', 'google_interactions', 'bedrock_converse', 'codex_responses']:
            config['providers'][protocol] = dict(config['providers']['mock'], protocol=protocol,
                path='/native' if protocol == 'google_generate_content' else '/replay/'+protocol, models=enabled)
        config['providers']['mock']['models'] = enabled
        config['providers']['codex_responses'].update(path='/codex/responses', models={
            **enabled, 'gpt-6.3-astra': {'input_modalities': ['text', 'image']}})
        config['providers']['agy']=dict(config['providers']['mock'],protocol='google_antigravity_generate_content',path='/agy',models={'gemini-test':enabled['test']})
        self.config.write_text(json.dumps(config))
        self.start()

    def tool(self, *calls, model='test', retry=False):
        start = len(self.upstream.requests)
        sid = self.create(provider='google_generate_content', model=model)
        # Restricted sessions can perceive their own workspace, not arbitrary host paths.
        root = self.root / 'data' / 'workspaces' / sid
        self.upstream.calls = []
        for call in calls:
            source = Path(call['path'])
            shutil.copyfile(source, root / source.name)
            self.upstream.calls.append(dict(call, path='/workspace/'+source.name))
        self.enqueue(sid)
        self.api('POST', f'/api/sessions/{sid}/run', expected=202)
        result = self.wait_finished(sid, drain_queue=True, timeout=15)
        self.assertEqual(result['status']['last_operation']['outcome'], 'Completed', result['status']['last_operation'])
        self.assertEqual(len(self.upstream.requests) - start, 3 if retry else 2)
        self.assertNotIn('wish-local-google-',json.dumps(self.upstream.requests[-1]))
        return sid, self.upstream.requests[-1]['contents'][-1]['parts']

    def initial(self, provider, items, status=201, model='test'):
        attachments, text = [], 'before '
        for name, data, perceive in items:
            token = '<file-' + hashlib.sha256(data).hexdigest() + '>'
            text += token + ' next '
            attachments.append({'kind':'file', 'name':name, 'placeholder':token, **({'auto_perceive':True} if perceive=='auto' else {'perceive':perceive}),
                                'data_base64':base64.b64encode(data).decode()})
        result=self.api('POST','/api/sessions',{'provider':provider,'cwd':str(self.root),
            'config':{'model':model,'max_output_tokens':2048 if provider=='anthropic_messages' else None,'stream':provider=='codex_responses','tools':[], 'run':{'tools':'Serial'}},
            'first_input':{'request_id':str(uuid.uuid4()),'text':text,'attachments':attachments}},status)
        if status!=201:return result
        sid=result['session']['id']
        result=self.wait_finished(sid,drain_queue=True,timeout=12)
        self.assertEqual(result['status']['last_operation']['outcome'],'Completed',result['status']['last_operation'])
        return self.upstream.requests[-1]

    def codex_audio(self, error=None, with_image=False):
        sid = self.create(provider='codex_responses', model='gpt-6.3-astra', stream=True, shell=True)
        audio = self.root / 'signal.wav'
        ff('-f', 'lavfi', '-i', 'sine=f=420:d=30', audio)
        self.upstream.calls = [{'path': str(audio), 'start_s': 8, 'end_s': 26}]
        if with_image:
            from PIL import Image
            image = self.root / 'still.png'
            Image.new('RGB', (12, 12), 'red').save(image)
            self.upstream.calls.append({'path': str(image)})
        self.upstream.codex_error = error
        self.enqueue(sid)
        self.api('POST', f'/api/sessions/{sid}/run', expected=202)
        result = self.wait_finished(sid, drain_queue=True, timeout=12)
        return sid, result['status']['last_operation']['outcome']

    def test_missing_catalog_audio_tries_only_requested_clip_on_current_model(self):
        sid, outcome = self.codex_audio()
        self.assertEqual(outcome, 'Completed')
        _, followup = self.upstream.requests
        clip, = [p['audio_url'] for m in followup['input'] if m.get('role') == 'user'
                 for p in m['content'] if p['type'] == 'input_audio']
        selected = self.root / 'clip.mp3'
        selected.write_bytes(decode(clip))
        pcm = ff('-i', selected, '-ac', '1', '-ar', '16000', '-f', 's16le', '-')
        self.assertAlmostEqual(len(pcm) / 32000, 18, delta=0.1)
        attachment = self.initial('codex_responses', [(selected.name, selected.read_bytes(), 'auto')],
                                  model='gpt-6.3-astra')
        self.assertNotIn('audio_url', json.dumps(attachment))
        self.assertIn(selected.name, json.dumps(attachment))
        # Even another audio-capable model on this provider needs a fresh tool request.
        self.api('PATCH', f'/api/sessions/{sid}', {'config': {'model': 'test', 'stream': True,
                 'tools': [], 'run': {'tools': 'Serial'}}})
        self.enqueue(sid)
        self.api('POST', f'/api/sessions/{sid}/run', expected=202)
        self.wait_finished(sid, drain_queue=True)
        body = json.dumps(self.upstream.requests[-1])
        self.assertNotIn('audio_url', body)
        self.assertIn('Not included:', body)

    def test_audio_refusal_retries_without_audio_and_keeps_images(self):
        sid, outcome = self.codex_audio({'code': 'invalid_request_error',
            'message': "Invalid value: 'input_audio'. Supported values are: 'input_text', 'input_image'."}, True)
        self.assertEqual(outcome, 'Completed')
        _, attempt, retry = self.upstream.requests
        self.assertIn('audio_url', json.dumps(attempt))
        self.assertIn('image_url', json.dumps(retry))
        self.assertNotIn('audio_url', json.dumps(retry))
        self.assertIn('audio input rejected by upstream', json.dumps(retry))
        self.assertIn('MediaRef', json.dumps(self.api('GET', f'/api/sessions/{sid}/entries')))
        self.enqueue(sid)
        self.api('POST', f'/api/sessions/{sid}/run', expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.assertEqual(len(self.upstream.requests), 4)
        self.assertNotIn('audio_url', json.dumps(self.upstream.requests[-1]))

    def test_audio_data_error_does_not_trigger_omission(self):
        _, outcome = self.codex_audio({'code': 'invalid_audio', 'message': 'Invalid input_audio data'})
        self.assertNotEqual(outcome, 'Completed')
        self.assertEqual(len(self.upstream.requests), 2)
        self.assertIn('audio_url', json.dumps(self.upstream.requests[-1]))

    def test_codex_explicit_pdf_uses_input_file_but_not_automatic_attachments(self):
        pdf = self.root / 'pages.pdf'
        pdf.write_bytes(pdf_bytes())
        sid = self.create(provider='codex_responses', model='incomplete', stream=True, shell=True)
        self.upstream.calls = [{'path': str(pdf)}]
        self.upstream.codex_error = {'code': 'invalid_request_error',
                                     'message': "Invalid value: 'input_file'. Supported values are: 'input_text'."}
        self.enqueue(sid)
        self.api('POST', f'/api/sessions/{sid}/run', expected=202)
        state = self.wait_finished(sid, drain_queue=True)
        self.assertEqual(state['status']['last_operation']['outcome'], 'Completed')
        _, attempt, retry = self.upstream.requests
        data, = [p['file_data'] for m in attempt['input'] if m.get('role') == 'user'
                 for p in m['content'] if p['type'] == 'input_file']
        self.assertEqual(decode(data), pdf.read_bytes())
        self.assertNotIn('file_data', json.dumps(retry))
        self.assertIn('document input rejected by upstream', json.dumps(retry))
        auto = self.initial('codex_responses', [(pdf.name, pdf.read_bytes(), 'auto')])
        self.assertNotIn('file_data', json.dumps(auto))

    def test_codex_image_calls_with_extraneous_selectors(self):
        from PIL import Image
        sid = self.create(provider='codex_responses', stream=True, shell=True)
        env = self.api('GET', f'/api/sessions/{sid}/environment')
        root = Path(env['WISH_TMPDIR'])
        root.mkdir(exist_ok=True, parents=True)
        image = root / 'five.jpg'
        Image.new('RGB', (20, 10), 'green').save(image)
        (root / 'misnamed.pdf').write_bytes(image.read_bytes())
        self.upstream.calls = [
            {'path': '$WISH_TMPDIR/five.jpg', 'start_s': 0, 'end_s': 1, 'pages': []},
            {'path': '$WISH_TMPDIR/five.jpg', 'start_s': 0, 'end_s': 0, 'pages': [1]},
            {'path': '$WISH_TMPDIR/five.jpg', 'start_s': 0, 'end_s': 1, 'pages': [1]},
            {'path': '$WISH_TMPDIR/misnamed.pdf', 'start_s': 0, 'end_s': 0, 'pages': []},
            {'path': '$WISH_TMPDIR/five.jpg'},
        ]
        self.enqueue(sid)
        self.api('POST', f'/api/sessions/{sid}/run', expected=202)
        state = self.wait_finished(sid, drain_queue=True)
        self.assertEqual(state['status']['last_operation']['outcome'], 'Completed')
        first, followup = self.upstream.requests
        tool = next(t for t in first['tools'] if t['name'] == 'perceive')
        self.assertIs(tool['strict'], False)
        self.assertEqual(tool['parameters']['required'], ['path'])
        outputs = [m['output'] for m in followup['input'] if m.get('type') == 'function_call_output']
        self.assertEqual(outputs, [''] * 5)
        images = [p['image_url'] for m in followup['input'] if m.get('role') == 'user'
                  for p in m['content'] if p['type'] == 'input_image']
        self.assertEqual(len(images), 5)
        self.assertEqual(len(set(images)), 1)
        self.assertEqual(Image.open(io.BytesIO(decode(images[0]))).size, (20, 10))

    def test_invalid_selectors_never_send_entire_media(self):
        audio, _ = samples(self.root)
        pdf = self.root / 'not-an-image.jpg'
        pdf.write_bytes(pdf_bytes())
        _, parts = self.tool({'path': str(pdf), 'pages': []}, {'path': str(pdf), 'pages': [0]},
                             {'path': str(pdf), 'end_s': 1}, {'path': str(pdf), 'pages': [2], 'start_s': 0, 'end_s': 1},
                             {'path': str(audio), 'pages': [1]}, {'path': str(audio), 'start_s': 0, 'end_s': 0},
                             {'path': str(audio), 'end_s': 1})
        self.assertNotIn('inlineData', str(parts))
        self.assertEqual(len([p for p in parts if 'functionResponse' in p and 'failed' in str(p).lower()]), 7)

    def test_clipped_native_audio_video(self):
        audio, video = samples(self.root)
        sid, parts = self.tool({'path':str(audio),'start_s':0,'end_s':0.8,'pages':[]}, {'path':str(video),'start_s':1.1,'end_s':1.9})
        media = [p['inlineData'] for p in parts if 'inlineData' in p]
        self.assertEqual([m['mimeType'] for m in media], ['audio/flac','video/mp4'], str(parts)[:600])
        self.assertTrue(all('functionResponse' in p for p in parts[:2]))
        clip=self.root/'clip.mp4';clip.write_bytes(decode(media[1]['data']))
        rendered=ff('-i',clip,'-vf','scale=1:1','-pix_fmt','rgb24','-f','rawvideo','-')
        self.assertGreater(len(rendered),30)
        self.assertTrue(all(b>200 and r<30 for r,b in zip(rendered[0::3],rendered[2::3])))
        import array
        sound=self.root/'clip.flac';sound.write_bytes(decode(media[0]['data']))
        for file,expected in [(sound,440),(clip,880)]:
            pcm=array.array('h',ff('-i',file,'-vn','-ac','1','-ar','16000','-f','s16le','-'))
            self.assertAlmostEqual(len(pcm)/16000,0.8,delta=0.06)
            self.assertAlmostEqual(sum(a<=0<b for a,b in zip(pcm,pcm[1:]))*16000/len(pcm),expected,delta=10)
        entries=json.dumps(self.api('GET',f'/api/sessions/{sid}/entries'))
        self.assertIn('MediaRef',entries);self.assertNotIn(media[1]['data'][:200],entries)
        video.unlink();audio.unlink();self.stop();self.start();self.enqueue(sid)
        self.api('POST', f'/api/sessions/{sid}/run',expected=202);self.wait_finished(sid,drain_queue=True)
        self.assertIn(media[1]['data'],json.dumps(self.upstream.requests[-1]))

    @skipUnless(shutil.which('pdftoppm'), 'requires poppler')
    def test_perceive_tries_video_and_pdf_selections_despite_incomplete_catalog(self):
        _, video = samples(self.root)
        pdf = self.root / 'pages.pdf'
        pdf.write_bytes(pdf_bytes())
        sid, parts = self.tool({'path': str(video), 'start_s': 1.1, 'end_s': 1.9},
                               {'path': str(pdf), 'pages': [2]}, model='incomplete')
        media = [p['inlineData'] for p in parts if 'inlineData' in p]
        self.assertEqual([m['mimeType'] for m in media], ['video/mp4', 'application/pdf'])
        self.assertNotEqual(decode(media[0]['data']), video.read_bytes())
        self.assertNotEqual(decode(media[1]['data']), pdf.read_bytes())
        self.api('PATCH', f'/api/sessions/{sid}', {'config': {'model': 'test', 'stream': False,
                 'tools': [], 'run': {'tools': 'Serial'}}})
        self.enqueue(sid)
        self.api('POST', f'/api/sessions/{sid}/run', expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.assertNotIn('inlineData', json.dumps(self.upstream.requests[-1]))
        self.assertEqual(json.dumps(self.upstream.requests[-1]).count('Not included:'), 2)

    def test_refused_modality_is_the_only_one_omitted_and_is_remembered(self):
        audio, video = samples(self.root)
        pdf = self.root / 'pages.pdf'
        pdf.write_bytes(pdf_bytes())
        for refused, error in [('video/mp4', 'The model does not support video input.'),
                               ('application/pdf', 'Document inputs are not supported by this model.')]:
            with self.subTest(refused=refused):
                self.upstream.media_error = error
                sid, parts = self.tool(*({'path': str(file)} for file in [audio, video, pdf]),
                                       model='unknown', retry=True)
                original = self.upstream.requests[-2]['contents'][-1]['parts']
                all_inputs = [p['inlineData'] for p in original if 'inlineData' in p]
                self.assertEqual([m['mimeType'] for m in all_inputs], ['audio/wav', 'video/mp4', 'application/pdf'])
                kept = [p['inlineData'] for p in parts if 'inlineData' in p]
                self.assertEqual(kept, [m for m in all_inputs if m['mimeType'] != refused])
                self.assertIn('input rejected by upstream', json.dumps(parts))
                self.enqueue(sid)
                self.api('POST', f'/api/sessions/{sid}/run', expected=202)
                self.wait_finished(sid, drain_queue=True)
                again = [p['inlineData'] for m in self.upstream.requests[-1]['contents']
                         for p in m['parts'] if 'inlineData' in p]
                self.assertEqual(again, kept)

    def test_direct_and_reference(self):
        audio, video=samples(self.root)
        result=self.initial('google_generate_content',[(audio.name,audio.read_bytes(),True),(video.name,video.read_bytes(),False)])
        parts=result['contents'][-1]['parts']
        media=[p['inlineData'] for p in parts if 'inlineData' in p]
        self.assertEqual(len(media),1);self.assertEqual(decode(media[0]['data']),audio.read_bytes())
        self.assertLess(next(i for i,p in enumerate(parts) if 'inlineData' in p),next(i for i,p in enumerate(parts) if video.name in p.get('text','')))
        body=self.initial('mock',[(audio.name,audio.read_bytes(),True)])
        part=next(p for m in body['messages'] if isinstance(m.get('content'),list) for p in m['content'] if 'input_audio' in p)
        self.assertEqual(part['input_audio']['format'],'wav');self.assertEqual(decode(part['input_audio']['data']),audio.read_bytes())

    def test_automatic_media_retains_references_without_retry(self):
        audio,video=samples(self.root)
        self.assertTrue(self.api('GET','/api/version')['auto_perceive'])
        body=self.initial('mock',[(video.name,video.read_bytes(),'auto'),(audio.name,audio.read_bytes(),'auto')])
        parts=[p for m in body['messages'] if isinstance(m.get('content'),list) for p in m['content']]
        self.assertEqual([decode(p['input_audio']['data']) for p in parts if 'input_audio' in p],[audio.read_bytes()])
        self.assertIn(video.name,json.dumps(parts))
        self.assertEqual(len(self.upstream.requests),1)
        unknown=self.initial('google_generate_content',[(audio.name,audio.read_bytes(),'auto')],model='unknown')
        self.assertIn(audio.name,json.dumps(unknown))
        self.assertNotIn('inlineData',json.dumps(unknown))
        damaged=self.initial('google_generate_content',[('broken.pdf',b'%PDF-broken','auto'),('document.pdf',pdf_bytes(),'auto')])
        parts=damaged['contents'][-1]['parts']
        self.assertIn('broken.pdf',json.dumps(parts))
        self.assertEqual([p['inlineData']['mimeType'] for p in parts if 'inlineData' in p],['application/pdf'])
        self.assertEqual(len(self.upstream.requests),3)

    def test_automatic_existing_session_preserves_receipt_and_order(self):
        import urllib.request
        sid = self.create()
        audio, video = samples(self.root)
        items = []
        for file in (video, audio):
            req = urllib.request.Request(f'http://127.0.0.1:{self.port}/api/sessions/{sid}/resources',
                data=file.read_bytes(), headers={'Authorization':'Bearer test-secret',
                'X-Wish-Api-Contract':'6', 'Content-Type':'application/octet-stream'})
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as response:
                key = json.load(response)['id']
            items.append({'id':key, 'name':file.name, 'kind':'file', 'placeholder':f'<file-{key}>', 'auto_perceive':True})
        body = {'text':' '.join(item['placeholder'] for item in items),
                'request_id':str(uuid.uuid4()), 'attachments':items}
        path = f'/api/sessions/{sid}/input'
        receipt = self.api('POST',path,body,202)
        self.assertEqual(self.api('POST',path,body,202)['entry'],receipt['entry'])
        self.wait_finished(sid,drain_queue=True)
        self.assertEqual(len(self.upstream.requests),1)
        contents = [p for m in self.upstream.requests[0]['messages'] if isinstance(m.get('content'),list) for p in m['content']]
        self.assertEqual([decode(p['input_audio']['data']) for p in contents if 'input_audio' in p],[audio.read_bytes()])
        self.assertLess(next(i for i,p in enumerate(contents) if video.name in p.get('text','')),
                        next(i for i,p in enumerate(contents) if 'input_audio' in p))

    def test_denied_inputs_never_sent(self):
        audio,video=samples(self.root)
        for provider,model,file in [('mock','test',video),('google_generate_content','unknown',audio)]:
            self.initial(provider,[(file.name,file.read_bytes(),True)],400,model)
        self.assertFalse(self.upstream.requests)
        _,parts=self.tool({'path':str(audio),'start_s':1.0},{'path':str(video),'start_s':1,'end_s':5})
        self.assertNotIn('inlineData',str(parts));self.assertIn('failed',str(parts).lower())

    def test_pdf_routes(self):
        pdf=pdf_bytes()
        for wire in ['google_generate_content','openai_responses','anthropic_messages','google_interactions','bedrock_converse']:
            with self.subTest(wire=wire):
                result=self.initial(wire,[('report.pdf',pdf,True)])
                body=json.dumps(result)
                self.assertIn(base64.b64encode(pdf).decode(),body)
                self.assertIn({'google_generate_content':'inlineData','openai_responses':'input_file','anthropic_messages':'document','google_interactions':'document','bedrock_converse':'document'}[wire],body)

    @skipUnless(shutil.which('pdftoppm'), 'requires poppler')
    def test_page_selection(self):
        pdf=self.root/'slides.pdf';pdf.write_bytes(pdf_bytes())
        _,parts=self.tool({'path':str(pdf),'pages':[2]})
        media=[p['inlineData'] for p in parts if 'inlineData' in p]
        self.assertEqual(len(media),1,str(parts)[:600])
        out=self.root/'one.pdf';out.write_bytes(decode(media[0]['data']))
        self.assertNotEqual(out.read_bytes(),pdf.read_bytes())
        from PIL import Image
        rgb=Image.open(io.BytesIO(subprocess.check_output(['pdftoppm','-scale-to','10','-singlefile',out]))).getpixel((2,2))
        self.assertGreater(rgb[2],200);self.assertLess(rgb[0],30)

    def test_subscription_shapes(self):
        audio, video = samples(self.root)
        body=self.initial('codex_responses',[(audio.name,audio.read_bytes(),True)])
        item=next(p for u in body['input'] if u.get('role')=='user' for p in u['content'] if p['type']=='input_audio')
        self.assertTrue(item['audio_url'].startswith('data:audio/wav;base64,'))
        self.assertEqual(decode(item['audio_url']),audio.read_bytes())
        self.initial('codex_responses',[(video.name,video.read_bytes(),True)],400)
        body=self.initial('agy',[(video.name,video.read_bytes(),True)],model='gemini-test')
        media=next(p['inlineData'] for part in body['request']['contents'] for p in part['parts'] if 'inlineData' in p)
        self.assertEqual(media['mimeType'],'video/mp4')
        self.assertIn(b'ftyp',decode(media['data'])[:32])

    def test_switch_model_does_not_replay_unsupported_media(self):
        audio,_=samples(self.root)
        sid,_=self.tool({'path':str(audio)})
        self.api('PATCH',f'/api/sessions/{sid}',{'config':{'model':'other','stream':False,'tools':[],'run':{'tools':'Serial'}}})
        self.enqueue(sid);self.api('POST', f'/api/sessions/{sid}/run',expected=202)
        self.wait_finished(sid,drain_queue=True)
        body=json.dumps(self.upstream.requests[-1]);self.assertNotIn('inlineData',body);self.assertIn('Not included',body)
