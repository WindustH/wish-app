"""Website preview resource typing, upstream headers and revocation of active streams."""
import base64
import hashlib
import http.client
import json
import socket
from http.server import BaseHTTPRequestHandler
from wish_test.server import ServerTestCase, paired_operator


class DevelopmentSite(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == '/live':
            handshake = self.headers['Sec-WebSocket-Key'] + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
            self.send_response(101)
            self.send_header('Connection', 'Upgrade')
            self.send_header('Upgrade', 'websocket')
            self.send_header('Sec-WebSocket-Accept', base64.b64encode(hashlib.sha1(handshake.encode()).digest()).decode())
            self.end_headers()
            self.server.release.wait(10)
            return
        self.send_response(200)
        if self.path == '/events':
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(b'data: ready\n\n')
            self.wfile.flush()
            self.server.release.wait(10)
            return
        self.send_header('Set-Cookie', 'session=demo; Path=/; HttpOnly; SameSite=Strict; Domain=localhost')
        if self.path == '/protected':
            self.send_header('Content-Security-Policy', "default-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(b'page')


class WebsiteProxyTests(ServerTestCase):
    upstream_handler = DevelopmentSite

    def setUp(self):
        super().setUp()
        self.session_path = '/api/sessions/' + self.create()
        site = self.api('POST', self.session_path + '/websites', {
            'url': f'http://localhost:{self.upstream.server_port}', 'name': '  Preview  ',
        })
        self.resource = self.session_path + '/resources/' + site['id']
        self.ticket = self.api('POST', self.resource + '/website', {})
        self.headers = {'Host': self.ticket['label'].upper() + '.EXAMPLE',
                        'Cookie': 'wish_view=' + self.ticket['secret']}

    def visit(self, path, extra=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        self.addCleanup(conn.close)
        conn.request('GET', path, headers={**self.headers, **(extra or {})})
        response = conn.getresponse()
        self.addCleanup(response.close)
        return response

    def test_client_asset_is_bounded_and_scoped_to_its_preview(self):
        path = self.resource + '/website'
        asset = 'const marker = "CLIENT_SCRIPT and SITE_PATH";'
        self.api('POST', path, {'client_script': asset}, expected=401, auth=False)
        self.api('POST', path, {'client_script': 'a' * 32769}, expected=400)
        self.api('POST', path, {'client_script': '</ScRiPt>'}, expected=400)
        ticket = self.api('POST', path, {'client_script': asset})
        headers = {'Host': ticket['label'] + '.localhost'}
        html = self.visit('/.wish-open/' + ticket['secret'], headers).read().decode()
        self.assertIn(asset, html)
        self.assertLess(html.index('history.replaceState'), html.index(asset))
        self.assertNotIn(ticket['secret'], html)
        self.assertNotIn(asset.encode(), self.visit('/.wish-open/' + self.ticket['secret']).read())
        self.api('DELETE', path + '/' + ticket['label'], expected=204)
        self.assertEqual(self.visit('/.wish-open/' + ticket['secret'], headers).status, 410)

    def test_http_loopback_offers_same_site_and_partitioned_preview_credentials(self):
        headers = {'Host': self.ticket['label'] + '.localhost'}
        bootstrap = self.visit('/.wish-open/' + self.ticket['secret'] + '?secure=0', headers)
        cookies = bootstrap.headers.get_all('Set-Cookie')
        self.assertIn('SameSite=Lax', cookies[0])
        self.assertNotIn('Secure', cookies[0])
        self.assertIn('Secure; Partitioned', cookies[1])
        for cookie in cookies:
            self.assertEqual(self.visit('/', {**headers, 'Cookie': cookie.split(';')[0]}).status, 200)

    def test_embedded_response_and_cookie_scope(self):
        bootstrap = self.visit('/.wish-open/' + self.ticket['secret'] + '?secure=1')
        self.assertEqual(bootstrap.status, 200)
        cookie = self.visit('/').getheader('Set-Cookie')
        self.assertEqual(cookie.split('; '), [
            'wish_up_session=demo', 'Path=/', 'HttpOnly', 'SameSite=None', 'Secure', 'Partitioned',
        ])
        blocked = self.visit('/protected', {'Sec-Fetch-Dest': 'iframe'})
        self.assertEqual(blocked.status, 403)
        self.assertIn(b'content=embedding', blocked.read())
        self.assertIn("frame-ancestors 'none'", self.visit('/protected').getheader('Content-Security-Policy'))

    def test_resource_delete_closes_active_response(self):
        stream = self.visit('/events')
        self.assertEqual(stream.readline(), b'data: ready\n')
        self.api('DELETE', self.resource)
        self.assertEqual(stream.read(), b'\n')
        self.assertEqual(self.visit('/').status, 410)

    def test_preview_close_disconnects_upgraded_socket(self):
        sock = socket.create_connection(('127.0.0.1', self.port), timeout=3)
        self.addCleanup(sock.close)
        headers = {**self.headers, 'Connection': 'Upgrade', 'Upgrade': 'websocket',
                   'Sec-WebSocket-Key': 'aGVsbG93b3JsZDEyMzQ1Ng==', 'Sec-WebSocket-Version': '13'}
        request = ['GET /live HTTP/1.1', *(f'{k}: {v}' for k, v in headers.items()), '', '']
        sock.sendall('\r\n'.join(request).encode())
        with sock.makefile('rb') as stream:
            self.assertIn(b' 101 ', stream.readline())
            while stream.readline().strip():
                pass
            self.api('DELETE', self.resource + '/website/' + self.ticket['label'], expected=204)
            self.assertEqual(stream.read(1), b'')

    def test_shutdown_closes_active_response(self):
        stream = self.visit('/events')
        self.assertEqual(stream.readline(), b'data: ready\n')
        self.stop()
        self.assertEqual(stream.read(), b'\n')

    def test_session_delete_closes_active_response(self):
        stream = self.visit('/events')
        self.assertEqual(stream.readline(), b'data: ready\n')
        self.api('DELETE', self.session_path, expected=204)
        self.assertEqual(stream.read(), b'\n')

    def test_oversized_upload_is_rejected_before_forwarding(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        self.addCleanup(conn.close)
        conn.request('POST', '/upload', headers={**self.headers, 'Content-Length': str(32 * 1024**2 + 1)})
        self.assertEqual(conn.getresponse().status, 413)

    def test_lookalike_upload_is_text(self):
        name, = self.api('GET', self.session_path + '/resources')['items']
        self.assertEqual(name['name'], 'Preview')
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        self.addCleanup(conn.close)
        path, headers = paired_operator(self.session_path + '/resources?name=example.txt',
                                        {'Authorization': 'Bearer test-secret', 'Content-Type': 'application/octet-stream'})
        conn.request('POST', path, b'Wish-Website/1\n7c555188-c716-41a5-875f-43a49d368c99\nhttp://localhost/', headers)
        response = conn.getresponse()
        self.assertIn(response.status, (200, 201))
        upload = json.load(response)
        self.assertEqual(upload['mime_type'], 'text/plain')
        self.api('POST', self.session_path + '/resources/' + upload['id'] + '/website', {}, expected=400)

    def test_linked_html_serves_static_dir_verbatim_with_range_and_security_boundaries(self):
        # Ancestor dot-directory must NOT block previewing entry or sibling files.
        outside = self.root / 'outside.txt'
        outside.write_text('top-secret-outside')
        site_dir = self.root / '.worktree' / 'demo'
        (site_dir / 'sub').mkdir(parents=True)
        entry = site_dir / 'demo.html'
        entry.write_text('<!doctype html><html><head><title>Demo</title></head><body><canvas id="c"></canvas></body></html>')
        (site_dir / 'app.mjs').write_text('export const answer = 42;\n')
        (site_dir / 'styles.css').write_text('body { margin: 0; }\n')
        (site_dir / 'data.wasm').write_bytes(b'\x00asm\x01\x00\x00\x00')
        (site_dir / 'sub' / 'index.html').write_text('<!doctype html><html><body>Sub</body></html>')
        (site_dir / '.env').write_text('SECRET=1')
        (site_dir / 'escape.txt').symlink_to(outside)
        (site_dir / 'alias-env.txt').symlink_to(site_dir / '.env')

        linked = self.api('POST', self.session_path + '/resources/link', {'path': str(entry)})
        resource = self.session_path + '/resources/' + linked['id']
        ticket = self.api('POST', resource + '/website', {})
        self.assertEqual(ticket['kind'], 'static_dir')
        headers = {'Host': ticket['label'] + '.localhost', 'Cookie': 'wish_view=' + ticket['secret']}

        bootstrap = self.visit('/.wish-open/' + ticket['secret'], {'Host': headers['Host']})
        self.assertEqual(bootstrap.status, 200)
        frame_html = bootstrap.read()
        self.assertIn(b'"/demo.html"', frame_html)
        self.assertNotIn(b'wish-page-state', frame_html)
        self.assertNotIn(b'wish-pick-start', frame_html)
        self.assertIn(b'wish-website-loaded', frame_html)
        self.assertNotIn(b'html2canvas', frame_html)

        self.assertEqual(self.visit('/.wish-view/html2canvas.js', headers).status, 404)
        self.assertEqual(self.visit('/.wish-view/webgl-preserve.js', headers).status, 404)

        page = self.visit('/demo.html', headers)
        self.assertEqual(page.status, 200)
        self.assertEqual(page.getheader('Content-Type'), 'text/html;charset=utf-8')
        self.assertEqual(page.getheader('Referrer-Policy'), 'no-referrer')
        self.assertEqual(page.getheader('X-Content-Type-Options'), 'nosniff')
        self.assertEqual(page.getheader('Cache-Control'), 'no-cache')
        etag = page.getheader('ETag')
        self.assertEqual(page.read().decode(), entry.read_text())

        self.assertEqual(self.visit('/demo.html', {**headers, 'If-None-Match': etag}).status, 304)
        self.assertEqual(self.visit('/', headers).status, 200)

        js = self.visit('/app.mjs', headers)
        self.assertEqual((js.status, js.getheader('Content-Type')), (200, 'text/javascript;charset=utf-8'))
        css = self.visit('/styles.css', headers)
        self.assertEqual((css.status, css.getheader('Content-Type')), (200, 'text/css;charset=utf-8'))
        wasm = self.visit('/data.wasm', headers)
        self.assertEqual((wasm.status, wasm.getheader('Content-Type')), (200, 'application/wasm'))
        sub = self.visit('/sub/', headers)
        self.assertEqual(sub.status, 200)
        self.assertIn(b'Sub', sub.read())

        partial = self.visit('/app.mjs', {**headers, 'Range': 'bytes=0-5'})
        self.assertEqual((partial.status, partial.read()), (206, b'export'))

        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        self.addCleanup(conn.close)
        conn.request('POST', '/demo.html', headers=headers)
        self.assertEqual(conn.getresponse().status, 405)

        for blocked in ('/.env', '/../outside.txt', '/%2e%2e/outside.txt', '/escape.txt', '/alias-env.txt', '/sub'):
            with self.subTest(blocked=blocked):
                self.assertEqual(self.visit(blocked, headers).status, 404)

        self.api('DELETE', resource)
        self.assertEqual(self.visit('/demo.html', headers).status, 410)

    def test_uploaded_html_resource_serves_on_isolated_origin(self):
        # Leading comment causes 512-byte sniffer to see text/plain; .html name must still work.
        payload = (b'<!-- ' + b'x' * 600 + b' -->\n<!doctype html><html><body>Standalone</body></html>')
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        self.addCleanup(conn.close)
        path, headers = paired_operator(self.session_path + '/resources?name=standalone.html',
                                        {'Authorization': 'Bearer test-secret', 'Content-Type': 'application/octet-stream'})
        conn.request('POST', path, payload, headers)
        upload = json.load(conn.getresponse())
        resource = self.session_path + '/resources/' + upload['id']
        ticket = self.api('POST', resource + '/website', {})
        self.assertEqual(ticket['kind'], 'static_resource')
        headers = {'Host': ticket['label'] + '.localhost', 'Cookie': 'wish_view=' + ticket['secret']}

        bootstrap = self.visit('/.wish-open/' + ticket['secret'], {'Host': headers['Host']})
        self.assertEqual(bootstrap.status, 200)
        self.assertIn(b'"/"', bootstrap.read())

        root = self.visit('/', headers)
        self.assertEqual((root.status, root.getheader('Content-Type')), (200, 'text/html;charset=utf-8'))
        self.assertEqual(root.read(), payload)
        self.assertEqual(self.visit('/other.js', headers).status, 404)

        self.api('DELETE', resource)
        self.assertEqual(self.visit('/', headers).status, 410)
