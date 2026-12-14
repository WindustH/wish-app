"""Verify Endpoint's Bedrock signatures against fixed AWS CRT vectors, without sockets."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from wish_test.embedded_core import prepare_fixture
from wish_test.paths import ROOT


class SigV4Tests(unittest.TestCase):
    def test_bedrock_reference_signatures(self):
        fixture = ROOT / "fixtures/wish_core_sigv4/main.rs"
        with tempfile.TemporaryDirectory(prefix="wish-sigv4-") as directory:
            root = Path(directory)
            prepare_fixture(fixture, root, "wish-core-sigv4-vectors")
            env = dict(os.environ)
            env.setdefault("CARGO_TARGET_DIR", str(ROOT / ".cache/wish-core-agent-target"))
            result = subprocess.run(
                ["cargo", "run", "--offline", "--quiet", "--manifest-path", str(root / "Cargo.toml")],
                env=env, text=True, capture_output=True, timeout=300,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr[-6000:])
