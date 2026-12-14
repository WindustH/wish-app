"""Standalone process checks of the Wish engine and session storage."""

from wish_test.paths import APP, ROOT
from pathlib import Path
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from wish_test.embedded_core import prepare_fixture


@unittest.skipUnless(shutil.which("cargo"), "Cargo is required")
class WishCoreAgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="wish-core-agent-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        repo = ROOT
        prepare_fixture(repo / "fixtures/wish_core_agent/main.rs", cls.root,
                        "wish-core-agent-blackbox")
        # Exercise the actual application retry snapshot without opening an HTTP listener.
        shutil.copyfile(APP / "src/application/session/live.rs", cls.root / "src/server_preview.rs")
        with (cls.root / "src/main.rs").open("a") as main:
            main.write("\npub(crate) mod server_preview;\n")
        cls.env = dict(os.environ)
        cls.env["CARGO_TARGET_DIR"] = str(repo / ".cache/wish-core-agent-target")
        build = subprocess.run(
            ["cargo", "build", "--offline", "--manifest-path", str(cls.root / "Cargo.toml")],
            text=True, capture_output=True, timeout=180, env=cls.env,
        )
        if build.returncode:
            raise RuntimeError(build.stdout + build.stderr)
        cls.binary = Path(cls.env["CARGO_TARGET_DIR"]) / "debug/wish-core-agent-blackbox"
        listing = subprocess.run([str(cls.binary), "--list"], check=True, text=True, capture_output=True, timeout=10)
        cls.cases = listing.stdout.splitlines()
        if not cls.cases or len(set(cls.cases)) != len(cls.cases):
            raise RuntimeError("Fixture scenario registry is empty or contains duplicates")

    def test_public_agent_contract(self):
        for case in self.cases:
            with self.subTest(case=case):
                result = subprocess.run(
                    [str(self.binary), case], text=True, capture_output=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_session_persisted_type_names(self):
        with tempfile.TemporaryDirectory(prefix="wish-core-session-kinds-") as directory:
            path = Path(directory) / "session.sqlite"
            write = subprocess.run([str(self.binary), "session_kinds", "write", str(path)],
                                   text=True, capture_output=True, timeout=10)
            self.assertEqual(write.returncode, 0, write.stdout + write.stderr)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT kind FROM wish_objects").fetchall(),
                                 [("wish_core::session::persistence::SessionRecord",)])
                lists = db.execute("SELECT name, kind FROM wish_lists").fetchall()
                self.assertEqual({kind for _, kind in lists}, {
                    "wish_core::session::history::entry::Entry",
                    "wish_core::session::history::entry::EntryId",
                    "wish_core::session::history::HistoryRecord",
                    "wish_core::session::history::event::SessionEvent",
                    "wish_core::session::context::generation::Generation",
                    "wish_core::session::statistics::ModelCallRecord",
                })
                # The run's tool batch went when its tools finished; the result is an entry.
            read = subprocess.run([str(self.binary), "session_kinds", "read", str(path)],
                                  text=True, capture_output=True, timeout=10)
            self.assertEqual(read.returncode, 0, read.stdout + read.stderr)
