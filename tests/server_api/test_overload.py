"""One terminal overload in an unaccepted Responses turn. No real network."""
import json
import time
from wish_test.server import ServerTestCase
from wish_test.upstream import Upstream

class OverloadWire(Upstream):
    def do_POST(self):
        if self.path != '/v1/responses':
            return super().do_POST()
        req = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append(req)
        first = len(self.server.requests) == 1
        if first or req['model'] == 'persistent':
            code = 'invalid_request' if req['model'] == 'permanent' else 'server_is_overloaded'
            events = [
                {'type':'response.output_item.added','item':{'type':'function_call','id':'unfinished','call_id':'bad','name':'elicit'}},
                {'type':'response.function_call_arguments.delta','item_id':'unfinished','delta':'{"action":"create"'},
                {'type':'response.failed','response':{'status':'failed','error':{'code':code,'message':'provider failure'}}},
            ]
        else:
            events = [
                {'type':'response.content_part.added','item_id':'ok','part':{'type':'output_text','text':''}},
                {'type':'response.output_text.delta','item_id':'ok','delta':'clean result'},
                {'type':'response.output_item.done','item':{'type':'message','id':'ok','status':'completed'}},
                {'type':'response.completed','response':{'status':'completed','usage':{'input_tokens':22,'output_tokens':2}}},
            ]
        data = ''.join('event: '+e['type']+'\ndata: '+json.dumps(e)+'\n\n' for e in events).encode()
        self.send_response(200)
        self.send_header('Content-Type','text/event-stream')
        self.send_header('Content-Length',str(len(data)))
        self.end_headers()
        self.wfile.write(data)

class OverloadTests(ServerTestCase):
    upstream_handler = OverloadWire
    def begin(self, model):
        sid = self.create(model=model, stream=True, provider='responses')
        self.api('POST',f'/api/sessions/{sid}/input',{'text':'Hello'},202)
        return sid

    def test_overload_rewind(self):
        sid=self.begin('transient')
        result=self.wait_finished(sid,drain_queue=True,timeout=12)
        self.assertEqual(result['status']['last_operation']['outcome'],'Completed')
        self.assertEqual(len(self.upstream.requests),2)
        self.assertEqual(self.upstream.requests[0]['input'],self.upstream.requests[1]['input'])
        entries=json.dumps(self.active_messages(sid))
        self.assertIn('clean result',entries)
        self.assertNotIn('unfinished',entries)
        self.assertEqual(self.api('POST',f'/api/sessions/{sid}/elicit',{'action':'list'}),[])

    def test_overload_not_generic(self):
        sid=self.begin('permanent')
        result=self.wait_finished(sid,drain_queue=True)
        self.assertIn('StreamFailed',result['status']['last_operation']['outcome'])
        self.assertEqual(len(self.upstream.requests),1)

    def test_overload_cancellable(self):
        sid=self.begin('persistent')
        for _ in range(100):
            if self.upstream.requests:break
            time.sleep(.025)
        time.sleep(.2)
        self.api('POST',f'/api/sessions/{sid}/interrupt')
        result=self.wait_finished(sid,drain_queue=True,timeout=2)
        self.assertEqual(result['status']['last_operation']['outcome'],'Interrupted')
        self.assertEqual(len(self.upstream.requests),1)

    def test_overload_bounded(self):
        sid=self.begin('persistent')
        result=self.wait_finished(sid,drain_queue=True,timeout=23)
        self.assertIn('StreamFailed',result['status']['last_operation']['outcome'])
        self.assertEqual(len(self.upstream.requests),3)
