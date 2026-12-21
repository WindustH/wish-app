"""Real files and native archive/restore, with temporary storage and a loopback-only provider."""
from pathlib import Path
import json
import uuid
import zipfile

from wish_test.server import ServerTestCase


class AutoWorkspaceTests(ServerTestCase):
    def create_project(self, **changes):
        return self.api('POST', '/api/sessions', {
            'provider': 'mock', 'config': {'model': 'simple-command', 'stream': False, 'tools': [], 'run': {'tools':'Serial'}},
            'tools': {'shell': True}, **changes,
        }, 201)['session']

    def workspace(self, sid):
        return self.root / 'data' / 'workspaces' / sid

    def restore(self, archive):
        path = '/api/archives/' + archive['archive_id']
        preview = self.api('GET', path + '/restore-preview')
        self.assertNotIn('archive.workdir_not_reused', [w['code'] for w in preview['warnings']])
        self.api('POST', path + '/restore', {
            'request_id': str(uuid.uuid4()), 'preview_token': preview['preview_token'],
        })

    def test_workspace_environment_and_model_paths(self):
        sid = self.create_project(cwd='auto')['id']
        path = f'/api/sessions/{sid}'
        workspace = str(self.workspace(sid))
        env = self.api('GET', path + '/environment')
        self.assertEqual(env['WISH_WORKSPACE'], workspace)
        self.assertNotEqual(env['WISH_WORKSPACE'], env['WISH_TMPDIR'])
        system = next(m['System'] for m in self.active_messages(sid)
                      if m.get('System', {}).get('metadata', {}).get('source') == 'wish_environment')
        self.assertIn('$WISH_WORKSPACE', json.dumps(system))
        self.assertNotIn(workspace, json.dumps(system))
        self.assertEqual(self.run_command(sid, 'test "$PWD" = "$WISH_WORKSPACE" && echo hello > file.txt && pwd'),
                         (0, workspace + '\n'))
        text = [m['content'] for m in self.upstream.requests[-1]['messages'] if m['role']=='tool'][-1]
        self.assertEqual(text.strip(), '$WISH_WORKSPACE')
        code, text = self.run_command(sid, "wish library mention '${WISH_WORKSPACE}/file.txt' --label Example")
        self.assertEqual(code, 0, text)
        self.assertIn('Example', text)
        self.api('PUT', path + '/cwd', {'cwd':str(self.root)})
        self.stop(); self.start()
        self.assertEqual(self.run_command(sid, 'test "$PWD" != "$WISH_WORKSPACE" && cat "$WISH_WORKSPACE/file.txt"'),
                         (0, 'hello\n'))
        second = self.create_project(cwd=str(self.root))['id']
        url = f'/api/sessions/{second}'
        self.assertNotIn('WISH_WORKSPACE', self.api('GET', url + '/environment'))
        self.api('PUT', url + '/cwd', {'cwd':'auto'})
        self.assertEqual(self.run_command(second, 'printf %s "$WISH_WORKSPACE"'), (0, str(self.workspace(second))))

    def test_folder_archive_with_empty_workspace(self):
        folder = self.api('POST', '/api/folders', {'name':'workspace'}, 201)['id']
        sid = self.create_project(folder=folder, cwd='auto')['id']
        archive = self.api('POST', f'/api/folders/{folder}/archive')['archive']
        self.assertFalse(self.workspace(sid).exists())
        self.restore(archive)
        self.assertEqual(list(self.workspace(sid).iterdir()), [])
        self.assertEqual(self.api('GET',f'/api/sessions/{sid}/environment')['WISH_WORKSPACE'], str(self.workspace(sid)))

    def test_default_shell_switch_fork_and_delete(self):
        config = self.api('GET', '/api/config')
        self.assertEqual(config['config']['defaults']['cwd'], 'auto')
        session = self.create_project()
        sid = session['id']
        path = f'/api/sessions/{sid}'
        workspace = self.workspace(sid)
        self.assertEqual(session['cwd'], str(workspace))
        self.assertTrue(workspace.is_dir())
        self.assertEqual(workspace.stat().st_mode & 0o077, 0)
        code, output = self.run_command(sid, 'printf kept > local.txt; pwd')
        self.assertEqual((code, output.strip()), (0, str(workspace)))
        fork = self.api('POST', path + '/fork', expected=201)['session']
        self.assertEqual(Path(fork['cwd']), self.workspace(fork['id']))
        self.assertFalse((Path(fork['cwd']) / 'local.txt').exists())
        external = self.root / 'manual'
        external.mkdir()
        (external / 'keep').write_text('external')
        self.api('PUT', path + '/cwd', {'cwd': str(external)})
        self.stop(); self.start()
        self.assertEqual(self.api('PUT', path + '/cwd', {'cwd': 'auto'})['session']['cwd'], str(workspace))
        self.assertEqual((workspace / 'local.txt').read_text(), 'kept')
        self.api('PUT', path + '/cwd', {'cwd': str(external)})
        self.api('DELETE', path, expected=204)
        self.assertFalse(workspace.exists())
        self.assertEqual((external / 'keep').read_text(), 'external')
        self.assertTrue(self.workspace(fork['id']).exists())

    def test_default_override_missing_checkout_and_unclaimed_path(self):
        cfg = self.api('GET', '/api/config')
        cfg['config']['defaults']['cwd'] = str(self.root)
        self.api('PUT', '/api/config', cfg)
        project = self.create_project()
        self.assertEqual(project['cwd'], str(self.root))
        auto = self.create_project(cwd='auto')
        self.assertEqual(auto['cwd'], str(self.workspace(auto['id'])))
        handmade = self.workspace(project['id'])
        handmade.mkdir()
        (handmade / 'keep').write_text('not owned')
        path = '/api/sessions/' + project['id']
        self.api('PUT', path + '/cwd', {'cwd':'auto'}, expected=409)
        self.api('DELETE', path, expected=204)
        self.assertTrue((handmade / 'keep').is_file())
        cfg = self.api('GET', '/api/config')
        cfg['config']['defaults']['cwd'] = 'auto'
        self.api('PUT', '/api/config', cfg)
        cwd = self.root / 'checkout'
        cwd.mkdir()
        sid = self.create_project(cwd=str(cwd))['id']
        self.stop(); cwd.rmdir(); self.start()
        self.assertEqual(self.api('GET', f'/api/sessions/{sid}')['session']['cwd'], str(self.workspace(sid)))

    def test_archive_and_restore(self):
        sid = self.create_project(cwd='auto')['id']
        path = f'/api/sessions/{sid}'
        ws = self.workspace(sid)
        (ws / 'empty').mkdir()
        (ws / 'src').mkdir()
        (ws / 'src/hello.sh').write_text('echo hello')
        (ws / 'src/hello.sh').chmod(0o700)
        (ws / '.hidden.tmp').write_bytes(b'\x00\x01')
        (ws / '笔记.md').write_text('你好')
        external = self.root / 'external'
        external.mkdir()
        (external / 'private.txt').write_text('private')
        self.api('PUT', path + '/cwd', {'cwd':str(external)})
        archive = self.api('POST', path + '/archive')
        self.assertFalse(ws.exists())
        self.assertEqual(archive['counts']['workspaces'], 1)
        with zipfile.ZipFile(self.root / 'data/archives' / (archive['archive_id'] + '.zip')) as z:
            self.assertEqual(z.read('workspace/src/hello.sh'), b'echo hello')
            self.assertFalse(any('private.txt' in name for name in z.namelist()))
        self.stop(); self.start()
        self.restore(archive)
        self.assertEqual(self.api('GET', path)['session']['cwd'], str(ws))
        self.assertEqual((ws / 'src/hello.sh').read_text(), 'echo hello')
        self.assertTrue((ws / 'src/hello.sh').stat().st_mode & 0o100)
        self.assertTrue((ws / 'empty').is_dir())
        self.assertEqual((ws / '.hidden.tmp').read_bytes(), b'\x00\x01')
        self.assertEqual((ws / '笔记.md').read_text(), '你好')
        self.assertEqual((external / 'private.txt').read_text(), 'private')
        self.restore(self.api('POST', path + '/archive'))
        self.assertEqual((ws / '笔记.md').read_text(), '你好')

    def test_group_and_collision(self):
        root, child = (self.create_project(cwd='auto')['id'] for _ in range(2))
        self.api('POST', f'/api/sessions/{child}/parent', {'parent': root})
        for sid in (root, child):
            (self.workspace(sid) / 'owner').write_text(sid)
        archive = self.api('POST', f'/api/sessions/{root}/archive')
        self.assertEqual(archive['counts']['workspaces'], 2)
        self.workspace(child).mkdir()
        self.api('GET', '/api/archives/' + archive['archive_id'] + '/restore-preview', expected=409)
        self.workspace(child).rmdir()
        self.restore(archive)
        for sid in (root, child):
            self.assertEqual((self.workspace(sid) / 'owner').read_text(), sid)

    def test_archive_does_not_follow_links_or_discard_files(self):
        sid = self.create_project(cwd='auto')['id']
        ws = self.workspace(sid)
        (ws / 'keep').write_text('keep')
        (ws / 'external').symlink_to(self.root)
        self.api('POST', f'/api/sessions/{sid}/archive', expected=409)
        self.assertTrue((ws / 'external').is_symlink())
        self.assertEqual((ws / 'keep').read_text(), 'keep')
        self.api('GET', f'/api/sessions/{sid}')
