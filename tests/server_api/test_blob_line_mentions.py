"""Line mentions through the real CLI bridge, direct resource tool and persisted history."""
import json
import shlex
import subprocess

from wish_test.server import ServerTestCase

MAX_LINE = 9_007_199_254_740_991


class ResourceLineMentionTests(ServerTestCase):
    def command(self, session, command, status=0):
        output = self.api('POST', f'/api/sessions/{session}/tasks', {
            'action': 'execute', 'operation': {
                'operation': 'start', 'command': command, 'timeout': 3,
            },
        })
        self.assertEqual(output['process']['exit_code'], status, output)
        return output['text']

    def expand(self, sid, result):
        return {**result, 'mention': {
            k: self.expand_model_text(sid, v) if isinstance(v, str) else v
            for k, v in result['mention'].items()
        }, 'markdown': self.expand_model_text(sid, result['markdown'])}

    def test_cli_literal_path_and_result_history_survive_restart(self):
        sid = self.create(shell=True)
        base = f'/api/sessions/{sid}'
        path = self.root / 'notes #line=22 [中文].txt'
        path.write_text('one line only\n')
        cmd = f'wish library mention {shlex.quote(path.name)} --label "Notes [here]"'
        schema = json.loads(self.command(sid, 'wish library --schema'))['input_schema']['properties']
        self.assertEqual({key: schema['line'][key] for key in ('type', 'minimum', 'maximum')},
                         {'type': 'integer', 'minimum': 1, 'maximum': MAX_LINE})

        anchored = self.expand(sid, json.loads(self.command(sid, cmd + ' --line 4294967296')))
        resource = anchored['mention']['id']
        href = f'wish://resource/{sid}/{resource}'
        self.assertEqual(anchored['markdown'], f'[Notes \\[here\\]](<{href}#line=4294967296>)')
        self.assertEqual(anchored['mention']['line'], 4_294_967_296)
        # The file really has just one line; the server does not clamp or reject this coordinate.
        self.assertEqual(self.api('GET', base + '/resources')['total'], 0)
        [entry] = self.api('GET', base + '/resources?include_hidden=true')['items']
        self.assertEqual(entry['id'], resource)
        self.assertEqual(entry['local_path'], str(path))
        self.assertFalse((self.root / 'data/resources' / sid / (resource + '.json')).exists())

        alias = next(k for k, v in self.api('GET', base + '/environment').items() if v == resource)
        maxed = self.expand(sid, json.loads(self.command(sid, f"wish library mention '$WISH_RESOURCE_ROOT/${alias}' --line {MAX_LINE}")))
        self.assertEqual(maxed['mention']['line'], MAX_LINE)
        self.assertTrue(maxed['markdown'].endswith(f'(<{href}#line={MAX_LINE}>)'))
        plain = self.expand(sid, json.loads(self.command(sid, cmd)))
        self.assertEqual(plain, {
            'mention': dict(owner=sid, id=resource, name='Notes [here]', mime_type=anchored['mention']['mime_type'], page=None, time=None),
            'markdown': f'[Notes \\[here\\]](<{href}>)',
        })
        legacy = self.expand(sid, json.loads(self.command(sid, cmd + ' --page 3 --time 12.5')))
        self.assertEqual(legacy, {
            'mention': {**plain['mention'], 'page': 3, 'time': 12.5},
            'markdown': f'[Notes \\[here\\]](<{href}?page=3&time=12.5>)',
        })

        def command_events():
            history = self.api('GET', base + '/history?limit=100')['items']
            events = [row['content']['value'].get('Application', {}) for row in history
                      if row['content']['kind'] == 'event']
            return [e for e in events if e.get('type') in ('command_tool_use', 'command_tool_result') and e.get('name') == 'library']

        events = command_events()
        self.assertEqual(len(events), 4)  # Schema discovery does not record a tool call; only invocation is recorded.
        self.assertTrue(all(e['type'] == 'command_tool_use' and 'call_id' not in e for e in events))
        [trace] = [e for e in events if e.get('arguments', {}).get('line') == MAX_LINE]
        self.assertEqual(trace['arguments']['action'], 'mention')
        self.stop(); self.start()
        self.assertEqual(command_events(), events)
        self.assertEqual(self.upstream.requests, [])

    def test_invalid_cli_and_json_arguments_do_not_link_or_display(self):
        sid = self.create(shell=True)
        path = self.root / 'not linked on invalid line.txt'
        path.write_text('a\nb\n')
        base = f'/api/sessions/{sid}/resources'
        for options in ('--line', "--line ''", '--line 0', '--line -1', '--line +1', '--line 1.0',
                        '--line 1e1', '--line ١', f'--line {MAX_LINE + 1}', f'--line {2**64}',
                        '--line 1 --line 1', '--line 1 --page 3', '--time 0 --line 1'):
            with self.subTest(options=options):
                output = self.command(sid, f'wish library mention {shlex.quote(path.name)} --visible {options}', 2)
                self.assertIn('line', output)
        for args in ({'line': n} for n in (False, None, '', '12', 0, -1, 1.0, MAX_LINE + 1)):
            with self.subTest(args=args):
                payload = json.dumps(dict(action='mention', source=path.name, visible=True, **args))
                self.assertIn('line', self.command(sid, 'wish library --json ' + shlex.quote(payload), 2))
        for extra in ({'page': 1}, {'time': 0}):
            payload = json.dumps(dict(action='mention', source=path.name, line=1, visible=True, **extra))
            self.assertIn('cannot be combined', self.command(sid, 'wish library --json ' + shlex.quote(payload), 2))
        self.assertEqual(self.api('GET', base + '?include_hidden=true')['total'], 0)
        self.assertEqual(path.read_text(), 'a\nb\n')
        payload = json.dumps(dict(action='mention', source=path.name, line=1))
        via_stdin = json.loads(self.command(sid, 'printf %s ' + shlex.quote(payload) + ' | wish library --stdin'))
        self.assertEqual(via_stdin['mention']['line'], 1)
        self.assertTrue(via_stdin['markdown'].endswith('#line=1>)'))
        self.assertEqual(self.upstream.requests, [])

    def test_direct_model_tool_and_offline_help(self):
        sid = self.create(model='resource-request', shell=True)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'library_delivery': 'tool'})
        path = self.root / 'program.rs'
        path.write_text('fn main() {}\n')
        anchor = dict(action='mention', source=str(path), line=MAX_LINE)
        denied = self.session_tool(sid, {**anchor, 'time': 0})
        self.assertEqual(denied['status'], 'failed')
        self.assertIn('cannot be combined', denied['message'])
        self.assertEqual(self.api('GET', f'/api/sessions/{sid}/resources?include_hidden=true')['total'], 0)
        allowed = self.session_tool(sid, anchor)
        self.assertEqual(allowed['status'], 'success', allowed)
        self.assertEqual(allowed['output']['mention']['line'], MAX_LINE)
        self.assertTrue(allowed['output']['markdown'].endswith(f'#line={MAX_LINE}>)'))
        self.assertIn('#line=42', json.dumps(self.active_messages(sid)))
        for args, needle in ((('library', '--help'), '--line N'), (('docs', 'getting-started'), '%231.txt#line=42'),
                             (('docs', 'tools-and-extensions'), 'mention.line')):
            with self.subTest(args=args):
                result = subprocess.run([self.binary, *args], text=True, capture_output=True, check=True, timeout=5)
                self.assertIn(needle, result.stdout)
