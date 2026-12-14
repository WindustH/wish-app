"""Exact command spellings and provider choice against local model/image servers."""
from http.server import ThreadingHTTPServer
import json
import subprocess
import threading

from wish_test.image import ImageUpstream
from wish_test.server import ServerTestCase


class SelectionTests(ServerTestCase):
    def test_exact_command_names(self):
        def help_for(*command):
            return subprocess.run([self.binary, *command, '--help'], text=True, capture_output=True, timeout=5)

        for name in ('ask_user', 'image_generate', 'web_search', 'web_fetch'):
            with self.subTest(name=name):
                self.assertIn(name, help_for().stdout)
                self.assertIn('wish ' + name, help_for(name).stdout)
        for args in [('askuser',), ('image-generate',), ('image', 'generate'), ('websearch',),
                     ('webfetch',), ('ask-user',), ('web-search',), ('web-fetch',)]:
            with self.subTest(args=args):
                self.assertNotEqual(help_for(*args).returncode, 0)

    def images(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), ImageUpstream)
        server.seen = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        settings = self.api('GET', '/api/config')
        config = settings['config']
        config['accounts']['fixture'] = {'name': 'Fixture', 'preset': 'custom', 'api_key': 'synthetic-only'}
        presets = {p['id']: p for p in self.api('GET', '/api/image-presets')['presets']}
        services = {'first': 'openai_images', 'second': 'seedream_ark_images', 'third': 'openai_images',
                    'off': 'openai_images', 'unordered': 'openai_images'}
        config['image_generation'] = {'order': ['first', 'second', 'third', 'off'], 'providers': {
            name: {'preset': preset, 'credential_id': 'fixture', 'model': presets[preset]['model'],
                   'enabled': name != 'off', 'proxy_enabled': False,
                   'base_url': f'http://127.0.0.1:{server.server_port}/{name}'}
            for name, preset in services.items()}}
        self.api('PUT', '/api/config', settings)
        return server.seen

    def test_shortcut_selects_one_service_without_fallback(self):
        seen = self.images()
        sid = self.create(model='run-command', shell=True)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'image_generate': True, 'image_generate_delivery': 'command'})
        code, result = self.run_command(sid, 'wish image_generate list')
        self.assertEqual(code, 0, result)
        self.assertNotIn('synthetic-only', result)
        self.assertEqual({row['tool']: row['services'] for row in json.loads(result)['tools']},
                         {'openai_image': ['first', 'third'], 'seedream_image': ['second']})
        self.assertEqual(seen, [])
        for name in ('first', 'second', 'third'):
            suffix = '' if name == 'first' else f' --service {name}'
            code, result = self.run_command(sid, 'wish image_generate "A lake"' + suffix)
            self.assertEqual(code, 0, result)
            self.assertEqual(json.loads(result)['provider'], name)
            self.assertTrue(seen[-1][1].startswith('/' + name + '/'))
        for name in ('missing', 'off', 'unordered'):
            self.assertNotEqual(self.run_command(sid, f'wish image_generate lake --service {name}')[0], 0)
        self.assertEqual(len(seen), 3)

    def test_discovery_never_falls_through_to_paid_generation(self):
        seen = self.images()
        sid = self.create(model='run-command', shell=True)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'image_generate': True})
        for bad in ['extension search image', 'extension inspect openai_image',
                    'extension call openai_image --json \'{"prompt":"old"}\'',
                    'image_generate list --unknown', 'image_generate inspect', 'image_generate call',
                    'image_generate inspect openai_image extra', 'image_generate call openai_image',
                    'image_generate --service first list', 'web_search inspect openai_image',
                    'web_fetch call openai_image --json \'{"prompt":"cross-category"}\'']:
            with self.subTest(bad=bad):
                code, text = self.run_command(sid, 'wish ' + bad)
                self.assertNotEqual(code, 0, text)
        code, text = self.run_command(sid, 'wish image_generate list mask')
        self.assertEqual(code, 0, text)
        self.assertEqual(json.loads(text)['tools'], [])
        self.assertEqual(seen, [])
        code, text = self.run_command(sid, 'wish image_generate -- list')
        self.assertEqual(code, 0, text)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][3]['prompt'], 'list')

    def test_advertised_tool_selects_service_and_rejects_unregistered_targets(self):
        seen = self.images()
        sid = self.create(model='preempt-tools')
        self.api('PUT', f'/api/sessions/{sid}/tools', {'image_generate': True, 'image_generate_delivery': 'tool'})
        self.api('POST', f'/api/sessions/{sid}/context/clear')

        def request(**args):
            self.preempt_calls(sid, [{'name': 'extension_tools', 'arguments': args}])
            state = self.wait_finished(sid, drain_queue=True, timeout=10)
            self.assertEqual(state['status']['last_operation']['outcome'], 'Completed')
            last = self.upstream.requests[-1]
            return next(m['content'] for m in reversed(last['messages']) if m['role'] == 'tool')

        result = request(action='search', tags=['image'])
        self.assertIn('third', result)
        result = request(action='inspect', tool='openai_image')
        self.assertIn('third', result)
        self.assertEqual(len(seen), 0)
        arguments = json.dumps({'prompt': 'test', 'service': 'third'})
        result = request(action='call', tool='openai_image', arguments_json=arguments)
        self.assertIn('third', result)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0][1].startswith('/third/'))
        for name in ('extension_tools', 'shell', 'seedream_image'):
            request(action='call', tool=name, arguments_json=arguments)
        request(action='call', tool='openai_image', arguments_json=arguments, tags=['image'])
        request(action='call', tool='openai_image', arguments_json='[]')
        self.api('PUT', f'/api/sessions/{sid}/tools', {'image_generate': False})
        request(action='call', tool='openai_image', arguments_json=arguments)
        self.assertEqual(len(seen), 1)
