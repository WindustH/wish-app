"""Explicitly resume a suspended turn without replaying its unconfirmed tool dispatch."""
import json
from pathlib import Path
import subprocess
import time

from wish_test.server import ServerTestCase
from wish_test.upstream import Upstream


class BrowserToolModel(Upstream):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append(body)
        received = any(m['role'] == 'tool' for m in body['messages'])
        if received:
            message, finish = {'role': 'assistant', 'content': 'I have recorded the unknown result.'}, 'stop'
        else:
            message, finish = {'role': 'assistant', 'tool_calls': [{
                'id': 'fixture-action', 'type': 'function', 'function': {'name': 'browser',
                'arguments': json.dumps({'target': 'client', 'action': 'click', 'ref': 'fixture'})},
            }]}, 'tool_calls'
        self.reply({'id': 'fixture', 'object': 'chat.completion', 'model': 'fixture',
                    'choices': [{'index': 0, 'message': message, 'finish_reason': finish}]})


class UnknownResumeTests(ServerTestCase):
    upstream_handler = BrowserToolModel

    def test_explicit_http_run_reaches_model_with_original_unknown_result_without_replaying_tool(self):
        sid = self.create(shell=False)
        path = f'/api/sessions/{sid}'
        self.api('PUT', path + '/tools', {'browser': True, 'browser_delivery': 'tool'})
        count = Path(self.root) / 'device-dispatches.txt'
        script = r'''
const fs = require('node:fs');
const [url, path, mode] = process.argv.slice(1);
const ws = new WebSocket(url);
const timer = setTimeout(() => { process.exit(4); }, 12000);
ws.onmessage = ({data}) => {
  const m = JSON.parse(data);
  if (m.type === 'ready') console.log('ready');
  if (m.type !== 'command') return;
  // The mock records one harmless effect (a line) without executing any browser action.
  fs.appendFileSync(path, JSON.stringify(m.args) + '\n');
  if (mode === 'disconnect') ws.close(); // no result: the server cannot know whether it took effect
  else ws.send(JSON.stringify({id: m.id, result: {recorded: true}}));
};
ws.onerror = () => process.exit(3);
ws.onclose = () => clearTimeout(timer);
'''
        def attach(mode):
            ticket = self.api('POST', path + '/browser/connect?target=client', {})['ticket']
            device = subprocess.Popen(['node', '-e', script,
                f'ws://127.0.0.1:{self.port}{path}/browser/socket?ticket={ticket}', str(count), mode],
                stdout=subprocess.PIPE, text=True)
            def cleanup():
                if device.poll() is None:
                    device.terminate()
                device.wait(timeout=5)
                device.stdout.close()
            self.addCleanup(cleanup)
            self.assertEqual(device.stdout.readline().strip(), 'ready')
            return device

        first = attach('disconnect')
        self.api('POST', path + '/input', {'text': 'Dispatch the harmless fixture action.'}, expected=202)
        first.wait(timeout=5)
        state = self.wait_finished(sid, drain_queue=True, timeout=8)['status']
        self.assertEqual(state['phase'], 'Suspended')
        self.assertEqual(state['last_operation']['outcome'], 'ToolOutcomeUnknown')
        self.assertEqual(len(self.upstream.requests), 1)
        [dispatch] = count.read_text().splitlines()
        self.assertEqual(json.loads(dispatch)['action'], 'click')

        attach('acknowledge')  # a replay would now find a functioning device and be counted
        time.sleep(.2)
        self.assertEqual(len(self.upstream.requests), 1, 'no model continuation without explicit user action')
        self.assertEqual(count.read_text().splitlines(), [dispatch])
        self.api('POST', path + '/run', expected=202)
        state = self.wait_finished(sid, timeout=8)['status']
        self.assertEqual(state['last_operation']['outcome'], 'Completed')
        self.assertEqual(len(self.upstream.requests), 2)
        [prior] = [m for m in self.upstream.requests[1]['messages'] if m['role'] == 'tool']
        self.assertEqual(prior['tool_call_id'], 'fixture-action')
        self.assertIn('unknown', prior['content'].lower())
        self.assertEqual(count.read_text().splitlines(), [dispatch], 'resume did not re-dispatch the old tool')
