"""Operator restoration against real, isolated servers and the native archive writer.

Set WISH_RESTORE_BIN to a pinned normal binary, WISH_RESTORE_FAULT_BIN to a build with
`--features restore-test-faults`, and WISH_RESTORE_LEGACY_BIN to a genuine 6a2aeb4 build
for the optional legacy/fault lifecycle cases. All upstream traffic is loopback mock only.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import http.client
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import Request, ProxyHandler, build_opener
import uuid
import zipfile

from wish_test.server import ServerTestCase, paired_operator

FAULT = os.environ.get("WISH_RESTORE_FAULT_BIN")
LEGACY = os.environ.get("WISH_RESTORE_LEGACY_BIN")


class RestoreTests(ServerTestCase):
    @classmethod
    def setUpClass(cls):
        if binary := os.environ.get("WISH_RESTORE_BIN"):
            cls.binary = Path(binary)
        else:
            super().setUpClass()

    def session_path(self, sid):
        return f"/api/sessions/{sid}"

    def folder(self, name, parent=None):
        return self.api("POST", "/api/folders", {"name": name, "parent": parent}, 201)["id"]

    def archive(self, sid):
        value = self.api("POST", self.session_path(sid) + "/archive")
        return self.archive_path(value)

    def archive_path(self, value):
        return f'/api/archives/{value["archive_id"]}'

    def preview(self, path):
        value = self.api("GET", path + "/restore-preview")
        return value, {"request_id": str(uuid.uuid4()), "preview_token": value["preview_token"]}

    def zip_path(self, path):
        return self.root / "data/archives" / (path.rsplit("/", 1)[-1] + ".zip")

    def raw_http(self, path, method="GET", data=None, auth=True, content_type="application/json"):
        path, headers = paired_operator(path, {"Content-Type": content_type,
                                               **({"Authorization": "Bearer test-secret"} if auth else {})})
        req = Request(f"http://127.0.0.1:{self.port}{path}", method=method, data=data, headers=headers)
        try:
            return build_opener(ProxyHandler({})).open(req, timeout=8)
        except HTTPError as response:
            return response

    def upload(self, session, payload):
        with self.raw_http(session + "/resources", "POST", payload,
                           content_type="application/octet-stream") as res:
            self.assertIn(res.status, (200, 201))
            return json.load(res)["id"]

    def error(self, code, method, path, body=None, status=409):
        result = self.api(method, path, body, expected=status)
        self.assertEqual(result["error"]["code"], code, result)
        return result

    def assert_consumed(self, path, request, grant):
        self.api("GET", path, expected=404)
        self.api("DELETE", path, expected=404)
        for url, auth in [(path + "/download", True), (grant, False)]:
            with self.raw_http(url, auth=auth) as response:
                self.assertEqual(response.status, 404)
        self.assertNotIn(path.rsplit("/", 1)[-1],
                         [row["archive_id"] for row in self.api("GET", "/api/archives")["items"]])
        self.error("archive.already_restored", "POST", path + "/restore",
                   {**request, "request_id": str(uuid.uuid4())})
        receipt = self.api("GET", "/api/archive-restores/" + request["request_id"])
        self.assertEqual(receipt["state"], "restored")
        self.assertEqual(self.api("POST", path + "/restore", request), receipt)
        self.error("archive.restore_request_conflict", "POST", path + "/restore",
                   {**request, "preview_token": "changed"})
        return receipt

    def test_native_solo_queue_history_attachment_and_consumption(self):
        sid = self.create(shell=True)
        session = self.session_path(sid)
        request_id = str(uuid.uuid4())
        self.api("POST", session + "/input", {"text": "old delivered", "request_id": request_id}, 202)
        self.wait_finished(sid, drain_queue=True)
        self.api("POST", session + "/messages", {
            "User": {"content": [{"Text": {"text": "old pending never delivered"}}]}
        }, 201)
        payload = b"saved owned attachment from the original session"
        resource = self.upload(session, payload)
        external = self.root / "previous-files"
        external.mkdir()
        (external / "canary.txt").write_text("external original")
        lf = self.api("POST", session + "/library/folders/link", {"path": str(external)})["id"]
        path = self.archive(sid)
        (external / "canary.txt").write_text("new host content must not be read")
        grant = self.api("POST", path + "/download-grant")["download_url"]
        self.assertEqual(self.api("GET", path)["restore"], {"can_preview": True, "reason_code": None})
        self.api("GET", path + "/restore-preview", expected=401, auth=False)
        self.api("GET", path + "/restore-preview?" + grant.split("?", 1)[1], expected=401, auth=False)
        before = self.zip_path(path).read_bytes()
        preview, request = self.preview(path)
        self.assertEqual(self.zip_path(path).read_bytes(), before)
        self.assertFalse((self.root / "data/resources" / sid).exists())
        self.assertEqual(preview["root"], {"kind": "session", "id": sid})
        self.assertIn({"code": "archive.pending_inputs_inactive", "count": 1}, preview["warnings"])
        self.assertIn({"code": "archive.external_links_inactive", "count": 1}, preview["warnings"])
        self.assertNotIn(str(external), json.dumps(preview))
        self.api("POST", path + "/restore", {**request, "target_path": "/not-admitted"}, expected=400)
        self.api("POST", path + "/restore", request, expected=401, auth=False)
        events = self.sse("/api/events")
        self.next_frame(events, "snapshot")
        done = self.api("POST", path + "/restore", request)
        self.assertEqual(done["result"]["warnings"], preview["warnings"])
        restored = self.next_frame(events, "archive_restored")
        self.assertEqual(restored["request_id"], request["request_id"])
        self.assertEqual(restored["session_ids"], [sid])
        self.next_frame(events, "list_changed")
        events.close()
        self.api("GET", "/api/archive-restores/" + request["request_id"], expected=401, auth=False)
        self.assert_consumed(path, request, grant)
        self.assertFalse(self.zip_path(path).exists())
        first = self.api("GET", session)
        self.assertFalse(first["session"]["tools"]["shell"])
        self.assertNotEqual(first["session"]["cwd"], str(self.root))
        self.assertEqual(first["status"]["queue_count"], 0)
        self.assertEqual(first["status"]["config"]["model"], "test")
        self.assertEqual(len(self.upstream.requests), 1)
        with self.raw_http(session + "/resources/" + resource) as res:
            self.assertEqual(res.read(), payload)
        self.api("GET", session + f"/library/folders/{lf}/children", expected=404)
        self.stop(); self.start()
        self.assert_consumed(path, request, grant)
        self.assertEqual(self.api("GET", session)["status"]["queue_count"], 0)
        self.assertEqual(len(self.upstream.requests), 1)
        # Same old input key is now a deliberate fresh request. It is not a receipt replay.
        self.api("POST", session + "/input", {"text": "new deliberate input", "request_id": request_id}, 202)
        self.wait_finished(sid, drain_queue=True)
        self.assertEqual(len(self.upstream.requests), 2)
        self.assertNotIn("old pending never delivered", json.dumps(self.upstream.requests[-1]))
        self.assertIn("new deliberate input", json.dumps(self.upstream.requests[-1]))
        self.assertIn("old pending never delivered", json.dumps(self.api("GET", session + "/history")))
        # Native writer includes both incarnations of the input receipt. Another archive ID can
        # restore again; replay on the consumed first archive still doesn't rebuild anything.
        second = self.archive(sid)
        self.assertNotEqual(second, path)
        _, next_request = self.preview(second)
        self.api("POST", second + "/restore", next_request)
        self.assertEqual(len(self.upstream.requests), 2)
        self.assertEqual(self.api("GET", session)["status"]["queue_count"], 0)
        self.assertEqual(self.api("POST", path + "/restore", request)["result"], done["result"])

    def test_cold_shell_registry_link_and_unavailable_provider_stay_inert(self):
        previous = self.root / "untrusted-prior-workspace"
        previous.mkdir()
        linked = previous / "secret-canary.txt"
        linked.write_text("never use this external source")
        sid = self.api("POST", "/api/sessions", {
            "provider": "mock", "cwd": str(previous), "tools": {"shell": True},
            "config": {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"}},
        }, 201)["session"]["id"]
        session = self.session_path(sid)
        link_id = self.api("POST", session + "/library/link", {"path": str(linked)})["resource"]["id"]
        self.api("PUT", session + "/shell", {"env": {"RESTORE_SECRET_CANARY": "not-in-zip"}})
        # `read` exits when the killed server closes its stdin pipe, leaving no stray command,
        # but the dead supervisor cannot mark the original record as terminal.
        start = self.api("POST", session + "/tasks", {"action": "execute", "operation": {
            "operation": "start", "command": "printf archived-output; read -r line",
            "interactive": True, "timeout": 0,
        }})
        task_id = start["execution_id"]
        self.assertEqual(start["process"]["status"], "running")
        output = self.api("POST", session + "/tasks", {"action": "execute", "operation": {
            "operation": "poll", "execution_id": task_id, "wait_ms": 3000,
        }})
        self.assertIn("archived-output", output["text"])
        self.process.kill(); self.process.wait(timeout=5)
        self.start()
        path = self.archive_path(self.api("DELETE", session + "?archive=true"))
        with zipfile.ZipFile(self.zip_path(path)) as archived:
            record = json.loads(archived.read("management.json"))
            self.assertNotIn("not-in-zip", json.dumps(record))
            runtime = json.loads(archived.read(f"shell/{task_id}/task.json"))
            self.assertEqual(runtime["process"]["status"], "running")
        # A local provider setting edit changes a warning and invalidates the first plan.
        _, old = self.preview(path)
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["mock"]["enabled"] = False
        self.api("PUT", "/api/config", settings)
        self.error("archive.restore_preview_stale", "POST", path + "/restore", old)
        preview, request = self.preview(path)
        self.assertEqual({w["code"]: w["count"] for w in preview["warnings"]}, {
            "archive.external_links_inactive": 1,
            "archive.pending_inputs_inactive": 1,  # Original env/catalog notice, never delivered.
            "archive.provider_unavailable": 1,
            "archive.shell_env_redacted": 1,
            "archive.unfinished_work_inactive": 1,
            "archive.workdir_not_reused": 1,
        })
        for secret in (str(previous), "RESTORE_SECRET_CANARY", "archived-output", "mock"):
            self.assertNotIn(secret, json.dumps(preview))
        result = self.api("POST", path + "/restore", request)
        self.assertEqual(result["result"]["warnings"], preview["warnings"])
        capture = self.root / "data/shell" / sid / ".archive-captures" / task_id
        self.assertEqual(json.loads((capture / "task.json").read_text())["task_id"], task_id)
        self.assertEqual((capture / "output.log").read_bytes(), b"archived-output")
        for after_restart in (False, True):
            if after_restart:
                self.stop(); self.start()
            restored = self.api("GET", session)
            self.assertEqual(restored["session"]["provider"], "mock")
            self.assertNotEqual(restored["session"]["cwd"], str(previous))
            self.assertNotIn("shell_command", restored["session"])
            self.assertEqual(self.api("GET", session + "/tasks")["tasks"], [])
            self.api("GET", session + "/resources/" + link_id, expected=404)
            self.error("session.provider_unavailable", "POST", session + "/input", {"text": "explicit new input"})
            self.assertEqual(self.api("GET", session)["status"]["queue_count"], 0)
        self.assertEqual(self.upstream.requests, [])
        self.assertEqual(linked.read_text(), "never use this external source")

    def test_group_missing_folder_stale_then_explicit_and_conflicts(self):
        outside = self.folder("outside")
        kept = self.folder("keep")
        root, first, second = [self.create() for _ in range(3)]
        for sid in (first, second):
            self.api("POST", self.session_path(sid) + "/parent", {"parent": root})
        self.api("POST", "/api/conversations/move", {"ids": [root], "folder": outside}, 204)
        self.api("POST", "/api/conversations/move", {"ids": [second], "folder": kept}, 400)
        path = self.archive(root)
        _, old = self.preview(path)
        self.api("DELETE", f"/api/folders/{outside}")
        self.error("archive.restore_preview_stale", "POST", path + "/restore", old)
        preview, request = self.preview(path)
        self.assertEqual(preview["kind"], "session_group")
        self.assertTrue(preview["requires_top_level_confirmation"])
        self.assertIn({"code": "archive.parent_folder_missing", "count": 1}, preview["warnings"])
        self.error("archive.restore_confirmation_required", "POST", path + "/restore", request)
        residual = self.root / "data/shell" / first
        residual.mkdir(parents=True)
        (residual / "sentinel").write_text("do not clobber")
        self.error("archive.restore_conflict", "GET", path + "/restore-preview")
        self.error("archive.restore_conflict", "POST", path + "/restore", {**request, "confirm_top_level": True})
        self.assertEqual((residual / "sentinel").read_text(), "do not clobber")
        (residual / "sentinel").unlink(); residual.rmdir()
        response = self.api("POST", path + "/restore", {**request, "confirm_top_level": True})
        self.assertEqual(response["result"]["session_count"], 3)
        with closing(sqlite3.connect(self.root / "data/management.sqlite")) as db, db:
            records = dict((sid, (folder, parent)) for sid, folder, parent in db.execute("SELECT id,folder,parent_id FROM sessions"))
        self.assertEqual(records, {root:(None,None),first:(None,root),second:(None,root)})

    def test_missing_session_parent_is_not_downgraded_and_empty_folder(self):
        parent, child = self.create(), self.create()
        p, c = self.session_path(parent), self.session_path(child)
        self.api("POST", c + "/parent", {"parent": parent})
        path = self.archive(child)
        self.api("DELETE", p, expected=204)
        self.error("archive.restore_relationship_conflict", "GET", path + "/restore-preview")
        self.assertTrue(self.zip_path(path).is_file())
        root = self.folder("empty")
        sub = self.folder("nested", root)
        path = self.archive_path(self.api("POST", f"/api/folders/{root}/archive")["archive"])
        preview, request = self.preview(path)
        self.assertEqual((preview["session_count"], preview["folder_count"]), (0, 2))
        self.api("POST", path + "/restore", request)
        folders = {r["id"]: r["parent"] for r in self.api("GET", "/api/folders")}
        self.assertEqual(folders, {root: None, sub: root})

    def test_oversized_native_zip_directory_is_rejected_without_receipt(self):
        sid = self.create()
        path = self.archive(sid)
        _, request = self.preview(path)
        saved = self.zip_path(path).read_bytes()
        self.assertEqual(saved[-22:-18], b"PK\x05\x06")
        oversized = (32_769).to_bytes(2, "little")
        modified = saved[:-14] + oversized * 2 + saved[-10:]
        self.zip_path(path).write_bytes(modified)
        with closing(sqlite3.connect(self.root / "data/management.sqlite")) as db, db:
            db.execute("UPDATE archives SET manifest=json_set(manifest,'$.sha256',?) WHERE id=?",
                       (hashlib.sha256(modified).hexdigest(), path.rsplit("/", 1)[-1]))
        self.assertTrue(self.api("GET", path)["restore"]["can_preview"])
        self.error("archive.restore_too_large", "GET", path + "/restore-preview", status=413)
        self.error("archive.restore_too_large", "POST", path + "/restore", request, status=413)
        self.api("GET", "/api/archive-restores/" + request["request_id"], expected=404)
        self.assertEqual(self.zip_path(path).read_bytes(), modified)
        self.api("GET", self.session_path(sid), expected=404)

    def rewrite(self, path, transform):
        """Keep catalog digest truthful so validation reaches the relevant malformed records."""
        zip_path = self.zip_path(path)
        with zipfile.ZipFile(zip_path) as saved:
            files = [(part, saved.read(part)) for part in saved.infolist()]
        altered = io.BytesIO()
        with zipfile.ZipFile(altered, "w", zipfile.ZIP_DEFLATED) as out:
            for info, bytes_ in transform(files):
                out.writestr(info, bytes_)
        raw = altered.getvalue()
        zip_path.write_bytes(raw)
        with closing(sqlite3.connect(self.root / "data/management.sqlite")) as db, db:
            db.execute("UPDATE archives SET bytes=?,manifest=json_set(manifest,'$.archive_bytes',?,'$.sha256',?) WHERE id=?",
                       (len(raw), len(raw), hashlib.sha256(raw).hexdigest(), path.rsplit("/", 1)[-1]))

    def test_hash_missing_owned_and_unsafe_entries_fail_without_consuming(self):
        for corruption in ("hash", "missing", "unsafe", "missing-row"):
            with self.subTest(corruption=corruption):
                sid = self.create()
                resource = self.upload(self.session_path(sid), b"owned required resource")
                path = self.archive(sid)
                if corruption == "hash":
                    with self.zip_path(path).open("ab") as zip_:
                        zip_.write(b"unexpected bytes")
                elif corruption == "missing":
                    self.rewrite(path, lambda files: [(part,data) for part,data in files if part.filename != f"resources/{resource}"])
                elif corruption == "unsafe":
                    self.rewrite(path, lambda files: files + [(zipfile.ZipInfo("../outside"), b"touch forbidden")])
                elif corruption == "missing-row":
                    self.rewrite(path, lambda files: [(part, b"\n".join(data.splitlines()[:-1]) + b"\n" if part.filename == "storage/items.jsonl" else data) for part,data in files])
                self.assertTrue(self.api("GET", path)["restore"]["can_preview"])
                self.error("archive.restore_invalid", "GET", path + "/restore-preview", status=422)
                self.assertTrue(self.zip_path(path).exists())
                self.api("GET", self.session_path(sid), expected=404)
        export = self.api("POST", self.session_path(self.create()) + "/export")
        self.error("archive.restore_not_supported", "GET", f'/api/archives/{export["export_id"]}/restore-preview', status=422)

    @unittest.skipUnless(FAULT, "opt in with WISH_RESTORE_FAULT_BIN")
    def test_crash_boundaries_restart_no_orphan_resurrection(self):
        for point in ("staged", "installed_one", "before_publish", "published", "zip_renamed", "zip_unlinked"):
            with self.subTest(point=point):
                self.stop(); self.binary = Path(FAULT); self.start({"WISH_RESTORE_TEST_FAULT": point})
                root = self.folder(point)
                sid = self.create()
                session = self.session_path(sid)
                resource = self.upload(session, point.encode())
                self.api("POST", "/api/conversations/move", {"ids": [sid], "folder": root}, 204)
                path = self.archive_path(self.api("POST", f"/api/folders/{root}/archive")["archive"])
                original = self.zip_path(path).read_bytes()
                grant = self.api("POST", path + "/download-grant")["download_url"]
                _, request = self.preview(path)
                try:
                    self.api("POST", path + "/restore", request)
                except (OSError, URLError):
                    pass  # The request reached the injected boundary but lost its response.
                self.assertEqual(self.process.wait(timeout=8), 91)
                if point == "zip_renamed":
                    # Exercise the precise legacy orphan-reindex path in addition to the private
                    # name. A copy of the exact same ZIP must never become an archive again.
                    self.zip_path(path).write_bytes(original)
                    self.zip_path(path).with_suffix(".removing").write_bytes(original)
                self.start()
                status = self.api("GET", "/api/archive-restores/" + request["request_id"])
                if point in ("staged", "installed_one", "before_publish"):
                    self.assertEqual(status["state"], "failed")
                    self.assertEqual(status["error"]["code"], "archive.restore_interrupted")
                    self.assertEqual(self.zip_path(path).read_bytes(), original)
                    self.assertEqual(self.api("POST", path + "/restore", request), status)
                    self.api("GET", session, expected=404)
                    self.assertFalse((self.root / "data/resources" / sid).exists())
                    _, fresh = self.preview(path)
                    self.api("POST", path + "/restore", fresh)
                else:
                    self.assertEqual(status["cleanup"], "complete")
                    self.assert_consumed(path, request, grant)
                self.assertFalse(self.zip_path(path).exists())
                self.api("GET", session)
                with self.raw_http(session + "/resources/" + resource) as response:
                    self.assertEqual(response.read(), point.encode())

    @unittest.skipUnless(FAULT, "opt in with WISH_RESTORE_FAULT_BIN")
    def test_concurrent_keys_delete_and_postcommit_cleanup_only(self):
        self.stop(); self.binary = Path(FAULT)
        gate = self.root / "release"
        self.start({"WISH_RESTORE_TEST_FAULT": "hold_staged", "WISH_RESTORE_TEST_GATE": str(gate)})
        sid = self.create()
        path = self.archive(sid)
        _, request = self.preview(path)
        lookup = "/api/archive-restores/" + request["request_id"]
        try:
            self.assertEqual(self.api("POST", path + "/restore", request, expected=202)["state"], "in_progress")
            self.assertTrue(gate.with_suffix(".ready").is_file())
            self.assertEqual(self.api("GET", lookup)["state"], "in_progress")
            self.assertEqual(self.api("POST", path + "/restore", request, expected=202)["state"], "in_progress")
            self.error("archive.restore_in_progress", "POST", path + "/restore", {**request, "request_id": str(uuid.uuid4())})
            self.error("archive.restore_in_progress", "DELETE", path)
            self.assertNotIn(sid, json.dumps(self.api("GET", "/api/conversations")))
            self.assertTrue(self.zip_path(path).exists())
        finally:
            gate.touch()
        for _ in range(140):
            if self.api("GET", lookup)["state"] == "restored": break
            time.sleep(.02)
        else:
            self.fail("restore did not publish")
        self.stop(); self.start({"WISH_RESTORE_TEST_FAULT": "cleanup_fail"})
        sid = self.create()
        path = self.archive(sid)
        grant = self.api("POST", path + "/download-grant")["download_url"]
        _, request = self.preview(path)
        result = self.api("POST", path + "/restore", request)
        self.assertEqual((result["state"], result["cleanup"]), ("restored", "pending"))
        self.assertTrue(self.zip_path(path).exists())
        self.assert_consumed(path, request, grant)
        self.stop(); self.start()
        self.assertEqual(self.assert_consumed(path, request, grant)["cleanup"], "complete")
        self.assertFalse(self.zip_path(path).exists())

    @unittest.skipUnless(LEGACY, "opt in with a genuine format-15 WISH_RESTORE_LEGACY_BIN")
    def test_genuine_legacy_v1_sparse_positions_and_attachment(self):
        current = self.binary
        self.stop()
        shutil.rmtree(self.root / "data")  # The fixture's initial current data dir is disposable.
        self.binary = Path(LEGACY)
        self.start()
        sid = self.create()
        session = self.session_path(sid)
        self.api("POST", session + "/input", {"text": "released historical position"}, 202)
        self.wait_finished(sid, drain_queue=True)
        self.api("POST", session + "/context/clear")
        self.api("POST", "/api/storage/prune", {"sessions": [sid]})
        payload = b"legacy binary uploaded these bytes"
        resource = self.upload(session, payload)
        self.api("POST", session + "/input", {"text":"legacy owned attachment", "attachments":[{"id":resource,"kind":"file","name":"legacy.txt"}]}, 202)
        self.wait_finished(sid, drain_queue=True)
        # A genuine process crash leaves a CallingModel header; archive it cold without opening
        # the live session, so the previous binary does not settle it before packaging.
        interrupted_sid=self.create(model="slow",stream=True)
        interrupted=self.session_path(interrupted_sid)
        self.api("POST", interrupted+"/input", {"text":"interrupted old turn"}, 202)
        self.assertTrue(self.upstream.partial_sent.wait(5))
        self.api("POST", interrupted+"/messages", {"User":{"content":[{"Text":{"text":"legacy pending"}}]}}, 201)
        self.process.kill(); self.process.wait(timeout=5)
        self.upstream.release.set()
        self.start()
        interrupted_path=self.archive_path(self.api("DELETE", interrupted+"?archive=true"))
        with zipfile.ZipFile(self.zip_path(interrupted_path)) as old:
            self.assertIn(b'"CallingModel"',old.read("storage/objects.jsonl"))
        path = self.archive_path(self.api("DELETE", session + "?archive=true"))
        with zipfile.ZipFile(self.zip_path(path)) as old:
            self.assertEqual(json.loads(old.read("manifest.json"))["format_version"], 15)
            rows = [json.loads(line) for line in old.read("storage/items.jsonl").splitlines()]
            positions = [(row["list"], row["position"]) for row in rows if row.get("released")]
            self.assertTrue(positions)
            self.assertEqual(old.read("resources/" + resource), payload)
            self.assertIn(b"legacy.txt",old.read("storage/items.jsonl"))
        self.stop(); self.binary = current; self.start()
        interrupted_preview, interrupted_request=self.preview(interrupted_path)
        self.assertIn({"code":"archive.unfinished_work_inactive","count":1},interrupted_preview["warnings"])
        self.assertIn({"code":"archive.pending_inputs_inactive","count":1},interrupted_preview["warnings"])
        self.api("POST",interrupted_path+"/restore",interrupted_request)
        status=self.api("GET",interrupted)["status"]
        self.assertEqual((status["phase"],status["queue_count"]),("Suspended",0))
        _, request = self.preview(path)
        self.api("POST", path + "/restore", request)
        with closing(sqlite3.connect(self.root / "data/wish.sqlite")) as db:
            for name, pos in positions:
                self.assertEqual(db.execute("SELECT length(value) FROM wish_items JOIN wish_list_keys ON list=id WHERE name=? AND position=?", (name, pos)).fetchone(), (0,))
        self.assertEqual(self.api("GET", session)["status"]["queue_count"], 0)
        with self.raw_http(session + "/resources/" + resource) as response:
            self.assertEqual(response.read(), payload)

    @unittest.skipUnless(FAULT, "opt in with WISH_RESTORE_FAULT_BIN")
    def test_capacity_is_definite_only_for_new_keys_and_disconnect_does_not_cancel(self):
        completed = self.archive(self.create())
        _, receipt_body = self.preview(completed)
        self.api("POST", completed + "/restore", receipt_body)
        plans = [self.archive(self.create()) for _ in range(3)]
        bodies = [self.preview(path)[1] for path in plans]
        self.stop(); self.binary = Path(FAULT)
        gate = self.root / "plan-release"
        self.start({"WISH_RESTORE_TEST_FAULT":"hold_plan", "WISH_RESTORE_TEST_GATE":str(gate)})

        def marker(suffix):
            path=gate.with_suffix("."+suffix)
            deadline=time.monotonic()+5
            while not path.exists() and time.monotonic()<deadline:
                time.sleep(.01)
            self.assertTrue(path.exists(), suffix)

        def send(path, body):
            with self.raw_http(path+"/restore", "POST", json.dumps(body).encode()) as response:
                return response.status,json.load(response)

        # Client A deliberately posts once and disconnects before any receipt exists. A 404 here
        # is neither cancellation nor permission for a new operation: it can still be accepted.
        connection=http.client.HTTPConnection("127.0.0.1",self.port)
        connection.request("POST",plans[0]+"/restore",json.dumps(bodies[0]),
                           {"Authorization":"Bearer test-secret", "Content-Type":"application/json"})
        with ThreadPoolExecutor(max_workers=3) as pool:
            try:
                marker(plans[0].split("/")[-1]+".hold_plan")
                connection.close()
                second=pool.submit(send,plans[1],bodies[1])
                marker(plans[1].split("/")[-1]+".hold_plan")
                duplicate=pool.submit(send,plans[1],bodies[1])
                marker(bodies[1]["request_id"]+".key_waiting")
                self.assertFalse(duplicate.done())
                for body in bodies[:2]:
                    self.api("GET", "/api/archive-restores/"+body["request_id"], expected=404)
                self.assertEqual(self.api("POST",completed+"/restore",receipt_body)["state"],"restored")
                self.error("archive.restore_request_conflict","POST",completed+"/restore",{**receipt_body,"confirm_top_level":True})
                self.error("archive.restore_busy","POST",plans[2]+"/restore",bodies[2])
                self.api("GET","/api/archive-restores/"+bodies[2]["request_id"],expected=404)
                self.assertTrue(self.zip_path(plans[2]).exists())
            finally:
                connection.close()
                gate.touch()
            for future in (second,duplicate):
                status,body=future.result(timeout=8)
                self.assertIn(status,(200,202),body)
                self.assertEqual(body["request_id"],bodies[1]["request_id"])
        for body in bodies[:2]:
            for _ in range(150):
                op=self.api("GET","/api/archive-restores/"+body["request_id"])
                if op["state"]=="restored":break
                time.sleep(.02)
            else:self.fail("the accepted operation did not publish")
        _, new_body=self.preview(plans[2])
        self.api("POST",plans[2]+"/restore",new_body)
