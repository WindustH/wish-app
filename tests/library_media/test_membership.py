"""Displayed Library membership and safe model/user resource operations on isolated services."""
import hashlib
import os
import json
import shlex
import struct
import zlib
import urllib.request
import http.client
import time
from urllib.parse import urlencode

def png_bytes():
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 160, 120, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress((b'\x00' + b'\xCC\x88\x44' * 160) * 120)) + chunk(b'IEND', b''))

PNG = png_bytes()


from wish_test.server import ServerTestCase, paired_operator

class WishResourceLibraryTests(ServerTestCase):
    def upload(self, sid, data, **query):
        path = f'/api/sessions/{sid}/resources?' + urlencode(query)
        req = self.operator_request('POST', path, data, {'Authorization': 'Bearer test-secret'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as response:
            return json.load(response)['id']

    def test_membership_pins_pagination_names_and_restart(self):
        h = self
        sid = h.create()
        route = f'/api/sessions/{sid}/resources'
        first = self.upload(sid, b'first', name='中文 1.txt')
        second = self.upload(sid, b'second')
        crop = self.upload(sid, b'temporary', temporary='true', name='selection.png')
        raw = self.upload(sid, b'model-only', temporary='true')
        self.assertFalse((h.root / 'data/resources' / sid / (raw + '.json')).exists())
        self.assertEqual({x['id'] for x in h.api('GET', route)['items']}, {first, second})
        self.assertEqual(h.api('GET', route + '?include_hidden=true')['total'], 4)
        self.assertEqual(h.api('GET', route + '/' + crop + '/meta')['name'], 'selection.png')
        h.api('PATCH', route + '/' + first + '/library', {'pinned': True})
        page = h.api('GET', route + '?limit=1')
        self.assertEqual(page['items'][0]['id'], first)
        self.assertEqual(page['items'][0]['name'], '中文 1.txt')
        self.assertEqual(page['next'], 1)
        h.api('PATCH', route + '/' + first + '/library', {'visible': False})
        self.assertEqual(h.api('GET', route)['total'], 1)
        h.api('PATCH', route + '/' + raw + '/library', {'pinned': True})
        h.api('PATCH', route + '/' + raw + '/library', {'visible': False, 'pinned': True}, expected=400)
        h.api('PATCH', route + '/' + raw + '/library', {}, expected=400)
        h.api('PATCH', route + '/' + 'f'*64 + '/library', {'visible': True}, expected=404)
        h.api('DELETE', route + '/' + raw, auth=False, expected=401)
        # Reading/re-saving a file as a temporary crop preserves the user's hide/pin choice.
        self.upload(sid, b'first', temporary='true')
        h.stop(); h.start()
        page = h.api('GET', route)
        self.assertEqual(page['items'][0]['id'], raw)
        self.assertEqual({x['id'] for x in page['items']}, {raw, second})
        self.assertFalse(h.api('GET', route + '/' + first + '/meta')['pinned'])
        h.api('DELETE', route + '/' + raw)
        self.assertEqual(h.api('GET', route + '?include_hidden=true')['total'], 3)
        h.api('GET', route + '/' + raw + '/meta', expected=404)

    def test_library_cleanup_previews_all_folders_and_preserves_live_references(self):
        sid = self.create()
        base = f'/api/sessions/{sid}'
        directory = self.root / 'data/resources' / sid
        visible = self.upload(sid, b'visible file')
        active = self.upload(sid, b'active alias reference', temporary='true')
        environment = self.api('GET', base + '/environment')
        alias = next(key for key, value in environment.items() if value == active)
        self.api('POST', base + '/messages', {'User': {'content': [
            {'Text': {'text': 'Keep [file]($WISH_RESOURCE_ROOT/${' + alias + '})'}}]}}, 201)
        self.api('POST', base + '/run', expected=202)
        self.wait_finished(sid, drain_queue=True)
        image = self.upload(sid, PNG, temporary='true')
        self.api('POST', base + '/messages', {'User': {'content': [
            {'ImageRef': {'mime_type': 'image/png', 'resource_id': image, 'byte_count': len(PNG)}}]}}, 201)
        unused = self.upload(sid, b'unused hidden', temporary='true')
        folder = self.api('POST', base + '/library/folders', {'name': 'Nested', 'parent': None})['id']
        self.api('POST', base + '/library/move', {'ids': [unused], 'folder': folder})
        raw = self.upload(sid, b'model orphan', temporary='true')
        source = self.root / 'keep-original.txt'
        source.write_text('original stays')
        linked = self.api('POST', base + '/resources/link', {'path': str(source), 'temporary': True})['id']
        missing = self.root / 'gone.txt'
        missing.write_text('gone')
        broken = self.api('POST', base + '/resources/link', {'path': str(missing)})['id']
        missing.unlink()
        broken_used_path = self.root / 'gone-but-referenced.txt'
        broken_used_path.write_text('gone too')
        broken_used = self.api('POST', base + '/resources/link', {'path': str(broken_used_path)})['id']
        broken_used_path.unlink()
        self.api('POST', base + '/messages', {'User': {'content': [{'Text': {'text': broken_used}}]}}, 201)
        options = {'missing_links': True, 'unused_hidden': True}
        before = self.api('GET', base + '/history?limit=100')
        preview = self.api('POST', base + '/library/cleanup', {**options, 'dry_run': True})
        self.assertEqual(preview['missing_links'], 1)
        self.assertEqual(preview['unused_hidden'], 3)
        self.assertEqual(preview['protected'], 3)
        self.assertEqual(set(preview['ids']), {unused, raw, linked, broken})
        self.assertTrue((directory / unused).exists())
        # A reviewed hidden file becomes visible; a new hidden upload must not join the reviewed batch.
        self.api('PATCH', base + '/resources/' + unused + '/library', {'visible': True})
        later = self.upload(sid, b'uploaded after preview', temporary='true')
        result = self.api('POST', base + '/library/cleanup', {**options, 'ids': preview['ids']})
        self.assertEqual(set(result['ids']), {raw, linked, broken})
        self.assertEqual(source.read_text(), 'original stays')
        for resource in (visible, active, image, unused, later):
            self.api('GET', base + '/resources/' + resource + '/meta')
        rows = self.api('GET', base + '/resources?include_hidden=true')['items']
        self.assertIn(broken_used, {row['id'] for row in rows})
        self.assertNotIn(broken, {row['id'] for row in rows})
        self.assertFalse((directory / '.library.json').exists())
        for resource in result['ids']:
            self.assertNotIn(resource, {row['id'] for row in rows})
        self.assertEqual(before, self.api('GET', base + '/history?limit=100'))
        self.assertTrue(any(item['id'] == folder for item in self.api('GET', base + '/resources')['folders']))

    def test_library_cleanup_rechecks_pending_references_and_validates_scope(self):
        sid = self.create()
        other = self.create()
        base = f'/api/sessions/{sid}'
        resource = self.upload(sid, b'referenced after preview', temporary='true')
        foreign = self.upload(other, b'other owner', temporary='true')
        options = {'missing_links': False, 'unused_hidden': True}
        preview = self.api('POST', base + '/library/cleanup', {**options, 'dry_run': True})
        self.assertEqual(preview['ids'], [resource], 'environment examples must not retain ID_0')
        entry = self.api('POST', base + '/messages', {'User': {'content': [{'Text': {'text': resource}}]}}, 201)['entry']
        kept = self.api('POST', base + '/library/cleanup', {**options, 'ids': preview['ids']})
        self.assertEqual(kept['ids'], [])
        self.assertEqual(kept['protected'], 1)
        self.api('DELETE', base + f'/queue/{entry}', expected=204)
        removed = self.api('POST', base + '/library/cleanup', {**options, 'ids': [resource, foreign]})
        self.assertEqual(removed['ids'], [resource])
        self.api('GET', f'/api/sessions/{other}/resources/{foreign}/meta')
        self.api('POST', base + '/library/cleanup', options, auth=False, expected=401)
        self.api('POST', base + '/library/cleanup', {**options, 'ids': ['../escape']}, expected=400)
        self.api('POST', base + '/library/cleanup', {'missing_links': False, 'unused_hidden': False}, expected=400)

    def test_cleanup_waits_for_upload_publication_and_keeps_unfinished_legacy_media(self):
        sid = self.create()
        base = f'/api/sessions/{sid}'
        directory = self.root / 'data/resources' / sid
        options = {'missing_links': True, 'unused_hidden': True}
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        self.addCleanup(connection.close)
        path, headers = paired_operator(base + '/resources?name=upload.txt', {'Authorization': 'Bearer test-secret'})
        connection.putrequest('POST', path)
        for name, value in headers.items():
            connection.putheader(name, value)
        connection.putheader('Transfer-Encoding', 'chunked')
        connection.endheaders()
        connection.send(b'4\r\nkept\r\n')
        deadline = time.monotonic() + 5
        while not list(directory.glob('.*.tmp')) and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(list(directory.glob('.*.tmp')), 'upload is staged but not published')
        self.api('POST', base + '/library/cleanup', options, expected=409)
        pruned = self.api('POST', '/api/storage/prune', {'sessions': [sid]})
        self.assertEqual(pruned['skipped'], [{'id': sid, 'reason': 'uploading'}])
        connection.send(b'0\r\n\r\n')
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        uploaded = json.load(response)['id']
        self.assertTrue(self.api('GET', base + '/resources/' + uploaded + '/meta')['visible'])
        pending = self.upload(sid, b'pending media result', temporary='true')
        jobs = directory / '.media-jobs'
        jobs.mkdir(exist_ok=True)
        job = jobs / 'pending.json'
        timestamps = self.upload(sid, b'pending captions', temporary='true')
        record = {'phase': 'downloading', 'artifacts': [{'id': pending}], 'timestamps': {'id': timestamps}}
        job.write_text(json.dumps(record))
        protected = self.api('POST', base + '/library/cleanup', options)
        self.assertEqual(protected['ids'], [])
        self.assertEqual(protected['protected'], 2)
        job.write_text(json.dumps({**record, 'phase': 'succeeded'}))
        self.assertCountEqual(self.api('POST', base + '/library/cleanup', options)['ids'], [pending, timestamps])

    def test_cleanup_preserves_candidates_when_job_records_are_damaged(self):
        sid = self.create()
        base = f'/api/sessions/{sid}'
        resource = self.upload(sid, b'possibly unfinished media', temporary='true')
        jobs = self.root / 'data/resources' / sid / '.media-jobs'
        jobs.mkdir(exist_ok=True)
        damaged = jobs / 'damaged.json'
        options = {'missing_links': True, 'unused_hidden': True}
        terminal = json.dumps({'phase': 'succeeded', 'artifacts': [{'id': resource}]})
        for reason, record in [('malformed', '{"phase":"downloading","artifacts":['),
                               ('oversized', terminal + ' ' * (2 * 1024 * 1024))]:
            with self.subTest(reason=reason):
                damaged.write_text(record)
                result = self.api('POST', base + '/library/cleanup', options)
                self.assertEqual(result['ids'], [])
                self.assertEqual(result['unreadable_jobs'], 1)
                self.assertEqual(result['protected'], 1)
                self.api('GET', base + '/resources/' + resource + '/meta')
        damaged.unlink()
        self.assertEqual(self.api('POST', base + '/library/cleanup', options)['ids'], [resource])

    def test_cleanup_removes_hidden_ghost_metadata_and_invalidates_same_mtime_catalog(self):
        sid = self.create()
        base = f'/api/sessions/{sid}'
        directory = self.root / 'data/resources' / sid
        visible = self.upload(sid, b'visible ghost')
        ghost = self.upload(sid, b'hidden ghost', temporary='true')
        removed = self.upload(sid, b'hidden bytes', temporary='true')
        for resource in (visible, ghost):
            (directory / resource).unlink()
            self.assertFalse((directory / (resource + '.json')).exists())
        self.api('GET', base + '/resources?include_hidden=true')
        stamp = directory.stat()
        result = self.api('POST', base + '/library/cleanup', {'missing_links': False, 'unused_hidden': True})
        self.assertEqual(set(result['ids']), {ghost, removed})
        self.assertEqual(result['unused_hidden'], 1)
        self.assertEqual(result['stale_entries'], 1)
        self.assertEqual(result['protected'], 0)
        os.utime(directory, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        page = self.api('GET', base + '/resources?include_hidden=true')
        self.assertEqual(page['total'], 1)
        self.assertEqual(page['items'][0]['id'], visible)
        self.assertFalse(page['items'][0]['available'], 'visible membership survives missing file and reports unavailable')
        self.assertFalse((directory / '.library.json').exists())
        # Upload and direct deletion also update immediately even when filesystem ticks coincide.
        added = self.upload(sid, b'new after empty scan')
        os.utime(directory, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(self.api('GET', base + '/resources')['total'], 2)
        self.api('DELETE', base + '/resources/' + added)
        os.utime(directory, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(self.api('GET', base + '/resources')['total'], 1)
        self.api('DELETE', base + '/resources/' + visible)
        self.assertEqual(self.api('GET', base + '/resources')['total'], 0)

    def test_data_cleanup_keeps_hidden_files_with_unreadable_job_ownership(self):
        sid = self.create()
        base = f'/api/sessions/{sid}'
        resource = self.upload(sid, b'job may still own this', temporary='true')
        self.api('POST', base + '/messages', {'User': {'content': [{'Text': {'text': resource + ' ' + 'f' * 64}}]}}, 201)
        self.api('POST', base + '/run', expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.api('POST', base + '/context/clear')
        jobs = self.root / 'data/resources' / sid / '.media-jobs'
        jobs.mkdir(exist_ok=True)
        (jobs / 'damaged.json').write_text('{')
        complete = jobs / 'complete.json'
        complete.write_text(json.dumps({'id': 'f' * 64, 'phase': 'succeeded', 'artifacts': []}))
        preview = self.api('POST', '/api/storage/prune', {'sessions': [sid], 'dry_run': True})
        self.assertEqual(preview['unreadable_jobs'], 1)
        self.assertEqual(preview['files'], 0)
        result = self.api('POST', '/api/storage/prune', {'sessions': [sid]})
        self.assertEqual(result['files'], 0)
        self.assertEqual(result['unreadable_jobs'], 1)
        self.assertEqual(result['sessions'][0]['unreadable_jobs'], 1)
        self.assertTrue(complete.exists(), 'retain readable job records while another job is damaged')
        self.api('GET', base + '/resources/' + resource + '/meta')

    def test_history_cleanup_protects_timestamps_owned_by_a_retained_job(self):
        sid = self.create()
        base = f'/api/sessions/{sid}'
        captions = self.upload(sid, b'generated captions', temporary='true')
        unused = self.upload(sid, b'unused output', temporary='true')
        self.api('POST', base + '/messages', {'User': {'content': [{'Text': {'text': captions + ' ' + unused}}]}}, 201)
        self.api('POST', base + '/run', expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.api('POST', base + '/context/clear')
        jobs = self.root / 'data/resources' / sid / '.media-jobs'
        jobs.mkdir(exist_ok=True)
        (jobs / 'retained.json').write_text(json.dumps({
            'id': 'a' * 64, 'phase': 'succeeded', 'artifacts': [], 'timestamps': {'id': captions},
        }))
        result = self.api('POST', '/api/storage/prune', {'sessions': [sid]})
        self.assertEqual(result['files'], 1)
        self.api('GET', base + '/resources/' + captions + '/meta')
        self.api('GET', base + '/resources/' + unused + '/meta', expected=404)

    def test_data_history_cleanup_preserves_visible_links_and_removes_hidden_descriptors(self):
        sid = self.create()
        base = f'/api/sessions/{sid}'
        directory = self.root / 'data/resources' / sid
        ids = []
        sources = []
        for name, temporary in [('visible.txt', False), ('hidden.txt', True), ('missing.txt', False)]:
            source = self.root / name
            source.write_text(name)
            sources.append(source)
            ids.append(self.api('POST', base + '/resources/link', {'path': str(source), 'temporary': temporary})['id'])
        self.api('POST', base + '/messages', {'User': {'content': [{'Text': {'text': ' '.join(ids)}}]}}, 201)
        self.api('POST', base + '/run', expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.api('POST', base + '/context/clear')
        sources[2].unlink()
        preview = self.api('POST', '/api/storage/prune', {'sessions': [sid], 'dry_run': True})
        self.assertEqual(preview['files'], 1)
        result = self.api('POST', '/api/storage/prune', {'sessions': [sid]})
        self.assertEqual(result['files'], 1)
        self.assertFalse((directory / (ids[0] + '.json')).exists())
        self.assertFalse((directory / (ids[1] + '.json')).exists())
        self.assertFalse((directory / (ids[2] + '.json')).exists())
        self.assertEqual(sources[1].read_text(), 'hidden.txt')
        self.assertEqual({row['id'] for row in self.api('GET', base + '/resources?include_hidden=true')['items']}, {ids[0], ids[2]})

    def test_temporary_local_link_and_external_file_survive_deletion(self):
        h = self; sid = h.create(); route = f'/api/sessions/{sid}/resources'
        file = h.root / '引用 [中文].txt'; file.write_text('original')
        linked = h.api('POST', route + '/link', {'path': str(file), 'temporary': True})
        self.assertEqual(h.api('GET', route)['total'], 0)
        self.assertEqual(h.api('GET', route + '?include_hidden=true')['total'], 1)
        self.assertFalse(h.api('GET', route + '/' + linked['id'] + '/meta')['visible'])
        h.api('PATCH', route + '/' + linked['id'] + '/library', {'pinned': True})
        # An unavailable link can still be hidden/deleted without trying to read its source.
        file.unlink()
        self.assertFalse(h.api('GET', route)['items'][0]['available'])
        h.api('DELETE', route + '/' + linked['id'])
        file.write_text('restored')
        linked = h.api('POST', route + '/link', {'path': str(file)})
        h.api('DELETE', route + '/' + linked['id'])
        self.assertEqual(file.read_text(), 'restored')

    def test_image_dependencies_are_protected_until_context_is_cleared(self):
        h = self; sid = h.create(); route = f'/api/sessions/{sid}'
        image = self.upload(sid, PNG)
        message = {'User': {'content': [{'ImageRef': {'mime_type': 'image/png', 'resource_id': image, 'byte_count': len(PNG)}}]}}
        queued = h.api('POST', route + '/messages', message, 201)['entry']
        h.api('DELETE', route + '/resources/' + image, expected=409)
        h.api('PATCH', route + '/resources/' + image + '/library', {'visible': False})
        h.api('DELETE', route + f'/queue/{queued}', expected=204)
        h.api('DELETE', route + '/resources/' + image)
        self.upload(sid, PNG)
        h.api('POST', route + '/messages', message, 201)
        h.api('POST', route + '/run', expected=202)
        h.wait_finished(sid, drain_queue=True)
        h.api('DELETE', route + '/resources/' + image, expected=409)
        h.stop(); h.start()
        h.api('DELETE', route + '/resources/' + image, expected=409)
        h.api('POST', route + '/context/clear')
        h.api('DELETE', route + '/resources/' + image)

    def test_resource_command_copies_links_mentions_and_organizes(self):
        h = self; sid = h.create(model='run-command', shell=True)
        route = f'/api/sessions/{sid}/resources'
        file = h.root / '中文 image [a].txt'; file.write_text('resource command source')
        def command(text):
            code, output = h.run_command(sid, 'wish library ' + text)
            self.assertEqual(code, 0, output)
            return json.loads(output)
        schema = command('--schema')
        self.assertIn('mention', schema['input_schema']['properties']['action']['enum'])
        mention = command('mention ' + shlex.quote(file.name) + ' --page 3 --time 12.5 --label "File [one]"')
        self.assertEqual(mention['mention']['page'], 3)
        self.assertEqual(mention['mention']['time'], 12.5)
        self.assertIn('wish://resource/', mention['markdown'])
        self.assertIn('File \\[one\\]', mention['markdown'])
        self.assertEqual(h.api('GET', route)['total'], 0)
        linked = mention['mention']['id']
        command('pin ' + linked)
        self.assertTrue(h.api('GET', route)['items'][0]['pinned'])
        command('hide ' + linked)
        self.assertEqual(h.api('GET', route)['total'], 0)
        copied = command('add ' + shlex.quote(file.name))['id']
        self.assertNotEqual(copied, linked)
        self.assertEqual(h.api('GET', route)['items'][0]['id'], h.api('GET', f'/api/sessions/{sid}/environment')[copied.removeprefix('$')])
        command('delete ' + copied)
        command('delete ' + linked)
        self.assertTrue(file.exists())
        self.assertEqual(h.api('GET', route + '?include_hidden=true')['total'], 0)

    def test_legacy_user_attachments_and_links_exclude_reply_crops(self):
        h = self; sid = h.create(); route = f'/api/sessions/{sid}'
        original = self.upload(sid, b'original file', name='old.txt')
        crop = self.upload(sid, PNG, temporary='true', name='crop.png')
        ref = {
            'id': 'c' * 64, 'session': sid, 'source': f'resource_{original}',
            'label': 'crop.png', 'text': '', 'imageId': crop,
            'region': {'x': 0, 'y': 0, 'width': 10, 'height': 10, 'sourceWidth': 160, 'sourceHeight': 120, 'unit': 'px'},
        }
        h.api('POST', route + '/input', {
            'text': f'check <file-{original}> <reply-{ref["id"]}>',
            'attachments': [
                {'id': original, 'kind': 'file', 'name': 'old.txt', 'placeholder': f'<file-{original}>'},
            ],
            'references': [ref],
        }, 202)
        h.wait_finished(sid, drain_queue=True)
        file = h.root / 'old link.txt'; file.write_text('link')
        link = h.api('POST', route + '/resources/link', {'path': str(file)})['id']
        h.stop()
        self.assertFalse((h.root / 'data/resources' / sid / '.library.json').exists())
        h.start()
        items = h.api('GET', route + '/resources')['items']
        self.assertEqual({x['id'] for x in items}, {original, link})
        self.assertEqual(next(x for x in items if x['id'] == original)['name'], 'old.txt')

    def test_website_lives_only_in_sqlite_and_mentions_url_to_model(self):
        h = self; sid = h.create(); route = f'/api/sessions/{sid}'
        site = h.api('POST', route + '/websites', {'url': 'http://127.0.0.1:5173/dashboard', 'name': 'Dashboard'})
        directory = h.root / 'data/resources' / sid
        self.assertFalse((directory / site['id']).exists())
        self.assertFalse((directory / (site['id'] + '.json')).exists())
        self.assertEqual(site['url'], 'http://127.0.0.1:5173/dashboard')
        placeholder = f"<file-{site['id']}>"
        h.api('POST', route + '/input', {
            'text': f'Inspect {placeholder}',
            'attachments': [{'id': site['id'], 'kind': 'file', 'name': 'Dashboard', 'placeholder': placeholder}],
        }, 202)
        h.wait_finished(sid, drain_queue=True)
        texts = [row[1] for row in h.history_texts(sid, 'User')]
        self.assertTrue(any('[Website $WISH_RESOURCE_ID_' in t and 'http://127.0.0.1:5173/dashboard' in t for t in texts), texts)

    def test_missing_disk_image_degrades_gracefully_during_model_run(self):
        h = self; sid = h.create(); route = f'/api/sessions/{sid}'
        image = self.upload(sid, PNG)
        h.api('POST', route + '/messages', {'User': {'content': [
            {'Text': {'text': 'describe image'}},
            {'ImageRef': {'mime_type': 'image/png', 'resource_id': image, 'byte_count': len(PNG)}},
        ]}}, 201)
        (h.root / 'data/resources' / sid / image).unlink()
        self.assertFalse(h.api('GET', route + '/resources')['items'][0]['available'])
        h.api('POST', route + '/run', expected=202)
        h.wait_finished(sid, drain_queue=True)
        self.assertEqual(h.api('GET', route)['status']['phase'], 'Idle')
