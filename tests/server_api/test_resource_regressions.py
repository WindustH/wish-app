"""Behavioral regressions for the November core audit; isolated real server and mock upstream."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC')



from wish_test.server import ServerTestCase

class WishAuditRegressionTests(ServerTestCase):
    def test_small_context_does_not_probe_remote_token_counts_each_turn(self):
        h = self
        config = h.api('GET', '/api/config')
        config['config']['providers']['responses']['compaction'] = None
        h.api('PUT', '/api/config', config)
        sid = h.api('POST', '/api/sessions', {
            'provider': 'responses', 'cwd': str(h.root),
            'config': {'model': 'test', 'stream': False, 'tools': [], 'run': {'tools': 'Serial'},
                       'compaction': {'trigger_tokens': 1000000, 'target_tokens': 500000, 'segment_tokens': 100000}},
        }, 201)['session']['id']
        for _ in range(4):
            h.api('POST', f'/api/sessions/{sid}/input', {'text': 'a short turn'}, expected=202)
            result = h.wait_finished(sid, drain_queue=True)
            self.assertEqual(result['status']['last_operation']['outcome'], 'Completed')
        paths = [path for path, _ in h.upstream.request_headers]
        self.assertEqual(sum(path.endswith('/responses') for path in paths), 4)
        self.assertFalse(any(path.endswith('/input_tokens') for path in paths), paths)

    def test_library_presentation_does_not_depend_on_directory_timestamp(self):
        h = self
        sid = h.create()
        root = f'/api/sessions/{sid}'
        source = h.root / 'note.txt'
        source.write_text('a linked note')
        resource = h.api('POST', root + '/resources/link', {'path': str(source)})['id']
        directory = h.root / 'data' / 'resources' / sid
        stat = directory.stat()
        self.assertEqual(h.api('GET', root + '/resources')['items'][0]['name'], 'note.txt')
        for patch in [{'pinned': True}, {'pinned': False, 'visible': False}, {'visible': True}]:
            h.api('PATCH', root + '/resources/' + resource + '/library', patch)
            os.utime(directory, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            page = h.api('GET', root + '/resources?include_hidden=true')
            for key, value in patch.items():
                self.assertEqual(page['items'][0][key], value)
        self.assertEqual(h.api('GET', root + '/resources')['total'], 1)

    def test_relative_data_directory_has_one_absolute_owner_namespace(self):
        h = self
        h.stop()
        config = json.loads(h.config.read_text())
        config['data_dir'] = os.path.relpath(h.root / 'data')
        h.config.write_text(json.dumps(config))
        h.start()
        sid = h.create()
        environment = h.api('GET', f'/api/sessions/{sid}/environment')
        root = Path(environment['WISH_RESOURCE_ROOT'])
        self.assertTrue(root.is_absolute())
        self.assertEqual(root.resolve(), h.root / 'data' / 'resources' / sid)

    def test_peer_paths_preserve_prefix_collisions_and_missing_sender_files(self):
        h = self
        sender, target = h.create(model='session-request'), h.create()
        source_env = h.api('GET', f'/api/sessions/{sender}/environment')
        target_env = h.api('GET', f'/api/sessions/{target}/environment')
        for text, expected in [
            (target_env['WISH_TMPDIR'] + '2/file.txt', target_env['WISH_TMPDIR'] + '2/file.txt'),
            ('Read $WISH_RESOURCE_ROOT/missing.txt', 'Read ' + source_env['WISH_RESOURCE_ROOT'] + '/missing.txt'),
        ]:
            result = h.session_tool(sender, {'action': 'send', 'target': target, 'input': {'text': text}})
            self.assertEqual(result['status'], 'success', result)
            h.wait_finished(target, drain_queue=True)
            messages = [row[1] for row in h.history_texts(target, 'User') if row[2].get('source') == 'session_message']
            environment = h.api('GET', f'/api/sessions/{target}/environment')
            actual = messages[-1].split('\n', 1)[1]
            actual = re.sub(r'\$(WISH_[A-Z0-9_]+)', lambda m: environment.get(m[1], m[0]), actual)
            self.assertEqual(actual, expected)

    def test_inspection_and_omitted_images_do_not_read_resource_bytes(self):
        h = self
        config = h.api('GET', '/api/config')
        config['config']['providers']['mock']['models'] = {'text-only': {'input_modalities': ['text']}}
        h.api('PUT', '/api/config', config)
        for model in ['test', 'text-only']:
            sid = h.create(model=model)
            root = f'/api/sessions/{sid}'
            h.api('POST', root + '/messages', {'User': {'content': [{'Image': {'mime_type': 'image/png', 'data_base64': base64.b64encode(PNG).decode()}}]}}, 201)
            if model == 'test':
                h.api('POST', root + '/run', expected=202)
                h.wait_finished(sid, drain_queue=True)
            image = hashlib.sha256(PNG).hexdigest()
            (h.root / 'data' / 'resources' / sid / image).unlink()
            preview = h.api('GET', root + '/context/inspect')
            if model == 'test':
                self.assertIn(image, json.dumps(preview))
            else:
                h.api('POST', root + '/run', expected=202)
                self.assertEqual(h.wait_finished(sid, drain_queue=True)['status']['last_operation']['outcome'], 'Completed')
                self.assertIn('model does not support images', json.dumps(h.upstream.requests[-1]))

    def test_repeated_image_budget_records_both_inclusion_and_omission(self):
        h = self
        sid = h.create()
        root = f'/api/sessions/{sid}'
        # Valid PNG with trailing bytes: retained ImageRefs already passed admission.
        data = PNG + b'\0' * (2 * 1024 * 1024 - len(PNG))
        resource = hashlib.sha256(data).hexdigest()
        (h.root / 'data' / 'resources' / sid / resource).write_bytes(data)
        image = {'ImageRef': {'resource_id': resource, 'byte_count': len(data), 'mime_type': 'image/png'}}
        h.api('POST', root + '/messages', {'User': {'content': [image] * 10}}, 201)
        h.api('POST', root + '/run', expected=202)
        self.assertEqual(h.wait_finished(sid, drain_queue=True)['status']['last_operation']['outcome'], 'Completed')
        history = h.api('GET', root + '/history?limit=100')['items']
        notices = [item['content']['value'].get('Application', {}) for item in history]
        notices = [event for event in notices if event.get('type') == 'image_delivery']
        self.assertEqual(len(notices), 1)
        self.assertTrue(notices[0]['included'])
        self.assertEqual(notices[0]['reason'], 'image budget exceeded')
        self.assertIn('newer occurrence included; older occurrence omitted', json.dumps(notices))
