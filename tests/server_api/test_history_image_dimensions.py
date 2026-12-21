"""Image sizes come from the retained bytes, not a later filesystem lookup or model hint."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import unittest
import uuid

try:
    from PIL import Image
except ImportError:
    Image = None
from wish_test.server import ServerTestCase


@unittest.skipIf(Image is None, "Pillow is required to verify the retained raster")
class HistoryImageDimensions(ServerTestCase):
    @classmethod
    def setUpClass(cls):
        if binary := os.environ.get('WISH_TEST_CORE_BIN'):
            cls.binary = Path(binary)
        else:
            super().setUpClass()

    def api(self, method, path, body=None, expected=200, auth=True):
        headers = {'Authorization': 'Bearer test-secret', 'X-Wish-Api-Contract': '6'} if auth else {}
        status, _, data = self.exchange(method, path, headers, body)
        self.assertEqual(status, expected, (method, path, data[:256]))
        return json.loads(data) if data else None

    def image_entries(self, sid):
        rows = self.api('GET', f'/api/sessions/{sid}/history?limit=100')['items']
        return [(entry['id'], image, msg.get('metadata', {}))
                for row in rows if row['content']['kind'] == 'message'
                for entry in [row['content']['value']] for msg in entry['message'].values()
                if isinstance(msg.get('content'), list) for b in msg['content'] if (image := b.get('ImageRef'))]

    def assert_projection(self, sid, eid, ref):
        entry = self.api('GET', f'/api/sessions/{sid}/entries/{eid}')
        [blocks] = entry['message'].values()
        [image] = [b['Image'] for b in blocks['content'] if 'Image' in b]
        self.assertEqual(image['image_resource_id'], ref['resource_id'])
        self.assertEqual(image.get('dimensions'), ref.get('dimensions'))

    def wire_images(self):
        return [b for m in self.upstream.requests[-1]['messages'] if isinstance(m.get('content'), list)
                for b in m['content'] if b.get('type') == 'image_url']

    def test_attachment_original_and_retained_raster(self):
        # Orientation 6 turns the wide source upright; the derivative is subsequently resized.
        image = Image.new('RGB', (3072, 1536), '#286090'); exif = Image.Exif(); exif[274] = 6
        buf = io.BytesIO(); image.save(buf, 'JPEG', exif=exif)
        sid = self.api('POST', '/api/sessions', {'provider': 'mock', 'cwd': str(self.root),
            'config': {'model': 'test', 'stream': False, 'tools': [], 'run': {'tools': 'Serial'}},
            'first_input': {'request_id': str(uuid.uuid4()), 'text': 'fixture', 'attachments': [{
                'kind': 'image', 'data_base64': base64.b64encode(buf.getvalue()).decode()}]}}, 201)['session']['id']
        self.wait_finished(sid, drain_queue=True)
        [(eid, ref, meta)] = self.image_entries(sid)
        self.assertEqual(meta['attachments'][0]['dimensions'], [1536, 3072])
        self.assertEqual(ref['dimensions'], [1024, 2048])
        [native] = self.wire_images(); self.assertNotIn('dimensions', native['image_url'])
        data = base64.b64decode(native['image_url']['url'].split(',', 1)[1]);self.assertEqual(hashlib.sha256(data).hexdigest(), ref['resource_id'])
        self.assertEqual(list(Image.open(io.BytesIO(data)).size), ref['dimensions'])
        # Without the backing resource (and after restart), both reads must still return its known size.
        (self.root / 'data/resources' / sid / ref['resource_id']).unlink(); self.stop(); self.start()
        self.assert_projection(sid, eid, ref); self.assertEqual(self.image_entries(sid)[0][1], ref)

    def test_perceive_image_and_legacy_ref(self):
        buf = io.BytesIO(); Image.new('RGB', (97, 51), 'blue').save(buf, 'PNG'); source = buf.getvalue()
        self.upstream.image_path = str(self.root / 'seen.png'); Path(self.upstream.image_path).write_bytes(source)
        sid = self.create(model='image', shell=True);self.enqueue(sid);self.api('POST', f'/api/sessions/{sid}/run', expected=202)
        self.assertEqual(self.wait_finished(sid)['status']['last_operation']['outcome'], 'Completed')
        [(eid, ref, meta)] = self.image_entries(sid);self.assertEqual((meta['tool_name'],ref['dimensions']), ('perceive',[97,51]));self.assert_projection(sid,eid,ref)
        self.assertEqual(self.wire_images(), [{'type':'image_url','image_url':{'url':'data:image/png;base64,'+base64.b64encode(source).decode()}}]);self.assertEqual(len(self.upstream.requests),2)
        model_results = [m['content'] for m in self.upstream.requests[-1]['messages'] if m['role']=='tool'];self.assertIn('',model_results)
        # Old durable ImageRefs lack the field and still work, without guessing 1x1.
        old = {k:v for k,v in ref.items() if k != 'dimensions'}
        legacy = self.api('POST', '/api/sessions', {'provider':'mock','cwd':str(self.root),
            'config':{'model':'test','stream':False,'tools':[],'run':{'tools':'Serial'}},
            'initial_messages':[{'User':{'content':[{'ImageRef':old}]}}]},201)['session']['id']
        [(other, raw, _)] = self.image_entries(legacy);self.assertNotIn('dimensions',raw);self.assert_projection(legacy,other,raw)

    def test_server_screenshot_retained_raster(self):
        chrome = os.environ.get('CHROME')
        if not chrome: self.skipTest('set CHROME to run the server Chromium screenshot fixture')
        config=self.api('GET','/api/config');config['config']['browser_executable']=chrome;self.api('PUT','/api/config',config)
        sid=self.create(model='preempt-tools');self.api('PUT',f'/api/sessions/{sid}/tools',{'browser':True})
        self.preempt_calls(sid,[{'name':'browser','arguments':{'action':'screenshot'}}]);state=self.wait_finished(sid,drain_queue=True,timeout=25)
        self.assertEqual(state['status']['last_operation']['outcome'],'Completed');[(eid,ref,meta)]=self.image_entries(sid)
        self.assertEqual(meta['tool_name'],'browser'); data=(self.root/'data/resources'/sid/ref['resource_id']).read_bytes()
        self.assertEqual(list(Image.open(io.BytesIO(data)).size), ref['dimensions']);self.assert_projection(sid,eid,ref)
        self.assertEqual(len(self.wire_images()),1);self.assertNotIn('dimensions',json.dumps(self.upstream.requests[-1]['messages']));self.assertEqual(len(self.upstream.requests),2)
