"""Structural session archives and safe deletion, on a disposable offline server."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import io
import json
import shlex
import sqlite3
import time
import urllib.error
import urllib.request
import zipfile

from wish_test.server import ServerTestCase


class SubagentArchiveTests(ServerTestCase):
    def request(self, method, path, body=None, *, token="test-secret", content_type="application/json"):
        data = body if isinstance(body, bytes) else None if body is None else json.dumps(body).encode()
        req = self.operator_request(method, path, data=data,
            headers={"Authorization": f"Bearer {token}", "Content-Type": content_type})
        try:
            response = urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=12)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read()
            if response.headers.get_content_type() == "application/json":
                return response.status, json.loads(raw)
            return response.status, raw

    def named(self, name, *, shell=False, message=None):
        body = {"name": name, "provider": "mock", "cwd": str(self.root),
                "tools": {"shell": shell, "sessions": True},
                "config": {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"}}}
        if message:
            body["initial_messages"] = [{"User": {"content": [{"Text": {"text": message}}]}}]
        return self.api("POST", "/api/sessions", body, 201)["session"]["id"]

    def parent(self, sid, parent, expected=200):
        return self.api("POST", f"/api/sessions/{sid}/parent", {"parent": parent}, expected)

    def task(self, sid, **operation):
        return self.api("POST", f"/api/sessions/{sid}/tasks", {"action": "execute", "operation": operation})

    def bearer(self, sid):
        # Only the disposable session's own shell gets a bridge token; don't print it in task output.
        scratch = self.root / "temporary-bearer"
        result = self.task(sid, operation="start", timeout=3,
            command=f'umask 077; printf %s "$WISH_SESSION_TOKEN" > {shlex.quote(str(scratch))}')
        self.assertEqual(result["process"]["exit_code"], 0)
        token = scratch.read_text()
        scratch.unlink()
        self.assertEqual(len(token), 64)
        return token

    def offspring(self, sid, token, name, *, shell=False, top_level=False):
        status, result = self.request("POST", f"/api/sessions/{sid}/peers",
            {"name": name, "model": "test", "shell": shell, "top_level": top_level}, token=token)
        self.assertEqual(status, 201, result)
        self.assertEqual(self.expand_model_text(sid, result["created_by"]), sid)
        if top_level:
            self.assertIsNone(result["parent_id"])
        else:
            self.assertEqual(self.expand_model_text(sid, result["parent_id"]), sid)
        return self.expand_model_text(sid, result["id"])

    def assert_no_releases(self):
        self.assertEqual(self.api("GET", "/api/archives")["items"], [])
        self.assertEqual(list((self.root / "data/archives").glob("*")), [])
        with closing(sqlite3.connect(self.root / "data/management.sqlite")) as db:
            self.assertEqual(db.execute("SELECT id FROM session_releases").fetchall(), [])

    def test_owner_archives_nested_subtree_in_one_verified_zip(self):
        parent = self.named("Parent", message="parent transcript")
        child = self.named("Child", message="child transcript")
        grandchild = self.named("Grandchild", message="grandchild transcript")
        survivor = self.named("Unrelated")
        relationships = {parent: None, child: parent, grandchild: child}
        self.parent(child, parent)
        self.parent(grandchild, child)
        assets = {}
        for sid in relationships:
            data = f"owned file {sid}".encode()
            status, resource = self.request("POST", f"/api/sessions/{sid}/resources", data, content_type="application/octet-stream")
            self.assertEqual(status, 200, resource)
            assets[sid] = (resource["id"], data)

        export = self.api("POST", f"/api/sessions/{parent}/export")
        status, raw = self.request("GET", export["download_url"])
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            self.assertEqual(json.loads(z.read("manifest.json"))["kind"], "session")
            self.assertFalse(any(path.startswith("sessions/") for path in z.namelist()))
        self.api("GET", f"/api/sessions/{child}")

        with self.sse("/api/events") as events:
            self.next_frame(events, "snapshot")
            # Both the dedicated archive endpoint and the archive-on-delete action use the group path.
            archive = self.api("DELETE", f"/api/sessions/{parent}?archive=true")
            archived = self.next_frame(events, "session_archived")
            self.assertEqual((archived["id"], archived["parent_id"], archived["archive"]), (parent, None, archive))
            deleted = [self.next_frame(events, "session_deleted") for _ in relationships]
            self.assertEqual({event["id"]: event["parent_id"] for event in deleted}, relationships)
        self.assertEqual((archive["kind"], archive["session_id"], archive["name"], archive["included_sessions"]),
                         ("session_group", parent, "Parent", 3))
        listed = self.api("GET", f"/api/archives?kind=session_group&session_id={parent}")
        [entry] = listed["items"]
        self.assertEqual(entry.pop("restore"), {"can_preview": True, "reason_code": None})
        self.assertEqual(entry, archive)
        self.assertEqual(self.api("GET", "/api/archives")["total"], 1)
        aid = archive["archive_id"]
        status, raw = self.request("GET", f"/api/archives/{aid}/download")
        self.assertEqual(status, 200)
        self.assertEqual(len(raw), archive["archive_bytes"])
        self.assertEqual(hashlib.sha256(raw).hexdigest(), archive["sha256"])
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            self.assertIsNone(z.testzip())
            tree = json.loads(z.read("sessions.json"))
            self.assertEqual(tree["root"], parent)
            self.assertEqual({row["id"]: row["parent_id"] for row in tree["members"]}, relationships)
            self.assertEqual(json.loads(z.read("manifest.json"))["included_sessions"], 3)
            for sid, text in [(parent, "parent"), (child, "child"), (grandchild, "grandchild")]:
                prefix = f"sessions/{sid}/"
                management = json.loads(z.read(prefix + "management.json"))["session"]
                self.assertEqual((management["id"], management.get("parent_id")), (sid, relationships[sid]))
                self.assertIn(f"{text} transcript".encode(), z.read(prefix + "transcript.md"))
                self.assertIn(f"{text} transcript".encode(), z.read(prefix + "storage/items.jsonl"))
                resource, data = assets[sid]
                self.assertEqual(z.read(prefix + "resources/" + resource), data)
                self.api("GET", f"/api/sessions/{sid}", expected=404)
                self.assertFalse((self.root / "data/resources" / sid).exists())
        self.api("GET", f"/api/sessions/{survivor}")
        self.api("DELETE", f"/api/archives/{aid}", expected=204)
        self.assertEqual(self.upstream.requests, [])

    def test_hard_delete_and_folder_release_never_leave_dangling_children(self):
        root, leaf = self.named("Root"), self.named("Leaf")
        self.parent(leaf, root)
        error = self.api("DELETE", f"/api/sessions/{root}", expected=409)
        self.assertEqual(error["error"]["message"], "session has subagents; archive the group instead")
        batch = self.api("POST", "/api/sessions/batch-delete", {"ids": [root]})
        self.assertEqual(batch["succeeded"], [])
        self.assertEqual([(item["id"], item["status"]) for item in batch["failed"]], [(root, 409)])
        folder = self.api("POST", "/api/folders", {"name": "Session folder"}, 201)["id"]
        self.api("POST", "/api/conversations/move", {"ids": [root], "folder": folder}, 204)
        for method, suffix in [("DELETE", ""), ("POST", "/archive")]:
            denied = self.api(method, f"/api/folders/{folder}{suffix}", expected=409)
            self.assertIn("subagents outside the folder", denied["error"]["message"])
            self.api("GET", f"/api/sessions/{leaf}")
        self.assert_no_releases()
        self.api("POST", "/api/conversations/move", {"ids": [leaf], "folder": folder}, 400)
        self.parent(leaf, None)
        self.api("POST", "/api/conversations/move", {"ids": [leaf], "folder": folder}, 204)
        # A folder can archive both sessions once they are independent roots.
        with self.sse("/api/events") as events:
            self.next_frame(events, "snapshot")
            archived = self.api("POST", f"/api/folders/{folder}/archive")
            self.assertCountEqual(archived["session_ids"], [root, leaf])
            self.assertEqual(archived["archive"]["kind"], "folder")
            deleted = [self.next_frame(events, "session_deleted") for _ in range(2)]
            self.assertEqual({event["id"]: event["parent_id"] for event in deleted}, {root: None, leaf: None})
        self.assertEqual(self.api("GET", "/api/folders"), [])
        self.api("GET", f"/api/sessions/{root}", expected=404)
        self.api("GET", f"/api/sessions/{leaf}", expected=404)

    def test_solo_archive_and_delete_keep_former_parent_in_sse(self):
        parent, archived, deleted = [self.named(name) for name in ("Parent", "Archived", "Deleted")]
        self.parent(archived, parent)
        self.parent(deleted, parent)
        with self.sse("/api/events") as events:
            self.next_frame(events, "snapshot")
            result = self.api("POST", f"/api/sessions/{archived}/archive")
            self.assertEqual(result["kind"], "session")
            archive_event = self.next_frame(events, "session_archived")
            self.assertEqual((archive_event["id"], archive_event["parent_id"]), (archived, parent))
            delete_event = self.next_frame(events, "session_deleted")
            self.assertEqual((delete_event["id"], delete_event["parent_id"]), (archived, parent))
            self.api("DELETE", f"/api/sessions/{deleted}", expected=204)
            delete_event = self.next_frame(events, "session_deleted")
            self.assertEqual((delete_event["id"], delete_event["parent_id"]), (deleted, parent))
        self.api("GET", f"/api/sessions/{parent}")

    def test_bridge_requires_root_and_every_foreign_branch_to_be_managed(self):
        actor = self.named("Actor", shell=True)
        token = self.bearer(actor)
        managed = self.offspring(actor, token, "Managed", shell=True)
        nested = self.offspring(managed, self.bearer(managed), "Nested")
        moved = self.offspring(actor, token, "Independently managed", top_level=True)
        self.parent(moved, managed)
        foreign = self.named("Mounted foreign parent", shell=True)
        foreign_child = self.offspring(foreign, self.bearer(foreign), "Foreign child")
        self.parent(foreign, managed)
        path = f"/api/sessions/{managed}/archive"
        status, refused = self.request("POST", path, token=token)
        self.assertEqual(status, 403, refused)
        self.assertCountEqual(refused["error"]["details"]["refused_ids"], [foreign, foreign_child])
        status, refused = self.request("POST", f"/api/sessions/{actor}/peers/{foreign}/archive", token=token)
        self.assertEqual(status, 403, refused)
        self.assertEqual(refused["error"]["details"]["refused_ids"], [foreign])
        status, refused = self.request("POST", f"/api/sessions/{actor}/peers/{nested}/archive", token=token)
        self.assertEqual(status, 403, refused)  # Not independently managed outside its owning branch.
        self.assert_no_releases()

        self.parent(foreign, None)
        with self.sse("/api/events") as events:
            self.next_frame(events, "snapshot")
            status, archived = self.request("POST", f"/api/sessions/{actor}/peers/{managed}/archive", token=token)
            self.assertEqual(status, 200, archived)
            event = self.next_frame(events, "session_archived")
            self.assertEqual((event["id"], event["parent_id"]), (managed, actor))
        self.assertEqual((archived["kind"], self.expand_model_text(actor, archived["session_id"]),
                          archived["included_sessions"]), ("session_group", managed, 3))
        for sid in [nested, moved, managed]:
            self.api("GET", f"/api/sessions/{sid}", expected=404)
        for sid in [actor, foreign, foreign_child]:
            self.api("GET", f"/api/sessions/{sid}")
        # The standard route allows an idle actor to manage itself; the traced peer action does not.
        status, denied = self.request("POST", f"/api/sessions/{actor}/peers/{actor}/archive", token=token)
        self.assertEqual(status, 403, denied)
        status, solo = self.request("POST", f"/api/sessions/{actor}/archive", token=token)
        self.assertEqual(status, 200, solo)
        self.assertEqual((solo["kind"], solo["session_id"]), ("session", actor))
        self.assertEqual(self.upstream.requests, [])

    def test_active_child_or_failed_commit_preserves_entire_group(self):
        parent = self.named("Parent")
        child = self.named("Child", shell=True)
        self.parent(child, parent)
        tasks_path = f"/api/sessions/{child}/tasks"
        # Keep the HTTP shell invocation in the foreground on a separate thread. A detached
        # invocation wakes a model run when it ends, which would race the injected SQL failure.
        with ThreadPoolExecutor(max_workers=1) as pool:
            command = pool.submit(self.request, "POST", tasks_path, {"action": "execute",
                "operation": {"operation": "start", "command": "exec sleep 30", "timeout": 10}})
            deadline = time.monotonic() + 5
            while True:
                live = self.api("GET", tasks_path)["tasks"]
                if live and live[0]["process"]["status"] == "running":
                    break
                if command.done() or time.monotonic() >= deadline:
                    self.fail("foreground shell task did not start")
                time.sleep(.025)
            try:
                denied = self.api("POST", f"/api/sessions/{parent}/archive", expected=409)
                self.assertIn(child, denied["error"]["message"])
                self.assertIn("wait for running tools before archiving", denied["error"]["message"])
                self.assert_no_releases()
            finally:
                stopped = self.task(child, operation="kill", execution_id=live[0]["task_id"], mode="force")
                self.assertEqual(stopped["process"]["status"], "killed")
            status, stopped = command.result(timeout=5)
            self.assertEqual(status, 200, stopped)
            self.assertEqual(stopped["process"]["status"], "killed")
        self.wait_finished(child, drain_queue=True)
        # A fault after deleting the first row rolls back the shared catalog row and all journals.
        with closing(sqlite3.connect(self.root / "data/management.sqlite")) as db:
            db.execute(f"""CREATE TRIGGER fail_release BEFORE DELETE ON sessions WHEN OLD.id='{max(parent, child)}'
                BEGIN SELECT RAISE(ABORT, 'fixture commit failure'); END""")
            error = self.api("POST", f"/api/sessions/{parent}/archive", expected=500)
            self.assertEqual(error["error"], {"code": "server.internal", "message": "Internal server error", "details": None})
            self.assert_no_releases()
            self.api("GET", f"/api/sessions/{parent}")
            self.api("GET", f"/api/sessions/{child}")
            db.execute("DROP TRIGGER fail_release")
        manifest = self.api("POST", f"/api/sessions/{parent}/archive")
        self.assertEqual(manifest["included_sessions"], 2)
        self.assertEqual(self.upstream.requests, [])

    def test_new_attachment_and_reparent_during_pack_invalidate_both_snapshots(self):
        parent, child, grandchild = [self.named(name) for name in ("Parent", "Child", "Grandchild")]
        archives = self.root / "data/archives"
        path = f"/api/sessions/{parent}/archive"

        def race(sid, attach_to):
            # WAL permits archive reads while the test holds SQLite's write reservation. Wait for
            # the verified ZIP (not just temp creation), then change the authoritative relationship
            # before allowing the archive transaction to acquire its own write reservation.
            with closing(sqlite3.connect(self.root / "data/management.sqlite", isolation_level=None)) as db, ThreadPoolExecutor(max_workers=1) as pool:
                db.execute("BEGIN IMMEDIATE")
                pending = pool.submit(self.request, "POST", path)
                try:
                    deadline = time.monotonic() + 4
                    while not list(archives.glob("*.zip")):
                        if pending.done():
                            self.fail(f"archive did not reach commit: {pending.result()}")
                        if time.monotonic() >= deadline:
                            self.fail("archive did not publish its verified ZIP before the commit barrier")
                        time.sleep(.005)
                    db.execute("UPDATE sessions SET parent_id=?,record=json_set(record,'$.session.parent_id',?) WHERE id=?",
                        (attach_to, attach_to, sid))
                    db.commit()
                finally:
                    if db.in_transaction:
                        db.rollback()
                status, error = pending.result(timeout=10)
                self.assertEqual(status, 409, error)
                self.assertIn("subagents changed", error["error"]["message"])
            self.assert_no_releases()

        race(child, parent)   # Initially solo; a child appears during packing.
        self.parent(grandchild, child)
        race(grandchild, parent)   # Same IDs in the group, but the parent edge is different.
        archive = self.api("POST", path)
        self.assertEqual(archive["included_sessions"], 3)
        late = self.named("Late mount")
        self.parent(late, parent, expected=404)
        self.assertIsNone(self.api("GET", f"/api/sessions/{late}")["parent_id"])

    def test_group_recovery_checks_shared_zip_before_detaching_any_member(self):
        root, leaf = self.named("Root"), self.named("Leaf")
        self.parent(leaf, root)
        aid = self.api("POST", f"/api/sessions/{root}/archive")["archive_id"]
        self.stop()
        data = self.root / "data"
        with closing(sqlite3.connect(data / "management.sqlite")) as db, db:
            for sid in [root, leaf]:
                directory = data / "resources" / sid
                directory.mkdir(parents=True)
                (directory / "recover").write_text("retained source")
                db.execute("INSERT INTO session_releases(id,pending) VALUES(?,?)",
                           (sid, json.dumps({"archive_id": aid, "temp_dir": None})))
        package = data / "archives" / f"{aid}.zip"
        original = package.read_bytes()
        package.write_bytes(b"corrupt")
        self.start()
        for sid in [root, leaf]:
            self.assertTrue((data / "resources" / sid / "recover").is_file())
        self.api("DELETE", f"/api/archives/{aid}", expected=409)
        self.stop()
        package.write_bytes(original)
        self.start()
        for sid in [root, leaf]:
            self.assertFalse((data / "resources" / sid).exists())
            self.api("GET", f"/api/sessions/{sid}", expected=404)
        self.api("DELETE", f"/api/archives/{aid}", expected=204)
