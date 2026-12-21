"""Read-through linked directories, display-only names and durable message bookmarks."""
from urllib.parse import urlencode
from wish_test.server import ServerTestCase


class LibraryNavigationTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.sid = self.create()
        self.base = f'/api/sessions/{self.sid}'
        self.source = self.root / 'source'
        self.source.mkdir()
        (self.source / 'chapter').mkdir()
        (self.source / 'chapter' / 'README.md').write_text('# Original\nHello')

    def link(self):
        return self.api('POST', self.base + '/library/folders/link', {'path': str(self.source)})

    def test_live_website_membership_and_preview_lifetime(self):
        import http.client
        resources = self.base + '/websites'
        parent = self.api('POST', self.base + '/library/folders', {'name': 'Demos'})['id']
        address = f'http://localhost:{self.upstream.server_port}/demo'
        self.api('POST', resources, {'url': 'https://example.org/'}, expected=400)
        descriptor = self.api('POST', resources, {'url': address, 'name': 'Playground', 'parent': parent})
        self.assertEqual(descriptor['mime_type'], 'application/vnd.wish.website')
        item, = self.api('GET', self.base + '/resources?folder=' + parent)['items']
        self.assertEqual((item['id'], item['name']), (descriptor['id'], 'Playground'))
        resource = self.base + '/resources/' + item['id']
        endpoint = resource + '/website'
        self.api('POST', endpoint, {}, auth=False, expected=401)

        def visit(grant, path):
            connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
            try:
                connection.request('GET', path, headers={'Host': grant['label'] + '.localhost'})
                response = connection.getresponse()
                return response.status, response.getheader('Set-Cookie', '')
            finally:
                connection.close()

        first = self.api('POST', endpoint, {})
        second = self.api('POST', endpoint, {})
        self.assertNotEqual(first['label'], second['label'])
        self.assertEqual(visit(first, '/api/sessions')[0], 403)
        status, cookie = visit(first, '/.wish-open/' + first['secret'])
        self.assertEqual(status, 200)
        self.assertIn('HttpOnly', cookie)
        self.api('DELETE', endpoint + '/' + first['label'], expected=204)
        self.assertEqual(visit(first, '/')[0], 410)
        self.assertEqual(visit(second, '/.wish-open/' + second['secret'])[0], 200)
        self.api('DELETE', resource)
        self.assertEqual(visit(second, '/')[0], 410)

    def test_unified_link_detects_type_and_retries_preserve_display_names(self):
        url = self.base + '/library/link'
        file = self.source / 'chapter' / 'README.md'
        linked = self.api('POST', url, {'path': str(file)})
        self.assertEqual(linked['kind'], 'file')
        self.assertTrue(linked['resource']['linked'])
        self.api('PATCH', self.base + '/resources/' + linked['resource']['id'] + '/library', {'display_name': 'Notes'})
        folder = self.api('POST', url, {'path': str(self.source)})
        self.assertEqual(folder['kind'], 'folder')
        folder_id = folder['folder']['id']
        self.api('PATCH', self.base + '/library/folders/' + folder_id, {'name': 'My project'})
        alias = self.root / 'source-alias'
        alias.symlink_to(self.source, target_is_directory=True)
        retry = self.api('POST', url, {'path': str(alias)})
        self.assertEqual(retry['folder']['id'], folder_id)
        self.assertEqual(retry['folder']['name'], 'My project')
        self.assertEqual(self.api('POST', url, {'path': str(file)})['resource']['id'], linked['resource']['id'])
        self.stop(); self.start()
        page = self.api('GET', self.base + '/resources')
        self.assertEqual(page['total'], 1, 'linking a folder does not import its contents')
        self.assertEqual(len(page['folders']), 1)
        self.assertEqual(page['items'][0]['display_name'], 'Notes')
        self.assertEqual(self.children(folder_id)['items'][0]['path'], 'chapter')
        self.assertEqual(file.read_text(), '# Original\nHello')

    def test_unified_links_use_current_library_folder_and_reject_invalid_destinations(self):
        url = self.base + '/library/link'
        parent = self.api('POST', self.base + '/library/folders', {'name': 'Collection'})['id']
        file = self.source / 'chapter' / 'README.md'
        linked = self.api('POST', url, {'path': str(file), 'parent': parent})['resource']
        folder = self.api('POST', url, {'path': str(self.source), 'parent': parent})['folder']
        page = self.api('GET', self.base + '/resources?folder=' + parent)
        self.assertEqual(page['items'][0]['folder'], parent)
        self.assertEqual(folder['parent'], parent)
        self.assertEqual(self.api('GET', self.base + '/resources?folder=/')['total'], 0)
        missing = self.source / 'new.txt'
        missing.write_text('keep source')
        for target, status in [('folder_missing', 404), (folder['id'], 400)]:
            self.api('POST', url, {'path': str(missing), 'parent': target}, expected=status)
            self.api('POST', url, {'path': str(self.source / 'chapter'), 'parent': target}, expected=status)
        self.assertEqual(self.api('GET', self.base + '/resources?include_hidden=true')['total'], 1,
                         'invalid destinations cannot publish even hidden files')
        self.api('POST', url, {'path': str(file), 'parent': None})
        self.assertEqual(self.api('GET', self.base + '/resources?folder=/')['items'][0]['id'], linked['id'])

    def test_unified_link_validates_paths_and_owner_before_publication(self):
        import os
        url = self.base + '/library/link'
        for path, status in [('', 400), ('relative.txt', 400), (str(self.root / 'absent'), 404), ('/' + 'x' * 4096, 400)]:
            self.api('POST', url, {'path': path}, expected=status)
        fifo = self.source / 'pipe'
        os.mkfifo(fifo)
        self.api('POST', url, {'path': str(fifo)}, expected=400)
        self.api('POST', url, {'path': str(self.source)}, auth=False, expected=401)
        self.api('POST', '/api/sessions/00000000-0000-0000-0000-000000000000/library/link',
                 {'path': str(self.source)}, expected=404)
        page = self.api('GET', self.base + '/resources?include_hidden=true')
        self.assertEqual(page['total'], 0)
        self.assertEqual(page['folders'], [])

    def children(self, folder, path='', **kwargs):
        return self.api('GET', self.base + f'/library/folders/{folder}/children?' + urlencode({'path': path, **kwargs}))

    def message_sequence(self, text):
        self.api('POST', self.base + '/messages', {'User': {'content': [{'Text': {'text': text}}]}}, expected=201)
        self.api('POST', self.base + '/run', expected=202)
        self.wait_finished(self.sid)
        page = self.api('GET', self.base + '/history?order=asc&limit=100')
        return next(row['record']['sequence'] for row in page['items']
                    if row['content']['kind'] == 'message' and 'User' in row['content']['value']['message'])

    def test_link_browses_live_children_and_unlink_preserves_sources(self):
        folder = self.link()['id']
        self.assertEqual(self.children(folder)['items'][0]['path'], 'chapter')
        self.assertTrue(self.children(folder)['items'][0]['directory'])
        self.assertEqual(self.api('GET', self.base + '/resources?include_hidden=true')['total'], 0,
                         'browsing directories does not import every child')
        (self.source / 'chapter' / 'later.txt').write_text('new file')
        page = self.children(folder, 'chapter', limit=1)
        self.assertEqual(page['items'][0]['name'], 'README.md')
        self.assertEqual(self.children(folder, 'chapter', after=page['next'])['items'][0]['name'], 'later.txt')
        resource = self.api('POST', self.base + f'/library/folders/{folder}/open', {'path': 'chapter/README.md'})
        self.assertTrue(resource['linked'])
        self.assertEqual(self.api('GET', self.base + '/resources')['total'], 0, 'preview alone stays hidden')
        self.api('DELETE', self.base + '/resources/' + resource['id'])
        self.api('DELETE', self.base + '/library/folders/' + folder)
        self.assertEqual((self.source / 'chapter' / 'README.md').read_text(), '# Original\nHello')
        self.assertEqual(self.api('GET', self.base + '/resources')['folders'], [])

    def test_link_boundary_and_read_only_children(self):
        folder = self.link()['id']
        (self.source / 'outside').symlink_to(self.root, target_is_directory=True)
        self.assertNotIn('outside', [item['name'] for item in self.children(folder)['items']])
        for path in ['../config.json', '/etc/passwd', 'outside/config.json', 'chapter/../../config.json',
                     'chapter//README.md', 'chapter/./README.md', 'chapter/README.md/']:
            self.api('GET', self.base + f'/library/folders/{folder}/children?' + urlencode({'path': path}), expected=400)
            self.api('POST', self.base + f'/library/folders/{folder}/open', {'path': path}, expected=400)
        self.api('POST', self.base + '/library/folders', {'name': 'nested', 'parent': folder}, expected=400)
        other = self.api('POST', self.base + '/library/folders', {'name': 'virtual'})
        self.api('POST', self.base + '/library/move', {'ids': [other['id']], 'folder': folder}, expected=400)
        sid = self.create()
        self.api('GET', f'/api/sessions/{sid}/library/folders/{folder}/children', expected=404)
        self.api('POST', self.base + '/library/folders/link', {'path': str(self.source)}, auth=False, expected=401)

    def test_link_pages_skip_unavailable_and_external_links_before_counting(self):
        for index in range(85):
            (self.source / f'00_{index:03d}').symlink_to(self.root, target_is_directory=True)
        (self.source / '01_broken').symlink_to(self.source / 'missing')
        folder = self.link()['id']
        page = self.children(folder, limit=1)
        self.assertEqual([item['name'] for item in page['items']], ['chapter'])
        self.assertIsNone(page['next'])

    def test_display_names_persist_without_renaming_sources_or_changing_content(self):
        folder = self.link()['id']
        self.api('PATCH', self.base + f'/library/folders/{folder}', {'name': 'Course'})
        self.api('PATCH', self.base + f'/library/folders/{folder}/children', {'path': 'chapter/README.md', 'name': '阅读说明'})
        resource = self.api('POST', self.base + f'/library/folders/{folder}/open', {'path': 'chapter/README.md'})
        self.assertEqual(self.children(folder, 'chapter')['items'][0]['display_name'], '阅读说明')
        metadata = self.api('GET', self.base + '/resources/' + resource['id'] + '/meta')
        self.assertEqual((metadata['name'], metadata['display_name']), ('README.md', '阅读说明'))
        self.assertIsNone(metadata['folder'])
        virtual = self.api('POST', self.base + '/library/folders', {'name': 'Reading'})['id']
        self.api('POST', self.base + '/library/move', {'ids': [resource['id']], 'folder': virtual})
        self.assertEqual(self.api('GET', self.base + '/resources/' + resource['id'] + '/meta')['folder'], virtual)
        self.api('PATCH', self.base + '/resources/' + resource['id'] + '/library', {'display_name': '  Notes  ', 'visible': True})
        self.api('POST', self.base + '/resources/link', {'path': str(self.source / 'chapter' / 'README.md')})
        self.stop(); self.start()
        page = self.api('GET', self.base + '/resources')
        self.assertEqual(next(f for f in page['folders'] if f['id'] == folder)['name'], 'Course')
        self.assertEqual(page['items'][0]['display_name'], 'Notes', 'link retry must not overwrite a custom name')
        self.assertEqual(page['items'][0]['name'], 'README.md')
        self.api('POST', self.base + f'/library/folders/{folder}/open', {'path': 'chapter/README.md'})
        self.assertEqual(self.children(folder, 'chapter')['items'][0]['display_name'], 'Notes', 'preview never resets a newer name')
        self.assertEqual(self.api('GET', self.base + '/resources/' + resource['id'] + '/meta')['display_name'], 'Notes')
        self.assertEqual((self.source / 'chapter' / 'README.md').read_text(), '# Original\nHello')
        self.assertFalse((self.source / 'chapter' / 'Notes').exists())
        for name in ['', '  ', 'bad\nname']:
            self.api('PATCH', self.base + '/resources/' + resource['id'] + '/library', {'display_name': name}, expected=400)

    def test_whole_and_excerpt_bookmarks_persist_deduplicate_and_rename(self):
        seq = self.message_sequence('Alpha 😀 beta **same** and **same**.')
        url = self.base + '/library/bookmarks'
        whole = self.api('POST', url, {'seq': seq})
        self.assertIsNone(whole['start'])
        self.assertEqual(self.api('POST', url, {'seq': seq})['id'], whole['id'])
        excerpt = self.api('POST', url, {'seq': seq, 'block': 0, 'start': 6, 'end': 8})
        self.assertEqual(excerpt['text'], '😀', 'browser coordinates use UTF-16, not UTF-8 bytes')
        self.api('PATCH', url + '/' + excerpt['id'], {'name': 'Important'})
        self.stop(); self.start()
        bookmarks = self.api('GET', url)
        self.assertEqual(len(bookmarks), 2)
        self.assertEqual(next(b for b in bookmarks if b['id'] == excerpt['id'])['name'], 'Important')
        history = self.api('GET', self.base + f'/history/{seq}')
        self.assertEqual(history[0]['record']['sequence'], seq)
        fork = self.api('POST', self.base + '/fork', expected=201)['session']['id']
        self.assertEqual(self.api('GET', f'/api/sessions/{fork}/library/bookmarks'), [], 'fork history has different sequence IDs')
        self.api('DELETE', url + '/' + whole['id'])
        self.assertEqual(len(self.api('GET', url)), 1)
        self.assertEqual(self.api('GET', self.base + f'/history/{seq}'), history, 'removing a bookmark leaves history intact')

    def test_bookmark_validates_owner_message_and_text_ranges(self):
        seq = self.message_sequence('abc😀def')
        url = self.base + '/library/bookmarks'
        for target in [{'seq': seq, 'block': 0}, {'seq': seq, 'block': 9, 'start': 0, 'end': 1},
                       {'seq': seq, 'block': 0, 'start': 4, 'end': 5},
                       {'seq': seq, 'block': 0, 'start': 3, 'end': 4},
                       {'seq': seq, 'block': 0, 'start': 0, 'end': 100},
                       {'seq': seq, 'block': 0, 'start': 2, 'end': 2}]:
            self.api('POST', url, target, expected=400)
        self.api('POST', url, {'seq': 9999999}, expected=404)
        item = self.api('POST', url, {'seq': seq})
        other = self.create()
        self.api('DELETE', f'/api/sessions/{other}/library/bookmarks/{item["id"]}', expected=404)
        self.api('POST', url, {'seq': seq}, auth=False, expected=401)

    def test_bookmark_coordinates_follow_displayed_user_bubbles(self):
        reply_id = 'b' * 64
        cases = [
            ([{'Text': {'text': 'alpha'}}, {'Text': {'text': 'beta'}}], {}, 0, 4, 7, 'abe'),
            ([{'Text': {'text': ' '}}, {'Text': {'text': '[File internal path]'}}, {'Text': {'text': 'tail'}}],
             {'input_parts': [{'type': 'text', 'text': ' '}, {'type': 'attachment', 'index': 0}, {'type': 'text', 'text': 'tail'}],
              'attachments': [{'id': 'a' * 64, 'kind': 'file', 'name': 'note.txt'}]}, 1, 1, 4, 'ail'),
            ([{'Text': {'text': '[Expanded reference] quoted text\nafter 😀 quote'}}],
             {'input_parts': [{'type': 'reference', 'index': 0}, {'type': 'text', 'text': 'after 😀 quote'}],
              'references': [
                 {'id': reply_id, 'session': self.sid, 'source': 'message_1', 'text': 'quoted text', 'label': 'quote'}]},
             1, 6, 8, '😀'),
        ]
        for content, metadata, block, start, end, expected in cases:
            sid = self.create()
            base = f'/api/sessions/{sid}'
            self.api('POST', base + '/messages', {'User': {'content': content, 'metadata': metadata}}, expected=201)
            self.api('POST', base + '/run', expected=202)
            self.wait_finished(sid)
            history = self.api('GET', base + '/history?order=asc&limit=100')['items']
            seq = next(row['record']['sequence'] for row in history
                       if row['content']['kind'] == 'message' and 'User' in row['content']['value']['message'])
            bookmark = self.api('POST', base + '/library/bookmarks', {'seq': seq, 'block': block, 'start': start, 'end': end})
            self.assertEqual(bookmark['text'], expected)
