"""Public API black-box checks for indexed session history and its built-in tool."""

from wish_test.paths import ROOT
from pathlib import Path
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from wish_test.embedded_core import prepare_fixture


@unittest.skipUnless(shutil.which("cargo"), "Cargo required")
class WishCoreHistoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="wish-core-history-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        repo = ROOT
        prepare_fixture(repo / "fixtures/wish_core_history/main.rs", cls.root,
                        "wish-core-history-blackbox")
        env = dict(os.environ, CARGO_TARGET_DIR=str(repo / ".cache/wish-core-agent-target"))
        result = subprocess.run(["cargo", "build", "--offline", "--manifest-path", str(cls.root / "Cargo.toml")], env=env, text=True, capture_output=True, timeout=600)
        if result.returncode:
            raise RuntimeError(result.stdout + result.stderr)
        cls.binary = Path(env["CARGO_TARGET_DIR"]) / "debug/wish-core-history-blackbox"

    def run_case(self, case, *args):
        result = subprocess.run([str(self.binary), case, *map(str, args)], text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_queries_and_tool(self):
        for case in ["filters", "pages", "tool", "replies"]:
            with self.subTest(case=case):
                self.run_case(case)

    def test_index_avoids_loading_unmatched_messages(self):
        path = self.root / "indexed.sqlite"
        self.run_case("write", path)
        with sqlite3.connect(path) as db:
            db.execute("UPDATE wish_items SET value=? WHERE list=? AND position=1", (b"invalid JSON", "session/61/entries"))
            plan = db.execute("EXPLAIN QUERY PLAN SELECT sequence FROM wish_history_index WHERE list=? AND message_type=? ORDER BY sequence", ("session/61/history", "user")).fetchall()
            self.assertTrue(any("wish_history_by_message" in row[-1] for row in plan), plan)
        # Any whole-history decoding here would hit the corrupted, nonmatching message.
        self.run_case("read", path)
