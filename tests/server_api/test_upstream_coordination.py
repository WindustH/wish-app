"""Local-only upstream coordination. Exercise real request counts and late replies."""
from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate
from http.server import ThreadingHTTPServer
import threading
import time
from unittest.mock import patch

from wish_test import mcp_server
from wish_test.image import ImageUpstream
from wish_test.server import ServerTestCase
from wish_test.upstream import Upstream
from . import test_incremental


class CoordinationUpstream(Upstream):
    def do_GET(self):
        if self.path == '/v1/models':
            self.server.requests.append(self.path)
            if not getattr(self.server, 'healthy', False):
                time.sleep(.25)
                return self.reply({'error': 'catalog unavailable'}, 400)
        super().do_GET()


class CoordinationTests(ServerTestCase):
    upstream_handler = CoordinationUpstream

    def test_concurrent_failed_cold_reads_share_one_result(self):
        snapshot = self.api('GET', '/api/config')
        snapshot['config']['providers']['mock'].update(model_list='openai_models', model_list_path='/v1/models')
        self.api('PUT', '/api/config', snapshot)
        url = '/api/providers/mock/models'
        start = threading.Barrier(6)

        def query(_):
            start.wait(timeout=3)
            return self.api('GET', url, expected=502)['error']['code']

        with ThreadPoolExecutor(6) as pool:
            self.assertEqual(len(set(pool.map(query, range(6)))), 1)
        self.assertEqual(len(self.upstream.requests), 1)
        self.upstream.healthy = True
        self.assertEqual(self.api('GET', url)['items'][0]['id'], 'local-model')

    def mcp(self):
        server = mcp_server.start_http()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.configure_mcp({'fake': {'transport': 'http', 'url': f'http://127.0.0.1:{server.server_port}/mcp'}})

    def test_catalog_tracks_resolved_binding_not_just_server_id(self):
        self.mcp()
        settings = self.api('GET', '/api/config')
        settings['config']['providers']['keyed'] = {
            'protocol': 'openai_chat', 'api_key': 'synthetic-first',
            'base_url': f'http://127.0.0.1:{self.upstream.server_port}', 'path': '/v1/chat/completions'}
        settings['config']['mcp']['servers']['fake']['auth_provider'] = 'keyed'
        self.api('PUT', '/api/config', settings)
        self.api('POST', '/api/mcp/servers/fake/check')
        settings = self.api('GET', '/api/config')
        self.api('PUT', '/api/config', settings)
        self.assertTrue(self.api('GET', '/api/mcp/servers')[0]['tools'])
        settings = self.api('GET', '/api/config')
        settings['config']['providers']['keyed']['api_key'] = 'synthetic-second'
        self.api('PUT', '/api/config', settings)
        self.assertIsNone(self.api('GET', '/api/mcp/servers')[0]['tools'])

    def test_late_check_does_not_repopulate_a_replaced_server(self):
        self.mcp()
        entered, finish = threading.Event(), threading.Event()
        original = mcp_server.handle

        def slow(message):
            if message.get('method') == 'tools/list':
                entered.set()
                finish.wait(3)
            return original(message)

        with patch.object(mcp_server, 'handle', slow), ThreadPoolExecutor(1) as pool:
            check = pool.submit(self.api, 'POST', '/api/mcp/servers/fake/check')
            try:
                self.assertTrue(entered.wait(2))
                self.configure_mcp({'fake': self.stdio_mcp()})
            finally:
                finish.set()
            self.assertTrue(check.result()['tools'])
        self.assertIsNone(self.api('GET', '/api/mcp/servers')[0]['tools'])

    def test_refused_discovery_is_not_sent_twice(self):
        self.mcp()
        attempts = []
        original = mcp_server.handle

        def reject(message):
            if message.get('method') == 'tools/list':
                attempts.append(message['id'])
                return {'jsonrpc': '2.0', 'id': message['id'], 'error': {'code': -32601, 'message': 'unavailable'}}
            return original(message)

        sid = self.mcp_session()
        with patch.object(mcp_server, 'handle', reject):
            self.run_command(sid, 'wish mcp list')
        self.assertEqual(len(attempts), 1)
        self.assertIn('fake (6 tools)', self.run_command(sid, 'wish mcp list')[1])
        self.assertIsNone(self.api('GET', '/api/mcp/servers')[0]['error_code'])


class HandshakeUpstream(test_incremental.IncrementalUpstream):
    def do_GET(self):
        self.server.refused = time.monotonic()
        self.send_response(429)
        self.send_header('Retry-After', getattr(self.server, 'delay', '1'))
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_POST(self):
        self.server.elapsed = time.monotonic() - self.server.refused
        super().do_POST()


class HandshakeTests(ServerTestCase):
    upstream_handler = HandshakeUpstream

    def test_fallback_observes_retry_after(self):
        sid = test_incremental.IncrementalTests.session(self, 'codex_responses', '/http-only',
                                                       'responses_websocket', stream=True)
        test_incremental.IncrementalTests.turn(self, sid, 'one generation')
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertGreaterEqual(self.upstream.elapsed, .99)

    def test_long_handshake_cooldown_does_not_trigger_early_replay(self):
        self.upstream.delay = '300'
        sid = test_incremental.IncrementalTests.session(self, 'codex_responses', '/http-only',
                                                       'responses_websocket', stream=True)
        self.api('POST', f'/api/sessions/{sid}/messages', {'User': {'content': [{'Text': {'text': 'wait'}}]}}, 201)
        self.api('POST', f'/api/sessions/{sid}/run', expected=202)
        self.wait_finished(sid)
        self.assertTrue(hasattr(self.upstream, 'refused'))
        self.assertEqual(self.upstream.requests, [])


class PollingUpstream(ImageUpstream):
    def do_GET(self):
        if self.path == '/bfl/result':
            self.server.polls.append(time.time())
            if len(self.server.polls) == 1:
                self.server.resume_at = int(time.time()) + 4
                self.send_response(503)
                self.send_header('Retry-After', formatdate(self.server.resume_at, usegmt=True))
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
        super().do_GET()


class PollingTests(ServerTestCase):
    def test_only_status_query_is_retried_after_http_date(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), PollingUpstream)
        server.seen, server.polls = [], []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        snapshot = self.api('GET', '/api/config')
        snapshot['config']['accounts'] = {'images': {'api_key': 'synthetic-key'}}
        snapshot['config']['image_generation'] = {'order': ['test'], 'providers': {'test': {
            'preset': 'bfl_images', 'credential_id': 'images', 'model': 'example',
            'base_url': f'http://127.0.0.1:{server.server_port}/bfl', 'proxy_enabled': False}}}
        self.api('PUT', '/api/config', snapshot)
        sid = self.create(model='run-command', shell=True)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'image_generate': True})
        code, text = self.run_command(sid, '''wish image_generate call bfl_generate --json '{"prompt":"A lake"}' ''')
        self.assertEqual(code, 0, text)
        self.assertEqual(sum(m == 'POST' for m, *_ in server.seen), 1)
        self.assertEqual(len(server.polls), 2)
        self.assertGreaterEqual(server.polls[1] + .01, server.resume_at)
