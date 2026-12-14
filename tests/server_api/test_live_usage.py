"""Usage and context size publish before a multi-turn tool run completes."""
import json
import time



from wish_test.server import ServerTestCase

class LiveUsageTests(ServerTestCase):
    def test_call_usage_is_visible_while_tool_is_still_running(self):
        h = self
        sid = h.create(model='preempt-tools', shell=True)
        path = f'/api/sessions/{sid}'
        release = h.root / 'release-usage-tool'
        self.addCleanup(release.touch)
        command = 'while [ ! -e release-usage-tool ]; do sleep 0.05; done; printf done'
        text = json.dumps([{'name': 'shell', 'arguments': {'command': command}}])
        h.api('POST', path + '/input', {'text': text}, expected=202)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            status = h.api('GET', path)['status']
            usage = h.api('GET', path + '/usage')['statistics']
            if usage['totals']['committed_responses'] == 1:
                break
            time.sleep(.025)
        else:
            self.fail(f'completed call is missing during tool execution: {usage}')
        self.assertTrue(status['running'], status)
        self.assertEqual(status['context_tokens'], 12)
        self.assertEqual(usage['totals']['tokens']['input_tokens'], 12)
        self.assertEqual(usage['totals']['tokens']['total_tokens'], 16)
        # Refreshing aggregates must not double-count the indexed record.
        self.assertEqual(h.api('GET', path + '/usage')['statistics'], usage)
        release.touch()
        h.wait_finished(sid, drain_queue=True)
        final = h.api('GET', path + '/usage')['statistics']
        self.assertEqual(final['model_attempts'], 2)
        self.assertEqual(final['totals']['tokens']['total_tokens'], 32)
        h.stop()
        h.start()
        self.assertEqual(h.api('GET', path + '/usage')['statistics'], final)
