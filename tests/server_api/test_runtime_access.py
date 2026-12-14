"""Exercise scoped runtime actions using an isolated backend and a local model fixture."""
import hashlib
import http.client
import json
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from contextlib import closing
from wish_test.server import ServerTestCase
from wish_test.upstream import Upstream


class BoundaryModel(Upstream):
    """Two independent gates distinguish receipt, actual consumption and settlement."""
    def do_POST(self):
        if not hasattr(self.server, 'gates'):
            return super().do_POST()
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append(body)
        n = len(self.server.requests)
        if n <= len(self.server.gates):
            entered, release = self.server.gates[n - 1]
            entered.set()
            release.wait(12)
        try:
            self.reply({'choices': [{'message': {'role': 'assistant', 'content': f'answer-{n}'},
                                     'finish_reason': 'stop'}]})
        except (BrokenPipeError, ConnectionResetError):
            pass


def payload(text, mode='steer'):
    return dict(text=text, mode=mode, request_id=str(uuid.uuid4()))


class RuntimeAccess(ServerTestCase):
    upstream_handler = BoundaryModel

    def hold(self, count):
        self.upstream.gates = [(Event(), Event()) for _ in range(count)]
        for _, release in self.upstream.gates:
            self.addCleanup(release.set)
        return self.upstream.gates

    def allow(self, sid, *grants):
        # Same display name on purpose: a label cannot confer another key's authority.
        self.file.write_text(json.dumps([
            dict(session=sid, name='test', sha256=hashlib.sha256(key.encode()).hexdigest(),
                 allow=actions.split()) for key, actions in grants
        ]))

    def grant(self, sid):
        self.key = 'wish_app_' + secrets.token_hex(32)
        self.file = self.config.with_name('applications.json')
        self.allow(sid, (self.key, 'input current_run'))

    def app(self, path, body=None, expected=200, *, key=None):
        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=4)) as conn:
            conn.request('GET' if body is None else 'POST', '/api/' + path,
                         None if body is None else json.dumps(body),
                         {'Authorization': 'Bearer ' + (key or self.key), 'X-Wish-Api-Contract': '5',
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
        self.assertEqual(current, {**status['last_operation']['run'], 'steer_request_ids': []})
        self.assertIsNone(self.app(path+'runs/current')['run'])
        self.file.unlink()
        self.app(path+'runs/current', expected=401)

    def test_scoped_steer_at_tool_boundary(self):
        sid = self.create(model='run-command', shell=True)
        self.grant(sid)
        path = f'sessions/{sid}/'
        def command(name, duration):
            return dict(text=f'echo "$WISH_RUN_ID $WISH_INPUT_REQUEST_ID $WISH_STEER_REQUEST_IDS" > {name}; sleep {duration}',
                        mode='steer', request_id=str(uuid.uuid4()))
        first = command('original', 2)
        first['mode'] = 'queue'
        steer = command('insert', .8)
        self.app(path+'input', steer, 400)
        grants = json.loads(self.file.read_text())
        grants[0]['allow'].append('steer')
        self.file.write_text(json.dumps(grants))
        self.assertTrue(self.app(path+'runs/current')['steer'])
        self.app(path+'input', first, 202)
        def values(name):
            for _ in range(180):
                f = self.root/name
                if f.exists() and f.read_text().strip():
                    return f.read_text().split()
                time.sleep(.025)
            self.fail('no '+name)
        original = values('original')
        self.assertEqual(original[1:], [first['request_id']])
        receipt = self.app(path+'input', steer, 202)
        self.assertEqual(receipt, self.app(path+'input', steer, 202))
        self.assertEqual(values('insert'), original + [steer['request_id']])
        current = self.app(path+'runs/current')
        self.assertEqual(current['run']['run_id'], original[0])
        self.assertEqual(current['run']['steer_request_ids'], [steer['request_id']])
        self.wait_finished(sid, drain_queue=True)
        self.assertEqual(self.app(path+'runs/current'), {'run': None, 'steer': True})
        idle = command('idle', .4)
        self.app(path+'input', idle, 202)
        later = values('idle')
        self.assertNotEqual(later[0], original[0])
        self.assertEqual(later[1:], [idle['request_id']])
        self.wait_finished(sid, drain_queue=True)

    def test_consumption_is_scoped_and_queue_is_the_application_default(self):
        sid = self.create()
        self.grant(sid)
        other = 'wish_app_' + secrets.token_hex(32)
        path = f'sessions/{sid}/'
        actions = 'input steer current_run'
        self.allow(sid, (self.key, actions), (other, actions))
        (start, resume), (again, finish), (next_run, release) = self.hold(3)
        current = lambda key: self.app(path+'runs/current', key=key)
        first = payload('first', 'queue')
        self.app(path+'input', first, 202)
        self.assertTrue(start.wait(5))
        run = current(self.key)['run']
        self.assertEqual(run['input_request_id'], first['request_id'])
        self.assertIsNone(current(other)['run']['input_request_id'])
        queued = dict(text='deferred', request_id=str(uuid.uuid4()))
        q = self.app(path+'input', queued, 202, key=other)
        self.assertEqual(q, self.app(path+'input', dict(queued, mode='queue'), 202, key=other))
        one, two = payload('one'), payload('two')
        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(pool.map(lambda i: self.app(path+'input', [one, two][i % 2], 202,
                                                     key=[self.key, other][i % 2]), range(8)))
        self.assertEqual(len({r['entry'] for r in replies}), 2)
        grants = json.loads(self.file.read_text())
        grants[0]['name'] = 'renamed'
        self.file.write_text(json.dumps(grants))
        self.assertEqual(self.app(path+'input', one, 202), replies[0])
        self.app(path+'input', one, 409, key=other)
        self.app(path+'input', dict(one, text='wrong body'), 409)
        self.app(path+'input', dict(one, mode='queue'), 409)
        for key in [self.key, other]:
            self.assertEqual(current(key)['run']['steer_request_ids'], [], 'receipt is not consumption')
        resume.set()
        self.assertTrue(again.wait(5))
        self.assertEqual(current(self.key), dict(run=dict(run, steer_request_ids=[one['request_id']]), steer=True))
        self.assertEqual(current(other)['run']['steer_request_ids'], [two['request_id']])
        self.assertIsNone(current(other)['run']['input_request_id'])
        users = [m['content'] for m in self.upstream.requests[1]['messages'] if m['role']=='user']
        self.assertCountEqual(users, ['first', 'one', 'two'])
        # Revoke while live. Rotation to a new key with the same label is not a handoff.
        rotated = 'wish_app_' + secrets.token_hex(32)
        self.allow(sid, (rotated, actions), (other, 'input current_run'))
        self.app(path+'runs/current', expected=401)
        self.app(path+'input', one, 401)
        self.assertEqual(current(rotated)['run']['steer_request_ids'], [])
        self.assertIsNone(current(rotated)['run']['input_request_id'])
        self.assertFalse(current(other)['steer'])
        self.assertEqual(current(other)['run']['steer_request_ids'], [])
        self.app(path+'input', two, 400, key=other)
        finish.set()
        self.assertTrue(next_run.wait(5))
        next_owner = current(other)['run']
        self.assertNotEqual(run['run_id'], next_owner['run_id'])
        self.assertEqual(next_owner['input_request_id'], queued['request_id'])
        release.set()
        self.wait_finished(sid, drain_queue=True)
        self.assertEqual(len(self.upstream.requests), 3)

    def test_revocation_restart_and_exact_pending_replay(self):
        sid = self.create()
        self.grant(sid)
        actions = 'input steer current_run'
        self.allow(sid, (self.key, actions))
        path = f'sessions/{sid}/'
        (start, resume), (next_run, release) = self.hold(2)
        first, pending = payload('first'), payload('pending')
        first_receipt = self.app(path+'input', first, 202)
        self.assertTrue(start.wait(5))
        old = self.app(path+'runs/current')
        self.assertEqual(old['run']['steer_request_ids'], [first['request_id']])
        receipt = self.app(path+'input', pending, 202)
        self.process.kill()
        self.process.wait(timeout=5)
        resume.set()
        self.start()
        self.assertEqual(self.app(path+'runs/current'), {'run': None, 'steer': True})
        self.assertEqual(self.app(path+'input', first, 202), first_receipt)
        self.assertFalse(next_run.wait(.15), 'a consumed receipt must not wake a different pending input')
        self.assertEqual(self.app(path+'input', pending, 202), receipt)
        self.assertTrue(next_run.wait(5))
        live = self.app(path+'runs/current')
        self.assertNotEqual(live['run']['run_id'], old['run']['run_id'])
        self.assertEqual(live['run']['steer_request_ids'], [pending['request_id']])
        self.api('POST', '/api/'+path+'interrupt')
        self.assertIsNone(self.app(path+'runs/current')['run'])
        release.set()
        self.wait_finished(sid)
        self.assertEqual(self.app(path+'input', pending, 202), receipt)
        self.assertEqual(len(self.upstream.requests), 2)

    def test_operator_and_untrusted_metadata_cannot_claim_a_binding(self):
        sid = self.create()
        self.grant(sid)
        path = f'sessions/{sid}/'
        self.allow(sid, (self.key, 'steer current_run'))
        self.app(path+'input', payload('no input permission'), 401)
        self.assertFalse(self.app(path+'runs/current')['steer'])
        self.allow(sid, (self.key, 'input steer current_run'))
        for invalid in [dict(text='missing'), dict(text='bad', request_id='not-a-uuid')]:
            self.app(path+'input', invalid, 400)
        (start, resume), (again, finish) = self.hold(2)
        body = payload('application')
        self.app(path+'input', body, 202)
        self.assertTrue(start.wait(5))
        marker = next(e['message']['User']['metadata']['application_receipt'] for e in
                      self.api('GET', '/api/'+path+'entries')['items'] if 'User' in e['message'])
        metadata = {'input_request_id': body['request_id'], 'application_receipt': marker,
                    'custom': {'origin': {'type': 'application', 'name': 'test'}}}
        self.api('POST', '/api/'+path+'messages', {'User': {'metadata': metadata,
                 'content': [{'Text': {'text': 'not an application'}}]}}, 201)
        # Operator input still defaults to steer, regardless of spoofed metadata.
        self.api('POST', '/api/'+path+'input', dict(request_id=str(uuid.uuid4()),
                 text='operator', metadata=metadata['custom']), 202)
        resume.set()
        self.assertTrue(again.wait(5))
        self.assertIn('operator', json.dumps(self.upstream.requests[1]['messages']))
        self.assertEqual(self.app(path+'runs/current')['run']['steer_request_ids'], [body['request_id']])
        finish.set()
        self.wait_finished(sid, drain_queue=True)

    def test_long_tool_handoff_inherits_only_consumed_ids_at_spawn(self):
        sid = self.preempt_session(enabled=True)
        self.grant(sid)
        self.allow(sid, (self.key, 'input steer current_run'))
        path = f'sessions/{sid}/'
        self.addCleanup((self.root/'release-before').touch)
        self.addCleanup((self.root/'release-after').touch)
        def command(name, mode):
            # Keep each child alive until the test explicitly releases it.
            text = (f'echo "$WISH_RUN_ID $WISH_INPUT_REQUEST_ID $WISH_STEER_REQUEST_IDS" > {name}; '
                    f'while [ ! -f release-{name} ]; do sleep .02; done')
            return payload(json.dumps([{'name':'shell','arguments':{'command':text}}]), mode)
        def values(name):
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                file = self.root/name
                if file.exists() and file.read_text().strip():
                    return file.read_text().split()
                time.sleep(.025)
            self.fail(f'{name} did not start')
        first = command('before', 'queue')
        self.app(path+'input', first, 202)
        before = values('before')
        self.assertEqual(before[1:], [first['request_id']])
        incoming = command('after', 'steer')
        self.app(path+'input', incoming, 202)
        after = values('after')
        self.assertEqual(after, before + [incoming['request_id']])
        self.assertTrue(any(task['background'] for task in self.wait_shell_tasks(sid, 2)))
        self.assertEqual(self.app(path+'runs/current')['run']['steer_request_ids'], [incoming['request_id']])
        self.assertNotIn('WISH_STEER_REQUEST_IDS', self.api('GET', '/api/'+path+'environment'))
        (self.root/'release-after').touch()
        (self.root/'release-before').touch()
        self.wait_finished(sid, drain_queue=True, timeout=10)

    def test_cancelled_steer_and_unprivileged_default(self):
        sid = self.create()
        self.grant(sid)
        path = f'sessions/{sid}/'
        (entered, finish), = self.hold(1)
        first = dict(text='no mode', request_id=str(uuid.uuid4()))
        self.app(path+'input', first, 202)
        self.assertTrue(entered.wait(5))
        self.assertEqual(self.app(path+'runs/current')['run']['input_request_id'], first['request_id'])
        self.allow(sid, (self.key, 'input steer current_run'))
        waiting = payload('cancel before boundary')
        receipt = self.app(path+'input', waiting, 202)
        self.api('DELETE', f"/api/{path}queue/{receipt['entry']}", expected=204)
        self.assertEqual(self.app(path+'input', waiting, 202), receipt)
        self.assertEqual(self.app(path+'runs/current')['run']['steer_request_ids'], [])
        finish.set()
        self.wait_finished(sid, drain_queue=True)
        self.assertEqual(len(self.upstream.requests), 1)

    def test_strict_payload_and_no_unscoped_fallback(self):
        sid = self.create()
        self.grant(sid)
        path = f'sessions/{sid}/'
        self.allow(sid, (self.key, 'input steer current_run'))
        for extra in [dict(attachments=[]), dict(references=[]), dict(mode=None),
                      dict(role='system'), dict(mode='immediate')]:
            self.app(path+'input', dict(payload('rejected'), **extra), 400)
        self.assertEqual(self.api('GET', f'/api/sessions/{sid}')['status']['queue_count'], 0)
        body = payload('same user metadata is not the same principal', 'queue')
        unscoped = dict(body, metadata={'origin': {'type': 'application', 'name': 'test'}, 'data': None})
        self.api('POST', '/api/'+path+'input', unscoped, 202)
        self.wait_finished(sid, drain_queue=True)
        self.app(path+'input', body, 409)
        self.assertEqual(len(self.upstream.requests), 1)
