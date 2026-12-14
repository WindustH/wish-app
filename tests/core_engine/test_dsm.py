"""Exercise the offline Core DSM scanner against known Rust source relationships."""
import csv
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from wish_test.paths import APP, ROOT


class CoreDsmTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix='wish-core-dsm-')
        cls.addClassCleanup(temp.cleanup)
        cls.target = Path(temp.name)
        cls.tool = ROOT / 'tools/core_dsm'
        subprocess.run(['cargo', 'build', '--locked', '--offline', '--manifest-path', cls.tool / 'Cargo.toml',
                        '--target-dir', cls.target], check=True, capture_output=True, timeout=60)
        cls.scanner = cls.target / 'debug/wish-dsm-extract'

    def fixture(self, files):
        temp = tempfile.TemporaryDirectory(dir=self.target)
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        src = root / 'src'
        for name, code in files.items():
            p = src / name
            p.parent.mkdir(exist_ok=True, parents=True)
            p.write_text(code, encoding='utf-8')
        return root

    def scan(self, root, name='report'):
        out = root / name
        subprocess.run(['python3', '-B', self.tool / 'report.py', '--scanner', self.scanner,
                        root / 'src', out], check=True, capture_output=True, timeout=20)
        return out

    def rows(self, out, name):
        with (out / name).open() as file:
            return list(csv.DictReader(file, delimiter='\t'))

    def test_bundled_extension_contract_is_acyclic(self):
        out = self.scan(APP, self.target / 'bundled')
        graphs = json.loads((out / 'summary.json').read_text())['graphs']
        for view in ('written', 'definition'):
            with self.subTest(view=view):
                components = graphs[view]['files']['nontrivial_sccs']
                self.assertEqual([group for group in components
                                  if any(path.startswith('extensions/') for path in group)], [])

    def test_resolves_use_trees_reexports_and_relative_module_roots(self):
        root = self.fixture({
            'main.rs': '''mod alpha; mod facade; mod consumer; mod lonely; fn main() {}
                #[cfg(test)] #[path = "../tests/rust/local.rs"] mod private_tests;''',
            'alpha/mod.rs': 'pub mod implementation;\n',
            'alpha/implementation.rs': 'pub struct Dto; pub struct Unused; pub fn call() -> Dto { Dto }\n',
            'facade.rs': '''pub use crate::alpha::{implementation::{Dto as Exposed, call}};
            pub mod glob { pub use crate::alpha::implementation::*; }''',
            'lonely.rs': '// No dependency.\n',
            'consumer.rs': '''use crate::{alpha::{implementation::{self as imp, Dto as Contract}},
                facade::{Exposed as Api, glob::*}};
            mod inline {
                mod deeper {
                    fn visit(_: super::super::imp::Dto, _: super::super::Api) -> crate::facade::Exposed {
                        super::super::imp::call()
                    }
                }
            }
            fn f(_: Contract, _: ::std::string::String) -> impl Iterator<Item = self::Api> {
                let answer: Dto = imp::call();
                std::iter::once(answer)
            }
            #[cfg(any())] fn unknown(_: crate::alpha::Missing) {}
            // crate::lonely::fake();
            const TEXT: &str = "crate::lonely::fake()";
            macro_rules! hidden { () => { crate::lonely::fake() } }
            ''',
        })
        subprocess.run(['rustc', '--edition=2024', '--emit=metadata', '-o', root / 'fixture.rmeta',
                        root / 'src/main.rs'], check=True, capture_output=True, timeout=30)
        out = self.scan(root)
        again = self.scan(root, 'repeat')
        self.assertEqual(sorted(f.name for f in out.iterdir()), sorted(f.name for f in again.iterdir()))
        for f in out.iterdir():
            self.assertEqual(f.read_bytes(), (again / f.name).read_bytes(), f.name)
        evidence = self.rows(out, 'evidence.tsv')
        unknown = self.rows(out, 'unresolved.tsv')
        source = [r for r in evidence if r['source'] == 'consumer.rs']
        inner = 'alpha/implementation.rs'

        def pair(kind, path, written, definition):
            [row] = [r for r in source if r['kind'] == kind and r['raw_path'] == path]
            self.assertEqual((row['written_file'], row['definition_file']), (written, definition))
            self.assertGreater(int(row['line']), 0)
            return row

        self.assertEqual(pair('import', 'crate::alpha::implementation', inner, inner)['binding'], 'imp')
        self.assertEqual(pair('import', 'crate::alpha::implementation::Dto', inner, inner)['binding'], 'Contract')
        self.assertEqual(pair('import', 'crate::facade::Exposed', 'facade.rs', inner)['binding'], 'Api')
        pair('type', 'super::super::imp::Dto', 'consumer.rs', inner)
        pair('call-or-value', 'super::super::imp::call', 'consumer.rs', inner)
        pair('type', 'crate::facade::Exposed', 'facade.rs', inner)
        pair('type', 'self::Api', 'consumer.rs', inner)
        pair('type', 'Dto', '', inner)  # only requested glob member; no Unused edge
        self.assertNotIn('Unused', {r['symbol'] for r in evidence})
        self.assertFalse(any(r['raw_path'] == '::std::string::String' for r in evidence + unknown))
        self.assertIn({'kind': 'type', 'status': 'external', 'witnesses': '1'}, self.rows(out, 'coverage.tsv'))
        self.assertTrue(any(r['raw_path'] == 'crate::alpha::Missing' and r['status'] == 'unresolved' for r in unknown))
        self.assertTrue(any(r['kind'] == 'reexport' and r['definition_file'] == inner for r in evidence))
        self.assertFalse(any(r['source'] == 'consumer.rs' and 'lonely.rs' in (r['definition_file'], r['written_file']) for r in evidence))
        stats = json.loads((out / 'summary.json').read_text())
        self.assertEqual(stats['unparsed_files'], [])
        self.assertEqual(stats['graphs']['ownership']['files']['edges'], 5)
        self.assertIn({'view': 'files', 'node': 'lonely.rs'}, self.rows(out, 'nodes.tsv'))

        # The production scanner must still reject an alternate path outside a test-only module.
        main = root / 'src/main.rs'
        main.write_text(main.read_text().replace('#[cfg(test)]', '#[cfg(not(test))]'))
        result = subprocess.run([self.scanner, root / 'src'], text=True, capture_output=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('unsupported alternate path', result.stderr)

    def test_group_cycle_does_not_imply_file_cycle(self):
        root = self.fixture({
            'main.rs': 'mod application; fn main() {}\n',
            'application/mod.rs': 'mod a; mod b;\n',
            'application/a/mod.rs': 'pub mod dto; mod handler;\n',
            'application/a/dto.rs': 'pub struct Dto;\n',
            'application/a/handler.rs': 'use crate::application::b::{dto::Dto};\n',
            'application/b/mod.rs': 'pub mod dto; mod handler;\n',
            'application/b/dto.rs': 'pub struct Dto;\n',
            'application/b/handler.rs': 'use crate::application::{a::dto::Dto};\n',
            'not_in_module_tree.rs': '// Must appear in the coverage report.\n',
        })
        out = self.scan(root)
        stats = json.loads((out / 'summary.json').read_text())
        self.assertEqual(stats['unparsed_files'], ['not_in_module_tree.rs'])
        written = stats['graphs']['written']
        self.assertEqual(written['files']['nontrivial_sccs'], [])
        self.assertEqual(written['application-groups']['nontrivial_sccs'], [['application/a', 'application/b']])
        self.assertEqual(written['application-groups']['edges'], 2)
        self.assertEqual(written['files']['edges'], 2)

        (root / 'src/application/a/handler.rs').write_text('// cut one edge\n', encoding='utf-8')
        after = self.scan(root, 'after')
        delta = subprocess.check_output(['python3', '-B', self.tool / 'compare.py', out, after],
                                        text=True, timeout=20)
        rows = list(csv.DictReader(delta.splitlines(), delimiter='\t'))
        cuts = {(r['view'], r['consumer'], r['provider']) for r in rows
                if r['graph'] == 'written' and r['change'] == 'removed'}
        self.assertIn(('application-groups', 'application/a', 'application/b'), cuts)
        self.assertIn(('files', 'application/a/handler.rs', 'application/b/dto.rs'), cuts)
        after_stats = json.loads((after / 'summary.json').read_text())
        self.assertEqual(after_stats['graphs']['written']['application-groups']['nontrivial_sccs'], [])
