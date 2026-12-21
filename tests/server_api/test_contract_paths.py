"""Probe the real routes without the fixture's automatic operator header."""
import http.client
import json
from wish_test.server import ServerTestCase


class ContractPaths(ServerTestCase):
    def raw(self, method, path, *versions, auth=True):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.putrequest(method, path)
            if auth: conn.putheader('Authorization', 'Bearer test-secret')
            for version in versions: conn.putheader('X-Wish-Api-Contract', version)
            conn.endheaders()
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_discovery_and_stable_routes(self):
        version = self.raw('GET', '/api/version')[1]
        self.assertEqual(version['api_contract'], 6)
        self.assertEqual(self.raw('GET', '/api/version', '3'), (200, version))
        self.assertEqual(self.raw('GET', '/version', auth=False), (200, version))
        self.assertEqual(self.raw('GET', '/health', auth=False), (200, {'status': 'ok'}))
        self.assertTrue({'input_request_id', 'input_queue_mode', 'session_custom_instructions'}.isdisjoint(version))
        self.assertEqual(self.raw('GET', '/api/version', auth=False)[0], 401)
        self.assertEqual(self.raw('GET', '/api/status', '6')[0], 200)
        self.assertEqual(self.raw('GET', '/api/v1/status', '6')[0], 404)
        for versions in [(), ('1',), ('2',), ('3',), ('4',), ('5',), ('6', '6'), ('3, 4',)]:
            code, body = self.raw('POST', '/api/sessions', *versions)
            self.assert_contract_mismatch(code, body)
        self.assert_contract_mismatch(*self.raw('POST', '/api/sessions/example/parent', '3'))

    def assert_contract_mismatch(self, code, body):
        self.assertEqual(code, 409)
        self.assertEqual(body['error']['code'], 'client.api_contract_mismatch')
        self.assertEqual(body['error']['details'], {'expected': 6})

    def test_removed_media_routes_and_config_pair_truthfully(self):
        retired = ('video_generation', 'audio_generation', 'audio_transcription')
        routes = [('GET', '/api/' + name.replace('_', '-')) for name in retired]
        routes += [('GET', '/api/media-presets'),
                   ('POST', '/api/sessions/example/media/image/old-job/status')]
        for method, path in routes:
            with self.subTest(method=method, path=path):
                self.assert_contract_mismatch(*self.raw(method, path, '3'))
                status, body = self.raw(method, path, '6')
                self.assertEqual((status, body['error']['code']), (404, 'request.not_found'))
                self.assertEqual(self.raw(method, path, '3', auth=False)[0], 401)

        self.assert_contract_mismatch(*self.raw('GET', '/api/config', '3'))
        self.assert_contract_mismatch(*self.raw('PUT', '/api/config', '3'))
        status, body = self.raw('GET', '/api/config', '6')
        self.assertEqual(status, 200)
        self.assertTrue(set(retired).isdisjoint(body['config']))
        self.assertIn('image_generation', body['config'])

    def test_removed_hints_and_duplicate_routes(self):
        sid = self.create()
        status, _, error = self.exchange('POST', f'/api/sessions/{sid}/input',
                                         {'Authorization': 'Bearer test-secret'},
                                         {'text': 'not submitted', 'background_shell': True})
        self.assertEqual(status, 422, error)
        self.assertIn(b'background_shell', error)
        for name in ['fetch', 'search']:
            self.api('GET', '/api/' + name, expected=404)
            self.assertIn('providers', self.api('GET', '/api/' + name + '/providers'))
