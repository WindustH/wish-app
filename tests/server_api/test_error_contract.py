"""Live wire assertions against the shared v1 error contract, with only local mock services."""
import json
import copy
import os

from wish_test.contract import WIRE
from wish_test.server import ServerTestCase
from wish_test.upstream import Upstream


class ErrorContractTests(ServerTestCase):
    def assert_failure(self, name, method, path, data=None, headers=None):
        expected = WIRE['http'][name]
        status, _, raw = self.exchange(method, path, {'Authorization': 'Bearer test-secret', **(headers or {})}, data)
        self.assertEqual(status, expected['status'], raw)
        error = json.loads(raw)['error']
        wanted = expected['body']['error']
        self.assertEqual(set(error), set(wanted))
        self.assertEqual((error['code'], error['details']), (wanted['code'], wanted['details']))
        self.assertTrue(error['message'])
        return error

    def test_revision_codes_have_distinct_sources_and_generic_conflict_is_not_a_revision(self):
        sid = self.create()
        path = f'/api/sessions/{sid}'
        stale = self.api('GET', '/api/config')
        self.api('PUT', '/api/config', {**stale, 'config': {**stale['config'], 'proxy': {'mode': 'direct'}}})
        self.assert_failure('config_changed', 'PUT', '/api/config', stale)
        self.api('PATCH', path, {'name': 'Existing name'})
        self.assert_failure('session_changed', 'PATCH', path, {'name': 'Stale rename'}, {'If-Match': '0'})
        queued = self.enqueue(sid)['entry']
        self.api('DELETE', f'{path}/queue/{queued}', expected=204)
        self.assert_failure('delivery_consumed', 'DELETE', f'{path}/queue/{queued}')
        moving = self.enqueue(sid)['entry']
        # A reordering conflict is not evidence that the submitted entry was consumed.
        self.assert_failure('conflict', 'PATCH', f'{path}/queue/{moving}', {'before': queued})
        folder = self.api('POST', '/api/folders', {'name': 'Folder'}, expected=201)['id']
        revision = self.api('GET', f'/api/folders/{folder}/preview')['revision']
        self.api('POST', '/api/folders', {'name': 'Child', 'parent': folder}, expected=201)
        self.assert_failure('folder_changed', 'DELETE', f'/api/folders/{folder}?revision={revision}')

    def test_config_validation_is_typed_and_does_not_echo_secrets(self):
        settings = self.api('GET', '/api/config')
        for name, category, value in [
            ('proxy_credentials', 'proxy', {'mode':'manual','url':'https://private-user:secret-password@127.0.0.1:1'}),
            ('missing_config_secret', 'shell', {'env': {'PRIVATE_UNSAVED_ENV': '<redacted>'}}),
            ('invalid_config_document', 'proxy', {'mode':'invalid-enum-secret'}),
            ('invalid_terminal_setting', 'terminal', {'font_size':7}),
        ]:
            with self.subTest(name=name):
                patch = copy.deepcopy(settings)
                patch['config'][category] = value
                failure = self.assert_failure(name, 'PUT', '/api/config', patch)
                for secret in ('private-user', 'secret-password', 'invalid-enum-secret', 'PRIVATE_UNSAVED_ENV'):
                    self.assertNotIn(secret, json.dumps(failure))
                self.assertEqual(self.api('GET', '/api/config'), settings)
        shape = self.api('PUT', '/api/config', {'revision': {'secret-value': True}, 'config': {}}, expected=422)['error']
        self.assertEqual(shape['code'], 'config.invalid_document')
        self.assertNotIn('secret-value', json.dumps(shape))

    def test_proxy_validation_distinguishes_four_other_refusals(self):
        settings = self.api('GET', '/api/config')
        for patch, code in [({},'url_required'), ({'url':'bad'},'url_invalid'),
                            ({'url':'ftp://127.0.0.1/'},'url_scheme'),
                            ({'url':'http://127.0.0.1/','password':'SENSITIVE'},'username_required')]:
            failure = self.api('PUT', '/api/config', {**settings, 'config': {
                **settings['config'], 'proxy': {'mode':'manual', **patch}}}, expected=400)['error']
            self.assertEqual(failure['code'], 'proxy.' + code)
            self.assertNotIn('SENSITIVE', json.dumps(failure))

    def test_file_only_link_distinguishes_directory_without_persisting_it(self):
        path = f'/api/sessions/{self.create()}'
        source = self.root / 'directory'
        source.mkdir()
        self.assert_failure('link_is_directory', 'POST', path + '/resources/link', {'path': str(source), 'temporary': True})
        listed = self.api('GET', path + '/resources')
        self.assertEqual(listed['items'], [])
        if hasattr(os, 'mkfifo'):
            fifo = self.root / 'not-a-regular-file'
            os.mkfifo(fifo)
            result = self.api('POST', path + '/resources/link', {'path': str(fifo)}, expected=400)
            self.assertEqual(result['error']['code'], 'request.invalid')
        linked = self.api('POST', path + '/library/link', {'path': str(source)})
        self.assertEqual(linked['kind'], 'folder')

    def test_catalog_codes_preserve_400_501_and_do_not_match_arbitrary_bad_requests(self):
        path = '/api/providers/mock/models'
        self.assert_failure('catalog_unconfigured', 'GET', path)
        snapshot = self.api('GET', '/api/config')
        snapshot['config']['providers']['mock']['model_list_path'] = '/mock-unused-catalog'
        self.api('PUT', '/api/config', snapshot)
        self.assert_failure('catalog_unsupported', 'GET', path)
        self.assertEqual(self.api('GET', path + '?limit=0', expected=400)['error']['code'], 'request.invalid')
        self.assertEqual(self.upstream.requests, [])


class SecretLeakingUpstream(Upstream):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))))
        value = {'error': {'message': 'mock secret TOKEN-FROM-UPSTREAM', 'code': 'RAW-EXTERNAL-CODE'}}
        if body.get('stream'):
            ok = {'id':'fixture','created':0,'model':'fixture','object':'chat.completion.chunk',
                  'choices':[{'index':0,'delta':{'role':'assistant','content':'initial text'},'finish_reason':None}]}
            data = ''.join('data: ' + json.dumps(row) + '\n\n' for row in (ok, value)).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.reply(value, 403)


class PublishedDiagnosticsTests(ServerTestCase):
    upstream_handler = SecretLeakingUpstream

    def test_upstream_body_and_vendor_code_are_not_exposed_as_http_diagnostics(self):
        error = self.api('POST', '/api/providers/mock/call', {
            'model': 'fixture', 'stream': False, 'tools': [], 'max_output_tokens': 16,
            'conversation': [{'User': {'content': [{'Text': {'text': 'Mock failure'}}]}}],
        }, expected=502)['error']
        self.assertEqual(error['code'], 'upstream.failed')
        self.assertEqual(error['details'], {'status': 403, 'retry_after_ms': None})
        self.assertNotIn('TOKEN-FROM-UPSTREAM', json.dumps(error))
        self.assertNotIn('RAW-EXTERNAL-CODE', json.dumps(error))

    def test_model_sse_keeps_error_event_and_closes_without_vendor_payload(self):
        status, _, raw = self.exchange('POST', '/api/providers/mock/call', {'Authorization':'Bearer test-secret'}, {
            'model':'fixture','stream':True,'tools':[],
            'conversation':[{'User':{'content':[{'Text':{'text':'Mock failure'}}]}}],
        })
        self.assertEqual(status, 200, raw)
        parsed = []
        for frame in raw.decode().strip().split('\n\n'):
            event, data = frame.split('\n', 1)
            parsed.append({'event':event.removeprefix('event: '),'data':json.loads(data.removeprefix('data: '))})
        self.assertTrue(any(frame['event'] == 'model_event' for frame in parsed), parsed)
        want = WIRE['sse']['model_stream_failed']
        self.assertEqual(parsed[-1]['event'], want['event'])
        self.assertEqual(set(parsed[-1]['data']), set(want['data']))
        self.assertEqual(parsed[-1]['data']['error_code'], want['data']['error_code'])
        self.assertNotIn(b'TOKEN-FROM-UPSTREAM', raw)
        self.assertNotIn(b'RAW-EXTERNAL-CODE', raw)
        self.assertFalse(any(frame['event'] == 'done' for frame in parsed))
