"""Durable reply backlinks resolve only through a completed conversation run."""

import base64
import json
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import urlencode
from wish_test.server import ServerTestCase

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class ReplyReferencesTests(ServerTestCase):
    def upload(self, sid, data, **query):
        path = f'/api/sessions/{sid}/resources?' + urlencode(query)
        req = self.operator_request('POST', path, data, {'Authorization': 'Bearer test-secret'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as response:
            return json.load(response)['id']
    def test_completed_links_survive_restart_and_failed_runs_do_not_link(self):
        h = self
        sid = h.create()
        path = f'/api/sessions/{sid}'
        source = 'message_42'
        ref = {
            'id': 'a' * 64,
            'session': sid,
            'source': source,
            'seq': 42,
            'block': 0,
            'start': 5,
            'end': 9,
            'text': 'same',
            'label': 'same',
        }
        self.assertEqual(h.api('POST', path + '/history/replies', {'source': source})['items'], [])
        h.api('POST', path + '/input', {'text': f'reply to <reply-{ref["id"]}>', 'references': [ref]}, expected=202)
        h.wait_finished(sid, drain_queue=True)
        links = h.api('POST', path + '/history/replies', {'source': source})['items']
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]['references'], [ref])
        reply = h.api('GET', path + f'/history/{links[0]["reply"]}')[0]
        self.assertIn('Assistant', reply['content']['value']['message'])
        self.assertGreater(links[0]['reply'], links[0]['input'])
        # A later unrelated completed run must not retarget the existing link.
        h.api('POST', path + '/input', {'text': 'unrelated follow-up'}, expected=202)
        h.wait_finished(sid, drain_queue=True)
        self.assertEqual(h.api('POST', path + '/history/replies', {'source': source})['items'], links)
        h.stop()
        h.start()
        self.assertEqual(h.api('POST', path + '/history/replies', {'source': source})['items'], links)
        h.api('POST', path + '/history/replies', {'source': source}, expected=401, auth=False)
        h.api('POST', path + '/history/replies', {'source': 'bad.path"'}, expected=400)
        other = h.create()
        self.assertEqual(h.api('POST', f'/api/sessions/{other}/history/replies', {'source': source})['items'], [])
        failed = h.create(model='denied-model')
        failed_ref = {**ref, 'session': failed}
        h.api('POST', f'/api/sessions/{failed}/input', {'text': 'failed reply', 'references': [failed_ref]}, expected=202)
        h.wait_finished(failed, drain_queue=True)
        self.assertEqual(h.api('POST', f'/api/sessions/{failed}/history/replies', {'source': source})['items'], [])

    def test_first_class_references_render_aliases_urls_paths_and_crops(self):
        h = self
        sid = h.create()
        path = f'/api/sessions/{sid}'

        # Upload a real file resource, a website resource, a local link resource, and a temporary crop image.
        file_resource = self.upload(sid, b'line1\nline2\nline3\n', name='notes.py')
        web_resource = h.api(
            'POST',
            path + '/websites',
            {'url': 'http://127.0.0.1:4173/docs', 'name': 'Example Docs'},
        )['id']
        crop_resource = self.upload(sid, PNG_1X1, temporary='true', name='crop.png')

        with tempfile.TemporaryDirectory() as tmpdir:
            linked_path = Path(tmpdir) / 'local.txt'
            linked_path.write_text('alpha\nbeta\n', encoding='utf-8')
            link_resource = h.api(
                'POST',
                path + '/resources/link',
                {'path': str(linked_path)},
            )['id']

            refs = [
                {
                    'id': '1' * 64,
                    'session': sid,
                    'source': 'message_7',
                    'seq': 7,
                    'block': 0,
                    'start': 0,
                    'end': 5,
                    'text': 'hello',
                    'label': 'hello',
                },
                {
                    'id': '2' * 64,
                    'session': sid,
                    'source': f'resource_{file_resource}',
                    'resource': file_resource,
                    'fileName': 'notes.py',
                    'lineStart': 2,
                    'lineEnd': 3,
                    'start': 6,
                    'end': 17,
                    'text': 'line2\nline3',
                    'label': 'notes.py:2-3',
                },
                {
                    'id': '3' * 64,
                    'session': sid,
                    'source': 'webpage',
                    'resource': web_resource,
                    'fileName': 'Example Docs',
                    'text': 'Title: Example Docs',
                    'label': 'Example Docs',
                },
                {
                    'id': '4' * 64,
                    'session': sid,
                    'source': f'resource_{link_resource}',
                    'resource': link_resource,
                    'fileName': 'local.txt',
                    'lineStart': 1,
                    'lineEnd': 1,
                    'start': 0,
                    'end': 5,
                    'text': 'alpha',
                    'label': 'local.txt:1',
                },
                {
                    'id': '5' * 64,
                    'session': sid,
                    'source': f'resource_{file_resource}',
                    'resource': file_resource,
                    'page': 2,
                    'time': 1.5,
                    'imageId': crop_resource,
                    'region': {
                        'x': 10,
                        'y': 20,
                        'width': 30,
                        'height': 40,
                        'sourceWidth': 100,
                        'sourceHeight': 200,
                        'unit': 'pt',
                    },
                    'text': '',
                    'label': 'notes.py · p.2',
                },
            ]
            tokens = ' '.join(f'<reply-{r["id"]}>' for r in refs)
            receipt = h.api(
                'POST',
                path + '/input',
                {'text': f'Inspect {tokens} please', 'references': refs},
                expected=202,
            )
            h.wait_finished(sid, drain_queue=True)

            # Inspect persisted User message: model content rendered by core, metadata.references structured.
            entry = h.api('GET', path + f'/entries?start={receipt["entry"]}&limit=1')['items'][0]
            user = entry['message']['User']
            self.assertEqual(user['metadata']['references'], refs)
            self.assertIsNone(user['metadata']['custom'])
            self.assertEqual(
                [p['type'] for p in user['metadata']['input_parts']],
                ['text', 'reference', 'text', 'reference', 'text', 'reference', 'text', 'reference', 'text', 'reference', 'text'],
            )
            texts = [b['Text']['text'] for b in user['content'] if 'Text' in b]
            joined = '\n'.join(texts)
            self.assertIn('[Reply to message 7, text block 0, source range 0:5]\n> hello', joined)
            self.assertIn('$WISH_RESOURCE_ID_', joined)
            self.assertNotIn(file_resource, joined)
            self.assertIn('lines=2:3', joined)
            self.assertIn('url="http://127.0.0.1:4173/docs"', joined)
            self.assertIn(f'path="{linked_path}"', joined)
            self.assertIn('page=2; time=1.5s; coordinates(top-left, pt)=', joined)
            self.assertTrue(any('ImageRef' in b for b in user['content']), 'crop image must materialize as ImageRef')

            # Backlinks resolve via first-class metadata.reference_sources / metadata.references across restart.
            links = h.api('POST', path + '/history/replies', {'source': 'message_7'})['items']
            self.assertEqual(len(links), 1)
            self.assertEqual(links[0]['references'], refs)
            h.stop()
            h.start()
            self.assertEqual(h.api('POST', path + '/history/replies', {'source': 'message_7'})['items'], links)

            # Crop image must remain hidden from the visible library.
            library_ids = {item['id'] for item in h.api('GET', path + '/resources')['items']}
            self.assertNotIn(crop_resource, library_ids)

        # Invalid references are rejected with 400.
        bad_session_ref = {**refs[0], 'session': 'wrong-session'}
        h.api('POST', path + '/input', {'text': 'bad', 'references': [bad_session_ref]}, expected=400)
        too_many = [{**refs[0], 'id': f'{i:064x}'} for i in range(9)]
        h.api('POST', path + '/input', {'text': 'too many', 'references': too_many}, expected=400)
