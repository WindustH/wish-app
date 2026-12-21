"""Intrinsic image dimensions are part of the existing thumbnail response."""
import json
import struct
import urllib.request
import zlib

from wish_test.library import pdf_bytes
from wish_test.server import ServerTestCase


AUTH = {'Authorization': 'Bearer test-secret', 'X-Wish-Api-Contract': '6'}
ORIGIN = {'Origin': 'http://example.test'}
SIZE_HEADERS = {'x-wish-image-width', 'x-wish-image-height'}


def png(width, height, orientation=1):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))

    # The eXIf chunk contains a little-endian TIFF IFD with a single Orientation tag.
    exif = b'II' + struct.pack('<HIHHHIHHI', 42, 8, 1, 0x112, 3, 1, orientation, 0, 0)
    rgb = (b'\x00' + b'\xcc\x88\x44' * width) * height
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'eXIf', exif) + chunk(b'IDAT', zlib.compress(rgb)) + chunk(b'IEND', b''))


class ImagePreviewDimensionsTests(ServerTestCase):
    def api(self, method, path, body=None, expected=200, auth=True):
        status, _, value = self.exchange(method, path, AUTH if auth else {}, body)
        self.assertEqual(status, expected, value)
        return json.loads(value) if value else None

    def upload(self, session, data):
        path = f'/api/sessions/{session}/resources'
        request = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}',
                                        data=data, method='POST', headers=AUTH)
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5) as response:
            return f"{path}/{json.load(response)['id']}"

    def test_oriented_original_dimensions_on_cold_and_cached_thumbnails(self):
        source = self.upload(self.create(), png(960, 480, orientation=6))
        path = source + '/image?width=384'
        auth = {**AUTH, **ORIGIN}
        original_body = None
        etag = None
        for _ in range(2):
            status, headers, body = self.exchange('GET', path, auth)
            self.assertEqual(status, 200, body if status != 200 else '')
            self.assertEqual(headers['content-type'], 'image/webp')
            self.assertEqual(headers['cache-control'], 'private, no-cache')
            self.assertEqual((headers.get('x-wish-image-width'), headers.get('x-wish-image-height')),
                             ('480', '960'))
            self.assertEqual(headers['access-control-allow-origin'], '*')
            exposed = {value.strip().lower() for value in headers['access-control-expose-headers'].split(',')}
            self.assertEqual(exposed, SIZE_HEADERS)
            self.assertEqual(body[:4], b'RIFF')
            self.assertEqual(body[8:16], b'WEBPVP8L')
            packed = int.from_bytes(body[21:25], 'little')
            self.assertEqual(((packed & 0x3fff) + 1, ((packed >> 14) & 0x3fff) + 1), (192, 384))
            if etag is not None:
                self.assertEqual((headers['etag'], body), (etag, original_body))
            etag, original_body = headers['etag'], body

        # Other renditions keep the same intrinsic size but a distinct cache validator.
        status, headers, _ = self.exchange('GET', source + '/image?width=768', AUTH)
        self.assertEqual(status, 200)
        self.assertEqual((headers['x-wish-image-width'], headers['x-wish-image-height']), ('480', '960'))
        self.assertNotEqual(headers['etag'], etag)
        self.assertNotIn('access-control-expose-headers', headers)
        self.assertEqual(self.upstream.requests, [])

    def test_conditions_and_failures_keep_the_existing_protocol(self):
        owner = self.create()
        path = self.upload(owner, png(16, 9)) + '/image?width=384'
        status, headers, _ = self.exchange('GET', path, AUTH)
        self.assertEqual(status, 200)
        self.assertEqual((headers.get('x-wish-image-width'), headers.get('x-wish-image-height')), ('16', '9'))
        etag = headers['etag']
        self.stop()
        self.start()
        for condition in (etag, 'W/' + etag, '*'):
            status, headers, data = self.exchange('GET', path, {**AUTH, **ORIGIN, 'If-None-Match': condition})
            self.assertEqual((status, data, headers['etag']), (304, b'', etag))
            self.assertFalse(SIZE_HEADERS & headers.keys())

        original = self.upload(owner, b'\x89PNG\r\n\x1a\ninvalid image fixture')
        corrupt = original + '/image?width=384'
        # The conditional fast path cannot depend on decoding a source.
        self.assertEqual(self.exchange('GET', corrupt, {**AUTH, 'If-None-Match': '*'})[::2], (304, b''))
        for route, auth, expected in (
                (corrupt, {**AUTH, **ORIGIN}, 400),
                (path.replace('width=384', 'width=400'), AUTH, 400),
                (path, ORIGIN, 401),
                (path.replace(owner, self.create()), AUTH, 404)):
            status, headers, data = self.exchange('GET', route, auth)
            self.assertEqual(status, expected, data)
            self.assertIn('error', json.loads(data))
            self.assertFalse(SIZE_HEADERS & headers.keys())
            self.assertNotIn('access-control-expose-headers', headers)
        self.assertEqual(self.upstream.requests, [])

    def test_pdf_cache_and_tokenless_cors_are_unchanged(self):
        owner = self.create()
        pdf = self.upload(owner, pdf_bytes()) + '/pdf'
        for route, content_type in ((pdf, 'application/json'), (pdf + '/page?page=1', 'application/pdf')):
            first = self.exchange('GET', route, {**AUTH, **ORIGIN})
            warm_status, warm_headers, warm_data = self.exchange('GET', route, {**AUTH, **ORIGIN})
            status, headers, data = first
            self.assertEqual((warm_status, warm_headers['etag'], warm_data), (status, headers['etag'], data))
            self.assertEqual(status, 200, data if status != 200 else '')
            self.assertIn(content_type, headers['content-type'])
            self.assertFalse(SIZE_HEADERS & headers.keys())
            self.assertNotIn('access-control-expose-headers', headers)

        path = self.upload(owner, png(8, 4)) + '/image?width=384'
        self.without_token()
        status, headers, data = self.exchange('GET', path, {**ORIGIN, 'X-Wish-Api-Contract': '6'})
        self.assertEqual(status, 200, data if status != 200 else '')
        self.assertEqual((headers.get('x-wish-image-width'), headers.get('x-wish-image-height')), ('8', '4'))
        self.assertNotIn('access-control-allow-origin', headers)
        self.assertNotIn('access-control-expose-headers', headers)
