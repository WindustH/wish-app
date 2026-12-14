"""Exercise the mobile SSH key algorithm against an isolated Wish endpoint."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from wish_test.server import build_server


@unittest.skipUnless(shutil.which('ssh') and shutil.which('ssh-keygen'), 'OpenSSH tools required')
class MobileSshKeyTest(unittest.TestCase):
    def test_p256_identity(self):
        binary = os.environ.get('WISH_TEST_CORE_BIN') or build_server()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, kind in [('host', 'ed25519'), ('phone', 'ecdsa'), ('other', 'ecdsa')]:
                extra = ['-b', '256'] if kind == 'ecdsa' else []
                subprocess.run(['ssh-keygen', '-q', '-t', kind, *extra, '-N', '', '-f', root/name], check=True)
            with socket.socket() as a, socket.socket() as b:
                a.bind(('127.0.0.1', 0)); b.bind(('127.0.0.1', 0))
                api, ssh = a.getsockname()[1], b.getsockname()[1]
            (root/'known').write_text(f'[127.0.0.1]:{ssh} ' + (root/'host.pub').read_text())
            config = {'listen': f'127.0.0.1:{api}', 'data_dir': str(root/'data'),
                      'ssh': {'listen': f'127.0.0.1:{ssh}', 'host_key': str(root/'host'),
                              'authorized_keys': str(root/'phone.pub')},
                      'providers': {'mock': {'protocol': 'openai_chat', 'base_url': 'http://127.0.0.1:1', 'path': '/chat', 'auth': 'none'}}}
            (root/'config').write_text(json.dumps(config))
            server = subprocess.Popen([binary, '--config', root/'config'], stdout=subprocess.DEVNULL, stderr=None)
            try:
                for _ in range(100):
                    if server.poll() is not None: self.fail('isolated Wish endpoint exited')
                    try:
                        with socket.create_connection(('127.0.0.1', api), timeout=.2): break
                    except OSError: time.sleep(.05)
                for name in ['other', 'phone']:
                    with self.subTest(identity=name):
                        cmd = ['ssh', '-F', 'none', '-o', 'IdentitiesOnly=yes', '-o', 'IdentityAgent=none',
                               '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                               '-o', f'UserKnownHostsFile={root}/known', '-i', root/name, '-p', str(ssh),
                               '-W', f'127.0.0.1:{api}', 'wish@127.0.0.1']
                        # Keep stdin open until the forwarded response arrives: sending EOF with
                        # the request can race the server's relay shutdown. Bound all waits.
                        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                              stderr=subprocess.PIPE) as client:
                            try:
                                client.stdin.write(f'GET /health HTTP/1.1\r\nHost: 127.0.0.1:{api}\r\nConnection: close\r\n\r\n'.encode())
                                client.stdin.flush()
                                code = client.wait(timeout=8)
                                if name == 'other':
                                    self.assertNotEqual(code, 0); self.assertIn(b'Permission denied', client.stderr.read())
                                else:
                                    self.assertEqual(code, 0, client.stderr.read()); self.assertIn(b'200 OK', client.stdout.read())
                            finally:
                                client.kill()
            finally:
                server.terminate(); server.wait(timeout=8)
