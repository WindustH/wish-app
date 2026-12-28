"""Library publications of immutable side chat snapshots."""
import json
import urllib.request
import uuid
from wish_test.server import ServerTestCase


class SideChatTests(ServerTestCase):
    def test_revision_is_one_visible_item_and_old_link_still_resolves(self):
        sid = self.create()
        base = f'/api/sessions/{sid}/resources'
        doc = {'format': 'wish.side-chat/1', 'id': str(uuid.uuid4()), 'turns': []}

        def upload(previous=''):
            data = json.dumps(doc, separators=(',', ':')).encode()
            url = base + '?name=question.wishchat' + ('&previous_chat=' + previous if previous else '')
            req = self.operator_request('POST', url, data, {'Authorization': 'Bearer test-secret',
                                                           'Content-Type': 'application/octet-stream'})
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as response:
                resource = json.load(response)
            self.assertEqual(resource['mime_type'], 'application/vnd.wish.side-chat+json')
            return resource['id']

        doc['turns'].append({'id': 'a', 'created': '2026-01-01', 'question': 'First', 'answer': 'A', 'quote': 'From main'})
        first = upload()
        original = doc['id']
        doc['id'] = str(uuid.uuid4())
        directory = self.root / 'data' / 'resources' / sid
        before = set(directory.iterdir())
        with self.assertRaises(urllib.error.HTTPError) as failure:
            upload(first)
        failure.exception.close()
        self.assertEqual(failure.exception.code, 400)
        self.assertEqual(set(directory.iterdir()), before)
        self.assertEqual([r['id'] for r in self.api('GET', base+'?include_hidden=true')['items']], [first])
        doc['id'] = original
        self.api('PATCH', f'{base}/{first}/library', {'display_name': 'renamed', 'pinned': True})
        doc['turns'].append({'id': 'b', 'created': '2026-01-02', 'question': 'More?', 'answer': 'B'})
        second = upload(first)
        self.assertNotEqual(first, second)
        self.assertEqual(upload(first), second, 'idempotent retry')
        self.stop(); self.start()
        [row] = self.api('GET', base)['items']
        self.assertEqual(row['id'], second)
        self.assertEqual(row['display_name'], 'renamed')
        self.assertTrue(row['pinned'])
        self.assertEqual(self.api('GET', f'{base}/{first}')['turns'], doc['turns'][:1])
        self.assertEqual(self.api('GET', f'{base}/{second}'), doc)
