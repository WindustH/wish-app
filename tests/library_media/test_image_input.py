"""Model image preparation through the real upload, persistence and provider request paths."""
import base64
import hashlib
import io
import json
import unittest
try:
    from PIL import Image
except ImportError:
    Image = None



from wish_test.library import LibraryTestCase

@unittest.skipIf(Image is None, 'Pillow is required to independently decode generated images')
class ModelImageInputTests(LibraryTestCase):
    def test_model_images_are_bounded_references_and_originals_survive(self):
        h = self
        for fmt, mode in [('BMP', 'RGB'), ('TIFF', 'RGB'), ('PNG', 'RGBA'), ('JPEG', 'RGB')]:
            with self.subTest(format=fmt):
                picture = Image.new(mode, (4096, 1024), (20, 80, 190, 128) if mode == 'RGBA' else (20, 80, 190))
                encoded = io.BytesIO()
                picture.save(encoded, format=fmt)
                original = encoded.getvalue()
                sid = h.create()
                original_id = self.upload(sid, original)
                h.api('POST', f'/api/sessions/{sid}/input', {'text': 'inspect', 'attachments': [
                    {'id': original_id, 'kind': 'image', 'name': 'wrong-extension.txt'}]}, expected=202)
                h.wait_finished(sid, drain_queue=True, timeout=20)
                entries = h.api('GET', f'/api/sessions/{sid}/entries')['items']
                user = next(entry['message']['User'] for entry in entries if 'User' in entry['message'])
                reference = next(block['ImageRef'] for block in user['content'] if 'ImageRef' in block)
                self.assertNotIn('data_base64', json.dumps(user))
                directory = h.root / 'data/resources' / sid
                self.assertEqual((directory / original_id).read_bytes(), original)
                prepared = (directory / reference['resource_id']).read_bytes()
                self.assertEqual(hashlib.sha256(prepared).hexdigest(), reference['resource_id'])
                self.assertLessEqual(len(prepared), 2 * 1024 * 1024)
                decoded = Image.open(io.BytesIO(prepared))
                self.assertLessEqual(max(decoded.size), 2048)
                if mode == 'RGBA': self.assertEqual(decoded.getpixel((0, 0))[3], 128)
                encoded_image = base64.b64encode(prepared).decode()
                self.assertTrue(any(encoded_image in json.dumps(request) for request in h.upstream.requests))
                self.assertFalse(any('wish-image-' in json.dumps(request) for request in h.upstream.requests))
                before = h.api('GET', f'/api/sessions/{sid}/context/inspect')['request']
                self.assertEqual(h.api('GET', f'/api/sessions/{sid}/context/inspect')['request'], before)
                h.stop()
                h.start()
                self.assertEqual(h.api('GET', f'/api/sessions/{sid}/context/inspect')['request'], before)
                self.assertEqual((directory / reference['resource_id']).read_bytes(), prepared)
                h.api('POST', f'/api/sessions/{sid}/input', {'text': 'look again'}, expected=202)
                h.wait_finished(sid, drain_queue=True, timeout=20)
                self.assertIn(encoded_image, json.dumps(h.upstream.requests[-1]))

    def test_corrupt_image_is_rejected_before_context_is_changed(self):
        h = self
        sid = h.create()
        digest = self.upload(sid, b'\x89PNG\r\n\x1a\nnot a PNG')
        h.api('POST', f'/api/sessions/{sid}/input', {'text': 'inspect', 'attachments': [
            {'id': digest, 'kind': 'image', 'name': 'bad.png'}]}, expected=400)
        entries = h.api('GET', f'/api/sessions/{sid}/entries')['items']
        self.assertFalse(any('User' in entry['message'] for entry in entries))
