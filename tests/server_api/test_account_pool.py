"""Account pool routing against the local mock only. Record attempts, not just results."""
import json
import time
from wish_test.server import ServerTestCase
from wish_test.upstream import Upstream


class PoolMock(Upstream):
    def do_GET(self):
        if self.path == '/user/balance' and self.headers.get('Authorization') == 'Bearer b' \
                and getattr(self.server, 'refuse_balance', False):
            return self.reply({'error': {'message': 'ACCOUNT-READ-SECRET', 'code':'EXTERNAL'}}, 403)
        return super().do_GET()

    def do_POST(self):
        if not self.path.startswith('/pool'):
            return super().do_POST()
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        key = self.headers['Authorization']
        self.server.requests.append((key, self.path))
        if self.path.startswith('/pool-opening') or self.path.startswith('/pool-stream'):
            if self.path.startswith('/pool-opening') and key == 'Bearer a':
                return self.reply({'error': {'status': 'RESOURCE_EXHAUSTED', 'message': 'retry later'}}, 429)
            events = [{'candidates': [{'content': {'parts': [{'text': 'partial'}]}}]},
                      {'error': {'code': 429, 'status': 'RESOURCE_EXHAUSTED', 'message': 'already started'}}]
            if self.path.startswith('/pool-opening'):
                events = [{'candidates': [{'content': {'parts': [{'text': 'ok'}]}, 'finishReason': 'STOP'}]}]
            wire = ''.join(f'data: {json.dumps(event)}\n\n' for event in events).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)
            return
        if self.path == '/pool-quota':
            if key == 'Bearer a':
                return self.reply({'error': {'code': 'rate_limit_exceeded', 'message': 'limited'}}, 429)
            from server_api.test_incremental import responses_events
            events = [{'type': 'codex.rate_limits', 'rate_limits': {
                'primary': {'used_percent': 26.5, 'window_minutes': 10080}}}, *responses_events('r1')]
            wire = ''.join(f'data: {json.dumps(event)}\n\n' for event in events).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)
            return
        if self.path == '/pool-responses':
            self.server.bodies.append(body)
            if len(self.server.bodies) == 2:
                return self.reply({'error': {'code': 'rate_limit_exceeded', 'message': 'probe limited'}}, 429)
            return self.reply({'id': 'r1', 'status': 'completed', 'store': True, 'output': [
                {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'ok'}]}]})
        if self.path.startswith('/pool-delays/') and key == 'Bearer a':
            mode = self.path.rsplit('/', 1)[-1]
            metadata = {'quotaResetDelay': '2h30m10s' if mode == 'compound' else '123ms'}
            if mode == 'deadline':
                metadata['quotaResetTimeStamp'] = self.server.deadline
            data = json.dumps({'error': {'status': 'RESOURCE_EXHAUSTED', 'message': 'quota', 'details': [
                {'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': '12.5s'},
                {'@type': 'type.googleapis.com/google.rpc.ErrorInfo', 'metadata': metadata}]}}).encode()
            self.send_response(429)
            if mode == 'header':
                self.send_header('Retry-After', '50')
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if key in self.server.pool_errors:
            status, delay = self.server.pool_errors[key]
            return self.reply({'error': {'status': 'RESOURCE_EXHAUSTED' if status == 429 else 'UNAUTHENTICATED',
                'message': 'mock', 'details': [{'@type': 'type.googleapis.com/google.rpc.ErrorInfo',
                                                'metadata': {'quotaResetDelay': delay}}]}}, status)
        self.reply({'candidates': [{'content': {'parts': [{'text': 'ok'}]}, 'finishReason': 'STOP'}]})


class AccountPoolTests(ServerTestCase):
    upstream_handler = PoolMock

    def setup_pool(self, key='a', **overrides):
        s = self.api('GET', '/api/config')
        base = f'http://127.0.0.1:{self.upstream.server_port}'
        s['config']['accounts'].update({'a': {'api_key': key, 'name': 'First'}, 'b': {'api_key': 'b'}})
        s['config']['providers']['pool'] = dict(protocol='google_generate_content', base_url=base,
            path='/pool/{model}', auth='bearer', credential_ids=['a', 'b'], model_list='openai_models',
            model_list_path='/v1/models', account_state='deepseek_user_balance', account_state_base_url=base) | overrides
        self.upstream.pool_errors = {}
        return s

    def turn(self, sid, text="go"):
        self.api('POST', f'/api/sessions/{sid}/input', {'text': text}, expected=202)
        return self.wait_finished(sid, drain_queue=True)['status']['last_operation']['outcome']

    def test_account_display_order_is_persistent_and_independent_of_routing(self):
        data = self.setup_pool()
        config = data['config']
        self.assertIn('account_order', config)
        config['account_order'] = ['b', 'gone', 'b', 'a']
        config['accounts']['unused'] = {'name': 'Not a provider', 'api_key': 'SECRET'}
        self.api('PUT', '/api/config', data)
        self.stop(); self.start()
        order = self.api('GET', '/api/config')['config']['account_order']
        self.assertEqual(order[:2], ['b', 'a'])
        self.assertCountEqual(order, config['accounts'])
        catalog = self.api('GET', '/api/providers')
        self.assertEqual(catalog['accounts'][:2], [{'id': 'b', 'name': ''}, {'id': 'a', 'name': 'First'}])
        self.assertNotIn('unused', [a['id'] for a in catalog['accounts']])
        self.assertEqual(next(p['credential_ids'] for p in catalog['items'] if p['id']=='pool'), ['a','b'])
        self.assertEqual(self.turn(self.create(model='first',provider='pool')), 'Completed')
        self.assertEqual(self.upstream.requests[0][0], 'Bearer a')

    def test_validation(self):
        for fields, message in [({'credential_id': 'a'}, 'cannot set both'),
                                ({'credential_ids': ['b', 'b']}, 'duplicate accounts'),
                                ({'credential_ids': ['a', 'missing']}, 'unknown account missing'),
                                ({'preset': 'openai'}, 'pooled accounts must share the same preset'),
                                ({'preset': 'openai_codex'}, 'subscription account is incompatible')]:
            settings = self.setup_pool(**fields)
            self.assertIn(message, self.api('PUT','/api/config',settings,expected=400)['error']['message'])
            draft = settings['config']
            self.assertIn(message,self.api('POST','/api/provider-draft/models',{
                'id':'pool', 'provider':draft['providers']['pool'], 'accounts':draft['accounts']},expected=400)['error']['message'])

    def test_account_200_members_keep_safe_typed_failures(self):
        self.upstream.refuse_balance = True
        self.api('PUT','/api/config',self.setup_pool())
        result = self.api('GET','/api/providers/pool/account')
        a, b = result['accounts']
        self.assertEqual(a['account_id'], 'a')
        self.assertIsNone(a['error_code'])
        self.assertEqual(b['account_id'], 'b')
        self.assertEqual(b['error_code'], 'upstream.failed')
        self.assertEqual(b['error_details'], {'status':403,'retry_after_ms':None})
        self.assertNotIn('ACCOUNT-READ-SECRET',json.dumps(result))

    def test_quota_history_is_global_and_skips_failed_pool_members(self):
        self.upstream.refuse_balance = True
        self.api('PUT', '/api/config', self.setup_pool())
        self.api('GET', '/api/providers/pool/account')
        [series] = self.api('GET', '/api/usage')['account_quota']
        self.assertEqual((series['provider'], series['account'], series['account_name']), ('pool', 'a', 'First'))
        self.assertEqual((series['kind'], series['unit'], series['count']), ('balance', 'CNY', 1))
        [(at, balance)] = series['points']
        self.assertEqual(balance, 3.51)
        self.assertEqual(self.api('GET', f'/api/usage?to_ms={at}')['account_quota'], [])
        self.assertEqual(self.api('GET', f'/api/usage?from_ms={at}&to_ms={at+1}')['account_quota'], [series])
        self.stop(); self.start()
        self.assertEqual(self.api('GET', '/api/usage')['account_quota'], [series])
        sid = self.create(provider='pool')
        self.assertNotIn('account_quota', self.api('GET', f'/api/sessions/{sid}/usage'))
        self.upstream.refuse_balance = False
        self.api('GET', '/api/providers/pool/account')
        self.assertEqual({r['account']: r['count'] for r in self.api('GET', '/api/usage')['account_quota']}, {'a': 2, 'b': 1})

    def test_quota_history_uses_the_account_that_served_the_stream(self):
        self.api('PUT', '/api/config', self.setup_pool(protocol='openai_responses', path='/pool-quota', account_state='openai_codex_usage'))
        self.assertEqual(self.turn(self.create(provider='pool', stream=True)), 'Completed')
        for _ in range(40):
            series = self.api('GET', '/api/usage')['account_quota']
            if series:
                break
            time.sleep(.05)
        [week] = series
        self.assertEqual((week['meter'], week['account'], week['kind']), ('primary', 'b', 'percent'))
        self.assertEqual(week['points'][0][1], 73.5)
        self.assertEqual(week['label']['duration'], 10080)
        self.assertEqual(len(self.upstream.requests), 2)

    def test_sticky_and_model_cooldown(self):
        self.api('PUT','/api/config',self.setup_pool())
        self.assertEqual(self.api('GET','/api/providers/pool')['credential_ids'], ['a','b'])
        self.upstream.pool_errors={'Bearer a':(429,'1.5s')}
        sid=self.create(model='first',provider='pool')
        self.assertEqual(self.turn(sid),'Completed')
        self.assertEqual([x[0] for x in self.upstream.requests],['Bearer a','Bearer b'])
        states=self.api('GET','/api/providers/pool/account'); a,b=states['accounts']
        self.assertEqual(states['balances'],b['state']['balances']); self.assertEqual(b['name'],'b')
        self.assertEqual(a['name'],'First'); self.assertEqual(a['cooldowns'][0]['scope'],'model:first')
        self.assertEqual(a['cooldowns'][0]['reason'],'quota_exhausted');self.assertEqual(a['cooldowns'][0]['until_ms'],a['cooldown_until'])
        remaining=a['cooldown_until']/1000-time.time();self.assertLessEqual(remaining,1.51);self.assertGreater(remaining,0)
        self.upstream.pool_errors.clear()
        self.assertEqual(self.turn(self.create(model='other',provider='pool')),'Completed')
        self.assertEqual(self.upstream.requests[-1][0],'Bearer a')
        time.sleep(max(0, a['cooldown_until']/1000-time.time())+.02)
        self.assertEqual(self.turn(sid),'Completed'); self.assertEqual(self.upstream.requests[-1][0],'Bearer b')

    def test_all_cooling_and_catalog(self):
        settings=self.setup_pool('refused-key'); draft=settings['config']; self.api('POST','/api/provider-draft/models',{
            'id':'pool','provider':draft['providers']['pool'],'accounts':draft['accounts']})
        self.api('PUT','/api/config',settings); self.api('GET','/api/providers/pool/models')
        self.assertEqual(self.upstream.catalog_auth,['Bearer refused-key','Bearer b']*2)
        self.upstream.pool_errors={'Bearer b':(401,'')}; sid=self.create(provider='pool')
        self.assertIn('all accounts in provider pool are cooling down', json.dumps(self.turn(sid)))
        self.assertEqual(len(self.upstream.requests),1)
        a,b=self.api('GET','/api/providers/pool/account')['accounts']
        for row in [a,b]: self.assertEqual((row['cooldowns'][0]['scope'],row['cooldowns'][0]['reason']),('global','auth_failed'))

    def test_relogin_updates_nonprimary_and_clears_global(self):
        self.configure_google_subscription()
        config=self.api('GET','/api/config'); p=config['config']['providers']['google-plan']; aid=p.pop('credential_id')
        config['config']['accounts'][aid]['api_key']='old'; config['config']['accounts']['primary']={'preset':'google_antigravity','api_key':'refused-key'}
        # The single-account alias signs into the same second account used by the pool.
        config['config']['providers']['login-alias']=dict(p,credential_id=aid)
        p.update(credential_ids=['primary',aid],model_list='openai_models',model_list_path='/v1/models')
        self.api('PUT','/api/config',config)
        self.api('GET','/api/providers/google-plan/models'); self.assertEqual(self.upstream.catalog_auth[-1],'Bearer old')
        # Refuse the secondary in a separate pool so its global cooldown applies to both pools.
        self.upstream.pool_errors={'Bearer old':(401,'')}
        config=self.api('GET','/api/config');config['config']['providers']['other']=dict(p,protocol='google_generate_content',path='/pool',model_list=None)
        self.api('PUT','/api/config',config); self.turn(self.create(provider='other'))
        self.assertTrue(self.api('GET','/api/providers/google-plan/account')['accounts'][1]['cooldowns'])
        from urllib.parse import parse_qs,urlparse,urlencode
        path='/api/providers/login-alias/google-login'; q=parse_qs(urlparse(self.api('POST',path,{})['authorization_url']).query)
        self.api('POST',path+'/complete',{'callback_url':q['redirect_uri'][0]+'?'+urlencode({'state':q['state'][0],'code':'test-code'})})
        self.assertFalse(self.api('GET','/api/providers/google-plan/account')['accounts'][1]['cooldowns'])
        self.upstream.pool_errors.clear(); self.assertEqual(self.turn(self.create(provider='other')),'Completed');self.assertEqual(self.upstream.requests[-1][0],'Bearer google-access')

    def test_stream_error_after_partial_never_switches(self):
        self.api('PUT', '/api/config', self.setup_pool(path='/pool-stream'))
        result = self.turn(self.create(provider='pool', stream=True))
        self.assertNotEqual(result, 'Completed')
        self.assertEqual(self.upstream.requests, [('Bearer a', '/pool-stream?alt=sse')])
        self.assertFalse(any(row['cooldowns'] for row in self.api('GET', '/api/providers/pool/account')['accounts']))

    def test_equal_keys_do_not_share_incremental_checkpoint(self):
        settings = self.setup_pool(key='b', protocol='openai_responses', incremental='responses', path='/pool-responses')
        self.api('PUT', '/api/config', settings)
        self.upstream.bodies = []
        sid = self.create(provider='pool')
        self.assertEqual(self.turn(sid, 'remember the original input'), 'Completed')
        # A separate session exhausts A. The original session still holds a valid A checkpoint.
        self.assertEqual(self.turn(self.create(provider='pool'), 'probe'), 'Completed')
        self.assertEqual(self.turn(sid, 'next input'), 'Completed')
        self.assertEqual(len(self.upstream.bodies), 4)
        self.assertEqual({key for key, _ in self.upstream.requests}, {'Bearer b'})
        replay = self.upstream.bodies[-1]
        self.assertNotIn('previous_response_id', replay)
        self.assertIn('remember the original input', json.dumps(replay['input']))
        # Control: a subsequent request on the same slot can use the checkpoint again.
        self.assertEqual(self.turn(sid, 'last input'), 'Completed')
        self.assertEqual(self.upstream.bodies[-1]['previous_response_id'], 'r1')

    def test_stream_opening_429_can_switch(self):
        self.api('PUT', '/api/config', self.setup_pool(path='/pool-opening'))
        self.assertEqual(self.turn(self.create(provider='pool', stream=True)), 'Completed')
        self.assertEqual([key for key, _ in self.upstream.requests], ['Bearer a', 'Bearer b'])

    def test_longest_google_or_http_retry_hint(self):
        from datetime import datetime, timedelta, timezone
        self.api('PUT', '/api/config', self.setup_pool(path='/pool-delays/{model}'))
        deadline = datetime.now(timezone.utc) + timedelta(seconds=105)
        self.upstream.deadline = deadline.isoformat()
        for model, seconds in [('compound', 9010), ('protobuf', 12.5), ('header', 50), ('deadline', 105)]:
            with self.subTest(model=model):
                before = time.time()
                self.assertEqual(self.turn(self.create(provider='pool', model=model)), 'Completed')
                rows = self.api('GET', '/api/providers/pool/account')['accounts'][0]['cooldowns']
                actual = next(c['until_ms'] for c in rows if c['scope'] == 'model:' + model) / 1000
                if model == 'deadline':
                    self.assertAlmostEqual(actual, deadline.timestamp(), delta=1)
                else:
                    self.assertGreaterEqual(actual, before + seconds - .1)
                    self.assertLessEqual(actual, time.time() + seconds + .1)
