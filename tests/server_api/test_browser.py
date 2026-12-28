"""Independent server Chromium and device browser command delivery."""
import http.client
import json
import os
import shlex
import shutil
import subprocess
import unittest
from wish_test.contract import WIRE
from wish_test.server import ServerTestCase
from wish_test.upstream import Upstream


class BrowserPage(Upstream):
    def do_GET(self):
        if self.path == '/browser-fixture':
            self.server.fixture_seen = True
            page = b'<title>Shared page</title><h1>Form</h1><input aria-label="Name"><button onclick="this.innerText=123">Apply</button>'
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', str(len(page)))
            self.end_headers()
            self.wfile.write(page)
        else:
            super().do_GET()


class BrowserTests(ServerTestCase):
    upstream_handler = BrowserPage

    def enable(self, sid):
        config = self.api('GET', '/api/config')
        path = os.environ.get('CHROME') or next((shutil.which(n) for n in ('google-chrome-stable', 'chromium', 'google-chrome') if shutil.which(n)), None)
        if not path:
            self.skipTest('Chromium is required')
        config['config']['browser_executable'] = path
        self.api('PUT', '/api/config', config)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'browser': True})

    def command(self, sid, **body):
        code, text = self.run_command(sid, 'wish browser --output-json --json ' + shlex.quote(json.dumps(body)))
        self.assertEqual(0, code, text)
        return json.loads(text)

    def test_server_actions_without_viewer(self):
        sid = self.create(model='run-command', shell=True)
        prefix = f'/api/sessions/{sid}/browser'
        self.api('POST', prefix + '/connect?target=client', {}, expected=409)
        self.enable(sid)
        url = f'http://127.0.0.1:{self.upstream.server_port}/browser-fixture'
        state = self.command(sid, action='open', url=url)
        self.assertEqual(self.command(sid, action='wait', selector='button'), {'matched': True})
        self.assertIn('Form', self.command(sid, action='read', section='Form')['text'])
        second = self.command(sid, action='new_tab', url=url)
        self.assertNotEqual(state['tab'], second['tab'])
        self.assertEqual(self.command(sid, action='tabs')['active'], second['tab'])
        self.assertEqual(self.command(sid, action='switch_tab', tab=state['tab'])['tab'], state['tab'])
        self.command(sid, action='close_tab', tab=second['tab'])
        field = next(el['ref'] for el in state['elements'] if el['name'] == 'Name')
        self.command(sid, action='fill', ref=field, text='hello')
        self.assertEqual(self.command(sid, action='evaluate',
            script='async ({n}) => document.querySelector("input").value.repeat(n)', args={'n': 2}), 'hellohello')
        shot = self.command(sid, action='screenshot')
        self.assertGreater(shot['bytes'], 300)
        large = self.command(sid, action='evaluate', script='() => "x".repeat(30000)')
        self.assertGreater(large['bytes'], 30000)
        env = self.api('GET', f'/api/sessions/{sid}/environment')
        shot_id = env.get(shot['resource'].lstrip('$'), shot['resource'])
        large_id = env.get(large['resource'].lstrip('$'), large['resource'])
        visible_ids = {item['id'] for item in self.api('GET', f'/api/sessions/{sid}/resources')['items']}
        self.assertNotIn(shot_id, visible_ids)
        self.assertNotIn(large_id, visible_ids)
        all_resources = {item['id']: item for item in self.api('GET', f'/api/sessions/{sid}/resources?include_hidden=true')['items']}
        self.assertIn(shot_id, all_resources)
        self.assertIn(large_id, all_resources)
        self.assertFalse(all_resources[shot_id]['visible'])
        self.assertFalse(all_resources[large_id]['visible'])
        for bid in (shot_id, large_id):
            status, _ = self.raw('GET', f'/api/sessions/{sid}/resources/{bid}', {'Authorization': 'Bearer test-secret'})
            self.assertEqual(status, 200)
        for query in ('', '?target=server'):
            status, _, _ = self.exchange('POST', prefix + '/connect' + query,
                                         {'Authorization': 'Bearer test-secret'}, {})
            self.assertEqual(status, 400)
        self.command(sid, action='open', url=url)
        code, text = self.run_command(sid, 'wish browser --json '+shlex.quote(json.dumps({'action':'click','ref':field})))
        self.assertNotEqual(code, 0)
        self.assertIn('stale_ref', text)
        # Server Chromium exists, but an unattached idle instance isn't a connected device.
        self.api('DELETE', f'/api/sessions/{sid}', expected=204)

    def test_direct_browser_without_shell(self):
        sid = self.create(model='preempt-tools', shell=False)
        self.enable(sid)
        self.preempt_calls(sid, [{'name':'browser','arguments':{'action':'evaluate','script':'async () => 6 * 7'}}])
        self.wait_finished(sid, drain_queue=True)
        entries = self.all_items(f'/api/sessions/{sid}/entries')
        results = [e['message']['ToolResult']['content'] for e in entries if 'ToolResult' in e['message']]
        self.assertIn({'status': 'success', 'output': 42}, results)
        self.preempt_calls(sid, [{'name': 'browser', 'arguments': {'action': 'screenshot'}}])
        self.wait_finished(sid, drain_queue=True)
        shots = [e['message']['ToolResult']['content'] for e in self.all_items(f'/api/sessions/{sid}/entries')
                 if 'ToolResult' in e['message']
                 and isinstance(e['message']['ToolResult']['content'].get('output'), dict)
                 and 'resource' in e['message']['ToolResult']['content']['output']]
        [shot] = shots
        self.assertEqual(shot['status'], 'success')
        projected = json.loads(shot['model_text'])
        self.assertNotIn('model_value', shot)
        env = self.api('GET', f'/api/sessions/{sid}/environment')
        self.assertTrue(projected['resource'].startswith('$WISH_RESOURCE_ID_'))
        self.assertEqual(env[projected['resource'][1:]], shot['output']['resource'])
        self.assertTrue(projected['path'].startswith('$WISH_RESOURCE_ROOT/'))
        self.assertEqual(self.expand_model_text(sid, projected['path']), shot['output']['path'])
        self.assertEqual(projected['bytes'], shot['output']['bytes'])

    def test_restricted_browser_does_not_contact_local_fixture(self):
        sid = self.create(model='preempt-tools', shell=False)
        self.enable(sid)
        self.upstream.fixture_seen = False
        self.preempt_calls(sid, [{'name':'browser','arguments':{'action':'open','target':'server',
            'url':f'http://127.0.0.1:{self.upstream.server_port}/browser-fixture'}}])
        self.wait_finished(sid, drain_queue=True)
        self.assertFalse(self.upstream.fixture_seen)
        self.api('DELETE', f'/api/sessions/{sid}', expected=204)

    def test_independent_client_target(self):
        sid = self.create(model='run-command', shell=True)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'browser': True})
        path = f'/api/sessions/{sid}/browser'
        def attach():
            ticket = self.api('POST', path + '/connect?target=client', {})['ticket']
            return f'ws://127.0.0.1:{self.port}{path}/socket?ticket={ticket}'

        targets = self.command(sid, action='targets')
        self.assertFalse(targets['client']['connected'])
        self.assertIn('observe', targets['client']['actions'])
        script = """
          const ws = new WebSocket(process.argv[1]);
          const timer = setTimeout(() => process.exit(3), 30000);
          ws.onmessage = ({data}) => {
            const msg = JSON.parse(data);
            if (msg.error) { console.log(JSON.stringify(msg)); ws.close(); return; }
            if (msg.type === 'ready') { console.log('ready'); return; }
            if (msg.type === 'command') ws.send(JSON.stringify({id:msg.id,result:{where:'local fixture',action:msg.args.action}}));
          };
          ws.onclose = () => clearTimeout(timer);
        """
        # Two tickets can be issued while unoccupied. Only one can attach.
        first, second = attach(), attach()
        with subprocess.Popen(['node','-e',script,first],stdout=subprocess.PIPE,text=True) as device:
            self.addCleanup(lambda: device.kill() if device.poll() is None else None)
            self.assertEqual(device.stdout.readline().strip(), 'ready')
            contract = WIRE
            self.assertEqual(self.api('POST', path + '/connect?target=client', {}, expected=409),
                             contract['http']['browser_occupied']['body'])
            duplicate = subprocess.check_output(['node','-e',script,second],timeout=5,text=True)
            self.assertEqual(json.loads(duplicate), contract['ws']['browser_occupied'])
            self.assertTrue(self.command(sid, action='targets')['client']['connected'])
            self.assertEqual(self.command(sid, target='client', action='observe'),
                             {'where':'local fixture','action':'observe'})
            rc, detail = self.run_command(sid, """wish browser --json '{"action":"observe"}'""")
            self.assertNotEqual(rc,0)
            self.assertIn('choose target',detail)
            self.api('PUT', f'/api/sessions/{sid}/tools', {'browser': False})
            device.wait(timeout=5)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'browser': True})
        rc, detail = self.run_command(sid, """wish browser --json '{"target":"client","action":"observe"}'""")
        self.assertNotEqual(rc,0)
        self.assertIn('disconnected',detail)

    def test_two_frontends_can_use_separate_sessions_and_handoff(self):
        first = self.create(model='run-command', shell=True)
        second = self.create(model='run-command', shell=True)
        for sid in [first, second]:
            self.api('PUT', f'/api/sessions/{sid}/tools', {'browser': True})
        peer_script = """
          const ws = new WebSocket(process.argv[1]);
          ws.onmessage = ({data}) => {
            const message = JSON.parse(data);
            if (message.type === 'command') {
              ws.send(JSON.stringify({id:message.id, result:process.argv[2]}));
            } else {
              console.log(message.error_code || message.type);
              if (message.error) ws.close();
            }
          };
          process.stdin.resume();
          process.stdin.once('data', () => ws.close());
          ws.onclose = () => process.exit(0);
          setTimeout(() => process.exit(2), 30000).unref();
        """
        def ticket(sid):
            path = f'/api/sessions/{sid}/browser'
            grant = self.api('POST', path + '/connect?target=client', {})['ticket']
            return f'ws://127.0.0.1:{self.port}{path}/socket?ticket={grant}'
        def start(sid, name, url=None):
            url = url or ticket(sid)
            peer = subprocess.Popen(['node', '-e', peer_script, url, name],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            def close():
                if peer.poll() is None:
                    peer.kill()
                peer.communicate()
            self.addCleanup(close)
            return peer
        grants = [ticket(first), ticket(first)]
        desktop, phone = start(first, 'desktop', grants[0]), start(first, 'phone', grants[1])
        outcomes = [p.stdout.readline().strip() for p in (desktop, phone)]
        self.assertCountEqual(outcomes, ['ready', 'browser.client_already_connected'])
        index = outcomes.index('ready')
        winner, winner_name = [(desktop, 'desktop'), (phone, 'phone')][index]
        next_name = ['phone', 'desktop'][index]
        other_session = start(second, next_name)
        self.assertEqual(other_session.stdout.readline().strip(), 'ready')
        def observe(sid):
            return self.command(sid, target='client', action='observe')
        self.assertEqual(observe(first), winner_name)
        self.assertEqual(observe(second), next_name)
        winner.stdin.write('close\n')
        winner.stdin.flush()
        winner.wait(timeout=5)
        self.assertFalse(self.command(first, action='targets')['client']['connected'])
        replacement = start(first, next_name)
        self.assertEqual(replacement.stdout.readline().strip(), 'ready')
        self.assertEqual(observe(first), next_name)
        self.assertEqual(observe(second), next_name)
