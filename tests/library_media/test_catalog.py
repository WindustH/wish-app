import hashlib
import json
import io
import struct
import zlib
import os
from pathlib import Path
import unittest
import wave

from wish_test.library import pdf_bytes

from wish_test.library import LibraryTestCase

class WishLibraryTests(LibraryTestCase):
    def test_ebml_container_types(self):
        h = self
        session = h.create()
        for document_type, expected in [(b'webm', 'video/webm'), (b'matroska', 'video/x-matroska'), (b'other', 'application/octet-stream')]:
            header = bytes.fromhex('4286 81 01 4282') + bytes([0x80 + len(document_type)]) + document_type
            data = bytes.fromhex('1a45dfa3') + bytes([0x80 + len(header)]) + header
            resource = self.upload(session, data)
            catalog = h.api('GET', f'/api/sessions/{session}/resources')
            self.assertEqual(next(item for item in catalog['items'] if item['id'] == resource)['mime_type'], expected)
        for suffix in [b'', b'\x00', b'\xff', b'\x81\x42']:
            resource = self.upload(session, bytes.fromhex('1a45dfa3') + suffix)
            catalog = h.api('GET', f'/api/sessions/{session}/resources')
            self.assertEqual(next(item for item in catalog['items'] if item['id'] == resource)['mime_type'], 'application/octet-stream')

    def test_catalog_pages_isolates_owners_and_includes_images_without_sidecars(self):
        h = self
        session, other = h.create(), h.create()
        path = f'/api/sessions/{session}/resources'
        self.assertEqual(h.api('GET', path), {'items': [], 'next': None, 'total': 0, 'folders': []})
        pdf = pdf_bytes()
        ids = [self.upload(session, pdf), self.upload(session, '中文 text'.encode()), self.upload(session, b'\0\1\2')]
        self.upload(other, b'belongs elsewhere')
        directory = h.root / 'data/resources' / session
        png = b'\x89PNG\r\n\x1a\nmodel image'
        import urllib.request
        req = h.operator_request('POST', f'/api/sessions/{session}/resources?temporary=true', png, {'Authorization': 'Bearer test-secret'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as resp:
            image_id = json.load(resp)['id']
        (directory / '.unfinished.part').write_bytes(b'unpublished')
        (directory / ('f' * 64 + '.json')).write_text('{}')
        (directory / ('e' * 64)).mkdir()
        (directory / ('d' * 64)).symlink_to(h.config)
        self.assertFalse((directory / (image_id + '.json')).exists())
        items, start = [], 0
        while True:
            page = h.api('GET', path + f'?start={start}&limit=2&include_hidden=true')
            self.assertEqual(page['total'], 4)
            self.assertLessEqual(len(page['items']), 2)
            items += page['items']
            if page['next'] is None: break
            start = page['next']
        by_id = {item['id']: item for item in items}
        self.assertEqual(set(by_id), {*ids, image_id})
        self.assertEqual(by_id[ids[0]]['mime_type'], 'application/pdf')
        self.assertEqual(by_id[ids[1]]['mime_type'], 'text/plain')
        self.assertEqual(by_id[ids[2]]['mime_type'], 'application/octet-stream')
        self.assertEqual(by_id[image_id]['mime_type'], 'image/png')
        self.assertFalse(by_id[image_id]['visible'])
        self.assertEqual({item['id'] for item in h.api('GET', path)['items']}, set(ids))
        self.assertTrue(all(set(item) >= {'id', 'mime_type', 'byte_count', 'modified_at'} for item in items))
        h.api('GET', path + '?limit=0', expected=400)
        h.api('GET', path + '?limit=201', expected=400)
        h.api('GET', path, expected=401, auth=False)
        h.api('GET', '/api/sessions/not-a-session/resources', expected=404)
        status, headers, body = h.exchange('GET', path + '/' + ids[0],
            {'Authorization': 'Bearer test-secret', 'Range': 'bytes=0-7'})
        self.assertEqual((status, body), (206, pdf[:8]))
        self.assertEqual(headers['content-type'], 'application/pdf')

    def test_directory_browser_lists_files_only_when_requested(self):
        from urllib.parse import quote
        h = self
        root = h.root / 'browse files'
        root.mkdir()
        (root / 'folder').mkdir()
        (root / 'z.txt').write_text('z')
        (root / '.hidden').write_text('hidden')
        (root / 'a file.pdf').write_bytes(pdf_bytes())
        (root / 'linked.txt').symlink_to(root / 'z.txt')
        (root / 'broken').symlink_to(root / 'missing')
        if hasattr(os, 'mkfifo'):
            os.mkfifo(root / 'pipe')
        route = '/api/directories?path=' + quote(str(root), safe='')
        ordinary = h.api('GET', route)
        self.assertEqual(ordinary['directories'], ['folder'])
        self.assertNotIn('files', ordinary)
        listing = h.api('GET', route + '&include_files=true')
        self.assertEqual(listing['directories'], ['folder'])
        self.assertEqual(listing['files'], ['.hidden', 'a file.pdf', 'linked.txt', 'z.txt'])
        h.api('GET', route + '&include_files=true', auth=False, expected=401)
        h.api('GET', '/api/directories?path=relative&include_files=true', expected=400)

    def test_bounded_webp_previews(self):
        h = self
        session, other = h.create(), h.create()
        def chunk(kind, data):
            return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
        h.stop()
        h.start(extra_env={'PATH': '/no-preview-renderers'})
        png = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 2400, 1600, 8, 2, 0, 0, 0))
        png += chunk(b'IDAT', zlib.compress((b'\x00' + b'\xCC\x88\x44' * 2400) * 1600)) + chunk(b'IEND', b'')
        resource = self.upload(session, png)
        path = f'/api/sessions/{session}/resources/{resource}/image'
        auth = {'Authorization': 'Bearer test-secret'}
        for width in [384, 768, 1536]:
            status, headers, body = h.exchange('GET', path + f'?width={width}', auth)
            self.assertEqual(status, 200)
            self.assertEqual(headers['content-type'], 'image/webp')
            self.assertEqual(body[8:12], b'WEBP')
            self.assertEqual(body[12:16], b'VP8L')
            dimensions = int.from_bytes(body[21:25], 'little')
            size = f'{(dimensions & 0x3fff) + 1} {((dimensions >> 14) & 0x3fff) + 1}'
            w, height = map(int, size.split())
            self.assertEqual(w, width)
            self.assertLessEqual(height, width)
            status, _, cached = h.exchange('GET', path + f'?width={width}', {**auth, 'If-None-Match': headers['etag']})
            self.assertEqual((status, cached), (304, b''))
        h.api('GET', path + '?width=400', expected=400)
        h.api('GET', path + '?width=384', auth=False, expected=401)
        h.api('GET', path.replace(session, other) + '?width=384', expected=404)
        self.assertEqual(h.exchange('GET', path.removesuffix('/image'), auth)[2], png)
        linked = h.root / 'image[brackets].png'
        linked.write_bytes(png)
        linked_resource = h.api('POST', f'/api/sessions/{session}/resources/link', {'path': str(linked)})
        self.assertEqual(h.exchange('GET', f'/api/sessions/{session}/resources/{linked_resource["id"]}/image?width=384', auth)[0], 200)
        # Cold cache and no converter available: matching validators must never render.
        h.stop()
        h.start(extra_env={'PATH': '/no-preview-renderers'})
        for condition in [headers['etag'], 'W/' + headers['etag'], '"unrelated", W/' + headers['etag'], '*']:
            self.assertEqual(h.exchange('GET', path + '?width=1536', {**auth, 'If-None-Match': condition})[::2], (304, b''))
        self.assertEqual(h.exchange('GET', path + '?width=1536', {'If-None-Match': '*'})[0], 401)

    def test_bmp_and_tiff_previews(self):
        h = self
        session = h.create()
        # One red pixel: 24-bit BMP and uncompressed RGB little-endian TIFF.
        bmp = b'BM' + struct.pack('<IHHI', 58, 0, 0, 54)
        bmp += struct.pack('<IiiHHIIiiII', 40, 1, 1, 1, 24, 0, 4, 0, 0, 0, 0) + b'\x00\x00\xff\x00'
        entries = [(256, 4, 1, 1), (257, 4, 1, 1), (258, 3, 3, 134),
                   (259, 3, 1, 1), (262, 3, 1, 2), (273, 4, 1, 140),
                   (277, 3, 1, 3), (278, 4, 1, 1), (279, 4, 1, 3), (284, 3, 1, 1)]
        tiff = b'II' + struct.pack('<HIH', 42, 8, len(entries))
        tiff += b''.join(struct.pack('<HHII', *entry) for entry in entries)
        tiff += struct.pack('<IHHH', 0, 8, 8, 8) + b'\xff\x00\x00'
        for data, mime in [(bmp, 'image/bmp'), (tiff, 'image/tiff')]:
            with self.subTest(mime=mime):
                resource = self.upload(session, data)
                path = f'/api/sessions/{session}/resources/{resource}'
                self.assertEqual(h.api('GET', path + '/meta')['mime_type'], mime)
                status, headers, body = h.exchange('GET', path + '/image?width=384',
                    {'Authorization': 'Bearer test-secret'})
                self.assertEqual(status, 200)
                self.assertEqual(headers['content-type'], 'image/webp')
                self.assertEqual(body[8:12], b'WEBP')

    def test_server_pdf_pages_and_bookmarks(self):
        h = self
        session, other = h.create(), h.create()
        source = h.root / 'server book.pdf'
        source.write_bytes(pdf_bytes(8 * 1024 * 1024))
        resource = h.api('POST', f'/api/sessions/{session}/resources/link', {'path': str(source)})
        path = f'/api/sessions/{session}/resources/{resource["id"]}/pdf'
        h.stop()
        h.start(extra_env={'PATH': '/no-preview-renderers'})
        info = h.api('GET', path)
        self.assertEqual(info['pages'], 2)
        self.assertEqual([row['page'] for row in info['bookmarks']], [2, 1])
        self.assertEqual([row['depth'] for row in info['bookmarks']], [0, 1])
        auth = {'Authorization': 'Bearer test-secret'}
        status, headers, body = h.exchange('GET', path + '/page?page=1', auth)
        self.assertEqual(status, 200)
        self.assertEqual(headers['content-type'], 'application/pdf')
        self.assertTrue(body.startswith(b'%PDF-'))
        self.assertLess(len(body), 100_000)
        self.assertIn(b'Native page 1', body)
        self.assertNotIn(b'Native page 2', body)
        status, _, body = h.exchange('GET', path + '/page?page=1', {**auth, 'If-None-Match': headers['etag']})
        self.assertEqual((status, body), (304, b''))
        self.assertEqual(h.exchange('GET', path + '/page?page=1', {**auth, 'If-None-Match': '"other", W/' + headers['etag']})[0], 304)
        h.api('GET', path, auth=False, expected=401)
        h.api('GET', path.replace(session, other), expected=404)
        h.api('GET', path + '/page?page=0', expected=400)
        h.api('GET', path + '/page?page=3', expected=400)
        source.write_bytes(pdf_bytes())
        updated = h.api('GET', path)
        self.assertNotEqual(updated['version'], info['version'])

    def test_native_page_inheritance_and_unused_shared_scan_images(self):
        h = self
        session = h.create()
        original = pdf_bytes(inherited=True)
        resource = self.upload(session, original)
        h.stop()
        h.start(extra_env={'PATH': '/no-preview-renderers'})
        route = f'/api/sessions/{session}/resources/{resource}/pdf/page?page=1'
        status, headers, body = h.exchange('GET', route, {'Authorization': 'Bearer test-secret'})
        self.assertEqual((status, headers['content-type']), (200, 'application/pdf'))
        self.assertLess(len(body), 10_000)
        for token in [b'/Rotate 90', b'/CropBox', b'/MediaBox', b'/Helvetica', b'Inherited text', b'/Small']:
            self.assertIn(token, body)
        self.assertNotIn(b'/Unused', body)
        self.assertNotIn(b'Native page 2', body)

    @unittest.skipUnless(os.environ.get('WISH_PDF_SAMPLE'), 'optional real local PDF')
    def test_real_pdf_server_preview(self):
        h = self
        source = Path(os.environ['WISH_PDF_SAMPLE'])
        session = h.create()
        resource = h.api('POST', f'/api/sessions/{session}/resources/link', {'path': str(source)})
        path = f'/api/sessions/{session}/resources/{resource["id"]}/pdf'
        info = h.api('GET', path)
        self.assertGreater(info['pages'], 0)
        status, _, body = h.exchange('GET', path + '/page?page=1', {'Authorization': 'Bearer test-secret'})
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b'%PDF-'))
        print(json.dumps({'source_bytes': source.stat().st_size, 'pages': info['pages'], 'preview_bytes': len(body)}))

    def test_media_sniff_agrees_for_upload_link_and_download(self):
        from wish_test.media import WAV, MP4
        sid = self.create()
        route = f'/api/sessions/{sid}/resources'
        for expected, data in [('audio/wav', WAV), ('video/mp4', MP4)]:
            with self.subTest(mime=expected):
                stored = self.upload(sid, data)
                source = self.root / (stored + '.bin')
                source.write_bytes(data)
                link = self.api('POST', route + '/link', {'path':str(source)})
                self.assertEqual(link['mime_type'], expected)
                items = {row['id']:row for row in self.api('GET', route)['items']}
                for artifact in (stored, link['id']):
                    self.assertEqual(items[artifact]['mime_type'], expected)
                    status, headers, payload = self.exchange('GET', route + '/' + artifact,
                        {'Authorization':'Bearer test-secret','Range':'bytes=0-11'})
                    self.assertEqual((status,headers['content-type'],payload),(206,expected,data[:12]))

    def test_media_ranges_and_cache_validation(self):
        h = self
        session = h.create()
        audio = io.BytesIO()
        with wave.open(audio, 'wb') as output:
            output.setnchannels(1)
            output.setsampwidth(1)
            output.setframerate(8000)
            output.writeframes(b'\x80' * (2 * 1024 * 1024))
        data = audio.getvalue()
        resource = self.upload(session, data)
        grant = h.api('POST', f'/api/sessions/{session}/resources/{resource}/playback', {})
        path = '/api' + grant['path']
        status, headers, body = h.exchange('GET', path, {'Range': 'bytes=0-1023'})
        self.assertEqual((status, body), (206, data[:1024]))
        self.assertEqual(headers['accept-ranges'], 'bytes')
        self.assertEqual(headers['cache-control'], 'private, no-cache')
        status, _, body = h.exchange('GET', path, {'Range': 'bytes=65536-66559', 'If-Range': headers['etag']})
        self.assertEqual((status, body), (206, data[65536:66560]))
        status, _, body = h.exchange('GET', path, {'If-None-Match': headers['etag']})
        self.assertEqual((status, body), (304, b''))

    def test_linked_files_are_not_copied_and_track_changes(self):
        h = self
        session, other = h.create(), h.create()
        path = f'/api/sessions/{session}/resources'
        source = h.root / 'scanned book.pdf'
        source.write_bytes(pdf_bytes())
        resource = h.api('POST', path + '/link', {'path': str(source)})
        self.assertTrue(resource['linked'])
        self.assertEqual(resource['path'], str(source))
        directory = h.root / 'data/resources' / session
        self.assertFalse((directory / resource['id']).exists())
        self.assertFalse((directory / (resource['id'] + '.json')).exists())
        self.assertEqual(h.api('POST', path + '/link', {'path': str(source)})['id'], resource['id'])
        item = h.api('GET', path)['items'][0]
        self.assertEqual(item['name'], source.name)
        self.assertTrue(item['linked'] and item['available'])
        headers = {'Authorization': 'Bearer test-secret', 'Range': 'bytes=0-7'}
        status, first_headers, body = h.exchange('GET', path + '/' + resource['id'], headers)
        self.assertEqual((status, body), (206, b'%PDF-1.4'))
        self.assertEqual(first_headers['cache-control'], 'private, no-cache')
        original_version = h.api('GET', path + '/' + resource['id'] + '/meta')['version']
        self.assertEqual(original_version, first_headers['etag'])
        original_grant = h.api('POST', path + '/' + resource['id'] + '/playback', {})['path']
        conditional = {**headers, 'If-None-Match': first_headers['etag']}
        status, _, body = h.exchange('GET', path + '/' + resource['id'], conditional)
        self.assertEqual((status, body), (304, b''))
        self.assertEqual(h.exchange('GET', path + '/' + resource['id'], {'If-None-Match': first_headers['etag']})[0], 401)
        source.write_bytes(b'%PDF-1.7 changed file')
        status, _, body = h.exchange('GET', path + '/' + resource['id'], conditional)
        self.assertEqual((status, body), (206, b'%PDF-1.7'))
        status, next_headers, body = h.exchange('GET', path + '/' + resource['id'], headers)
        self.assertEqual((status, body), (206, b'%PDF-1.7'))
        self.assertNotEqual(first_headers['etag'], next_headers['etag'])
        self.assertEqual(h.api('GET', path + '/' + resource['id'] + '/meta')['byte_count'], source.stat().st_size)
        updated_version = h.api('GET', path + '/' + resource['id'] + '/meta')['version']
        self.assertNotEqual(original_version, updated_version)
        self.assertEqual(updated_version, next_headers['etag'])
        changed_grant = h.api('POST', path + '/' + resource['id'] + '/playback', {})['path']
        self.assertNotEqual(original_grant, changed_grant, 'changed media gets a fresh resource URL')
        self.assertEqual(h.exchange('GET', '/api' + changed_grant, {'Range': 'bytes=0-7'})[::2], (206, b'%PDF-1.7'))
        version = changed_grant.split('&v=')[1].split('&')[0]
        tampered = changed_grant.replace('&v=' + version, '&v=' + ('0' if version[0] != '0' else '1') + version[1:])
        self.assertEqual(h.exchange('GET', '/api' + tampered)[0], 401, 'version is authenticated with the grant')
        before = source.stat()
        source.write_bytes(b'%PDF-1.8 changed file')
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))
        self.assertEqual(before.st_size, source.stat().st_size)
        self.assertNotEqual(updated_version, h.api('GET', path + '/' + resource['id'] + '/meta')['version'])
        h.api('GET', f'/api/sessions/{other}/resources/' + resource['id'], expected=404)
        h.api('POST', path + '/link', {'path': 'relative.pdf'}, expected=400)
        h.api('POST', path + '/link', {'path': str(h.root)}, expected=400)
        h.api('POST', path + '/link', {'path': str(source)}, expected=401, auth=False)
        h.api('POST', f'/api/sessions/{other}/resources/link', {'path': str(source)})
        h.api('DELETE', f'/api/sessions/{other}', expected=204)
        self.assertTrue(source.exists(), 'deleting a session must preserve the linked source')
        source.unlink()
        self.assertFalse(h.api('GET', path)['items'][0]['available'])
        h.api('GET', path + '/' + resource['id'], expected=404)
        self.assertFalse((directory / resource['id']).exists())

    def test_upload_larger_than_old_limit_streams_into_library_and_draft(self):
        import http.client
        import uuid
        h = self
        session = h.create()
        block = b'%PDF-1.4' + b'x' * (1024 * 1024 - 8)
        size = len(block) * 33
        digest = hashlib.sha256(block * 33).hexdigest()
        for route, owner in [(f'/api/sessions/{session}/resources', session),
                             ('/api/session-drafts/{}/resources', str(uuid.uuid4()))]:
            route = route.format(owner)
            connection = http.client.HTTPConnection('127.0.0.1', h.port, timeout=30)
            connection.request('POST', route, body=iter([block] * 33),
                               headers={'Authorization': 'Bearer test-secret', 'Content-Type': 'application/octet-stream', 'X-Wish-API-Contract': '6'}, encode_chunked=True)
            response = connection.getresponse()
            data = json.loads(response.read())
            self.assertEqual(response.status, 200, data)
            self.assertEqual((data['id'], data['byte_count']), (digest, size))
            self.assertEqual((h.root / 'data/resources' / owner / digest).stat().st_size, size)
            self.assertFalse(list((h.root / 'data/resources' / owner).glob('.*.tmp')))
            connection.close()
