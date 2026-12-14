"""Subagent HTTP contracts, exercised against a disposable server and loopback mock."""

import contextlib
import sqlite3
import json
import shlex
import time
from urllib.parse import urlencode

from wish_test.server import ServerTestCase


class SubagentSessionsTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        self._tokens = {}

    def _create_root(self, name, *, folder=None, model="test"):
        result = self.api("POST", "/api/sessions", {
            "name": name, "folder": folder, "provider": "mock", "cwd": str(self.root),
            "tools": {"shell": True},
            "config": {"model": model, "stream": False, "tools": [], "run": {"tools": "Serial"}},
        }, expected=201)
        return result["session"]["id"]

    def _token(self, sid):
        # A trusted user task gets the actual ephemeral bridge bearer without a model turn.
        # Keep it in the fixture, not in shell output or the transcript.
        if sid not in self._tokens:
            path = self.root / f"bridge-{sid}"
            try:
                result = self.api("POST", f"/api/sessions/{sid}/tasks", {
                    "action": "execute", "operation": {
                        "operation": "start", "timeout": 3,
                        "command": 'umask 077; printf %s "$WISH_SESSION_TOKEN" > ' + shlex.quote(str(path)),
                    },
                })
                self.assertEqual(result["process"]["exit_code"], 0, result)
                self._tokens[sid] = path.read_text()
                self.assertTrue(self._tokens[sid], "the fixture shell must have a session bearer")
            finally:
                path.unlink(missing_ok=True)
        return self._tokens[sid]

    def _as_session(self, actor, method, path, body, expected):
        status, _, data = self.exchange(method, path, {"Authorization": f"Bearer {self._token(actor)}"}, body)
        self.assertEqual(status, expected, data)
        return json.loads(data) if data else None

    def _spawn(self, actor, name, *, model="test", shell=False, **fields):
        created = self._as_session(actor, "POST", f"/api/sessions/{actor}/peers", {
            "name": name, "provider": "mock", "model": model, "shell": shell, **fields,
        }, 201)
        return self.expand_model_text(actor, created["id"])

    def _detail(self, sid):
        return self.api("GET", f"/api/sessions/{sid}")

    def _assert_relation(self, detail, parent_id, parent_name, *, total=0, running=0, attention=0, descendants=None):
        self.assertEqual(detail["parent_id"], parent_id)
        self.assertEqual(detail["parent_name"], parent_name)
        self.assertEqual(detail["children"], {
            "total": total, "running": running, "attention": attention,
            "descendants": total if descendants is None else descendants,
        })

    def _list(self, endpoint="sessions", **params):
        return self.api("GET", f"/api/{endpoint}?" + urlencode(params))

    @staticmethod
    def _ids(page):
        return [item["session"]["id"] for item in page["items"]]

    def _assert_badges(self, page, sid, *, total, running=0, attention=0):
        [row] = [row for row in page["items"] if row.get("session", {}).get("id") == sid]
        self.assertEqual(row["children"], {"total": total, "running": running, "attention": attention})

    def _assert_pages(self, expected, **params):
        # Empty tail pages must still report the filtered total, and hidden rows must not
        # consume offsets or generate a spurious next page.
        for start in range(len(expected) + 1):
            with self.subTest(params=params, start=start):
                page = self._list(limit=1, start=start, **params)
                self.assertEqual(self._ids(page), expected[start:start + 1])
                self.assertEqual(page["total"], len(expected))
                self.assertEqual(page.get("next"), start + 1 if start + 1 < len(expected) else None)

    def _wait_child_counts(self, sid, *, total, running=0, attention=0):
        # The in-memory operation can finish just before the index publishes the new status.
        expected = {"total": total, "running": running, "attention": attention, "descendants": total}
        deadline = time.monotonic() + 5
        while True:
            counts = self._detail(sid)["children"]
            if counts == expected or time.monotonic() >= deadline:
                self.assertEqual(counts, expected)
                return
            time.sleep(.025)

    def _set_stream(self, sid, enabled):
        config = {**self._detail(sid)["status"]["config"], "stream": enabled, "tools": []}
        self.api("PUT", f"/api/sessions/{sid}/config", config)

    def _input(self, sid, text):
        self.api("POST", f"/api/sessions/{sid}/input", {"text": text}, expected=202)

    def _event(self, stream, kind, sid):
        for _ in range(40):
            event = self.next_frame(stream, kind)
            if event["id"] == sid:
                return event
        self.fail(f"no {kind} event for session {sid}")

    def test_root_all_and_direct_parent_scopes_are_paged_after_filtering(self):
        root = self._create_root("Batch root")
        child = self._spawn(root, "Batch child", shell=True)
        unrelated = self._create_root("Unrelated")
        grandchild = self._spawn(child, "Batch grandchild", shell=True)
        great_grandchild = self._spawn(grandchild, "Batch great-grandchild")
        sibling = self._spawn(root, "Batch sibling", top_level=False)
        top_level = self._spawn(child, "Batch independent", top_level=True)

        self._assert_relation(self._detail(root), None, None, total=2, descendants=4)
        self._assert_relation(self._detail(child), root, "Batch root", total=1, descendants=2)
        self._assert_relation(self._detail(grandchild), child, "Batch child", total=1)
        self._assert_relation(self._detail(great_grandchild), grandchild, "Batch grandchild")
        self._assert_relation(self._detail(sibling), root, "Batch root")
        self._assert_relation(self._detail(unrelated), None, None)
        independent = self._detail(top_level)
        self._assert_relation(independent, None, None)
        self.assertEqual(independent["session"]["created_by"], child)

        for sid, depth in ((root, 0), (child, 1), (grandchild, 2), (great_grandchild, 3), (top_level, 0)):
            self.assertEqual(self._detail(sid)["depth"], depth)

        all_page = self._list(scope="all")
        every = self._ids(all_page)
        self.assertCountEqual(every, [root, child, unrelated, grandchild, great_grandchild, sibling, top_level])
        self.assertEqual(all_page["total"], 7)
        self._assert_badges(all_page, root, total=2)
        self._assert_badges(all_page, child, total=1)
        self._assert_badges(all_page, great_grandchild, total=0)
        self._assert_badges(self._list("conversations"), root, total=2)
        roots = [sid for sid in every if sid in (root, unrelated, top_level)]
        children = [sid for sid in every if sid in (child, sibling)]
        self._assert_pages(every, scope="all")
        self._assert_pages(roots)
        self._assert_pages(roots, scope="root")
        self._assert_pages(children, parent=root)
        self._assert_pages(children, scope="all", parent=root)
        self._assert_pages([grandchild], parent=child)
        self._assert_pages([great_grandchild], parent=grandchild)
        self._assert_pages([], parent=great_grandchild)
        self._assert_pages([child], parent=root, query="Batch child")
        self.assertEqual(self.upstream.requests, [])

    def test_detail_and_storage_tolerate_a_missing_ancestor_but_reject_a_cycle(self):
        root = self._create_root("Root")
        child = self._spawn(root, "Child")
        # Seed a damaged, older catalog while this fixture's disposable daemon is stopped.
        def seed(parent):
            self.stop()
            with contextlib.closing(sqlite3.connect(self.root / "data/management.sqlite")) as db, db:
                db.execute("""UPDATE sessions SET parent_id=?, record=json_set(
                    json_remove(record,'$.status.running_since'),'$.session.parent_id',?) WHERE id=?""",
                           (parent, parent, root))
            self.start()
        seed("absent")
        for sid, parent, depth in ((root, None, 0), (child, root, 1)):
            detail = self._detail(sid)
            self.assertEqual((detail["depth"], detail["parent_id"]), (depth, parent))
            self.assertTrue(detail["warnings"])
            self.assertIsNone(detail["status"].get("running_since"))
        rows = self.api("GET", "/api/storage/sessions")["sessions"]
        self.assertCountEqual([(r["id"], r["parent_id"], r["parent_name"]) for r in rows],
                              [(root, None, None), (child, root, "Root")])
        seed(child)
        error = self.api("GET", f"/api/sessions/{child}", expected=500)
        self.assertEqual(error["error"], {"code":"server.internal", "message":"Internal server error", "details":None})

    def test_conversations_search_and_folder_counts_hide_children_by_default(self):
        folder = self.api("POST", "/api/folders", {"name": "Workspace"}, expected=201)["id"]
        inner = self.api("POST", "/api/folders", {"name": "Nested", "parent": folder}, expected=201)["id"]
        root = self._create_root("Workspace member", folder=folder)
        child = self._spawn(root, "Workspace hidden")
        outside = self._create_root("Workspace outside")

        self.assertEqual(self.listing(), [("folder", folder, False), ("session", outside, False)])
        self.assertEqual(self.listing(folder), [("folder", inner, False), ("session", root, False)])
        browse = self._list("conversations")
        self.assertEqual(browse["items"][0]["folder"]["items"], 2, "count the visible root and nested folder only")
        self.assertEqual(browse["total"], 2)
        self.assertCountEqual(self._ids(self._list("conversations", flat="true")), [root, outside])
        found = self._list("conversations", query="workspace")
        self.assertCountEqual(self._ids(found), [root, outside])
        self.assertEqual(found["total"], 2)
        hidden = self._list("conversations", query="Workspace hidden")
        self.assertEqual((self._ids(hidden), hidden["total"]), ([], 0))
        all_found = self._list("conversations", query="workspace", scope="all")
        self.assertCountEqual(self._ids(all_found), [root, child, outside])
        self.assertEqual(all_found["total"], 3)
        by_id = {item["session"]["id"]: item for item in all_found["items"]}
        self.assertEqual(by_id[root]["parent"], folder)
        self.assertIsNone(by_id[child]["parent"], "only root sessions have a folder placement")
        self.assertEqual(self.api("GET", f"/api/sessions/{child}")["parent_id"], root)

    def test_parent_mutation_validates_json_graph_and_actor(self):
        root = self._create_root("Creator")
        stranger = self._create_root("Other root")
        child = self._spawn(root, "Child", shell=True)
        grandchild = self._spawn(child, "Grandchild")
        endpoint = f"/api/sessions/{child}/parent"
        self.api("POST", endpoint, {}, expected=400)
        self.api("POST", endpoint, {"parent": 123}, expected=400)
        self.api("POST", endpoint, {"parent": None, "actor": root}, expected=400)
        self.api("POST", endpoint, {"parent": None}, auth=False, expected=401)
        self._as_session(stranger, "POST", endpoint, {"parent": None}, 403)
        for sid, parent, status, message in (
            (child, child, 400, "session cannot be its own parent"),
            (root, grandchild, 400, "session parent would create a cycle"),
            (child, "missing-parent", 404, "unknown parent session"),
        ):
            with self.subTest(sid=sid, parent=parent):
                error = self.api("POST", f"/api/sessions/{sid}/parent", {"parent": parent}, expected=status)
                self.assertEqual(error["error"]["message"], message)
        self._assert_relation(self._detail(child), root, "Creator", total=1)
        self._assert_relation(self._detail(root), None, None, total=1, descendants=2)

        detached = self._as_session(root, "POST", endpoint, {"parent": None}, 200)
        self._assert_relation(detached, None, None, total=1)
        self._assert_relation(self._detail(root), None, None)
        self.assertIn(child, self._ids(self._list()))
        attached = self.api("POST", endpoint, {"parent": stranger})
        self._assert_relation(attached, stranger, "Other root", total=1)
        self._assert_relation(self._detail(stranger), None, None, total=1, descendants=2)
        self.assertNotIn(child, self._ids(self._list()))
        # Being the current parent does not grant the unrelated creator's authority.
        self._as_session(stranger, "POST", endpoint, {"parent": None}, 403)
        attached = self._as_session(root, "POST", endpoint, {"parent": root}, 200)
        self._assert_relation(attached, root, "Creator", total=1)
        self._assert_relation(self._detail(root), None, None, total=1, descendants=2)
        self._assert_relation(self._detail(stranger), None, None)
        self._assert_relation(self._detail(grandchild), child, "Child")

    def test_global_sse_changed_and_deleted_identify_the_session_parent(self):
        root = self._create_root("Root")
        child = self._spawn(root, "Child")
        self._assert_relation(self._detail(root), None, None, total=1)
        with self.sse("/api/events") as stream:
            self.next_frame(stream, "snapshot")
            self.api("PATCH", f"/api/sessions/{root}", {"name": "Renamed root"})
            self.assertIsNone(self._event(stream, "session_changed", root)["parent_id"])
            self.api("PATCH", f"/api/sessions/{child}", {"name": "Renamed child"})
            self.assertEqual(self._event(stream, "session_changed", child)["parent_id"], root)
            self._assert_relation(self._detail(child), root, "Renamed root")
            self.api("POST", f"/api/sessions/{child}/parent", {"parent": None})
            self.assertIsNone(self._event(stream, "session_changed", child)["parent_id"])
            self._assert_relation(self._detail(root), None, None)
            self.api("POST", f"/api/sessions/{child}/parent", {"parent": root})
            self.assertEqual(self._event(stream, "session_changed", child)["parent_id"], root)
            self._assert_relation(self._detail(root), None, None, total=1)
            self.api("DELETE", f"/api/sessions/{child}", expected=204)
            self.assertEqual(self._event(stream, "session_deleted", child)["parent_id"], root)
            self._assert_relation(self._detail(root), None, None)
            self.api("DELETE", f"/api/sessions/{root}", expected=204)
            self.assertIsNone(self._event(stream, "session_deleted", root)["parent_id"])

    def test_child_counts_include_running_suspended_and_pending_questions(self):
        root = self._create_root("Root")
        slow = self._spawn(root, "Interrupted child", model="slow")
        asking = self._spawn(root, "Waiting child", model="ask-timeout")
        self._set_stream(slow, True)
        self._set_stream(asking, False)
        self._assert_relation(self._detail(root), None, None, total=2)

        try:
            with self.sse("/api/events") as stream:
                self.next_frame(stream, "snapshot")
                self._input(slow, "Hold the response in the local mock")
                self.assertTrue(self.upstream.partial_sent.wait(5))
                for _ in range(20):
                    event = self._event(stream, "session_changed", slow)
                    if event["status"]["running"]:
                        break
                self.assertTrue(event["status"]["running"])
                self.assertEqual(event["status"]["running_since"], self._detail(slow)["status"]["running_since"])
            self._assert_relation(self._detail(root), None, None, total=2, running=1)
            self._assert_badges(self._list(), root, total=2, running=1)
            status = self.api("GET", "/api/status")
            self.assertEqual(status["counts"]["sessions"], 3)
            self.assertEqual(status["queue"]["active_sessions"], 1)
            prune = self.api("POST", "/api/storage/prune", {"dry_run": True})
            self.assertCountEqual([row["id"] for row in prune["sessions"]], [root, asking])
            self.assertEqual(prune["skipped"], [{"id": slow, "reason": "running"}])
            self.assertTrue(self.api("POST", f"/api/sessions/{slow}/interrupt")["requested"])
            suspended = self.wait_finished(slow)["status"]
            self.assertIsNone(suspended.get("running_since"))
        finally:
            self.upstream.release.set()
        self.assertEqual(suspended["phase"], "Suspended")
        self.assertEqual(suspended["pending_questions"], [])
        self._wait_child_counts(root, total=2, attention=1)

        self._input(asking, "Ask a question and keep it open after timeout")
        finished = self.wait_finished(asking, drain_queue=True, timeout=10)["status"]
        self.assertEqual(finished["last_operation"]["outcome"], "Completed")
        self.assertFalse(finished["running"])
        self.assertNotEqual(finished["phase"], "Suspended")
        [question] = finished["pending_questions"]
        self.assertTrue(question["timed_out"])
        self._wait_child_counts(root, total=2, attention=2)
        self._assert_badges(self._list("conversations"), root, total=2, attention=2)
        prune = self.api("POST", "/api/storage/prune", {"dry_run": True})
        self.assertCountEqual([row["id"] for row in prune["sessions"]], [root, slow, asking])
        self.assertEqual(prune["skipped"], [])

    def test_storage_and_global_usage_include_subagents(self):
        root = self._create_root("Root", model="stats-root")
        child = self._spawn(root, "Hidden child", model="stats-child")
        self._set_stream(child, False)
        for sid in (root, child):
            self._input(sid, "One local mock completion")
            state = self.wait_finished(sid, drain_queue=True)["status"]
            self.assertEqual(state["last_operation"]["outcome"], "Completed")

        storage = self.api("GET", "/api/storage/sessions")["sessions"]
        self.assertEqual([row["id"] for row in storage], self._ids(self._list(scope="all")))
        self.assertCountEqual([(r["id"], r["parent_id"], r["parent_name"]) for r in storage],
                              [(root, None, None), (child, root, "Root")])
        for row in storage:
            self.assertGreaterEqual(row["messages"]["assistant"], 1, row["id"])
        for _ in range(200):
            usage = self.api("GET", "/api/usage")["statistics"]
            if usage["model_attempts"] >= 2:
                break
            time.sleep(.025)
        self.assertEqual(usage["model_attempts"], 2)
        self.assertEqual(usage["totals"]["tokens"]["total_tokens"], 32)
        self.assertCountEqual([(row["provider"], row["model"]) for row in usage["by_provider_model"]],
                              [("mock", "stats-root"), ("mock", "stats-child")])
        child_usage = self.api("GET", f"/api/sessions/{child}/usage")["statistics"]
        self.assertEqual(child_usage["model_attempts"], 1)
        self.assertEqual(self._ids(self._list()), [root])
