"""Unix modes on newly published user content, independently of the caller's umask."""
import json
import os
import stat
import subprocess
import sys
import urllib.request
import unittest
from wish_test.server import ServerTestCase


@unittest.skipUnless(os.name == 'posix', 'Unix permission bits')
class PrivatePublicationTests(ServerTestCase):
    def test_config_save_and_uploaded_resource_are_private(self):
        self.config.chmod(0o644)
        settings = self.api('GET', '/api/config')
        self.api('PUT', '/api/config', settings)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        session = self.create()
        req = self.operator_request('POST', f'/api/sessions/{session}/resources', b'private example',
                                    {'Authorization':'Bearer test-secret','Content-Type':'application/octet-stream'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as res:
            digest = json.load(res)['id']
        path = self.root / 'data' / 'resources' / session / digest
        self.assertEqual(path.read_bytes(), b'private example')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'XDG config location on Linux')
    def test_first_start_publishes_private_file_without_replacing_existing(self):
        # Fail before any listeners start, but after writing the default config.
        blocked = self.root / 'not-a-dir'; blocked.touch()
        env = dict(os.environ, XDG_CONFIG_HOME=str(self.root/'first'), XDG_DATA_HOME=str(blocked))
        for _ in range(2):
            res = subprocess.run([self.binary], env=env, umask=0o022, capture_output=True, timeout=5)
            self.assertNotEqual(res.returncode, 0)
            path = self.root/'first'/'wish-agent'/'config.json'
            if _ == 0:
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                original = path.read_bytes() + b'\n'
                path.write_bytes(original)
            else:
                self.assertEqual(path.read_bytes(), original)
