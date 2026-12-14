"""Exercise both directions of the runtime-policy split with an isolated, real session.

Set WISH_PREVIOUS_APP_BIN to a pre-split v0.3.1 executable (App 33b9a29).
All calls go to the local upstream fixture. No live session or account is used.
"""
import json
import os
from pathlib import Path
import unittest

from wish_test.server import ServerTestCase


@unittest.skipUnless(os.environ.get("WISH_PREVIOUS_APP_BIN"), "requires pre-split Wish v0.3.1")
class CompactionUpgradeTests(ServerTestCase):
    def test_existing_standby_cutover_and_rollback(self):
        current = self.binary
        previous = Path(os.environ["WISH_PREVIOUS_APP_BIN"]).resolve()

        def switch(binary):
            self.stop()
            self.binary = binary
            self.start()

        switch(previous)
        sid = self.api("POST", "/api/sessions", {
            "provider": "mock", "cwd": str(self.root),
            "config": {"model": "test", "stream": True, "tools": [], "run": {"tools": "Serial"},
                       "compaction": {"trigger_tokens": 100000, "target_tokens": 50000, "segment_tokens": 1}},
        }, 201)["session"]["id"]
        path = f"/api/sessions/{sid}"

        def run(action="run"):
            if action == "run":
                self.enqueue(sid)
            self.api("POST", f"{path}/{action}", expected=202)
            self.assertEqual(self.wait_finished(sid)["status"]["last_operation"]["outcome"], "Completed")

        def snapshot():
            generations = self.api("GET", path + "/generations")["items"]
            events = self.api("POST", path + "/history/query", {
                "filter": {"kind": "event", "event_types": ["CompactionSummary", "ContextCompacted"]},
            })["items"]
            return self.active_messages(sid), generations, events

        for _ in range(3):
            run()
        before = snapshot()
        self.assertEqual(len(before[2]), 1)
        switch(current)
        self.assertEqual(snapshot(), before)
        run("compact")
        self.assertIn("Context compacted at history", json.dumps(self.active_messages(sid)))
        run()
        committed = snapshot()
        self.assertGreater(len(committed[2]), 1)
        switch(previous)
        self.assertEqual(snapshot(), committed)
        run()
