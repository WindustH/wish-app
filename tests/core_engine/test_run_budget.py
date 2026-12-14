"""Exercise local summary budgets and uncapped conversation runs offline."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from wish_test.embedded_core import prepare_fixture
from wish_test.paths import ROOT


@unittest.skipUnless(shutil.which("cargo"), "Cargo is required")
class RunBudgetTests(unittest.TestCase):
    def test_summary_budget_and_conversation_compatibility(self):
        fixture = ROOT / "fixtures/wish_core_budget/main.rs"
        with tempfile.TemporaryDirectory(prefix="wish-core-budget-") as directory:
            root = Path(directory)
            prepare_fixture(fixture, root, "wish-core-budget-blackbox")
            env = dict(os.environ)
            env.setdefault("CARGO_TARGET_DIR", str(ROOT / ".cache/wish-core-agent-target"))
            result = subprocess.run(
                ["cargo", "run", "--offline", "--manifest-path", str(root / "Cargo.toml"),
                 "--", str(root / "legacy.sqlite")],
                env=env, text=True, capture_output=True, timeout=300,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
