"""Final chat-run facts and durable management receipts, with two clients and process kills."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
import uuid
import zipfile

from wish_test.server import ServerTestCase, paired_operator


class ChatRunSettlementTests(ServerTestCase):
    def path(self, sid):
        return f"/api/sessions/{sid}"

    def list_status(self, sid, endpoint="/api/sessions"):
        return next(row["status"] for row in self.api("GET", endpoint)["items"]
                    if row.get("session", {}).get("id") == sid)

    def detail_status(self, sid):
        return self.api("GET", self.path(sid))["status"]

    def assert_status(self, status, run, marker):
        self.assertEqual(status.get("last_run"), run)
        self.assertEqual(status.get("unseen_completion"), marker)

    def frame(self, stream, accept, *, forbid=()):
        for _ in range(1000):
            line = stream.readline()
            self.assertTrue(line, "stream closed before expected event")
            if line.startswith(b"data: "):
                value = json.loads(line[6:])
                self.assertNotIn(value["type"], forbid, value)
                if accept(value):
                    return value
        self.fail("expected event missing")

    def watch(self, path="/api/events"):
        stream = self.sse(path)
        self.addCleanup(stream.close)
        return stream, self.next_frame(stream, "snapshot")

    def next_settlement(self, stream, sid, outcome):
        event = self.next_frame(stream, "session_run_settled")
        self.assertEqual(event["id"], sid)
        self.assertIn("name", event)
        self.assertIn("parent_id", event)
        run, marker = event["last_run"], event["unseen_completion"]
        self.assertEqual(run["outcome"], outcome)
        self.assertIsInstance(run["sequence"], int)
        if outcome == "completed":
            self.assertEqual(marker["sequence"], run["sequence"])
            self.assertEqual(uuid.UUID(marker["token"]).version, 4)
        else:
            self.assertIsNone(marker)
        return run, marker

    def turn(self, sid, global_events, local_events, text="test completion", outcome="completed"):
        self.api("POST", self.path(sid) + "/input", {"text": text}, 202)
        run, marker = self.next_settlement(global_events, sid, outcome)
        self.assertEqual(self.next_frame(local_events, "operation_finished")["last_run"], run)
        return run, marker

    def seen(self, sid, mark, code=204, **opts):
        return self.api("POST", self.path(sid) + "/completion-seen", mark, code, **opts)

    def history(self, sid, kind="ChatRunSettled"):
        return self.api("POST", self.path(sid) + "/history/query",
                        {"filter": {"event_types": [kind]}, "page": {"limit": 100}})["items"]

    def reload_config_event(self, events, *forbidden):
        self.api("PUT", "/api/config", self.api("GET", "/api/config"))
        self.frame(events, lambda v: v["type"] == "configuration_changed", forbid=forbidden)

    def set_model(self, sid, model, stream=False, **extras):
        config = {**self.detail_status(sid)["config"], "model": model, "stream": stream, **extras}
        return self.api("PATCH", self.path(sid), {"config": config})

    def test_two_clients_use_same_token_and_exact_cas(self):
        sid = self.create()
        path = self.path(sid)
        left, _ = self.watch()
        right, _ = self.watch()
        local, snapshot = self.watch(path + "/events")
        self.assert_status(snapshot["data"]["status"], None, None)
        self.assert_status(self.list_status(sid), None, None)
        first, mark = self.turn(sid, left, local)
        self.assertEqual(self.next_settlement(right, sid, "completed"), (first, mark))
        self.assert_status(self.list_status(sid), first, mark)
        self.assert_status(self.list_status(sid, "/api/conversations"), first, mark)
        self.assert_status(self.detail_status(sid), first, mark)
        row, = self.history(sid)
        self.assertEqual(row["record"]["sequence"], first["sequence"])
        self.assertNotEqual(row["record"]["item"]["Event"], first["sequence"])
        expanded, = self.api("GET", f'{path}/history/{first["sequence"]}')
        self.assertEqual(expanded["record"], row["record"])
        self.assertEqual(expanded["content"]["value"], {"ChatRunSettled": {"outcome": "completed"}})
        for flag, included in [("", False), ("?include_outcomes=true", True)]:
            rows = self.api("GET", path + "/history" + flag)["items"]
            self.assertEqual(any(r["record"]["sequence"] == first["sequence"] for r in rows), included)

        wrong = {**mark, "token": str(uuid.uuid4())}
        self.seen(sid, wrong)
        self.seen(sid, {**mark, "sequence": mark["sequence"] + 1})
        self.seen(sid, mark, 401, auth=False)
        self.seen(str(uuid.uuid4()), mark, 404)
        for invalid in [{}, [], {**mark, "token": 1}, {**mark, "token": "invalid"},
                        {**mark, "sequence": "4"}, {**mark, "sequence": -1},
                        {**mark, "sequence": 2**64 - 1}, {**mark, "all": True}]:
            self.seen(sid, invalid, 400)
        endpoint, headers = paired_operator(path + "/completion-seen",
                                            {"Content-Type": "application/json", "Authorization": "Bearer test-secret"})
        req = Request(f"http://127.0.0.1:{self.port}{endpoint}", data=b"{", headers=headers)
        with self.assertRaises(HTTPError) as malformed:
            build_opener(ProxyHandler({})).open(req, timeout=5)
        self.assertEqual(malformed.exception.code, 400)
        malformed.exception.close()
        self.assert_status(self.detail_status(sid), first, mark)

        self.seen(sid, mark)
        for stream in (left, right):
            event = self.frame(stream, lambda x: x["type"] == "session_changed" and
                               x["status"].get("last_run") == first and
                               x["status"].get("unseen_completion", "missing") is None,
                               forbid=("session_run_settled",))
            self.assertEqual(event["id"], sid)
        self.seen(sid, mark)
        self.assert_status(self.list_status(sid), first, None)
        second, new_mark = self.turn(sid, left, local, "next completion")
        self.assertGreater(second["sequence"], first["sequence"])
        self.assertNotEqual(new_mark["token"], mark["token"])
        self.seen(sid, mark)
        self.assert_status(self.list_status(sid), second, new_mark)
        self.seen(sid, new_mark)
        self.assert_status(self.detail_status(sid), second, None)

    def test_restart_cold_noop_prune_and_cold_seen(self):
        sid = self.create()
        path = self.path(sid)
        events, _ = self.watch()
        local, _ = self.watch(path + "/events")
        run, mark = self.turn(sid, events, local)
        self.api("POST", "/api/storage/prune", {"sessions": [sid]})
        self.api("GET", f'{path}/history/{run["sequence"]}', expected=404)
        self.stop(); self.start()
        self.assert_status(self.list_status(sid), run, mark)
        events, _ = self.watch()
        self.seen(sid, {**mark, "token": str(uuid.uuid4())})
        self.reload_config_event(events, "session_changed", "session_run_settled")
        self.seen(sid, mark)
        event = self.frame(events, lambda v: v["type"] == "session_changed", forbid=("session_run_settled",))
        self.assertEqual(event["id"], sid)
        self.assertEqual(event["status"], {"last_run": run, "unseen_completion": None})
        self.seen(sid, mark)
        self.reload_config_event(events, "session_changed", "session_run_settled")
        self.assert_status(self.list_status(sid), run, None)
        _, snapshot = self.watch(path + "/events")
        self.assert_status(snapshot["data"]["status"], run, None)
        self.stop(); self.start()
        self.assert_status(self.list_status(sid), run, None)
        self.assert_status(self.detail_status(sid), run, None)

    def test_compact_refusals_failed_and_interrupted(self):
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["changes"] = dict(settings["config"]["providers"]["mock"])
        self.api("PUT", "/api/config", settings)
        sid = self.create(provider="changes")
        path = self.path(sid)
        events, _ = self.watch()
        local, _ = self.watch(path + "/events")
        completed, mark = self.turn(sid, events, local)
        self.api("POST", path + "/compact", expected=400)
        self.set_model(sid, "test", compaction={"trigger_tokens": 1000, "target_tokens": 500, "segment_tokens": 1})
        self.api("POST", path + "/compact", expected=202)
        self.assertNotIn("last_run", self.next_frame(local, "operation_finished"))
        self.assert_status(self.detail_status(sid), completed, mark)
        self.reload_config_event(events, "session_run_settled")

        self.set_model(sid, "denied-model")
        failed, _ = self.turn(sid, events, local, outcome="failed")
        self.assertGreater(failed["sequence"], completed["sequence"])
        self.assert_status(self.list_status(sid), failed, None)
        self.set_model(sid, "slow", stream=True)
        self.api("POST", path + "/input", {"text": "hold active call"}, 202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        self.api("POST", path + "/input", {"text": "queued for rejected scheduler"}, 202)
        settings = self.api("GET", "/api/config")
        del settings["config"]["providers"]["changes"]
        self.api("PUT", "/api/config", settings)
        self.api("POST", path + "/input", {"text": "preflight rejected"}, 409)
        self.api("POST", path + "/run", expected=409)
        self.assert_status(self.detail_status(sid), failed, None)
        self.assertTrue(self.api("POST", path + "/interrupt", {})["requested"])
        interrupted, _ = self.next_settlement(events, sid, "interrupted")
        self.assertEqual(self.next_frame(local, "operation_finished")["last_run"], interrupted)
        scheduled = self.next_frame(local, "operation_failed")
        self.assertEqual(scheduled["error_code"], "session.provider_unavailable")
        self.assertNotIn("last_run", scheduled)
        self.assert_status(self.list_status(sid), interrupted, None)
        self.reload_config_event(events, "session_run_settled")
        self.assertEqual([r["record"]["sequence"] for r in self.history(sid)],
                         [run["sequence"] for run in (completed, failed, interrupted)])

    def test_archive_delete_and_same_id_restore_do_not_replay_completion(self):
        sid = self.create()
        path = self.path(sid)
        events, _ = self.watch()
        local, _ = self.watch(path + "/events")
        old, mark = self.turn(sid, events, local)
        manifest = self.api("POST", path + "/archive")
        self.assertEqual(self.frame(events, lambda v: v["type"] == "session_archived",
                                    forbid=("session_run_settled",))["session_ids"], [sid])
        self.seen(sid, mark, 404)
        self.assertEqual(self.projection(sid), None)
        with zipfile.ZipFile(self.root / "data/archives" / (manifest["archive_id"] + ".zip")) as package:
            for name in package.namelist():
                self.assertNotIn(mark["token"].encode(), package.read(name), name)
        archive = "/api/archives/" + manifest["archive_id"]
        preview = self.api("GET", archive + "/restore-preview")
        self.api("POST", archive + "/restore", {"request_id": str(uuid.uuid4()),
                                                "preview_token": preview["preview_token"]})
        self.assertEqual(self.frame(events, lambda v: v["type"] == "archive_restored",
                                    forbid=("session_run_settled",))["session_ids"], [sid])
        self.assert_status(self.list_status(sid), old, None)
        self.seen(sid, mark)
        local, snapshot = self.watch(path + "/events")
        self.assert_status(snapshot["data"]["status"], old, None)
        new, new_mark = self.turn(sid, events, local)
        self.assertNotEqual(new_mark["token"], mark["token"])
        self.seen(sid, mark)
        self.assert_status(self.detail_status(sid), new, new_mark)
        self.api("DELETE", path, expected=204)
        self.seen(sid, new_mark, 404)
        self.assertIsNone(self.projection(sid))

    def projection(self, sid):
        with closing(sqlite3.connect(self.root / "data/wish.sqlite")) as db:
            row = db.execute("SELECT value,dirty FROM wish_chat_run_projection WHERE owner=?",
                             ("session/" + sid.encode().hex(),)).fetchone()
        return (json.loads(row[0]), row[1]) if row else None

    def wait_projection(self, sid, predicate):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            state = self.projection(sid)
            if state is not None and predicate(*state):
                return state
            time.sleep(.01)
        self.fail(f"durable projection not reached: {state}")

    def kill(self):
        self.process.kill()
        self.process.wait(timeout=5)

    def test_sigkill_after_engine_completion_and_after_seen_before_index(self):
        sid = self.create(model="slow", stream=True)
        path = self.path(sid)
        self.api("POST", path + "/input", {"text": "hold until catalog unavailable"}, 202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        management = self.root / "data/management.sqlite"
        with closing(sqlite3.connect(management)) as db:
            db.execute("BEGIN IMMEDIATE")
            self.upstream.release.set()
            state, dirty = self.wait_projection(sid, lambda v, d: d and v["unseen"] is not None)
            self.assertEqual(dirty, 1)
            self.assertIsNone(json.loads(db.execute("SELECT record FROM sessions WHERE id=?", (sid,))
                                         .fetchone()[0])["status"].get("last_run"))
            self.kill()
        run, mark = state["run"], state["unseen"]
        self.start()
        self.assert_status(self.list_status(sid), run, mark)
        self.assertEqual(self.projection(sid), (state, 0))
        events, _ = self.watch()
        self.reload_config_event(events, "session_run_settled")

        # Same-sequence receipt commits, but SQLite holds the management writer. Replay must
        # clear the old catalog token, not keep or regenerate it; the closed slot stays closed.
        with ThreadPoolExecutor(max_workers=1) as pool, closing(sqlite3.connect(management)) as db:
            db.execute("BEGIN IMMEDIATE")
            inflight = pool.submit(self.seen, sid, mark)
            cleared, _ = self.wait_projection(sid, lambda v, d: d and v == {"run": run, "unseen": None})
            self.assert_status(json.loads(db.execute("SELECT record FROM sessions WHERE id=?", (sid,))
                                          .fetchone()[0])["status"], run, mark)
            self.kill()
            with self.assertRaises((OSError, URLError)):
                inflight.result(timeout=5)
        self.start()
        self.assert_status(self.list_status(sid), run, None)
        self.assertEqual(self.projection(sid), (cleared, 0))
        events, _ = self.watch()
        self.seen(sid, mark)
        self.reload_config_event(events, "session_changed", "session_run_settled")
        self.assert_status(self.detail_status(sid), run, None)

    def test_transient_catalog_write_failure_repairs_cold_ack_without_restart(self):
        sid = self.create()
        events, _ = self.watch()
        local, _ = self.watch(self.path(sid) + "/events")
        run, mark = self.turn(sid, events, local)
        self.stop(); self.start()
        events, _ = self.watch()
        management = self.root / "data/management.sqlite"
        with closing(sqlite3.connect(management)) as db:
            db.executescript("""
                CREATE TRIGGER reject_clear BEFORE UPDATE OF record ON sessions
                WHEN json_extract(OLD.record,'$.status.unseen_completion.token') IS NOT NULL
                     AND json_extract(NEW.record,'$.status.unseen_completion.token') IS NULL
                BEGIN SELECT RAISE(ABORT, 'fixture: temporarily reject projection'); END;
            """)
            self.seen(sid, mark)
            self.assert_status(self.list_status(sid), run, mark)
            self.assertEqual(self.projection(sid), ({"run": run, "unseen": None}, 1))
            db.execute("DROP TRIGGER reject_clear")
        self.frame(events, lambda v: v["type"] == "list_changed", forbid=("session_run_settled",))
        self.assert_status(self.list_status(sid), run, None)
        self.assert_status(self.detail_status(sid), run, None)

    def test_sigkill_before_final_return_preserves_prior_completed_run(self):
        sid = self.create()
        path = self.path(sid)
        events, _ = self.watch()
        local, _ = self.watch(path + "/events")
        previous, mark = self.turn(sid, events, local)
        self.set_model(sid, "slow", stream=True)
        self.api("POST", path + "/input", {"text": "leave model unfinished"}, 202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        self.kill()
        self.upstream.release.set()
        self.start()
        self.assert_status(self.list_status(sid), previous, mark)
        events, _ = self.watch()
        self.assert_status(self.detail_status(sid), previous, mark)
        row, = self.history(sid)
        self.assertEqual(row["record"]["sequence"], previous["sequence"])
        self.assertTrue(any("Interrupted" == row["content"]["value"].get("Finished")
                            for row in self.api("GET", path + "/history?include_outcomes=true")["items"]
                            if row["content"]["kind"] == "event"))
        self.reload_config_event(events, "session_run_settled")

    @unittest.skipUnless(os.environ.get("WISH_LAST_RUN_LEGACY_BIN"), "opt in with genuine format-17 binary")
    def test_genuine_previous_version_does_not_backfill_old_finished(self):
        current = self.binary
        self.stop(); self.binary = Path(os.environ["WISH_LAST_RUN_LEGACY_BIN"])
        (self.root / "data/format.json").write_text('{"version":17}')
        with closing(sqlite3.connect(self.root / "data/wish.sqlite")) as db, db:
            db.execute("DROP TABLE IF EXISTS wish_chat_run_projection")
        self.start()
        sid = self.create()
        path = self.path(sid)
        local, _ = self.watch(path + "/events")
        self.api("POST", path + "/input", {"text": "truly pre-feature completion"}, 202)
        self.assertEqual(self.next_frame(local, "operation_finished")["outcome"], "Completed")
        self.stop(); self.binary = current; self.start()
        self.assert_status(self.list_status(sid), None, None)
        events, _ = self.watch()
        local, snapshot = self.watch(path + "/events")
        self.assert_status(snapshot["data"]["status"], None, None)
        self.assertEqual(self.history(sid), [])
        self.assertTrue(self.history(sid, "Finished"))
        self.reload_config_event(events, "session_run_settled")
        new, mark = self.turn(sid, events, local)
        self.assert_status(self.list_status(sid), new, mark)
