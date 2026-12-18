"""Exercise context edits through the live tool loop, never a real model account."""
import json
import platform
import threading
import unittest

from wish_test.server import ServerTestCase
from wish_test.upstream import Upstream


class ContextWire(Upstream):
    def do_POST(self):
        if self.path.endswith('/input_tokens') and hasattr(self.server, 'count_started'):
            self.server.count_started.set()
            self.server.count_resume.wait(8)
        if self.path != '/v1/responses':
            return super().do_POST()
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append(request)
        index = len(self.server.requests)
        code = getattr(self.server, 'context_code', None)
        if code:
            self.server.context_code = None
            item = {'type': 'function_call', 'call_id': f'call-{index}', 'name': 'context',
                    'arguments': json.dumps({'code': code})}
        else:
            item = {'type': 'message', 'role': 'assistant',
                    'content': [{'type': 'output_text', 'text': 'next'}]}
        used = getattr(self.server, 'reported_input', None)
        usage = {} if used is None else {'usage': {'input_tokens': used, 'output_tokens': 2}}
        self.reply({'id': f'resp-{index}', 'status': 'completed', 'store': True, 'output': [item], **usage})


@unittest.skipUnless(platform.system() == 'Linux' and platform.machine() in ('x86_64', 'aarch64'),
                     'isolated JS worker')
class ContextScriptTests(ServerTestCase):
    upstream_handler = ContextWire

    def enabled(self, shell=False):
        sid = self.create(model='preempt-tools', shell=shell)
        self.api('PUT', f'/api/sessions/{sid}/tools', {'context': True})
        return sid

    def invoke(self, sid, code, error=None, **extra):
        self.preempt_calls(sid, [{'name': 'context', 'arguments': {'code': code, **extra}}])
        detail = self.wait_finished(sid, drain_queue=True, timeout=15)
        self.assertEqual(detail['status']['last_operation']['outcome'], 'Completed')
        message = self.upstream.requests[-1]['messages'][-1]
        self.assertEqual(message['role'], 'tool')
        body = message['content']
        if error:
            self.assertIn(error, body)
            return
        self.assertTrue(body.startswith('{'), body[:400])
        return json.loads(body)['result']

    def test_opt_in_and_sandbox_are_independent_of_shell(self):
        for shell in (False, True):
            sid = self.create(model='preempt-tools', shell=shell)
            path = f'/api/sessions/{sid}/tools'
            def names():
                session = self.api('GET', f'/api/sessions/{sid}')
                return {tool['name'] for tool in session['status']['config']['tools']}
            self.assertNotIn('context', names())
            self.api('PUT', path, {'context': True})
            self.assertTrue({'context', 'shell' if shell else 'script'} <= names())
            self.assertEqual(self.invoke(sid, '''
                assert(typeof fs==='undefined' && typeof wish==='undefined');
                assert(typeof process==='undefined' && typeof fetch==='undefined');
                assert(context.snapshot().entries.filter(e=>e.fixed).every(e=>!e.text));
                state.calls = (state.calls || 0) + 1;
                return state.calls;
            '''), 1)
            self.api('PUT', path, {'context': False})
            self.assertNotIn('context', names())

    def budget_session(self, *, window=None, trigger=None, enabled=True, incremental=False):
        cfg = self.api('GET', '/api/config')
        provider = cfg['config']['providers']['responses']
        if incremental:
            provider['incremental'] = 'responses'
        if window:
            provider['models'] = {'test': window}
        self.api('PUT', '/api/config', cfg)
        config = {'model': 'test', 'stream': False, 'tools': [], 'run': {'tools': 'Serial'}}
        if trigger:
            config['compaction'] = {'trigger_tokens': trigger, 'target_tokens': trigger//2, 'segment_tokens': 5000}
        return self.api('POST', '/api/sessions', {'provider': 'responses', 'cwd': str(self.root),
                        'config': config, 'tools': {'context': enabled}}, 201)['session']['id']

    def budget_turn(self, sid, tokens, text='next', code=None):
        self.upstream.reported_input = tokens
        self.upstream.context_code = code
        self.api('POST', f'/api/sessions/{sid}/input', {'text': text}, 202)
        result = self.wait_finished(sid, drain_queue=True, timeout=12)
        self.assertEqual(result['status']['last_operation']['outcome'], 'Completed')
        return self.upstream.requests[-1]

    def test_budget_advisory_is_a_one_turn_suffix_and_does_not_break_incremental(self):
        sid = self.budget_session(window={'context_window_tokens': 200000, 'context_window': 300000},
                                  trigger=100000, incremental=True)
        marker = 'Context budget at this turn'
        first = self.budget_turn(sid, 84999)
        self.assertNotIn(marker, json.dumps(first))
        self.assertNotIn('# Context', json.dumps(first['input']))
        tool = next(t for t in first['tools'] if t['name'] == 'context')
        self.assertIn('context.capabilities()', tool['description'])
        self.assertNotIn(marker, json.dumps(self.budget_turn(sid, 85000)))
        warned = self.budget_turn(sid, 90000)
        self.assertEqual(warned['previous_response_id'], 'resp-2')
        self.assertEqual([item['role'] for item in warned['input']], ['user', 'developer'])
        note = json.dumps(warned['input'][-1])
        for part in [marker, '85000', 'model window 200000', 'trigger 100000', 'limit 15000']:
            self.assertIn(part, note)
        regular = self.budget_turn(sid, 95000)
        self.assertEqual(regular['previous_response_id'], 'resp-3')
        self.assertEqual(len(regular['input']), 1)
        self.assertNotIn(marker, json.dumps(regular))
        warned_again = self.budget_turn(sid, 97000)
        self.assertIn('95000', json.dumps(warned_again['input'][-1]))
        self.assertNotIn(marker, json.dumps(self.budget_turn(sid, 98000)))
        self.assertNotIn(marker, json.dumps(self.active_messages(sid)))
        self.assertNotIn(marker, json.dumps(self.api('GET', f'/api/sessions/{sid}/entries')))
        self.assertEqual(len(self.upstream.requests), 6, 'no provider counting or extra model calls')

    def test_budget_limits_visible_from_tool_and_warning_rearms_after_edit(self):
        sid = self.budget_session(window={'context_window': 100000})
        self.budget_turn(sid, 90000, 'old')
        follow = self.budget_turn(sid, 92000, 'check', 'return context.capabilities().budget')
        warned = self.upstream.requests[-2]['input'][-1]
        self.assertIn('trigger off', json.dumps(warned))
        self.assertIn('model window 100000', json.dumps(warned))
        output = next(p['output'] for p in follow['input'] if p.get('type') == 'function_call_output')
        self.assertEqual(json.loads(output)['result'], {'windowTokens': 100000, 'triggerTokens': None,
                                                       'lastInputTokens': 92000})
        self.assertNotIn('Context budget at this turn', json.dumps(follow))
        self.budget_turn(sid, 90000, 'edit', 'const c=context.snapshot();return c.without(c.findUnique(e=>e.text==="old")).commit()')
        self.assertNotIn('Context budget at this turn', json.dumps(self.upstream.requests[-1]))
        self.assertIn('Context budget at this turn', json.dumps(self.budget_turn(sid, 91000)))

    def test_budget_uses_smaller_window_and_waits_for_complete_tool_result(self):
        sid = self.budget_session(window={'context_window': 100000}, trigger=150000, incremental=True)
        follow = self.budget_turn(sid, 96000, 'inspect', 'return context.capabilities().budget')
        self.assertEqual(follow['previous_response_id'], 'resp-1')
        result, advisory = follow['input']
        self.assertEqual(result['type'], 'function_call_output')
        self.assertEqual(json.loads(result['output'])['result']['lastInputTokens'], 96000)
        self.assertEqual(advisory['role'], 'developer')
        self.assertIn('limit 4000', json.dumps(advisory))
        self.assertNotIn('Context budget at this turn', json.dumps(self.budget_turn(sid, 97000)))
        self.assertEqual(len(self.upstream.requests), 3)

    def test_no_budget_advisory_without_grant_or_limit(self):
        for sid in [self.budget_session(), self.budget_session(trigger=100000, enabled=False)]:
            self.budget_turn(sid, 96000)
            follow = self.budget_turn(sid, 96000)
            self.assertNotIn('Context budget at this turn', json.dumps(follow))

    def test_budget_warning_distinguishes_missing_window_and_usage(self):
        sid = self.budget_session(trigger=100000)
        self.budget_turn(sid, 86000)
        warned = self.budget_turn(sid, 87000)
        self.assertIn('model window unknown', json.dumps(warned))
        self.assertIn('trigger 100000', json.dumps(warned))
        other = self.budget_session(window={'context_window_tokens': 20000})
        estimated = self.budget_turn(other, None, 'x' * 90000)
        self.assertIn('estimated current input', json.dumps(estimated['input'][-1]))
        self.assertNotIn('provider-reported', json.dumps(estimated['input'][-1]))

    def test_anchors_diff_publication_and_restart(self):
        sid = self.enabled()
        before = self.invoke(sid, '''
            const c=context.snapshot();
            state.base=c;
            state.phase={name:'research',done:[1,2]};
            return c.length;
        ''')
        self.assertEqual(self.invoke(sid, '''
            const c=context.snapshot();
            assert(state.base.diff(c).commonPrefix.entries===state.base.length);
            assert(!c.commit().staged);
            return state.base.length;
        '''), before)
        old = self.active_messages(sid)
        report = self.invoke(sid, '''
            const c=context.snapshot();
            const target=c.findUnique(e=>e.role==='tool_call' && e.arguments.code.includes('state.phase='));
            const next=c.without(target);
            const at=next.entries.findIndex(e=>!e.fixed);
            const revised=next.slice(0,at).note('research complete').concat(next.slice(at));
            return {diff:revised.preview(), edit:revised.commit()};
        ''')
        self.assertTrue(report['edit']['staged'])
        self.assertTrue(report['diff']['resetsIncremental'])
        self.assertGreater(report['diff']['commonSuffix']['tokens'], 0)
        self.assertGreaterEqual(report['diff']['removed']['entries'], 2)
        current = self.active_messages(sid)
        self.assertTrue(any(m.get('Assistant', {}).get('metadata', {}).get('source') == 'wish_context_note'
                            for m in current))
        self.assertEqual(next(iter(current[-2])), 'ToolResult')
        self.assertNotIn('state.phase=', json.dumps([m for m in current if 'ToolUse' in m][:-1]))
        self.assertIn('state.phase=', json.dumps(old))
        self.assertIn('state.phase=', json.dumps(self.api('GET', f'/api/sessions/{sid}/history')['items']))
        self.stop()
        self.start()
        self.assertEqual(self.invoke(sid, '''
            assert(state.base.diff(context.snapshot()).removed.entries>0);
            assert(state.base.entries.some(e=>e.role==='user' && e.text.includes('state.phase=')));
            return [state.phase.name,state.phase.done,state.base.length];
        '''), ['research', [1, 2], before])

    def test_errors_discard_state_and_edit_and_protect_replay(self):
        sid = self.enabled()
        self.invoke(sid, 'state.value=7; return true')
        self.invoke(sid, '''
            state.value=10;
            const c=context.snapshot();
            c.without(c.units().find(u=>!u.locked)).commit();
            throw Error('abort edit');
        ''', 'abort edit')
        self.invoke(sid, 'state.value=99; while(true){}', 'discarded', timeout=.05)
        self.invoke(sid, 'state.x={"$wishView":[123456]};', 'reserved')
        self.invoke(sid, 'state.x="a".repeat(300000);', '256 KiB')
        self.invoke(sid, 'context.snapshot().slice(1).commit()', 'protected')
        self.invoke(sid, 'context.snapshot().slice(0,-1).commit()', 'protected')
        self.invoke(sid, '''
            const c=context.snapshot(); const e=c.find(e=>!e.locked && e.role==='tool_result');
            c.filter(row=>row.id!==e.id).commit()
        ''', 'replay')
        self.invoke(sid, 'await context.snapshot().compact()', 'unavailable')
        self.assertEqual(self.invoke(sid, 'return [state.value,context.capabilities().generation]'), [7, 0])

    def test_local_cutover_plans_only_after_edit_and_uses_updated_context(self):
        sid = self.api('POST', '/api/sessions', {
            'provider': 'mock', 'cwd': str(self.root), 'tools': {'context': True},
            'config': {'model': 'preempt-tools', 'stream': False, 'tools': [], 'run': {'tools': 'Serial'},
                       'compaction': {'trigger_tokens': 100000, 'target_tokens': 50000, 'segment_tokens': 1}},
        }, 201)['session']['id']
        path = f'/api/sessions/{sid}'

        def generation(status):
            rows = self.api('GET', path+'/generations?view=summary')['items']
            row, = [g for g in rows if g['status'] == status]
            return row, self.api('GET', path+f"/generations/{row['id']}/entries")['items']

        def finish():
            op = self.wait_finished(sid, drain_queue=True, timeout=12)['status']['last_operation']
            self.assertEqual(op['outcome'], 'Completed', op)

        for i in range(6):
            self.api('POST', path+'/input', {'text': f'turn-{i}'}, 202)
            finish()
        self.assertEqual(generation('Standby')[1], [])
        _, original = generation('Active')
        entries = self.api('GET', path+'/entries')['items']
        removed = next(i for i in original if 'turn-2' in json.dumps(entries[i]))
        self.preempt_calls(sid, [{'name': 'context', 'arguments': {'code': '''
            const c=context.snapshot();
            return c.without(c.findUnique(e=>e.text==='turn-2')).commit();
        '''}}])
        finish()
        active, raw = generation('Active')
        self.assertNotIn(removed, raw)
        self.assertEqual(generation('Standby')[1], [])
        self.stop()
        self.start()
        self.api('POST', path+'/input', {'text': 'continue'}, 202)
        finish()
        self.assertFalse(any(c['purpose']=='CompactionSummary' for c in self.api('GET', path+'/calls')['items']))
        count = len(self.upstream.requests)
        self.api('POST', path+'/compact', expected=202)
        finish()
        summaries = self.upstream.requests[count:]
        self.assertTrue(summaries)
        for request in summaries:
            self.assertIn('Produce compact replacement context', request['messages'][-1]['content'])
            texts = [m.get('content') for m in request['messages'] if m.get('role') == 'user']
            self.assertIn('turn-3', texts)
            self.assertNotIn('turn-2', texts)
        committed, compacted = generation('Active')
        self.assertNotEqual(active['id'], committed['id'])
        self.assertNotIn(removed, compacted)
        self.assertGreater(committed['compaction_cursor'], 0)
        self.assertIn('continue', json.dumps(self.active_messages(sid)))

    def test_steer_during_measurement_survives_edit(self):
        sid = self.create(provider='responses')
        path = f'/api/sessions/{sid}'
        self.api('PUT', path+'/tools', {'context': True})
        self.api('POST', path+'/input', {'text': 'discard this old turn'}, 202)
        self.wait_finished(sid, drain_queue=True)
        self.upstream.count_started = threading.Event()
        self.upstream.count_resume = threading.Event()
        self.addCleanup(self.upstream.count_resume.set)
        self.upstream.context_code = '''
            const c=context.snapshot();
            const d=c.without(c.findUnique(e=>e.text==='discard this old turn'));
            await d.countTokens();
            return d.commit();
        '''
        self.api('POST', path+'/input', {'text': 'in progress'}, 202)
        self.assertTrue(self.upstream.count_started.wait(8))
        self.api('POST', path+'/input', {'text': 'during edit'}, 202)
        self.upstream.count_resume.set()
        done = self.wait_finished(sid, drain_queue=True, timeout=12)
        self.assertEqual(done['status']['last_operation']['outcome'], 'Completed')
        messages = self.active_messages(sid)
        users = [m['User']['content'][0]['Text']['text'] for m in messages if 'User' in m]
        self.assertEqual(users, ['in progress', 'during edit'])
        self.assertEqual([m['ToolUse']['call_id'] for m in messages if 'ToolUse' in m],
                         [m['ToolResult']['call_id'] for m in messages if 'ToolResult' in m])

    def test_two_edits_in_one_batch_do_not_overwrite_each_other(self):
        sid = self.enabled()
        self.invoke(sid, 'state.owner="base";return true;')
        code = 'const c=context.snapshot(); c.without(c.units().find(u=>!u.locked)).commit();'
        self.preempt_calls(sid, [{'name': 'context', 'arguments': {'code': code + f'state.owner="{name}";'}}
                                 for name in ['first', 'second']])
        self.wait_finished(sid, drain_queue=True)
        results = [m['content'] for m in self.upstream.requests[-1]['messages'] if m['role']=='tool']
        self.assertIn('another edit already staged', results[-1])
        self.assertEqual(self.invoke(sid, 'return [state.owner,context.capabilities().lastEdit.status]'),
                         ['first', 'applied'])

    def test_provider_count_opaque_compaction_and_incremental_restart(self):
        cfg = self.api('GET', '/api/config')
        cfg['config']['providers']['responses']['incremental'] = 'responses'
        self.api('PUT', '/api/config', cfg)
        sid = self.create(provider='responses')
        path = f'/api/sessions/{sid}'
        self.api('PUT', path+'/tools', {'context': True})
        def turn(text, code=None):
            self.upstream.context_code = code
            self.api('POST', path+'/input', {'text': text}, 202)
            result = self.wait_finished(sid, drain_queue=True, timeout=15)
            self.assertEqual(result['status']['last_operation']['outcome'], 'Completed')
            return self.upstream.requests[-1]
        turn('old content')
        counted = turn('read only', '''
            const caps=context.capabilities();
            assert(caps.incremental && caps.upstreamCompaction && caps.upstreamTokenCount);
            return await context.snapshot().countTokens();
        ''')
        self.assertIn('previous_response_id', counted)
        self.assertEqual(json.loads(counted['input'][0]['output'])['result'], 17)
        edited = turn('current request', '''
            const result=await context.snapshot().compact();
            const item=result.findUnique(e=>e.role==='compaction');
            assert(!item.text && !JSON.stringify(item).includes('opaque-context'));
            return result.commit();
        ''')
        self.assertNotIn('previous_response_id', edited, str(edited['input'])[:300])
        self.assertTrue(any(m.get('encrypted_content') == 'opaque-context' for m in edited['input']))
        self.assertIn('current request', json.dumps(edited['input']))
        self.assertNotIn('old content', json.dumps(edited['input']))
        follow = turn('after')
        self.assertIn('previous_response_id', follow)
        self.assertEqual(len(follow['input']), 1)

        checked = turn('protect history', """
            const c=context.snapshot();
            const item=c.findUnique(e=>e.role==='compaction');
            assert(item.locked);
            try { c.filter(e=>e.role!=='compaction').commit(); }
            catch(e) { return String(e).includes('protected unit'); }
            return false;
        """)
        self.assertTrue(json.loads(checked['input'][0]['output'])['result'])

    def test_restore_sealed_units_and_saved_references(self):
        sid = self.enabled()
        self.invoke(sid, 'return "unique payload"')
        cut = self.invoke(sid, '''
            const c=context.snapshot();
            const unit=c.findUnique(e=>e.role==='tool_call').unitId;
            state.batch=c.filter(e=>e.unitId===unit);
            return [context.capabilities().generation, c.without(unit).commit()];
        ''')
        self.assertTrue(cut[1]['staged'])
        self.assertEqual(cut[0], 0)
        self.assertNotIn('unique payload', json.dumps(self.active_messages(sid)))
        # This mock derives call IDs from message count. Avoid reusing a previous
        # ID after shortening the context by a tool batch.
        self.api('POST', f'/api/sessions/{sid}/input', {'text':'intervening turn'}, 202)
        self.wait_finished(sid, drain_queue=True)
        self.invoke(sid, 'return context.generation(-1)', 'invalid generation')
        self.invoke(sid, 'return context.generation(123456)', 'unknown generation')
        self.invoke(sid, 'return context.generation(2)', 'sealed generation')
        self.assertTrue(self.invoke(sid, '''
            const c=context.snapshot(), old=context.generation(0);
            assert(c===context.generation(context.capabilities().generation));
            assert(old.entries.filter(e=>e.fixed).every(e=>!e.text));
            const call=old.findUnique(e=>e.role==='tool_call' && e.arguments.code.startsWith('return "unique'));
            const batch=old.filter(e=>e.unitId===call.unitId);
            assert(batch.findUnique(e=>e.role==='tool_result').text.includes('unique payload'));
            assert(!batch.diff(state.batch).added.entries);
            const i=c.entries.findIndex(e=>!e.locked);
            const add=v=>c.slice(0,i).concat(v).concat(c.slice(i));
            for (const [view, reason] of [[add(batch.slice(1)), 'complete historical'],
                [add(batch.slice(0,-1)), 'complete historical'], [batch.concat(c),'fixed prefix'],
                [add(batch.concat(batch)), 'duplicate'], [c.concat(batch),'current turn']]) {
              let error=''; try {view.validate()} catch(e){error=String(e)}
              assert(error.includes(reason), error+' expected '+reason);
            }
            state.recovered=batch;
            return add(batch).preview().added.tokens>0 && add(batch).validate().valid;
        '''))
        self.stop()
        self.start()
        self.api('PUT', f'/api/sessions/{sid}/tools', {'history_search': False})
        self.invoke(sid, 'return context.generation(0)', 'History permission')
        self.invoke(sid, 'return state.batch.concat(context.snapshot()).validate()', 'History permission')
        self.api('PUT', f'/api/sessions/{sid}/tools', {'history_search': True})
        self.assertTrue(self.invoke(sid, '''
            const c=context.snapshot(),i=c.entries.findIndex(e=>!e.locked);
            return c.slice(0,i).concat(state.recovered).concat(c.slice(i)).commit();
        ''')['staged'])
        self.assertEqual(self.invoke(sid, '''
            const c=context.snapshot();
            const restored=c.findUnique(e=>e.role==='tool_call' && e.arguments.code.startsWith('return "unique'));
            const result=c.findUnique(e=>e.role==='tool_result' && e.callId===restored.callId);
            return [context.capabilities().lastEdit.status, JSON.parse(result.text).result];
        '''), ['applied', 'unique payload'])

    def test_reassemble_encrypted_history_and_recompact(self):
        sid = self.budget_session(incremental=True)
        def turn(text, code=None):
            return self.budget_turn(sid, 100, text, code)
        turn('early')
        turn('first compact', 'return (await context.snapshot().compact()).commit()')
        old = next(m for m in self.active_messages(sid) if 'UpstreamCompaction' in m)
        removed = turn('explicit removal', '''
            const c=context.snapshot(),e=c.findUnique(e=>e.role==='compaction');
            state.g=context.capabilities().generation;
            return c.dropCompaction(e.id).commit();
        ''')
        self.assertFalse(any(m.get('type')=='compaction' for m in removed['input']))
        self.assertNotIn('previous_response_id', removed)
        restored = turn('restore', '''
            const c=context.snapshot(),old=context.generation(state.g);
            const encrypted=old.filter(e=>e.role==='compaction');
            assert(encrypted.length===1 && !encrypted.entries[0].text);
            const i=context.capabilities().fixedPrefixLength;
            const next=c.slice(0,i).concat(encrypted).concat(c.slice(i));
            assert(next.preview().added.entries===1 && next.validate().valid);
            return next.commit();
        ''')
        self.assertNotIn('previous_response_id', restored, str(restored)[:500])
        self.assertEqual([m for m in self.active_messages(sid) if 'UpstreamCompaction' in m], [old])
        items = restored['input']
        pos = next(i for i,m in enumerate(items) if m.get('type')=='compaction')
        self.assertEqual(items[pos]['encrypted_content'], 'opaque-context')
        self.assertIn('End of encrypted compaction', json.dumps(items[pos+1]))
        self.assertNotIn('opaque-context', json.dumps([m for m in items if m.get('type')=='function_call_output']))
        again = turn('compact again', '''
            const next=await context.snapshot().compact();
            let failed=false;
            try { next.filter(e=>e.role!=='compaction').commit(); } catch(e) {failed=true;}
            assert(failed);
            return next.commit();
        ''')
        self.assertNotIn('previous_response_id', again)
        self.assertEqual(sum(m.get('type')=='compaction' for m in again['input']), 1)

    def test_cannot_restore_old_instructions(self):
        sid = self.enabled()
        path = f'/api/sessions/{sid}'
        self.api('POST', path+'/messages', {'Developer':{'content':[{'Text':{'text':'retired instruction'}}]}}, 201)
        self.invoke(sid, 'state.g=context.capabilities().generation;return true')
        self.api('POST', path+'/context/clear')
        self.invoke(sid, '''
            const c=context.snapshot(), old=context.generation(state.g);
            const d=old.filter(e=>e.role==='developer');
            assert(d.length && d.entries.every(e=>!e.text && e.locked));
            return d.concat(c).commit();
        ''', 'historical instructions')
