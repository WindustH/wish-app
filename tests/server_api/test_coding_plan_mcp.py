"""Coding Plan opt-in dual-region coverage. Run using the explicitly tagged fixture binary."""
import copy
import json
import os
from pathlib import Path
import unittest

from wish_test.coding_plan_mock import FETCH, PRESETS, SEARCH, SECRETS, SEQUENCE, start
from wish_test.extensions import ExtensionTestCase


@unittest.skipUnless(os.environ.get('WISH_MCP_READ_TEST_BIN'), 'requires mcp-read-test-fixtures Rust binary')
class CodingPlanTests(ExtensionTestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = Path(os.environ['WISH_MCP_READ_TEST_BIN']).resolve(strict=True)

    def setUp(self):
        self.wires = {name: start(name) for name in ('sink', 'cn', 'global')}
        self.sink, self.cn, self.glob = [self.wires[name] for name in ('sink', 'cn', 'global')]
        for wire in self.wires.values():
            self.addCleanup(wire.server_close)
            self.addCleanup(wire.shutdown)
        self.cn.sink = self.glob.sink = self.sink.origin
        super().setUp()
        settings = self.api('GET', '/api/config')
        cfg = settings['config']
        cfg['accounts'].update({name: {'name': name, 'preset': PRESETS[name], 'api_key': key}
                                for name, key in SECRETS.items()})
        for kind, rest in [('search', 'zai_search'), ('fetch', 'zai_reader')]:
            cfg[kind] = {'order': ['cn', 'global', 'rest'], 'providers': {
                'cn': dict(preset=f'zhipu_coding_{kind}', credential_id='cn', proxy_enabled=False),
                'global': dict(preset=f'zai_coding_{kind}', credential_id='global', proxy_enabled=False),
                'rest': dict(preset=rest, credential_id='rest', proxy_enabled=False,
                             base_url=f'{self.sink.origin}/api/paas/v4'),
            }}
        self.api('PUT', '/api/config', settings)

    def start(self, extra_env=None):
        super().start({'WISH_TEST_MCP_READ_CN_LOOPBACK': self.cn.origin,
                       'WISH_TEST_MCP_READ_GLOBAL_LOOPBACK': self.glob.origin,
                       'WISH_TEST_MCP_READ_TIMEOUT_MS': '600', **(extra_env or {})})

    def session(self):
        # Unrelated synthetic loopback model, no Coding Plan model provider selected.
        sid = self.create(model='run-command', shell=True)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'web_search': True, 'web_fetch': True})
        return sid

    def check(self, kind, service, expected=200):
        return self.api('POST', f'/api/{kind}/providers/{service}/check', expected=expected)

    def clear(self):
        for wire in self.wires.values():
            wire.calls.clear()
            wire.args.clear()
            wire.valid.clear()
            wire.wrong.clear()

    def verify(self, name, path, methods=SEQUENCE, account=None):
        wire = self.wires[name]
        self.assertEqual(wire.calls, [(path, method, account or name) for method in methods])
        self.assertTrue(all(wire.valid))
        for candidate in self.wires.values():
            self.assertEqual(candidate.wrong, [])
            if candidate != wire:
                self.assertEqual(candidate.calls, [])

    def test_four_checks_and_native_tools_with_cursor_scope(self):
        self.assertNotEqual(self.cn.origin, self.glob.origin)
        sid = self.session()
        for region, prefix, host, brand in [('cn', 'zhipu', 'open.bigmodel.cn', 'Zhipu'),
                                             ('global', 'zai', 'api.z.ai', 'Z.AI')]:
            for kind, path in [('search', SEARCH), ('fetch', FETCH)]:
                tool = f'{prefix}_coding_{kind}'
                with self.subTest(region=region, kind=kind):
                    all_presets = self.api('GET', f'/api/{kind}-presets')['presets']
                    spec = next(p for p in all_presets if p['id'] == tool)
                    self.assertTrue(spec['fixed_endpoint'])
                    self.assertEqual((spec['region'], spec['brand']), (region, brand))
                    code, text = self.run_command(sid, f'wish web_{kind} inspect {tool}')
                    self.assertEqual(code, 0, text)
                    inspect = json.loads(text)
                    self.assertEqual([s['id'] for s in inspect['services']], [region])
                    case = self.check(kind, region)
                    self.verify(region, path)
                    wire = self.wires[region]
                    self.clear()
                    if kind == 'search':
                        self.assertEqual(spec['borrows_from'], [PRESETS[region]])
                        self.assertEqual(spec['base_url'], f'https://{host}{path}')
                        self.assertEqual(case['results'][0]['title'], f'{region} synthetic hit')
                        self.assertEqual(case['results'][0]['snippet'], 'Excerpt')
                        hits = self.command(sid, tool, {'query': 'test', 'allowed_domains': ['example.invalid'], 'max_results': 10})
                        self.assertIn(f'Provider: {region}\n', hits)
                        self.assertIn('https://example.invalid/a', hits)
                        self.assertNotIn('https://unrelated.invalid/', hits)
                        self.assertEqual(wire.args, [{'query' if region == 'cn' else 'search_query': 'test'}])
                    else:
                        self.assertEqual(spec['account_preset'], PRESETS[region])
                        self.assertEqual(spec['base_url'] + spec['path'], f'https://{host}{path}')
                        self.assertEqual(case['title'], f'{region} synthetic page')
                        url = f'{self.sink.origin}/do-not-fetch-locally'
                        page = self.command(sid, tool, {'url': url})
                        self.assertEqual((page['provider'], page['url'], page['title']), (region, url, case['title']))
                        self.assertEqual(page['start'], 0)
                        self.assertTrue(page['next_cursor'])
                        self.assertEqual(wire.args, [{'url': url}])
                        args = {'cursor': page['next_cursor']}
                        other = 'zai_coding_fetch' if region == 'cn' else 'zhipu_coding_fetch'
                        self.assertIn('another extension', self.command(sid, other, args, False))
                        second = self.command(sid, tool, dict(args, service=region))
                        self.assertEqual(second['start'], len(page['content']))
                    self.verify(region, path)
                    self.clear()

    def test_bad_config_binding_and_overrides_are_rejected_without_network(self):
        saved = self.api('GET', '/api/config')
        for kind in ('search', 'fetch'):
            for region, other in [('cn', 'global'), ('global', 'cn')]:
                for patch in [{'credential_id': other}, {'credential_id': 'rest'}, {'credential_id': None},
                              {'credential_id': None, 'credential_ids': [region, other]},
                              {'base_url': self.sink.origin}, {'headers': {'Authorization': 'fixture-not-a-key'}},
                              *([{'api_key': 'fixture-inline'}, {'api_key_env': 'DONT_SET_ME'},
                                 {'auth_provider': 'mock'}] if kind == 'search' else [])]:
                    with self.subTest(kind=kind, region=region, patch=patch):
                        new = copy.deepcopy(saved)
                        new['config'][kind]['providers'][region].update(patch)
                        self.api('PUT', '/api/config', new, expected=400)
        for kind in ('search', 'fetch'):
            with self.subTest(kind=kind, patch='same-region account without credentials'):
                new = copy.deepcopy(saved)
                new['config']['accounts']['empty-cn'] = {'name': 'Empty account', 'preset': PRESETS['cn']}
                new['config'][kind]['providers']['cn']['credential_id'] = 'empty-cn'
                self.api('PUT', '/api/config', new, expected=400)
        self.assertEqual(self.api('GET', '/api/config')['config'], saved['config'])
        for wire in self.wires.values():
            self.assertEqual((wire.calls, wire.wrong), ([], []))

    def test_rest_tools_resave_and_scopes_are_unchanged(self):
        saved = self.api('GET', '/api/config')
        self.api('PUT', '/api/config', saved)
        self.assertEqual(self.api('GET', '/api/config')['config'], saved['config'])
        sid = self.session()
        for tool, coding, kind, args in [('zai_search', 'zai_coding_search', 'search', {'query': 'test'}),
                                         ('zai_fetch', 'zai_coding_fetch', 'fetch', {'url': 'https://example.invalid/'})]:
            self.assertIn('no enabled service', self.command(sid, tool, dict(args, service='global'), False))
            self.assertIn('no enabled service', self.command(sid, coding, dict(args, service='rest'), False))
            self.assertEqual(self.sink.calls, [])
            result = self.command(sid, tool, args)
            if kind == 'search':
                self.assertIn('Provider: rest\n', result)
            else:
                self.assertEqual(result['provider'], 'rest')
            path = '/api/paas/v4/' + ('web_search' if kind == 'search' else 'reader')
            self.assertEqual(self.sink.calls, [(path, None, 'rest')])
            self.assertEqual((self.cn.calls, self.glob.calls), ([], []))
            self.clear()

    def test_schema_refusals_never_send_tools_call(self):
        for name, path, kind in [('cn', SEARCH, 'search'), ('global', FETCH, 'fetch')]:
            for mode in ('missing_tool', 'unknown_required', 'wrong_type', 'bad_output_schema'):
                with self.subTest(name=name, mode=mode):
                    self.wires[name].modes[path, name] = mode
                    self.check(kind, name, 400)
                    self.verify(name, path, SEQUENCE[:3])
                    self.clear()

    def test_refresh_is_explicit_or_refused_before_call(self):
        sid = self.session()
        args = {'url': 'https://example.invalid/', 'refresh': True}
        self.assertIn('upstream cache bypass', self.command(sid, 'zhipu_coding_fetch', args, False))
        self.verify('cn', FETCH, SEQUENCE[:3])
        self.clear()
        self.command(sid, 'zai_coding_fetch', args)
        self.verify('global', FETCH)
        self.assertEqual(self.glob.args, [{'url': args['url'], 'no_cache': True}])

    def test_response_failures_no_replay_no_wrong_destination_no_secret(self):
        saved = self.api('GET', '/api/config')
        # Same-region pool for coverage: unknown outcomes must not reach cn2, despite it being ready.
        primary = saved['config']['fetch']['providers']['cn']
        primary.pop('credential_id')
        primary['credential_ids'] = ['cn', 'cn2']
        self.api('PUT', '/api/config', saved)
        sid = self.session()
        for mode, marker in [('unknown_reply', 'unsupported tool result'), ('is_error', 'quota exhausted'),
                             ('rpc_error', 'key was refused'), ('reflected', 'unsupported tool result'),
                             ('timeout', 'timed out'), ('disconnect', 'connection failed')]:
            with self.subTest(mode=mode):
                self.cn.modes[FETCH, 'cn'] = mode
                text = self.command(sid, 'zhipu_coding_fetch', {'url': 'https://example.invalid/'}, False)
                self.assertIn(marker, text)
                for key in SECRETS.values():
                    self.assertNotIn(key, text)
                self.verify('cn', FETCH)
                self.clear()
        for mode, marker in [(401, 'authentication was refused'), (403, 'access was denied'),
                             (429, 'usage is limited'), ('redirect', 'redirects are refused'),
                             ('legacy_sse', 'invalid or unsupported reply')]:
            with self.subTest(mode=mode):
                self.glob.modes[SEARCH, 'global'] = mode
                text = self.command(sid, 'zai_coding_search', {'query': 'test'}, False)
                self.assertIn(marker, text)
                for key in SECRETS.values():
                    self.assertNotIn(key, text)
                self.verify('global', SEARCH, SEQUENCE[:1])
                self.clear()
        log = (self.root / 'server.log').read_text()
        for key in SECRETS.values():
            self.assertNotIn(key, log)

    def test_definitive_pre_call_limit_can_switch_inside_explicit_same_region_pool(self):
        saved = self.api('GET', '/api/config')
        service = saved['config']['search']['providers']['cn']
        service.pop('credential_id')
        service['credential_ids'] = ['cn', 'cn2']
        self.api('PUT', '/api/config', saved)
        self.cn.modes[SEARCH, 'cn'] = 429
        self.check('search', 'cn')
        self.assertEqual(self.cn.calls, [(SEARCH, 'initialize', 'cn')] + [(SEARCH, m, 'cn2') for m in SEQUENCE])
        self.assertEqual((self.glob.calls, self.sink.calls), ([], []))
        self.assertTrue(all(self.cn.valid))

    def assert_diagnostic(self, payload, kind, stage, reason, *, unsupported=False):
        error = payload['error']
        if kind == 'search':
            self.assertEqual(error['code'], 'upstream.unsupported' if unsupported else 'upstream.malformed')
        else:
            self.assertEqual(error['code'], 'fetch.check_failed')
            self.assertEqual(set(error['details']), {'mcp_read'})
            self.assertEqual(error['message'], 'The configured fetch provider could not complete the check')
        self.assertEqual(error['details']['mcp_read'], {'stage': stage, 'reason': reason})
        for secret in (*SECRETS.values(), 'prose with an unrelated query', 'user:pass', 'synthetic-unsupported'):
            self.assertNotIn(secret, str(payload))

    def test_cn_observed_streamable_profile_with_synthetic_schema(self):
        for kind, path in [('search', SEARCH), ('fetch', FETCH)]:
            for mode in ('cn_profile', 'cn_profile_missing_required', 'cn_profile_empty_required',
                         'cn_profile_url_format' if kind == 'fetch' else 'cn_profile_modern'):
                with self.subTest(kind=kind, mode=mode):
                    self.cn.modes[path, 'cn'] = mode
                    payload = self.check(kind, 'cn')
                    self.verify('cn', path)
                    if kind == 'search':
                        self.assertEqual(self.cn.args, [{'search_query': 'Wish'}])
                        self.assertEqual([x['title'] for x in payload['results']],
                                         ['Synthetic search hit', 'Another hit'])
                        self.assertEqual(payload['results'][0]['snippet'], 'Synthetic excerpt')
                    else:
                        self.assertEqual(self.cn.args, [{'url': 'https://example.com'}])
                        self.assertEqual(payload['title'], 'Synthetic reader')
                        self.assertTrue(payload['content'].startswith('Synthetic reader text'))
                    self.clear()

    def test_double_text_supported_and_triple_or_invalid_text_rejected_on_both_regions(self):
        for region in ('cn', 'global'):
            for kind, path in [('search', SEARCH), ('fetch', FETCH)]:
                for mode, stage, reason in (
                    ('plain_text', None, None), ('wrapped', None, None),
                    ('triple', 'result_decode', 'text_nesting_limit'),
                    ('nested_prose', 'result_decode', 'nested_text_not_json'),
                    ('nested_scalar', 'result_decode', 'text_value_type'),
                    ('escaped_reflection', 'result_decode', 'credential_reflection'),
                    ('bad_entry', 'result_validate', 'search_entry_url' if kind == 'search' else 'reader_body'),
                    ('bad_rpc_id', 'tools_call', 'rpc_id'),
                ):
                    with self.subTest(region=region, kind=kind, mode=mode):
                        self.wires[region].modes[path, region] = mode
                        payload = self.check(kind, region, 400 if stage else 200)
                        self.verify(region, path)
                        if stage:
                            self.assert_diagnostic(payload, kind, stage, reason)
                        else:
                            self.assertTrue(payload['results' if kind == 'search' else 'content'])
                        self.clear()
        for secret in SECRETS.values():
            self.assertNotIn(secret, (self.root / 'server.log').read_text())

    def test_incompatible_handshake_discovery_and_schemas_do_not_call(self):
        for kind, path in [('search', SEARCH), ('fetch', FETCH)]:
            for region, mode, stage, reason, unsupported in (
                ('cn', 'unknown_version', 'initialize', 'protocol_version', False),
                ('cn', 'legacy_sse', 'initialize', 'sse_frame', False),
                ('global', 'legacy_version', 'initialize', 'protocol_version', False),
                ('global', 'similar_tool', 'tools_list', 'tool_not_found', False),
                ('cn', 'cn_profile_similar_tool', 'tools_list', 'tool_not_found', False),
                ('cn', 'cn_profile_duplicate', 'tools_list', 'tool_duplicate', False),
                ('cn', 'cn_profile_extra_required', 'tools_list', 'required_arguments', True),
                ('cn', 'cn_profile_wrong_type', 'tools_list', 'argument_schema', True),
                ('cn', 'cn_profile_unknown_constraint', 'tools_list', 'argument_schema', True),
                *([('cn', 'cn_profile_ambiguous', 'tools_list', 'tool_duplicate', False)] if kind == 'search' else []),
            ):
                with self.subTest(kind=kind, region=region, mode=mode):
                    self.wires[region].modes[path, region] = mode
                    payload = self.check(kind, region, 400)
                    self.assert_diagnostic(payload, kind, stage, reason, unsupported=unsupported)
                    self.verify(region, path, SEQUENCE[:1 if stage == 'initialize' else 3])
                    self.clear()

    def test_oversize_wire_is_rejected_with_one_call(self):
        for kind, path, mode in [('search', SEARCH, 'oversize_json'), ('fetch', FETCH, 'oversize_sse')]:
            self.cn.modes[path, 'cn'] = mode
            payload = self.check(kind, 'cn', 400)
            self.assert_diagnostic(payload, kind, 'tools_call', 'body_too_large')
            self.verify('cn', path)
            self.clear()

    def test_definitive_http_refusal_after_submission_does_not_switch_accounts(self):
        saved = self.api('GET', '/api/config')
        for kind in ('search', 'fetch'):
            provider = saved['config'][kind]['providers']['cn']
            provider.pop('credential_id')
            provider['credential_ids'] = ['cn', 'cn2']
        self.api('PUT', '/api/config', saved)
        for kind, path, status in [('search', SEARCH, 429), ('fetch', FETCH, 401)]:
            self.cn.modes[path, 'cn'] = f'call_{status}'
            error = self.check(kind, 'cn', 400)['error']
            self.verify('cn', path)
            if kind == 'search':
                self.assertEqual(error['code'], 'upstream.failed')
                self.assertEqual(error['details'], {'status': status, 'retry_after_ms': 60000})
            else:
                self.assertEqual(error['code'], 'fetch.check_failed')
                self.assertIsNone(error['details'])
            for secret in SECRETS.values():
                self.assertNotIn(secret, str(error))
            self.clear()
