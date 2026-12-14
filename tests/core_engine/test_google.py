"""Exercise Google subscription calls with an in-memory transport, without sockets."""

from wish_test.paths import ROOT
from pathlib import Path
import os
import subprocess
import tempfile
import unittest
from wish_test.embedded_core import prepare_fixture


class WishCoreGoogleTests(unittest.TestCase):
    def test_subscription_protocol(self):
        repo = ROOT
        with tempfile.TemporaryDirectory(prefix="wish-google-") as directory:
            root = Path(directory)
            prepare_fixture(repo / "fixtures/wish_core_google/main.rs", root, "wish-core-google-blackbox")
            env = dict(os.environ, CARGO_TARGET_DIR=str(repo / ".cache/wish-core-agent-target"))
            result = subprocess.run(["cargo", "run", "--offline", "--quiet", "--manifest-path", str(root / "Cargo.toml")],
                                    env=env, text=True, capture_output=True, timeout=600)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr[-6000:])
