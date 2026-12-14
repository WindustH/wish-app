"""Exercise stored-entry coordinates and the custom instruction on real provider wires."""
from contextlib import closing
import http.client
import json
import sqlite3

from wish_test.server import ServerTestCase


CUSTOM = 'Apply this session instruction exactly once.'
FIXED = 'Keep this stored fixed instruction.'
FIRST = 'old turn marker'
LATEST = 'latest turn marker'


def content(text):
    return [{'Text': {'text': text}}]


class CompactionInstructionsTests(ServerTestCase):
    def api(self, method, path, body=None, expected=200, auth=True, *, headers=None):
        headers = {'X-Wish-Api-Contract': '5', 'Content-Type': 'application/json', **(headers or {})}
        if auth:
            headers['Authorization'] = 'Bearer test-secret'
        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)) as conn:
            conn.request(method, path, json.dumps(body).encode() if body is not None else None, headers)
            with conn.getresponse() as response:
                data = response.read()
                self.assertEqual(response.status, expected, (method, path, data))
                return json.loads(data) if data else None

    def new_session(self, provider, model='test', trigger=1000, target=500, segment=100000):
        config = {'model': model, 'stream': False, 'tools': [], 'run': {'tools': 'Serial'},
                  'compaction': {'trigger_tokens': trigger, 'target_tokens': target, 'segment_tokens': segment}}
        sid = self.api('POST', '/api/sessions', {
            'cwd': str(self.root), 'provider': provider, 'config': config,
            'custom_instructions': CUSTOM,
            'initial_messages': [{'Developer': {'fixed': True, 'content': content(FIXED)}}],
        }, 201)['session']['id']
        return sid, config

    def path(self, sid, suffix=''):
        return f'/api/sessions/{sid}{suffix}'

    def turn(self, sid, text):
        self.api('POST', self.path(sid, '/messages'), {'User': {'content': content(text)}}, 201)
        self.api('POST', self.path(sid, '/run'), expected=202)
        self.assert_completed(sid)

    def compact(self, sid):
        self.api('POST', self.path(sid, '/compact'), expected=202)
        self.assert_completed(sid)

    def assert_completed(self, sid):
        operation = self.wait_finished(sid)['status']['last_operation']
        self.assertEqual(operation.get('outcome'), 'Completed', operation)

    def calls(self, sid):
        return self.api('GET', self.path(sid, '/calls'))['items']

    def events(self, sid, name):
        result = self.api('GET', self.path(sid, '/history?limit=100'))
        return [event['content']['value'][name] for event in result['items']
                if event['content']['kind'] == 'event' and name in event['content']['value']]

    def provider_posts(self, suffix):
        return [body for (path, _), body in zip(self.upstream.request_headers, self.upstream.requests)
                if path.endswith(suffix)]

    def assert_instruction(self, body):
        text = json.dumps(body)
        self.assertEqual(text.count(CUSTOM), 1, text)
        self.assertEqual(text.count(FIXED), 1, text)

    def compacted_session(self):
        sid, config = self.new_session('responses')
        fixed = self.active_messages(sid)
        self.turn(sid, FIRST)
        before = self.active_messages(sid)
        self.api('POST', self.path(sid, '/compact'), expected=202)
        self.assert_completed(sid)
        return sid, config, fixed, before, self.active_messages(sid)

    def test_upstream_compaction_sends_slot_and_does_not_keep_old_raw_user(self):
        sid, _, fixed, before, compacted = self.compacted_session()
        self.assertNotIn(CUSTOM, json.dumps(fixed))
        [compact_request] = self.provider_posts('/compact')
        [count_request] = self.provider_posts('/input_tokens')
        for body in (compact_request, count_request):
            self.assert_instruction(body)
        self.assertIn(FIRST, json.dumps(compact_request))
        self.assertEqual([next(iter(message)) for message in compacted[:-2]],
                         [next(iter(message)) for message in fixed])
        self.assertEqual(compacted[:-2], fixed)
        self.assertEqual([next(iter(message)) for message in compacted[-2:]],
                         ['UpstreamCompaction', 'Developer'])
        self.assertEqual(compacted[-1]['Developer']['metadata']['last_user_message'], FIRST)
        upstream_call = next(call for call in self.calls(sid) if call['purpose'] == 'UpstreamCompaction')
        self.assertEqual(upstream_call['input_entry_count'], len(before))
        [event] = self.events(sid, 'ContextCompacted')
        self.assertEqual(event['removed_entries'], len(before) - len(fixed))

    def test_handoff_translates_only_opaque_item_with_slot_on_both_wires(self):
        sid, config, fixed, _, compacted = self.compacted_session()
        self.api('PATCH', self.path(sid), {'provider': 'mock', 'config': {**config, 'model': 'new-provider'}})
        self.turn(sid, LATEST)
        [handoff] = self.upstream.handoff_requests
        self.assert_instruction(handoff)
        self.assertIn('opaque-context', json.dumps(handoff))
        self.assertNotIn(FIRST, json.dumps(handoff), 'continuation after the encrypted entry is not replayed')
        [destination] = [r for r in self.provider_posts('/chat/completions') if r['model'] == 'new-provider']
        self.assert_instruction(destination)
        self.assertIn('Handoff: the earlier goal', json.dumps(destination))
        self.assertNotIn('opaque-context', json.dumps(destination))
        translated = self.active_messages(sid)
        self.assertEqual(translated[:len(fixed)], fixed)
        self.assertTrue(translated[len(fixed)]['UpstreamCompaction']['metadata']['handoff']['translated'])
        self.assertEqual(translated[len(fixed) + 1], compacted[-1])
        self.assertEqual(translated[len(fixed) + 2]['User']['content'], content(LATEST))
        self.assertNotIn(CUSTOM, json.dumps(translated))
        calls = self.calls(sid)
        self.assertEqual(next(c['input_entry_count'] for c in calls if c['purpose'] == 'CompactionTranslation'),
                         len(fixed) + 1)
        self.assertEqual(calls[-1]['input_entry_count'], len(translated) - 1)

    def test_cutover_replays_observed_prefix_and_reports_stored_span(self):
        sid, _ = self.new_session('mock', segment=1)
        start = len(self.active_messages(sid))
        self.turn(sid, FIRST)
        self.assertEqual(self.events(sid, 'CompactionSummary'), [])
        self.assertEqual(self.calls(sid)[-1]['input_entry_count'], start + 1)
        self.turn(sid, LATEST)
        self.assertEqual(self.events(sid, 'CompactionSummaryStarted'), [])
        self.compact(sid)
        chats = self.provider_posts('/chat/completions')
        [summary] = [r for r in chats if 'Produce compact replacement context' in json.dumps(r)]
        [latest] = [r for r in chats if r is not summary and LATEST in json.dumps(r)]
        self.assert_instruction(summary)
        self.assertEqual(summary['messages'][:-1], latest['messages'])
        prompt = json.dumps(summary['messages'][-1])
        self.assertIn(FIRST, prompt)
        self.assertNotIn(LATEST, prompt)
        [span] = self.events(sid, 'CompactionSummary')
        self.assertEqual((span['source_start'], span['source_end']), (start, start + 2))
        self.assertEqual([c['input_entry_count'] for c in self.calls(sid)
                          if c['purpose'] == 'CompactionSummary'], [start + 3])

    def test_legacy_call_count_is_safe_after_the_instruction_is_cleared(self):
        sid, _ = self.new_session('mock', segment=1)
        start = len(self.active_messages(sid))
        self.turn(sid, FIRST)
        # Format-20 records from before the fix counted the extra wire message. Recreate one
        # in an isolated fixture and reopen it under the fixed executable, without a migration.
        self.stop()
        with closing(sqlite3.connect(self.root / 'data' / 'wish.sqlite')) as db, db:
            [(list_id, position, raw)] = db.execute(
                'SELECT i.list, i.position, i.value FROM wish_items i '
                'JOIN wish_list_keys k ON k.id=i.list JOIN wish_lists l ON l.name=k.name '
                "WHERE l.kind='wish_core::session::statistics::ModelCallRecord'").fetchall()
            call = json.loads(raw)
            call.pop('input_entry_count_is_exact', None)
            call['input_entry_count'] = start + 2
            db.execute('UPDATE wish_items SET value=? WHERE list=? AND position=?',
                       (json.dumps(call).encode(), list_id, position))
        self.start()
        rev = self.api('GET', self.path(sid))['session']['revision']
        self.api('PATCH', self.path(sid), {'custom_instructions': ''}, headers={'If-Match': str(rev)})
        self.api('POST', self.path(sid, '/compact'), expected=202)
        self.assert_completed(sid)
        self.assertEqual(self.events(sid, 'CompactionSummary'), [], 'unseen reply is not eligible')
        self.turn(sid, LATEST)
        self.compact(sid)
        [span] = self.events(sid, 'CompactionSummary')
        self.assertEqual((span['source_start'], span['source_end']), (start, start + 2))
        self.assertNotIn(CUSTOM, json.dumps(self.provider_posts('/chat/completions')[-1]))

    def test_provider_usage_triggers_trim_without_removing_latest_replay_unit(self):
        sid, _ = self.new_session('mock', model='growing-context', trigger=24, target=18)
        fixed = self.active_messages(sid)
        self.turn(sid, FIRST + ' bulky text' * 800)
        self.assertEqual(self.events(sid, 'ContextCompacted'), [])
        self.turn(sid, LATEST)
        # Usage is checked before the next request, not after the run becomes idle.
        self.assertEqual(self.calls(sid)[-1]['last_request_input_tokens'], 24)
        self.assertEqual(self.events(sid, 'ContextCompacted'), [])
        self.turn(sid, 'fresh after trim')
        [event] = self.events(sid, 'ContextCompacted')
        self.assertEqual(event['reason'], 'Usage')
        self.assertEqual(event['removed_entries'], 2)
        active = self.active_messages(sid)
        self.assertEqual(active[:len(fixed)], fixed)
        self.assertEqual(active[len(fixed)]['Developer']['metadata']['source'], 'wish_compaction_notice')
        self.assertEqual(active[-4]['User']['content'][0]['Text']['text'], LATEST)
        self.assertIn('Assistant', active[-3])
        self.assertEqual(active[-2]['User']['content'][0]['Text']['text'], 'fresh after trim')
        self.assertIn('Assistant', active[-1])
        self.assertNotIn(CUSTOM, json.dumps(active))
        request = self.provider_posts('/chat/completions')[-1]
        self.assert_instruction(request)
        self.assertNotIn(FIRST, json.dumps(request))
        self.assertIn(LATEST, json.dumps(request))
