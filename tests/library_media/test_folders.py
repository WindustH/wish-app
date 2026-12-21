"""Persisted, owner-local Library organization; moves never alter linked source files."""
import json
import urllib.request
from urllib.parse import urlencode



from wish_test.server import ServerTestCase

class WishLibraryFolderTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.sid = self.create()
        self.base = f'/api/sessions/{self.sid}'

    def folder(self, name, parent=None):
        return self.api('POST', self.base + '/library/folders', {'name': name, 'parent': parent})['id']

    def upload(self, data):
        req = self.operator_request('POST', self.base + '/resources', data, {'Authorization': 'Bearer test-secret'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as response:
            return json.load(response)['id']

    def page(self, folder='/', **query):
        return self.api('GET', self.base + '/resources?' + urlencode({'folder': folder, **query}))

    def move(self, ids, folder, expected=200):
        return self.api('POST', self.base + '/library/move', {'ids': ids, 'folder': folder}, expected=expected)

    def test_folder_move_pagination_membership_and_restart(self):
        h = self
        files = [self.upload(f'file {i}'.encode()) for i in range(3)]
        folder = self.folder('课件')
        nested = self.folder('第一章', folder)
        h.api('PATCH', self.base + '/resources/' + files[0] + '/library', {'pinned': True})
        self.move(files[:2], nested)
        self.assertEqual([x['id'] for x in self.page()['items']], files[2:])
        page = self.page(nested, limit=1)
        self.assertEqual((page['total'], page['next']), (2, 1))
        self.assertEqual(page['items'][0]['id'], files[0])
        self.assertTrue(page['items'][0]['pinned'])
        self.assertEqual(page['items'][0]['folder'], nested)
        self.assertEqual({x['id'] for x in page['folders']}, {folder, nested})
        self.assertEqual(self.page(nested, start=1)['items'][0]['id'], files[1])
        self.assertEqual(h.api('GET', self.base + '/resources')['total'], 3, 'unscoped callers still see all files')
        h.api('PATCH', self.base + '/resources/' + files[1] + '/library', {'visible': False})
        self.assertEqual(self.page(nested)['total'], 1)
        self.assertEqual(self.page(nested, include_hidden='true')['total'], 2)
        h.stop(); h.start()
        self.assertEqual(self.page(nested)['items'][0]['folder'], nested)
        fork = h.api('POST', self.base + '/fork', expected=201)['session']['id']
        inherited = h.api('GET', f'/api/sessions/{fork}/resources?folder={nested}')
        self.assertEqual(inherited['folders'], self.page(nested)['folders'])
        self.assertEqual(inherited['items'][0]['id'], files[0])
        self.assertTrue(inherited['items'][0]['pinned'])
        self.move([files[0]], None)
        self.assertTrue(next(x for x in self.page()['items'] if x['id'] == files[0])['pinned'])

    def test_invalid_moves_are_atomic_and_folder_tree_has_no_cycles(self):
        h = self
        first = self.upload(b'first')
        top, sibling = self.folder('Top'), self.folder('Sibling')
        child = self.folder('Child', top)
        self.move([top], child, 400)
        self.move([top], top, 400)
        self.move([first, 'f'*64], child, 404)
        self.assertEqual(self.page()['items'][0]['id'], first)
        self.assertEqual(self.page(child)['total'], 0)
        self.folder('Child', sibling)
        self.move([child], sibling, 400)
        h.api('POST', self.base + '/library/folders', {'name': 'Top'}, expected=400)
        for invalid in ['', '..', 'a/b', 'a\\b', '\x00bad']:
            h.api('POST', self.base + '/library/folders', {'name': invalid}, expected=400)
        h.api('DELETE', self.base + '/library/folders/' + top, expected=400)
        self.move([first], child)
        h.api('DELETE', self.base + '/library/folders/' + child, expected=400)
        self.move([first], None)
        h.api('PATCH', self.base + '/library/folders/' + child, {'name': 'Renamed'})
        self.assertEqual(next(x for x in self.page()['folders'] if x['id'] == child)['name'], 'Renamed')
        h.api('DELETE', self.base + '/library/folders/' + child)
        h.api('DELETE', self.base + '/library/folders/' + top)
        self.assertNotIn(top, {x['id'] for x in self.page()['folders']})

    def test_owner_isolation_auth_and_linked_sources(self):
        h = self
        source = h.root / 'external.txt'
        source.write_text('source stays here')
        linked = h.api('POST', self.base + '/resources/link', {'path': str(source)})['id']
        folder = self.folder('Documents')
        self.move([linked], folder)
        self.assertEqual(source.read_text(), 'source stays here')
        self.assertEqual(self.page(folder)['items'][0]['local_path'], str(source))
        other = h.create()
        h.api('GET', f'/api/sessions/{other}/resources?folder={folder}', expected=404)
        h.api('POST', f'/api/sessions/{other}/library/move', {'ids': [linked], 'folder': None}, expected=404)
        h.api('DELETE', f'/api/sessions/{other}/library/folders/{folder}', expected=404)
        h.api('POST', self.base + '/library/move', {'ids': [linked], 'folder': None}, auth=False, expected=401)
        h.api('DELETE', self.base + '/resources/' + linked)
        h.api('DELETE', self.base + '/library/folders/' + folder)
        self.assertTrue(source.exists())
