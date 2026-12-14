"""Exercise scoped runtime actions using an isolated backend and a local model fixture."""
import hashlib
import http.client
import json
import secrets
import time
import uuid
from contextlib import closing
from wish_test.server import ServerTestCase


class RuntimeAccess(ServerTestCase):
    def grant(self, sid):
        self.key = 'wish_app_' + secrets.token_hex(32)
        self.file = self.config.with_name('applications.json')
        self.file.write_text(json.dumps([dict(session=sid, name='test',
            sha256=hashlib.sha256(self.key.encode()).hexdigest(), allow=['input', 'current_run'])]))

    def app(self, path, body=None, expected=200):
        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=4)) as conn:
            conn.request('GET' if body is None else 'POST', '/api/' + path,
                         None if body is None else json.dumps(body),
                         {'Authorization': 'Bearer ' + self.key, 'X-Wish-Api-Contract': '5',
                          'Content-Type': 'application/json'})
            response = conn.getresponse()
            result = response.read()
            self.assertEqual(response.status, expected, result)
            return json.loads(result)

    def test_scoped_run_correlation(self):
        sid = self.create(model='run-command', shell=True)
        self.grant(sid)
        path = f'sessions/{sid}/'
        self.assertIsNone(self.app(path+'runs/current')['run'])
        for forbidden in ('sessions', 'config', path+'history', path+'events', path+'tasks',
                          f'sessions/{self.create()}/runs/current'):
            self.app(forbidden, expected=401)
        self.app(path+'run', {}, 401)
        self.app(path+'input', {'text':'steer'}, 400)
        rid = str(uuid.uuid4())
        body = dict(text='echo "$WISH_SESSION $WISH_RUN_ID $WISH_INPUT_REQUEST_ID" > binding; sleep 0.6',
                    mode='queue', request_id=rid, metadata={'test':1})
        receipt = self.app(path+'input', body, 202)
        self.assertEqual(receipt, self.app(path+'input', body, 202))
        for _ in range(120):
            if (self.root/'binding').exists():
                break
            time.sleep(.025)
        current = self.app(path+'runs/current')['run']
        self.assertEqual(current['input_request_id'], rid)
        self.assertEqual((self.root/'binding').read_text().split(), [sid, current['run_id'], rid])
        status = self.wait_finished(sid, drain_queue=True)['status']
        self.assertEqual(status['last_operation']['run'], current)
        self.assertIsNone(self.app(path+'runs/current')['run'])
        self.file.unlink()
        self.app(path+'runs/current', expected=401)
