"""Legacy built-in media settings are ignored; recorded media and history are not."""
from contextlib import closing
import json
import shlex
import sqlite3

from wish_test.library import LibraryTestCase
from wish_test.media import MP4, WAV
from wish_test.upstream import Upstream


RETIRED_SERVICES = ('video_generation', 'audio_generation', 'audio_transcription')
RETIRED_SWITCHES = {
    key: value
    for name in ('video_generate', 'audio_generate', 'audio_transcribe')
    for key, value in ((name, True), (name + '_delivery', 'tool'))
}


class RetiredMediaWire(Upstream):
    def do_POST(self):
        if self.path.startswith('/retired/'):
            self.server.retired_requests.append(self.path)
            return self.reply({'error': 'retired fixture must never be called'}, 400)
        super().do_POST()


class RetiredMediaTests(LibraryTestCase):
    upstream_handler = RetiredMediaWire

    def test_retired_extensions_cannot_be_discovered_or_invoked(self):
        self.upstream.retired_requests = []
        base = f'http://127.0.0.1:{self.upstream.server_port}'
        settings = self.api('GET', '/api/config')
        settings['config']['accounts']['shared'] = {'api_key': 'synthetic-key'}
        settings['config']['search'] = {'order': ['search'], 'providers': {'search': {
            'preset': 'zai_search', 'credential_id': 'shared', 'base_url': base,
        }}}
        for kind, preset, model in [
            ('video_generation', 'minimax_h3', 'MiniMax-H3'),
            ('audio_generation', 'deepseek_speech', 'tts'),
            ('audio_transcription', 'deepseek_asr', 'asr'),
        ]:
            settings['config'][kind] = {'order': ['old'], 'providers': {'old': {
                'preset': preset, 'model': model, 'credential_id': 'shared',
                'base_url': base + '/retired', 'proxy_enabled': False,
            }}}
        self.api('PUT', '/api/config', settings)
        sid = self.create(model='run-command', shell=True)
        path = f'/api/sessions/{sid}'
        self.api('PUT', path + '/tools', {**RETIRED_SWITCHES, 'web_search': True})
        audio = self.upload(sid, WAV)
        # Keep the disposable session token out of shell output and model requests.
        credential = self.root / 'extension-token'
        code, text = self.run_command(sid, 'umask 077; printf %s "$WISH_SESSION_TOKEN" > ' + shlex.quote(str(credential)))
        self.assertEqual(code, 0, text)
        token = credential.read_text()
        credential.unlink()
        bridge = {'Authorization': f'Bearer {token}'}

        code, text = self.run_command(sid, 'wish web_search list')
        self.assertEqual(code, 0, text)
        self.assertIn('zai_search', {row['tool'] for row in json.loads(text)['tools']})
        for tag, tool, args in [
            ('video', 'minimax_video', {'prompt': 'test'}),
            ('audio', 'deepseek_speech', {'text': 'test'}),
            ('asr', 'deepseek_transcribe', {'audio': audio}),
        ]:
            with self.subTest(tool=tool):
                code, text = self.run_command(sid, f'wish web_search list {tag}')
                self.assertEqual(code, 0, text)
                self.assertEqual(json.loads(text)['tools'], [])
                code, text = self.run_command(sid, f'wish web_search inspect {tool}')
                self.assertNotEqual(code, 0, text)
                self.assertIn('unknown extension tool', text)
                code, text = self.run_command(sid, f'wish web_search call {tool} --json ' + shlex.quote(json.dumps(args)))
                self.assertNotEqual(code, 0, text)
                status, _, payload = self.exchange('POST', path + '/commands/' + tool, bridge, args)
                self.assertEqual((status, json.loads(payload)['error']['code']), (404, 'request.not_found'))
        self.assertEqual(self.upstream.retired_requests, [], 'retired tools must not reach former providers')

    def test_legacy_config_and_descriptor_load_without_losing_media_or_history(self):
        sid = self.create(model='run-command', shell=True)
        path = f'/api/sessions/{sid}'
        tools = self.api('PUT', path + '/tools', {'image_generate': True})['session']['tools']
        self.assertEqual(self.run_command(sid, 'wish session list')[0], 0)
        resources = {self.upload(sid, data): (mime, data) for mime, data in [('video/mp4', MP4), ('audio/wav', WAV)]}
        video = next(resource for resource, (mime, _) in resources.items() if mime == 'video/mp4')
        history = {
            'arguments': {'prompt': 'A historical video'},
            'content': {'status': 'success', 'output': {'artifacts': [{'id': video, 'mime_type': 'video/mp4'}]}},
        }
        defaults = self.api('GET', '/api/defaults')['defaults']['tools']
        self.stop()

        # Put the old wire shapes on disk; going through the current API would already strip them.
        config = json.loads(self.config.read_text())
        config.setdefault('defaults', {})['tools'] = {**defaults, **RETIRED_SWITCHES}
        config['accounts'] = {'old-media': {'preset': 'custom', 'api_key': 'historical-secret'}}
        config.update({section: {'order': ['historic'], 'providers': {'historic': {
            'preset': 'no-longer-known', 'model': 'old', 'credential_id': 'deleted-account',
        }}} for section in RETIRED_SERVICES})
        self.config.write_text(json.dumps(config))
        data = self.root / 'data'
        with closing(sqlite3.connect(data / 'management.sqlite')) as db, db:
            raw, = db.execute('SELECT record FROM sessions WHERE id=?', (sid,)).fetchone()
            record = json.loads(raw)
            record['session']['tools'].update(RETIRED_SWITCHES)
            db.execute('UPDATE sessions SET record=? WHERE id=?', (json.dumps(record), sid))

        # Turn a durable paired command observation into a historical media call/result.
        # Seed a stale model-tool definition separately, so a load cannot discard history as a side effect.
        legacy_tool = {'name': 'minimax_video', 'description': 'Legacy video generation',
                       'input_schema': {'type': 'object'}}
        replaced = set()
        with closing(sqlite3.connect(data / 'wish.sqlite')) as db, db:
            rows = db.execute("SELECT i.list, i.position, i.value, k.name FROM wish_items i "
                              "JOIN wish_list_keys k ON k.id=i.list "
                              "WHERE k.name LIKE '%/generations' OR k.name LIKE '%/events'").fetchall()
            self.assertTrue(any(key.endswith('/generations') for *_, key in rows))
            for list_id, pos, raw, key in rows:
                value = json.loads(raw)
                if key.endswith('/generations'):
                    value['config']['tools'].append(legacy_tool)
                else:
                    event = value.get('Application', {})
                    if event.get('name') != 'session' or event.get('type') != 'command_tool_use':
                        continue
                    event['name'] = legacy_tool['name']
                    event['arguments'] = history['arguments']
                    replaced.add('arguments')
                db.execute('UPDATE wish_items SET value=? WHERE list=? AND position=?',
                           (json.dumps(value).encode(), list_id, pos))
        self.assertEqual(replaced, {'arguments'})

        self.start()
        view = self.api('GET', path)
        self.assertEqual(view['session']['tools'], tools)
        self.assertIn('extension_tools', {tool['name'] for tool in view['status']['config']['tools']})
        self.assertNotIn(legacy_tool['name'], {tool['name'] for tool in view['status']['config']['tools']})
        self.assertEqual(self.api('GET', '/api/defaults')['defaults']['tools'], defaults)
        current = self.api('GET', '/api/config')
        self.assertTrue(set(RETIRED_SERVICES).isdisjoint(current['config']))
        self.assertEqual(current['config']['accounts']['old-media']['api_key'], '<redacted>')
        self.api('PUT', '/api/config', current)
        saved = json.loads(self.config.read_text())
        self.assertTrue(set(RETIRED_SERVICES).isdisjoint(saved))
        self.assertTrue(RETIRED_SWITCHES.keys().isdisjoint(saved['defaults']['tools']))
        self.assertEqual(saved['accounts']['old-media']['api_key'], 'historical-secret')

        [use] = [event for event in self.application_events(sid) if event.get('name') == legacy_tool['name']]
        self.assertEqual(use['arguments'], history['arguments'])
        catalog = {row['id']: row for row in self.api('GET', path + '/resources')['items']}
        for resource, (mime, body) in resources.items():
            with self.subTest(mime=mime):
                self.assertEqual(catalog[resource]['mime_type'], mime)
                grant = self.api('POST', path + '/resources/' + resource + '/playback', {})
                status, headers, ranged = self.exchange('GET', '/api' + grant['path'], {'Range': 'bytes=0-31'})
                self.assertEqual((status, headers['content-type'], ranged), (206, mime, body[:32]))
