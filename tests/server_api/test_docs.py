"""The built-in manual works from an isolated directory without any daemon or config."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from wish_test.paths import APP
from wish_test.server import build_server


class EmbeddedDocsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = build_server()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='wish-docs-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.executable = self.root / self.binary.name
        # The command must not look for docs beside the executable or in its cwd.
        shutil.copy2(self.binary, self.executable)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('WISH_')}
        self.env.update(HOME=str(self.root), XDG_CONFIG_HOME=str(self.root / 'config'),
                        XDG_DATA_HOME=str(self.root / 'data'), APPDATA=str(self.root / 'config'),
                        LOCALAPPDATA=str(self.root / 'data'))

    def run_docs(self, *args, code=0):
        result = subprocess.run([self.executable, 'docs', *args], cwd=self.root, env=self.env,
                                capture_output=True, text=True, encoding='utf-8', timeout=10)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), [self.executable.name],
                         'reading docs must not create config, data or other files')
        return result

    def test_index_includes_every_markdown_page_and_reads_exact_embedded_sources(self):
        index = self.run_docs().stdout
        self.assertEqual(index, self.run_docs('list').stdout)
        for source in sorted((APP / 'docs').rglob('*.md')):
            relative = source.relative_to(APP).as_posix()
            with self.subTest(page=relative):
                self.assertIn(relative, index)
                self.assertEqual(self.run_docs(relative).stdout, source.read_text())
        self.assertIn('wish docs', subprocess.check_output([self.executable, '--help'], text=True))

    def test_short_topics_show_search_and_export(self):
        config = (APP / 'docs/user/configuration.md').read_text()
        self.assertEqual(self.run_docs('configuration').stdout, config)
        self.assertEqual(self.run_docs('show', 'user/configuration.md').stdout, config)
        self.assertEqual(self.run_docs('configuration').stdout, self.run_docs('show', 'configuration').stdout)
        matches = self.run_docs('search', 'ShElL', 'PrOxY').stdout.splitlines()
        self.assertGreater(len(matches), 0)
        for match in matches:
            path, number, text = match.split(':', 2)
            self.assertEqual(text.lstrip(), (APP / path).read_text().splitlines()[int(number) - 1].lstrip())
            self.assertIn('shell', text.lower())
            self.assertIn('proxy', text.lower())
        self.assertIn(config, self.run_docs('--all').stdout)
        self.assertIn('No running server', self.run_docs('--help').stdout)
        self.run_docs('search', 'no-document-can-contain-this-98a8f', code=1)

    def test_invalid_arguments_do_not_start_server_or_read_arbitrary_files(self):
        for args in [('search',), ('search', '  '), ('show',), ('list', 'extra'),
                     ('--all', 'extra'), ('not-a-topic',), ('/etc/passwd',), ('../README.md',)]:
            with self.subTest(args=args):
                result = self.run_docs(*args, code=2)
                self.assertIn('wish docs:', result.stderr)
                self.assertEqual(result.stdout, '')

    @unittest.skipIf(os.name == 'nt', 'Unix pipe closure semantics')
    def test_closed_output_pipe_exits_without_panic(self):
        process = subprocess.Popen([self.executable, 'docs', '--all'], cwd=self.root, env=self.env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        process.stdout.close()
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertEqual(process.stderr.read(), b'')
        process.stderr.close()
