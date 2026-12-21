import base64
import contextlib
import hashlib
import http.client
import json
import os
import random
from pathlib import Path
import shlex
import shutil
import string
import socket
import sqlite3
import time
import urllib.error
from urllib.parse import urlencode
import urllib.request

from wish_test.server import ServerTestCase, paired_operator

class SessionsTests(ServerTestCase):
    def test_storage_counts_regular_files_around_workspace_sockets(self):
        if not hasattr(socket, "AF_UNIX") or not hasattr(os, "mkfifo"):
            self.skipTest("requires Unix sockets and pipes")
        sid = self.create()
        folder = self.root / "data" / "workspaces" / sid / "runtime"
        folder.mkdir()
        (folder / "data").write_bytes(b"abc")
        (folder / "link").symlink_to(folder / "data")
        os.mkfifo(folder / "pipe")
        # Bind at a short path: the full work directory may exceed sun_path.
        with socket.socket(socket.AF_UNIX) as sock:
            path = self.root / "test.sock"
            sock.bind(str(path))
            path.rename(folder / "service.sock")
            self.assertEqual(self.api("GET", "/api/storage")["bytes"]["workspaces"], 3)
            row = self.api("GET", "/api/storage/sessions")["sessions"][0]
            self.assertEqual(row["bytes"]["workspace"], 3)
            self.assertTrue((folder / "service.sock").is_socket())

    def test_storage_session_preview_is_bounded_and_read_only(self):
        sid = self.create()
        for i in range(4):
            self.api("POST", f"/api/sessions/{sid}/input", {"text": str(i) + "汉" * 800}, expected=202)
            self.wait_finished(sid)
        self.stop()
        library = self.root / "data" / "resources" / sid / ".library.json"
        library.unlink(missing_ok=True)
        self.start()
        url = f"/api/storage/sessions/{sid}/preview"
        self.api("GET",url,auth=False,expected=401)
        messages = self.api("GET",url)["messages"]
        self.assertEqual([m["role"] for m in messages], ["user", "assistant"] * 3)
        self.assertEqual([m["text"] for m in messages[::2]], [str(i) + "汉" * 639 + "…" for i in range(1, 4)])
        self.assertFalse(library.exists())
        self.api("GET","/api/storage/sessions/missing/preview",expected=404)

    def test_removed_provider_rejects_send_without_duplicating_the_queue(self):
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["retired"] = dict(settings["config"]["providers"]["mock"])
        self.api("PUT", "/api/config", settings)
        sid = self.create(provider="retired")
        path = f"/api/sessions/{sid}"
        self.enqueue(sid)
        before = self.api("GET", path + "/queue")["items"]
        settings = self.api("GET", "/api/config")
        del settings["config"]["providers"]["retired"]
        self.api("PUT", "/api/config", settings)
        for endpoint, body in [("/input", {"text": "new draft"}), ("/run", {})]:
            error = self.api("POST", path + endpoint, body, expected=409)["error"]
            self.assertIn("session provider 'retired' is unavailable", error["message"])
        self.assertEqual(self.api("GET", path + "/queue")["items"], before)
        self.assertEqual(self.upstream.requests, [])
        config = self.api("GET", path)["status"]["config"]
        self.api("PATCH", path, {"provider": "mock", "config": config})
        self.api("POST", path + "/run", {}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.assertEqual(len(self.upstream.requests), 1)

    def test_enqueued_messages_are_announced(self):
        sid = self.create()
        events = self.sse("/api/events")
        self.next_frame(events, "snapshot")
        self.enqueue(sid)
        self.assertEqual(self.next_frame(events, "session_changed")["id"], sid)

    def test_session_stream_ends_after_deletion(self):
        sid = self.create()
        stream = self.sse(f"/api/sessions/{sid}/events")
        self.next_frame(stream, "snapshot")
        self.api("DELETE", f"/api/sessions/{sid}", expected=204)
        self.next_frame(stream, "deleted")
        # The server closes the stream; a read returns end of file rather than waiting forever.
        while line := stream.readline():
            self.assertFalse(line.startswith(b"data: "), line)

    def test_a_reading_with_a_request_of_its_own_leaves_model_replies_alone(self):
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["balance"] = {**settings["config"]["providers"]["mock"],
            "account_state": "deepseek_user_balance"}
        self.api("PUT", "/api/config", settings)
        for stream in (False, True):
            sid = self.create(stream=stream, provider="balance")
            self.api("POST", f"/api/sessions/{sid}/input", {"text": "hello"}, expected=202)
            result = self.wait_finished(sid, drain_queue=True)
            self.assertEqual(result["status"]["last_operation"]["outcome"], "Completed")

    def test_folders_arrange_the_list(self):
        first, second = self.create(), self.create()
        gid = self.create()
        # Everything starts in the root.
        self.assertEqual({(kind, pinned) for kind, _, pinned in self.listing()}, {("session", False)})
        work = self.api("POST", "/api/folders", {"name": "Work"}, 201)
        inner = self.api("POST", "/api/folders", {"name": "Inner", "parent": work["id"]}, 201)
        self.assertEqual(inner["parent"], work["id"])
        self.api("POST", "/api/folders", {"name": "  "}, 400)
        self.api("POST", "/api/folders", {"name": "Lost", "parent": "missing"}, 400)
        # Moving changes where each is; a folder's listing holds its folders first, then the rest.
        self.api("POST", "/api/conversations/move", {"ids": [first, gid], "folder": work["id"]}, 204)
        self.assertEqual(self.listing(), [("folder", work["id"], False), ("session", second, False)])
        self.assertEqual([row[:2] for row in self.listing(work["id"])][0], ("folder", inner["id"]))
        self.assertEqual({row[1] for row in self.listing(work["id"])[1:]}, {first, gid})
        listed = self.api("GET", "/api/conversations?limit=50")["items"]
        self.assertEqual(listed[0]["folder"]["items"], 3)
        # A pinned entry comes first among its kind in its folder.
        self.api("POST", "/api/conversations/pin", {"ids": [gid], "pinned": True}, 204)
        rows = self.listing(work["id"])
        self.assertEqual(rows[1], ("session", gid, True))
        # A folder cannot go into itself, or into one inside it.
        self.api("POST", "/api/conversations/move", {"ids": [work["id"]], "folder": inner["id"]}, 400)
        self.api("POST", "/api/conversations/move", {"ids": [work["id"]], "folder": work["id"]}, 400)
        self.api("POST", "/api/conversations/move", {"ids": ["missing"], "folder": None}, 400)
        # Looking for words looks everywhere, and says where each is.
        found = self.api("GET", "/api/conversations?" + urlencode({"query": first[:8]}))["items"]
        self.assertEqual([(item["session"]["id"], item["parent"]) for item in found], [(first, work["id"])])
        self.assertEqual([folder["name"] for folder in self.api("GET", "/api/folders")], ["Inner", "Work"])
        renamed = self.api("PATCH", f"/api/folders/{inner['id']}", {"name": "Deep"})
        self.assertEqual(renamed["name"], "Deep")
        # A session made in a folder is there.
        made = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root), "folder": inner["id"],
            "config": {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        self.assertEqual([row[1] for row in self.listing(inner["id"])], [made])
        removed = self.api("DELETE", f"/api/folders/{work['id']}")
        self.assertEqual(set(removed["session_ids"]), {first, gid, made})
        self.assertEqual(removed["subfolders"], 1)
        self.assertEqual(self.listing(), [("session", second, False)])
        self.assertEqual(self.api("GET", "/api/folders"), [])
        for sid in removed["session_ids"]:
            self.api("GET", f"/api/sessions/{sid}", expected=404)

    def test_child_creation_from_a_folder_keeps_only_parent_in_folder(self):
        boss = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root), "name": "Boss", "tools": {"shell": True},
            "config": {"model": "run-command", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        folder = self.api("POST", "/api/folders", {"name": "Team"}, 201)["id"]
        self.api("POST", "/api/conversations/move", {"ids": [boss], "folder": folder}, 204)
        code, text = self.run_command(boss, "wish session create Kid --no-shell --model test")
        self.assertEqual(code, 0, text)
        code, text = self.run_command(boss, "wish session group create Crew Kid")
        self.assertNotEqual(code, 0, text)
        # Only roots have folder placements. The child is reached through its parent.
        self.assertEqual(self.listing(folder), [("session", boss, False)])
        children = self.listing(parent=boss)
        self.assertEqual(len(children), 1)
        self.assertEqual(self.listing(folder, scope="all"), [("session", boss, False)])
        self.assertEqual([kind for kind, _, _ in self.listing()], ["folder"])

    def test_resume_after_connection_loss_preserves_input_and_completed_tools(self):
        self.upstream.drop_checkpoint = True
        sid = self.create(model="retry-checkpoint",stream=True,shell=True)
        self.enqueue(sid)
        self.api("POST",f"/api/sessions/{sid}/run",expected=202)
        failed = self.wait_finished(sid,drain_queue=True)
        self.assertNotEqual(failed["status"]["last_operation"]["outcome"],"Completed")
        self.assertEqual((self.root/"retry-marker").read_text(),"x")
        self.upstream.drop_checkpoint = False
        self.api("POST",f"/api/sessions/{sid}/run",expected=202)
        completed = self.wait_finished(sid)
        self.assertEqual(completed["status"]["last_operation"]["outcome"],"Completed")
        self.assertEqual((self.root/"retry-marker").read_text(),"x", "Completed shell must not run twice")
        entries = self.api("GET",f"/api/sessions/{sid}/entries")["items"]
        self.assertEqual(sum("User" in e["message"] for e in entries),1)
        self.assertEqual(sum("ToolResult" in e["message"] for e in entries),1)
        self.assertTrue(any(m["role"]=="tool" for m in self.upstream.requests[-1]["messages"]))

    def test_stream_interrupt_and_shutdown(self):
        for shutdown in [False, True]:
            self.upstream.partial_sent.clear()
            sid = self.create(model="slow", stream=True)
            self.enqueue(sid)
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            stream, headers = paired_operator(f"/api/sessions/{sid}/events", {"Authorization": "Bearer test-secret"})
            connection.request("GET", stream, headers=headers)
            events = connection.getresponse()
            self.assertEqual(events.status, 200)
            self.assertIn(b"snapshot", events.read(120))
            events.close()
            connection.close()
            self.api("POST", f"/api/sessions/{sid}/run", expected=202)
            self.assertTrue(self.upstream.partial_sent.wait(3))
            time.sleep(.2)
            self.api("POST", f"/api/sessions/{sid}/run", expected=409)
            self.api("POST", f"/api/sessions/{sid}/history/query", {})
            if shutdown:
                self.stop()
                self.start()
            else:
                self.assertTrue(self.api("POST", f"/api/sessions/{sid}/interrupt")["requested"])
                result = self.wait_finished(sid)
                self.assertEqual(result["status"]["last_operation"]["outcome"], "Interrupted")
            entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
            self.assertIn("retained partial", json.dumps(entries))
            self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["status"]["phase"], "Suspended")

    def test_a_user_message_brings_its_session_to_the_top_of_the_list(self):
        older = self.create()
        time.sleep(0.02)
        newer = self.create()
        first = lambda: self.api("GET", "/api/sessions?limit=10&order=desc")["items"][0]["session"]["id"]
        self.assertEqual(first(), newer)
        time.sleep(0.02)
        self.enqueue(older)
        self.assertEqual(first(), older, "a queued message counts as the session's latest use")
        time.sleep(0.02)
        self.api("POST", f"/api/sessions/{newer}/input", {"text": "hello"}, expected=202)
        self.assertEqual(first(), newer, "so does input sent from the web app")
        self.wait_finished(newer)

    def test_model_and_effort_change_at_next_request(self):
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["mock-next"] = dict(settings["config"]["providers"]["mock"])
        self.api("PUT", "/api/config", settings)
        sid = self.create(model="slow", stream=True)
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "first"}, expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        config = self.api("GET", f"/api/sessions/{sid}")["status"]["config"]
        config["model"] = "next-model"
        config["reasoning"] = {"effort": "high"}
        updated = self.api("PATCH", f"/api/sessions/{sid}", {"provider": "mock-next", "config": config})
        self.assertTrue(updated["status"]["running"])
        self.assertTrue(updated["status"]["selection_pending"])
        self.assertEqual(updated["status"]["config"]["model"], "next-model")
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertEqual(self.upstream.requests[0]["model"], "slow")
        config["reasoning"] = {"effort": "low"}
        self.api("PATCH", f"/api/sessions/{sid}", {"provider": "mock-next", "config": config})
        bad = json.loads(json.dumps(config)); bad["stream"] = False
        self.api("PATCH", f"/api/sessions/{sid}", {"config": bad}, expected=409)
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "next turn"}, expected=202)
        self.upstream.release.set()
        result = self.wait_finished(sid)
        self.assertEqual(len(self.upstream.requests), 2)
        self.assertEqual(self.upstream.requests[1]["model"], "next-model")
        self.assertEqual(self.upstream.requests[1]["reasoning_effort"], "low")
        self.assertEqual(result["session"]["provider"], "mock-next")
        self.assertFalse(result["status"].get("selection_pending", False))
        self.stop(); self.start()
        result = self.api("GET", f"/api/sessions/{sid}")
        self.assertEqual(result["status"]["config"]["reasoning"]["effort"], "low")

    def test_rename_while_running_preserves_pending_selection(self):
        sid = self.create(model="slow", stream=True)
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "first"}, expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        config = self.api("GET", f"/api/sessions/{sid}")["status"]["config"]
        config["model"] = "next-model"
        self.api("PATCH", f"/api/sessions/{sid}", {"config": config})
        self.api("PATCH", f"/api/sessions/{sid}", {"name": 123}, expected=400)
        renamed = self.api("PATCH", f"/api/sessions/{sid}", {"name": "#dev wish"})
        self.assertEqual(renamed["session"]["name"], "#dev wish")
        self.assertTrue(renamed["status"]["running"])
        self.assertTrue(renamed["status"]["selection_pending"])
        self.assertEqual(len(self.upstream.requests), 1)
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "next"}, expected=202)
        self.upstream.release.set()
        self.wait_finished(sid)
        self.assertEqual(self.upstream.requests[-1]["model"], "next-model")
        self.stop(); self.start()
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["session"]["name"], "#dev wish")

    def test_pending_selection_survives_restart(self):
        sid = self.create(model="slow", stream=True)
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "first"}, expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        config = self.api("GET", f"/api/sessions/{sid}")["status"]["config"]
        config["model"] = "after-restart"
        self.api("PATCH", f"/api/sessions/{sid}", {"config": config})
        self.stop(); self.start()
        state = self.api("GET", f"/api/sessions/{sid}")
        self.assertEqual(state["status"]["config"]["model"], "after-restart")
        self.upstream.release.set()
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "continue"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.assertEqual(self.upstream.requests[-1]["model"], "after-restart")

    def test_live_snapshot_without_persistent_chunks(self):
        import sqlite3
        sid = self.create(model="slow", stream=True)
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        for _ in range(2):
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            self.addCleanup(connection.close)
            stream, headers = paired_operator(f"/api/sessions/{sid}/events", {"Authorization": "Bearer test-secret"})
            connection.request("GET", stream, headers=headers)
            response = connection.getresponse()
            try:
                while True:
                    line = response.readline()
                    if not line:
                        self.fail("SSE closed before snapshot")
                    if line.startswith(b"data:"):
                        frame = json.loads(line[5:])
                        break
                self.assertEqual(frame["type"], "snapshot")
                self.assertIn("retained partial", json.dumps(frame["live_events"]))
            finally:
                response.close()
                connection.close()
        with sqlite3.connect(self.root / "data" / "wish.sqlite") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM wish_history_index WHERE event_type='ModelStream'").fetchone()[0], 0)
        self.upstream.release.set()
        self.wait_finished(sid)
        self.assertIn("retained partial", json.dumps(self.api("GET", f"/api/sessions/{sid}/entries")))
        with sqlite3.connect(self.root / "data" / "wish.sqlite") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM wish_history_index WHERE event_type='ModelStream'").fetchone()[0], 0)
        self.stop()
        self.start()
        self.assertIn("retained partial", json.dumps(self.api("GET", f"/api/sessions/{sid}/entries")))

    def test_input_request_id_survives_concurrent_submissions_and_restart(self):
        from concurrent.futures import ThreadPoolExecutor
        import uuid

        sid = self.create()
        path = f"/api/sessions/{sid}"
        request_id = str(uuid.uuid4())
        body = {"request_id": request_id, "text": "exactly one input"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda _: self.api("POST", path + "/input", body, expected=202), range(2)))
        self.assertEqual(replies[0]["entry"], replies[1]["entry"])
        self.assertEqual([reply["request_id"] for reply in replies], [request_id, request_id])
        self.wait_finished(sid, drain_queue=True)
        self.stop()
        self.start()
        replay = self.api("POST", path + "/input", body, expected=202)
        self.assertEqual(replay["entry"], replies[0]["entry"])
        self.assertTrue(replay["first_user_message"])
        self.api("POST", path + "/input", {**body, "text": "different"}, expected=409)
        self.api("POST", path + "/input", {"request_id": "../invalid", "text": "invalid"}, expected=400)
        users = [entry["message"]["User"] for entry in self.api("GET", path + "/entries")["items"] if "User" in entry["message"]]
        self.assertEqual([user["metadata"]["input_request_id"] for user in users], [request_id])

    def test_replaying_an_input_drains_its_queue_after_restart(self):
        import uuid

        sid = self.create(model="slow", stream=True)
        path = f"/api/sessions/{sid}"
        self.api("POST", path + "/input", {"text": "hold this response"}, expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        body = {"request_id": str(uuid.uuid4()), "text": "recover queued input"}
        receipt = self.api("POST", path + "/input", body, expected=202)
        self.assertEqual(self.api("GET", path)["status"]["queue_count"], 1)
        self.process.kill()
        self.process.wait(timeout=5)
        self.upstream.release.set()
        self.start()
        self.assertEqual(self.api("GET", path)["status"]["queue_count"], 1)
        self.assertEqual(self.api("POST", path + "/input", body, expected=202)["entry"], receipt["entry"])
        self.wait_finished(sid, drain_queue=True)
        users = [entry["message"]["User"] for entry in self.api("GET", path + "/entries")["items"] if "User" in entry["message"]]
        self.assertEqual(sum(user["metadata"].get("input_request_id") == body["request_id"] for user in users), 1)

    def test_first_input_creates_only_a_session_with_accepted_message(self):
        import uuid
        request_id = str(uuid.uuid4())
        first = {"request_id": request_id, "text": "image", "attachments": [{
            "kind": "image", "name": "misnamed.png", "data_base64": base64.b64encode(
                b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00heicmif1").decode()}]}
        body = {"provider": "mock", "cwd": str(self.root), "config": {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"}}, "first_input": first}
        before = self.api("GET", "/api/sessions")
        error = self.api("POST", "/api/sessions", body, expected=400)
        self.assertIn("convert", json.dumps(error))
        self.assertEqual(self.api("GET", "/api/sessions"), before)
        self.assertFalse((self.root / "data" / "resources" / request_id).exists())
        first["attachments"][0]["kind"] = "file"
        first["text"] = "remember alpha"
        accepted = self.api("POST", "/api/sessions", body, expected=201)
        self.assertEqual(accepted["session"]["id"], request_id)
        self.assertIsInstance(accepted["first_input_entry"], int)
        self.wait_finished(request_id, drain_queue=True)
        replay = self.api("POST", "/api/sessions", body, expected=201)
        self.assertEqual(replay["first_input_entry"], accepted["first_input_entry"])
        entries = self.api("GET", f"/api/sessions/{request_id}/entries")["items"]
        self.assertEqual(sum("User" in e["message"] for e in entries), 1)
        self.assertEqual(next(e["message"]["User"]["metadata"]["input_request_id"] for e in entries if "User" in e["message"]), request_id)
        self.stop()
        self.start()
        replay = self.api("POST", "/api/sessions", body, expected=201)
        self.assertEqual(replay["session"]["id"], request_id)
        first["text"] = "different input"
        self.api("POST", "/api/sessions", body, expected=409)

    def test_first_input_stages_files_without_creating_a_session(self):
        import uuid
        request_id = str(uuid.uuid4())
        data = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00heicmif1"
        digest = hashlib.sha256(data).hexdigest()
        before = self.api("GET", "/api/sessions")
        request = self.operator_request("POST", f"/api/session-drafts/{request_id}/resources",
            data=data, headers={"Authorization": "Bearer test-secret", "Content-Type": "application/octet-stream"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5) as response:
            self.assertEqual(json.load(response)["id"], digest)
        self.assertEqual(self.api("GET", "/api/sessions"), before)
        token = f"<file-{digest}>"
        result = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root),
            "config": {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"}},
            "first_input": {"request_id": request_id, "text": token, "attachments": [
                {"kind": "file", "name": "misnamed.png", "placeholder": token, "id": digest}]}}, expected=201)
        self.assertEqual(result["session"]["id"], request_id)
        self.wait_finished(request_id, drain_queue=True)
        self.assertEqual((self.root / "data" / "resources" / request_id / digest).read_bytes(), data)

    def test_explicit_naming_is_stateless_and_first_message_has_no_agent_tools(self):
        sid = self.create(shell=True)
        path = f"/api/sessions/{sid}"
        first = self.api("POST", path + "/input", {"text": "Plan a garden"}, expected=202)
        self.assertTrue(first["first_user_message"])
        for _ in range(200):
            if self.upstream.requests:
                break
            time.sleep(.025)
        self.wait_finished(sid)
        self.assertEqual(len(self.upstream.requests), 1, "sending input never triggers backend naming")
        before = self.api("GET", path + "/entries")
        history = self.api("GET", path + "/history")
        named = self.api("POST", path + "/generate-name", {"mode": "first_message", "entry": first["entry"]})
        self.assertTrue(named["name"])
        sent = self.upstream.requests[-1]
        self.assertEqual(len(sent["messages"]), 2)
        self.assertEqual([m["role"] for m in sent["messages"]], ["system", "user"])
        self.assertEqual(sent["messages"][1]["content"], "Plan a garden")
        self.assertFalse(sent.get("tools"))
        self.assertNotIn("wish mcp", json.dumps(sent))
        self.assertNotIn("wish session", json.dumps(sent))
        self.assertEqual(self.api("GET", path + "/entries"), before)
        self.assertEqual(self.api("GET", path + "/history"), history)
        self.assertEqual(self.api("GET", path)["session"]["name"], "")
        second = self.api("POST", path + "/input", {"text": "Add roses"}, expected=202)
        self.assertFalse(second["first_user_message"])
        self.api("POST", path + "/generate-name", {"mode": "first_message", "entry": second["entry"]}, expected=400)

    def test_incomplete_naming_stream_never_returns_partial_title(self):
        sid = self.create(model="naming-truncated")
        path = f"/api/sessions/{sid}"
        self.api("PATCH", path, {"name": "Keep this title"})
        before = self.api("GET", path + "/entries")
        self.api("POST", path + "/generate-name", {"mode": "context"}, expected=502)
        self.assertEqual(self.api("GET", path)["session"]["name"], "Keep this title")
        self.assertEqual(self.api("GET", path + "/entries"), before)

    def test_naming_runs_beside_reply_and_preserves_intervening_rename(self):
        sid = self.create(model="slow", stream=True)
        path = f"/api/sessions/{sid}"
        first = self.api("POST", path + "/input", {"text": "Build a reading list"}, expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        self.assertTrue(self.api("GET", path)["status"]["running"])
        named = self.api("POST", path + "/generate-name", {"mode": "first_message", "entry": first["entry"]})
        self.assertTrue(self.api("GET", path)["status"]["running"], "naming does not wait for the chat reply")
        self.api("PATCH", path, {"name": "My own title"})
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}" + path,
            data=json.dumps({"name": named["name"]}).encode(), method="PATCH",
            headers={"Authorization": "Bearer test-secret", "Content-Type": "application/json",
                     "If-Match": str(named["revision"])})
        with self.assertRaises(urllib.error.HTTPError) as failed:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5)
        self.assertEqual(failed.exception.code, 409)
        failed.exception.close()
        self.assertEqual(self.api("GET", path)["session"]["name"], "My own title")
        self.upstream.release.set()
        self.wait_finished(sid)

    def test_interrupt_consumes_waiting_inputs(self):
        sid = self.create(model="slow", stream=True)
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "first"}, expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        for text in ["queued-one", "queued-two"]:
            self.api("POST", f"/api/sessions/{sid}/input", {"text": text}, expected=202)
        self.api("POST", f"/api/sessions/{sid}/interrupt")
        for _ in range(200):
            calls = self.api("GET", f"/api/sessions/{sid}/calls")["items"]
            if len(calls) == 2 and len(self.upstream.requests) == 2:
                break
            time.sleep(.025)
        else:
            self.fail("queued inputs were not consumed after interrupt")
        status = self.api("GET", f"/api/sessions/{sid}")["status"]
        self.assertTrue(status["running"])
        self.assertEqual(status["queue_count"], 0)
        request = json.dumps(self.upstream.requests[-1])
        self.assertIn("queued-one", request)
        self.assertIn("queued-two", request)
        self.upstream.release.set()
        self.assertEqual(self.wait_finished(sid)["status"]["phase"], "Idle")
        time.sleep(.1)
        self.assertEqual(len(self.api("GET", f"/api/sessions/{sid}/calls")["items"]), 2)

    def test_reopening_a_session_records_no_unchanged_configuration(self):
        sid = self.create()
        def recorded():
            with contextlib.closing(sqlite3.connect(self.root / "data" / "wish.sqlite")) as db:
                return db.execute("SELECT count(*) FROM wish_history_index WHERE event_type='ConfigUpdated'").fetchone()[0]
        before = recorded()
        for _ in range(2):
            self.stop(); self.start()
            self.api("GET", f"/api/sessions/{sid}")
        self.assertEqual(recorded(), before)

    def test_deleting_a_session_hands_its_room_back(self):
        kept, removed = self.create(), self.create()
        rng = random.Random(7)
        for _ in range(4):
            text = "".join(rng.choice(string.ascii_lowercase + " ") for _ in range(60000))
            self.api("POST", f"/api/sessions/{removed}/input", {"text": text}, expected=202)
            self.wait_finished(removed)
        self.api("POST", f"/api/sessions/{kept}/input", {"text": "a note about pelicans"}, expected=202)
        self.wait_finished(kept)
        database = self.root / "data" / "wish.sqlite"
        stored = lambda: sum(path.stat().st_size for path in database.parent.glob("wish.sqlite*"))
        before = stored()
        self.api("DELETE", f"/api/sessions/{removed}", expected=204)
        self.api("GET", f"/api/sessions/{removed}", expected=404)
        deadline = time.monotonic() + 12
        while stored() >= before / 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertLess(stored(), before / 3, before)
        with contextlib.closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
        # The kept session's history index and message content remain intact.
        found = self.api("POST", f"/api/sessions/{kept}/history/query", {"filter": {"message_types": ["user"]}, "page": {"limit": 10}})
        self.assertEqual(len(found["items"]), 1)
        seq = found["items"][0]["record"]["sequence"]
        self.assertIn("pelicans", json.dumps(self.api("GET", f"/api/sessions/{kept}/history/{seq}")))

    def test_cancel_and_refill_queue_while_running(self):
        sid = self.create(model="slow", stream=True)
        self.api("POST", f"/api/sessions/{sid}/input", {"text":"first"}, expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        original = self.api("POST", f"/api/sessions/{sid}/input", {"text":"original pending"}, expected=202)["entry"]
        self.api("POST", f"/api/sessions/{sid}/input", {"text":"keep pending"}, expected=202)
        self.api("DELETE", f"/api/sessions/{sid}/queue/{original}", expected=204)
        self.api("DELETE", f"/api/sessions/{sid}/queue/{original}", expected=409)
        self.api("POST", f"/api/sessions/{sid}/input", {"text":"edited pending"}, expected=202)
        self.upstream.release.set()
        self.wait_finished(sid)
        latest = json.dumps(self.upstream.requests[-1])
        self.assertNotIn("original pending", latest)
        self.assertIn("keep pending", latest)
        self.assertIn("edited pending", latest)
        self.assertLess(latest.index("keep pending"), latest.index("edited pending"))

    def test_stateless_ask_does_not_modify_session(self):
        sid = self.create(model="slow", stream=True)
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        before = self.api("GET", f"/api/sessions/{sid}/entries")
        response = self.api("POST", f"/api/sessions/{sid}/ask", {"text": "What is the objective?", "stream": False})
        self.assertIn("hello from upstream", json.dumps(response))
        main = next(body for body in self.upstream.requests if body.get("model") == "slow" and body.get("stream"))
        request = self.upstream.requests[-1]
        # The question repeats the running call's prompt so it reads that call's prompt cache.
        self.assertTrue(main.get("tools"))
        self.assertEqual(request.get("tools"), main.get("tools"))
        self.assertEqual(request.get("tool_choice"), main.get("tool_choice"))
        self.assertEqual(request["messages"][:len(main["messages"])], main["messages"])
        self.assertIn("remember alpha", json.dumps(main["messages"]))
        question = request["messages"][len(main["messages"]):]
        self.assertEqual([message["role"] for message in question], ["user"])
        self.assertIn("temporary BTW question", question[0]["content"])
        self.assertTrue(question[0]["content"].endswith("What is the objective?"))
        # A later ask of the same side conversation repeats the first one's messages unchanged.
        self.api("POST", f"/api/sessions/{sid}/ask", {"text": "And the next step?", "stream": False,
            "history": [{"question": "What is the objective?", "answer": "hello from upstream"}]})
        followup = self.upstream.requests[-1]["messages"]
        self.assertEqual(followup[:len(request["messages"])], request["messages"])
        self.assertEqual([message["role"] for message in followup[len(request["messages"]):]],
                         ["assistant", "user"])
        self.assertEqual(followup[-1]["content"], "And the next step?")
        self.assertEqual(before, self.api("GET", f"/api/sessions/{sid}/entries"))
        self.assertTrue(self.api("GET", f"/api/sessions/{sid}")["status"]["running"])
        self.api("POST", f"/api/sessions/{sid}/interrupt")
        self.wait_finished(sid)

    def test_cutover_summarizes_remaining_spans_with_bounded_parallelism(self):
        sid = self.api("POST", "/api/sessions", {
            "provider": "mock", "cwd": str(self.root), "metadata": {},
            "config": {"model": "test", "stream": True, "tools": [], "run": {"tools": "Serial"},
                       "compaction": {"trigger_tokens": 100000, "target_tokens": 50000,
                                      "segment_tokens": 1}},
        }, 201)["session"]["id"]
        for text in [f"seed-{n}" for n in range(12)]:
            self.api("POST", f"/api/sessions/{sid}/messages",
                     {"User": {"content": [{"Text": {"text": text}}]}}, 201)
            self.api("POST", f"/api/sessions/{sid}/run", expected=202)
            self.assertEqual(self.wait_finished(sid)["status"]["last_operation"]["outcome"], "Completed")
        self.assertFalse(any("Produce compact replacement context for one span" in json.dumps(request)
                             for request in self.upstream.requests))
        # Eleven full spans coalesce into eight. Four start concurrently. Delay
        # the oldest span: the others should keep filling slots without publishing a gap.
        self.upstream.hold_standby_summary = True
        self.upstream.hold_first_span = "seed-0"
        self.api("POST", f"/api/sessions/{sid}/compact", expected=202)
        for _ in range(200):
            if self.upstream.standby_summary_requests >= 4:
                break
            time.sleep(.025)
        time.sleep(.15)
        self.assertEqual(self.upstream.standby_summary_requests, 4)
        self.assertFalse(self.upstream.standby_summary_release.is_set())
        self.upstream.standby_others_release.set()
        for _ in range(200):
            if self.upstream.standby_summary_requests == 8:
                break
            time.sleep(.025)
        self.assertEqual(self.upstream.standby_summary_requests, 8)
        self.assertFalse(any(call['purpose']=='CompactionSummary'
                             for call in self.api('GET', f'/api/sessions/{sid}/calls')['items']))
        self.upstream.standby_summary_release.set()
        operation = self.wait_finished(sid)["status"]["last_operation"]
        self.assertEqual(operation.get("outcome"), "Completed", operation)
        events = self.api("POST", f"/api/sessions/{sid}/history/query", {
            "filter": {"kind": "event", "event_types": [
                "CompactionSummaryStarted", "CompactionSummary", "ContextCompacted"]},
            "page": {"limit": 100, "order": "oldest_first"},
        })["items"]
        self.assertEqual([item["event_type"] for item in events],
                         ["CompactionSummaryStarted"] * 8 + ["CompactionSummary"] * 8 + ["ContextCompacted"])
        # They commit in order, each continuing where the one before it ended.
        spans = []
        self.assertEqual(self.upstream.standby_summary_requests, 8)
        for item in (item for item in events if item["event_type"] == "CompactionSummary"):
            value = self.api("GET", f"/api/sessions/{sid}/history/{item['record']['sequence']}")[0]
            summary = value["content"]["value"]
            summary = summary.get("event", summary)["CompactionSummary"]
            spans.append((summary["source_start"], summary["source_end"]))
        self.assertEqual([start for start, _ in spans[1:]], [end for _, end in spans[:-1]])
        self.assertEqual(spans[-1][1] - spans[0][0], 22)
        active = json.dumps(self.active_messages(sid))
        self.assertIn('seed-11', active)
        self.assertNotIn('seed-10', active)
        # A fork keeps the summaries as context: they stay out of its history, and its later
        # summaries start after them.
        clone = self.api("POST", f"/api/sessions/{sid}/fork", expected=201)["session"]["id"]
        generations = self.api("GET", f"/api/sessions/{clone}/generations")["items"]
        active = next(g for g in generations if g["status"] == "Active")
        ids = self.api("GET", f"/api/sessions/{clone}/generations/{active['id']}/entries")["items"]
        entries = self.api("GET", f"/api/sessions/{clone}/entries")["items"]
        summaries = [index for index in ids if entries[index]["origin"] == "Summary"]
        self.assertEqual(len(summaries), 8)
        self.assertEqual(active["compaction_cursor"], ids.index(summaries[-1]) + 1)
        history = self.api("GET", f"/api/sessions/{clone}/history?limit=100")["items"]
        in_history = {item["content"]["value"]["id"] for item in history if item["content"]["kind"] == "message"}
        self.assertFalse(in_history & set(summaries))
        self.assertTrue(in_history)

    def test_running_selection_translates_at_stable_boundary(self):
        sid, config = self.upstream_compacted_session()
        old_config = dict(config, model="handoff-slow-old", stream=True)
        self.api("PATCH", f"/api/sessions/{sid}", {"config": old_config})
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        staged = self.api("PATCH", f"/api/sessions/{sid}", {"provider": "mock",
            "config": dict(old_config, model="handoff-new")})
        self.assertTrue(staged["status"]["selection_pending"])
        self.upstream.release.set()
        outcome = self.wait_finished(sid)
        self.assertEqual(outcome["status"]["last_operation"]["outcome"], "Completed")
        self.assertEqual(len(self.upstream.handoff_requests), 1)
        item = next(message["UpstreamCompaction"] for message in self.active_messages(sid)
                    if "UpstreamCompaction" in message)
        self.assertTrue(item["metadata"]["handoff"]["translated"])

    def test_killed_server_unstable_session_recovery(self):
        sid = self.create(model="slow", stream=True)
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(5))
        session = self.api("GET", f"/api/sessions/{sid}")
        self.assertEqual(session["status"]["phase"], "CallingModel")
        self.assertTrue(session["status"]["running"])

        # Abruptly kill the server without graceful shutdown
        self.process.kill()
        self.process.wait()

        # Restart server
        self.upstream.release.set()
        self.start()

        # Check healed session status
        healed = self.api("GET", f"/api/sessions/{sid}")
        self.assertEqual(healed["status"]["phase"], "Suspended")
        self.assertFalse(healed["status"]["running"])

        # Should be able to update config or send a new message and run
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "hello again"}, expected=202)
        outcome = self.wait_finished(sid, drain_queue=True)
        self.assertEqual(outcome["status"]["phase"], "Idle")

    def test_direct_session_messages_are_durable_without_groups(self):
        sender = self.create(model="session-request")
        target = self.create(model="test")
        other = self.create()
        shared = self.root / "shared.txt"
        shared.write_text("shared file")
        separate = self.root / "recipient.txt"
        separate.write_text("recipient file")
        shared_id = self.api("POST", f"/api/sessions/{sender}/resources/link", {"path":str(shared)})["id"]
        self.api("POST", f"/api/sessions/{target}/resources/link", {"path":str(separate)})
        text = "[Shared](wish://resource/$WISH_SESSION_ID_0/$WISH_RESOURCE_ID_0)\nhello\nworld"
        result = self.session_tool(sender, {"action":"send", "target":target, "input":{"text":text}})
        self.assertEqual(result["status"], "success", result)
        self.wait_finished(target, drain_queue=True)
        rows = [r for r in self.history_texts(target, "User") if r[2].get("source") == "session_message"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][2]["from"]["id"], sender)
        self.assertTrue(rows[0][1].endswith("hello\nworld"))
        recipient_env = self.api("GET", f"/api/sessions/{target}/environment")
        sender_name = next(key for key,value in recipient_env.items() if value == sender)
        shared_name = next(key for key,value in recipient_env.items() if value == shared_id)
        self.assertNotEqual(shared_name, "WISH_RESOURCE_ID_0")
        self.assertIn(f"wish://resource/${sender_name}/${shared_name}", rows[0][1])
        self.assertIn("$" + sender_name, rows[0][1])
        self.assertNotIn(sender, rows[0][1])
        self.assertEqual(self.history_texts(other, "User"), [])
        # An ordinary answer is not automatically forwarded to the sender.
        self.assertFalse(any(r[2].get("source") == "session_message" for r in self.history_texts(sender, "User")))
        self.assertEqual(self.session_tool(sender, {"action":"send", "target":sender, "input":{"text":"self"}})["status"], "failed")
        self.assertEqual(self.session_tool(sender, {"action":"send", "target":target, "input":{"text":"  "}})["status"], "failed")
        self.assertEqual(self.session_tool(sender, {"action":"send", "target":"missing", "input":{"text":"no"}})["status"], "failed")
        self.stop(); self.start()
        self.assertEqual([r for r in self.history_texts(target, "User") if r[2].get("source") == "session_message"], rows)
        with sqlite3.connect(self.root / "data" / "management.sqlite") as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE name IN ('groups','group_members','group_messages')").fetchall(), [])
        self.assertTrue(all(row["kind"] == "session" for row in self.api("GET", "/api/conversations?flat=true")["items"]))

    def test_alias_projection_handles_json_escaped_paths_and_cli_flags(self):
        self.stop()
        config = json.loads(self.config.read_text())
        directory = self.root / 'data "quoted"\\windows'
        config["data_dir"] = str(directory)
        self.config.write_text(json.dumps(config))
        self.start()
        sid = self.create(model="simple-command", shell=True)
        source = self.root / 'quoted "input".txt'
        source.write_text("content")
        code, output = self.run_command(sid, "wish library --output-json add " + shlex.quote(str(source)))
        self.assertEqual(code, 0, output)
        value = json.loads(output)
        self.assertIn("$WISH_RESOURCE_ROOT", json.dumps(value))
        self.assertNotIn(str(directory), json.dumps(value))
        self.assertIn("$WISH_RESOURCE_ID_0", json.dumps(value))
        code, output = self.run_command(sid, "wish library --output-json list")
        self.assertEqual(code, 0, output)
        self.assertIsInstance(json.loads(output), dict)

    def test_session_deletion_removes_scratch_but_preserves_working_directory(self):
        sid = self.create(shell=True)
        path = f"/api/sessions/{sid}"
        scratch = Path(self.api("GET", path)["session"]["temp_dir"])
        (scratch / "nested").mkdir()
        (scratch / "nested" / "output.txt").write_text("scratch")
        keep = self.root / "keep.txt"
        keep.write_text("project file")
        self.api("DELETE", path, expected=204)
        self.assertFalse(scratch.exists())
        self.assertEqual(keep.read_text(), "project file")

    def test_delete_closed_session_without_opening_its_library(self):
        sid = self.create()
        path = f"/api/sessions/{sid}"
        scratch = Path(self.api("GET", path)["session"]["temp_dir"])
        self.stop()
        # A broken alias file prevents a cold open. Deletion needs only the owner record.
        resources = self.root / "data" / "resources" / sid
        (resources / ".env-aliases.json").write_text("not-json")
        self.start()
        self.api("DELETE", path, expected=204)
        self.api("GET", path, expected=404)
        self.api("DELETE", path, expected=404)
        self.assertFalse(resources.exists())
        self.assertFalse(scratch.exists())

    def test_restart_collects_detached_directories_and_preserves_live_sessions(self):
        kept, removed = self.create(), self.create()
        self.api("DELETE", f"/api/sessions/{removed}", expected=204)
        self.stop()
        trash = self.root / "data" / ".deleted-sessions"
        # Simulate an interrupted cleanup even if the first worker already finished.
        detached = trash / removed
        detached.mkdir(parents=True, exist_ok=True)
        (detached / "partial-output").write_text("pending removal")
        self.start()
        self.api("GET", f"/api/sessions/{kept}")
        self.api("GET", f"/api/sessions/{removed}", expected=404)
        deadline = time.monotonic() + 5
        while detached.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertFalse(detached.exists())

    def test_session_environment_aliases_are_durable_and_usable(self):
        sid = self.create(model="simple-command", shell=True)
        path = f"/api/sessions/{sid}"
        env = self.api("GET", path + "/environment")
        self.assertEqual(env["WISH_SESSION_ID_0"], sid)
        self.assertEqual(env["WISH_RESOURCE_ROOT"], str(self.root / "data" / "resources" / sid))
        self.assertNotIn("WISH_SESSION_TOKEN", env)
        self.assertNotIn("PATH", env)
        def upload(data):
            return self.upload_resource(sid, data)["id"]
        first, second = upload(b"first file"), upload(b"second file")
        env = self.api("GET", path + "/environment")
        self.assertEqual([env["WISH_RESOURCE_ID_0"], env["WISH_RESOURCE_ID_1"]], [first, second])
        code, output = self.run_command(sid, 'cat "$WISH_RESOURCE_ROOT/$WISH_RESOURCE_ID_0"')
        self.assertEqual((code, output), (0, "first file"))
        # CLI output uses aliases; quoted literal aliases are resolved server-side too.
        code, output = self.run_command(sid, "wish library mention '$WISH_RESOURCE_ID_0' --label Document")
        self.assertEqual(code, 0, output)
        self.assertIn("$WISH_RESOURCE_ID_0", output)
        self.assertIn("$WISH_SESSION_ID_0", output)
        self.assertNotIn(first, output)
        self.assertNotIn(sid, output)
        # Shell env receives identifiers as values, but the model sees their short names.
        code, output = self.run_command(sid, 'printf "%s" "$WISH_SESSION_ID_0"')
        self.assertEqual((code, output), (0, sid))
        tool_text = [m["content"] for m in self.upstream.requests[-1]["messages"] if m["role"] == "tool"][-1]
        self.assertEqual(tool_text, "$WISH_SESSION_ID_0")
        reports = [entry["message"]["ToolResult"]["content"] for entry in self.all_items(path + "/entries")
                   if "ToolResult" in entry["message"] and entry["message"]["ToolResult"]["name"] == "shell"]
        report = next(r for r in reports if r.get("output", {}).get("text") == sid)
        self.assertEqual((report["status"], report["model_text"]), ("success", "$WISH_SESSION_ID_0"))
        self.assertNotIn("model_value", report)
        other = self.create()
        code, output = self.run_command(sid, "wish session list")
        self.assertEqual(code, 0, output)
        env = self.api("GET", path + "/environment")
        alias = next(key for key,value in env.items() if key.startswith("WISH_SESSION_ID_") and value == other)
        self.assertNotEqual(alias, "WISH_SESSION_ID_0")
        self.assertNotIn(other, output)
        code, output = self.run_command(sid, "wish session show '$" + alias + "'")
        self.assertEqual(code, 0, output)
        self.assertIn("$" + alias, output)
        self.assertNotIn(other, output)
        uses = [event for event in self.application_events(sid)
                if event.get("type") == "command_tool_use" and event.get("name") == "session"]
        self.assertTrue(any(event.get("arguments", {}).get("action") == "show" for event in uses))
        self.assertFalse(any(event.get("type") == "command_tool_result" for event in self.application_events(sid)))
        # A missing or private variable is rejected, not interpreted as process env or shell syntax.
        code, output = self.run_command(sid, "wish library mention '$WISH_SESSION_TOKEN'")
        self.assertNotEqual(code, 0)
        self.api("DELETE", path + "/resources/" + first)
        third = upload(b"third file")
        self.assertEqual(self.api("GET", path + "/environment")["WISH_RESOURCE_ID_2"], third)
        for index in range(3, 37):
            identifier = upload(f"file {index}".encode())
            if index in (9,10,35,36):
                suffix = {9:"9",10:"A",35:"Z",36:"10"}[index]
                self.assertEqual(self.api("GET", path + "/environment")["WISH_RESOURCE_ID_" + suffix], identifier)
        self.stop(); self.start()
        restored = self.api("GET", path + "/environment")
        self.assertEqual(restored["WISH_RESOURCE_ID_0"], first)
        self.assertEqual(restored["WISH_RESOURCE_ID_2"], third)
        self.assertEqual(restored[alias], other)
        copy = self.api("POST", path + "/fork", expected=201)["session"]["id"]
        fork_env = self.api("GET", f"/api/sessions/{copy}/environment")
        self.assertEqual(fork_env["WISH_SESSION_ID_0"], copy)
        self.assertEqual(fork_env["WISH_RESOURCE_ID_2"], third)
        code, output = self.run_command(copy, 'cat "$WISH_RESOURCE_ROOT/$WISH_RESOURCE_ID_2"')
        self.assertEqual((code, output), (0, "third file"))
        code, output = self.run_command(sid, 'cat "$WISH_RESOURCE_ROOT/${WISH_RESOURCE_ID_2}"')
        self.assertEqual((code, output), (0, "third file"))

    def test_session_temporary_directory_is_fixed_and_exposed(self):
        sid = self.create(model="simple-command", shell=True)
        path = f"/api/sessions/{sid}"
        scratch = Path(self.api("GET", path)["session"]["temp_dir"])
        self.addCleanup(shutil.rmtree, scratch, True)
        self.assertEqual(scratch.name, sid)
        self.assertEqual(scratch.parent.name, "wish-core")
        self.assertTrue(scratch.is_absolute() and scratch.is_dir())
        if os.name == "posix":
            self.assertEqual(scratch.stat().st_mode & 0o777, 0o700)
        env = next(m["System"] for m in self.active_messages(sid)
                   if m.get("System", {}).get("metadata", {}).get("source") == "wish_environment")
        self.assertIn("$WISH_TMPDIR", json.dumps(env))
        self.assertIn("WISH_TMPDIR", json.dumps(env))
        code, text = self.run_command(sid, 'printf "%s\\n" "$WISH_TMPDIR" "$PWD"; printf retained > "$WISH_TMPDIR/probe.txt"')
        self.assertEqual(code, 0, text)
        self.assertEqual(text.strip().splitlines(), [str(scratch), str(self.root)])
        clone = self.api("POST", path + "/fork", expected=201)["session"]
        clone_scratch = Path(clone["temp_dir"])
        self.addCleanup(shutil.rmtree, clone_scratch, True)
        self.assertNotEqual(clone_scratch, scratch)
        self.assertEqual(clone_scratch.name, clone["id"])
        self.assertTrue(clone_scratch.is_dir())
        clone_env = next(m["System"] for m in self.active_messages(clone["id"])
                         if m.get("System", {}).get("metadata", {}).get("source") == "wish_environment")
        self.assertIn("$WISH_TMPDIR", json.dumps(clone_env))
        self.assertNotIn(str(scratch), json.dumps(clone_env))
        cwd = self.root / "other-project"
        cwd.mkdir()
        self.api("PUT", path + "/cwd", {"cwd": str(cwd)})
        self.api("PUT", path + "/shell", {"program": "/bin/sh", "args": ["-e", "-c"]})
        self.stop()
        alternate_tmp = self.root / "alternate-temp"
        alternate_tmp.mkdir()
        self.start({"TMPDIR": str(alternate_tmp)})
        self.assertEqual(self.api("GET", path)["session"]["temp_dir"], str(scratch))
        code, text = self.run_command(sid, 'printf "%s\\n" "$WISH_TMPDIR" "$PWD"; cat "$WISH_TMPDIR/probe.txt"')
        self.assertEqual((code, text.strip().splitlines()), (0, [str(scratch), str(cwd), "retained"]))
        self.stop()
        shutil.rmtree(scratch)
        self.start({"TMPDIR": str(alternate_tmp)})
        self.assertEqual(self.api("GET", path)["session"]["temp_dir"], str(scratch))
        self.assertTrue(scratch.is_dir(), "OS cleanup recreates the original path when the session opens")

    def test_legacy_session_acquires_temporary_directory_once(self):
        sid = self.create(model="simple-command", shell=True)
        path = f"/api/sessions/{sid}"
        scratch = Path(self.api("GET", path)["session"]["temp_dir"])
        self.addCleanup(shutil.rmtree, scratch, True)
        self.stop()
        with contextlib.closing(sqlite3.connect(self.root / "data" / "management.sqlite")) as db:
            record = json.loads(db.execute("SELECT record FROM sessions WHERE id=?", (sid,)).fetchone()[0])
            record["session"].pop("temp_dir")
            db.execute("UPDATE sessions SET record=? WHERE id=?", (json.dumps(record), sid))
            db.commit()
        self.start()
        self.assertEqual(self.api("GET", path)["session"]["temp_dir"], str(scratch))
        notices = lambda: [item["message"] for item in self.api("GET", path + "/entries")["items"]
            if item["message"].get("System", {}).get("metadata", {}).get("next_generation_instruction", {}).get("source") == "wish_environment"]
        self.assertEqual(len(notices()), 1)
        self.assertIn("WISH_TMPDIR", json.dumps(notices()))
        code, text = self.run_command(sid, 'printf "%s" "$WISH_TMPDIR"')
        self.assertEqual((code, text), (0, str(scratch)))
        self.assertIn("Execution environment changed", json.dumps(self.active_messages(sid)))
        self.stop(); self.start()
        self.api("GET", path)
        self.assertEqual(len(notices()), 1, "reopening does not enqueue another environment notice")

    def test_generation_summary_detail_entry_and_json_gzip(self):
        import gzip
        import urllib.request

        sid = self.create(model="simple-command", shell=True)
        path = f"/api/sessions/{sid}"
        # Run a real shell command so the active generation has System, User, ToolUse, ToolResult, Assistant entries.
        self.run_command(sid, 'printf "hello-from-gzip-test\n"; seq 1 120')

        # 1. Default /generations still returns full config, while view=summary omits config and adds tool_count.
        full_gens = self.api("GET", f"{path}/generations")
        self.assertGreaterEqual(len(full_gens["items"]), 1)
        self.assertIn("config", full_gens["items"][0])
        expected_tools = len(full_gens["items"][0]["config"]["tools"])

        summary_gens = self.api("GET", f"{path}/generations?view=summary")
        self.assertEqual(len(summary_gens["items"]), len(full_gens["items"]))
        first = summary_gens["items"][0]
        self.assertNotIn("config", first)
        self.assertEqual(first["tool_count"], expected_tools)
        for key in ("id", "status", "entries", "compaction_cursor", "source", "tool_count"):
            self.assertIn(key, first)

        # 2. Single generation detail supports both "active" and numeric ID.
        active_gen = self.api("GET", f"{path}/generations/active")
        self.assertEqual(active_gen["status"], "Active")
        self.assertIn("config", active_gen)
        by_id = self.api("GET", f"{path}/generations/{active_gen['id']}")
        self.assertEqual(by_id["id"], active_gen["id"])
        self.api("GET", f"{path}/generations/999999", expected=404)
        self.api("GET", f"{path}/generations/not-a-gen", expected=400)

        # 3. /generations/active/structure with view=summary and kinds=User,Assistant / ToolUse,ToolResult.
        dialog = self.api("GET", f"{path}/generations/active/structure?view=summary&kinds=User,Assistant")
        self.assertNotIn("config", dialog["generation"])
        self.assertEqual(dialog["generation"]["id"], active_gen["id"])
        self.assertGreaterEqual(len(dialog["items"]), 2)
        for item in dialog["items"]:
            self.assertIn(item["role"], ("User", "Assistant"))
            self.assertNotIn("message", item)
            self.assertNotIn("tool", item)
            self.assertIsInstance(item["bytes"], int)
            self.assertIsInstance(item["preview"], str)

        tools_page = self.api("GET", f"{path}/generations/active/structure?view=summary&kinds=ToolUse,ToolResult")
        self.assertGreaterEqual(len(tools_page["items"]), 2)
        tool_use = next(i for i in tools_page["items"] if i["role"] == "ToolUse")
        tool_res = next(i for i in tools_page["items"] if i["role"] == "ToolResult")
        self.assertEqual(tool_use["tool"]["name"], "shell")
        self.assertTrue(tool_use["tool"]["call_id"])
        self.assertIn("hello-from-gzip-test", tool_use["preview"])
        self.assertEqual(tool_res["tool"]["name"], "shell")
        self.assertEqual(tool_res["tool"]["exit_code"], 0)
        self.assertEqual(tool_res["tool"]["state"], "exited")
        self.assertFalse(tool_res["tool"]["failed"])
        self.assertIn("hello-from-gzip-test", tool_res["preview"])
        self.assertGreater(tool_res["bytes"], 0)

        self.api("GET", f"{path}/generations/active/structure?kinds=InvalidKind", expected=400)

        # 4. Single entry detail endpoint returns full projected Entry JSON.
        entry_id = tool_res["id"]
        full_entry = self.api("GET", f"{path}/entries/{entry_id}")
        self.assertEqual(full_entry["id"], entry_id)
        self.assertIn("ToolResult", full_entry["message"])
        self.api("GET", f"{path}/entries/999999", expected=404)

        # 5. Non-SSE JSON responses >= 1024 bytes compress with gzip when Accept-Encoding: gzip is sent.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        headers = {"Authorization": "Bearer test-secret", "Accept-Encoding": "gzip"}
        req = self.operator_request("GET", f"{path}/generations", headers=headers)
        with opener.open(req, timeout=10) as resp:
            self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
            self.assertIn("Accept-Encoding", resp.headers.get("Vary", ""))
            raw_gz = resp.read()
        decoded = json.loads(gzip.decompress(raw_gz))
        self.assertEqual(decoded, full_gens)
        self.assertLess(len(raw_gz), len(json.dumps(full_gens).encode()))

        # Accept-Encoding: gzip;q=0 must not compress.
        req_no = self.operator_request("GET", f"{path}/generations",
                                       headers={**headers, "Accept-Encoding": "gzip;q=0"})
        with opener.open(req_no, timeout=10) as resp:
            self.assertIsNone(resp.headers.get("Content-Encoding"))
            self.assertEqual(json.loads(resp.read()), full_gens)

        # SSE /events must never be gzip-buffered even when Accept-Encoding: gzip is sent.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        stream_path, stream_headers = paired_operator(f"{path}/events", headers)
        conn.request("GET", stream_path, headers=stream_headers)
        sse_resp = conn.getresponse()
        self.assertEqual(sse_resp.status, 200)
        self.assertIn("text/event-stream", sse_resp.getheader("Content-Type", ""))
        self.assertIsNone(sse_resp.getheader("Content-Encoding"))

    def test_library_batch_operations_and_protected_image_partial_failure(self):
        import base64
        sid = self.create(model="test")
        # Upload two plain files and one PNG image that will be referenced in a user message.
        def upload(name, data):
            return self.upload_resource(sid, data, name)["id"]

        f1 = upload("one.txt", b"file-one")
        f2 = upload("two.txt", b"file-two")
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
        protected = upload("keep.png", png)
        # Reference `protected` in a queued user message so it becomes a protected image dependency.
        self.api("POST", f"/api/sessions/{sid}/messages", {
            "User": {
                "content": [
                    {"ImageRef": {"mime_type": "image/png", "resource_id": protected, "byte_count": len(png)}},
                ]
            }
        }, expected=201)

        # Empty and >500 ids rejected with 400.
        self.api("POST", f"/api/sessions/{sid}/library/batch", {"ids": [], "action": "hide"}, expected=400)
        self.api("POST", f"/api/sessions/{sid}/library/batch", {"ids": [f1] * 501, "action": "hide"}, expected=400)

        # Batch hide with duplicate + missing id.
        res = self.api("POST", f"/api/sessions/{sid}/library/batch", {
            "ids": [f1, f1, f2, "not-a-resource"],
            "action": "hide",
        })
        self.assertEqual([item["id"] for item in res["succeeded"]], [f1, f2])
        self.assertTrue(all(not item["entry"]["visible"] and not item["entry"]["pinned"] for item in res["succeeded"]))
        self.assertEqual(len(res["failed"]), 1)
        self.assertEqual(res["failed"][0]["id"], "not-a-resource")
        self.assertEqual((res["failed"][0]["status"], res["failed"][0]["code"],
                          res["failed"][0]["details"]), (404, "request.not_found", None))

        # Batch pin restores visible=True and sets pinned=True.
        res = self.api("POST", f"/api/sessions/{sid}/library/batch", {"ids": [f1, f2], "action": "pin"})
        self.assertEqual([item["id"] for item in res["succeeded"]], [f1, f2])
        self.assertTrue(all(item["entry"]["visible"] and item["entry"]["pinned"] for item in res["succeeded"]))

        # Batch unpin + show.
        res = self.api("POST", f"/api/sessions/{sid}/library/batch", {"ids": [f1], "action": "unpin"})
        self.assertFalse(res["succeeded"][0]["entry"]["pinned"])
        self.assertTrue(res["succeeded"][0]["entry"]["visible"])

        # Batch delete: protected image fails with 409, missing fails with 404, f1 & f2 succeed.
        res = self.api("POST", f"/api/sessions/{sid}/library/batch", {
            "ids": [f1, protected, f2, "0" * 64],
            "action": "delete",
        })
        self.assertEqual([item["id"] for item in res["succeeded"]], [f1, f2])
        self.assertTrue(all("entry" not in item for item in res["succeeded"]))
        failed_by_id = {item["id"]: item for item in res["failed"]}
        self.assertEqual((failed_by_id[protected]["status"], failed_by_id[protected]["code"],
                          failed_by_id[protected]["details"]), (409, "library.image_in_use", None))
        self.assertEqual(failed_by_id["0" * 64]["status"], 404)

        remaining = {item["id"] for item in self.api("GET", f"/api/sessions/{sid}/resources?include_hidden=true")["items"]}
        self.assertNotIn(f1, remaining)
        self.assertNotIn(f2, remaining)
        self.assertIn(protected, remaining)

    def test_batch_delete_sessions(self):
        s1 = self.create(model="test")
        s2 = self.create(model="test")
        self.api("POST", "/api/sessions/batch-delete", {"ids": []}, expected=400)
        self.api("POST", "/api/sessions/batch-delete", {"ids": [s1] * 501}, expected=400)

        res = self.api("POST", "/api/sessions/batch-delete", {"ids": [s1, s1, "missing-session", s2]})
        self.assertEqual(res["succeeded"], [s1, s2])
        self.assertEqual(len(res["failed"]), 1)
        self.assertEqual(res["failed"][0]["id"], "missing-session")
        self.assertEqual((res["failed"][0]["status"], res["failed"][0]["code"],
                          res["failed"][0]["details"]), (404, "request.not_found", None))

        self.api("GET", f"/api/sessions/{s1}", expected=404)
        self.api("GET", f"/api/sessions/{s2}", expected=404)
