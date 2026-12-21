"""End-to-end checks of the release-before-delete and temporary download contracts."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import sqlite3
import time
import uuid
import urllib.error
import urllib.request
import zipfile
from wish_test.server import ServerTestCase


class ArchiveTests(ServerTestCase):
    def download(self, path, auth=True, **headers):
        if auth:
            headers["Authorization"] = "Bearer test-secret"
        request = self.operator_request("GET", path, headers=headers)
        try:
            return urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            return exc

    def folder(self, name, parent=None):
        return self.api("POST", "/api/folders", {"name": name, "parent": parent}, 201)["id"]

    def test_release_empty_folders_and_stale_preview(self):
        for archive in (False, True):
            root = self.folder("Empty")
            path = "/api/folders/" + root
            preview = self.api("GET", path + "/preview")
            self.assertEqual((preview["sessions"], preview["subfolders"]), (0, 0))
            child = self.folder("Also empty", root)
            action = path + ("/archive" if archive else "")
            method = "POST" if archive else "DELETE"
            self.api(method, action + "?revision=" + preview["revision"], expected=409)
            self.assertEqual(len(self.api("GET", "/api/folders")), 2)
            if not archive:
                self.assertEqual(self.api("DELETE", "/api/folders/" + child)["session_ids"], [])
            result = self.api(method, action)
            self.assertEqual(result["session_ids"], [])
            self.assertEqual(result["subfolders"], int(archive))
            self.assertEqual(self.api("GET", "/api/folders"), [])
            if archive:
                aid = result["archive"]["archive_id"]
                with self.download(f"/api/archives/{aid}/download") as response, zipfile.ZipFile(io.BytesIO(response.read())) as z:
                    self.assertEqual({f["id"] for f in json.loads(z.read("folders.json"))["folders"]}, {root, child})
                empty = self.folder("No descendants")
                self.assertEqual(self.api("POST", f"/api/folders/{empty}/archive")["archive"]["counts"]["sessions"], 0)

    def test_folder_archive_keeps_tree_and_each_session_payload(self):
        outer = self.folder("Outside")
        root = self.folder("Course", outer)
        child = self.folder("Week", root)
        leaf = self.folder("Exercises", child)
        ids = [self.create(), self.create()]
        contents = {}
        for sid, parent in zip(ids, [root, leaf]):
            path = "/api/sessions/" + sid
            self.api("POST", "/api/conversations/move", {"ids": [sid], "folder": parent}, 204)
            self.api("POST", path + "/input", {"text": "lesson " + sid}, 202)
            self.wait_finished(sid, drain_queue=True)
            data = ("attachment " + sid).encode()
            req = self.operator_request("POST", path + "/resources", data,
                {"Authorization": "Bearer test-secret", "Content-Type": "application/octet-stream"})
            with urllib.request.urlopen(req) as res:
                contents[sid] = (json.load(res)["id"], data)
        self.api("POST", "/api/conversations/pin", {"ids": [leaf, ids[1]], "pinned": True}, 204)
        events = self.sse("/api/events")
        self.next_frame(events, "snapshot")
        result = self.api("POST", "/api/folders/" + root + "/archive")
        self.assertEqual(set(result["session_ids"]), set(ids))
        self.assertEqual(result["subfolders"], 2)
        archive = result["archive"]
        notice = self.next_frame(events, "folder_archived")
        self.assertEqual(notice["archive"]["archive_id"], archive["archive_id"])
        self.assertEqual(set(notice["session_ids"]), set(ids))
        self.next_frame(events, "list_changed")
        self.assertEqual({self.next_frame(events, "session_deleted")["id"] for _ in ids}, set(ids))
        events.close()
        self.assertEqual(archive["kind"], "folder")
        self.assertEqual(archive["name"], "Course")
        self.assertEqual(archive["counts"]["sessions"], 2)
        path = "/api/archives/" + archive["archive_id"]
        with self.download(path + "/download") as response, zipfile.ZipFile(io.BytesIO(response.read())) as z:
            self.assertIsNone(z.testzip())
            tree = json.loads(z.read("folders.json"))
            self.assertEqual(tree["root"], root)
            self.assertEqual({f["id"]: (f["name"], f["parent"], f["pinned"]) for f in tree["folders"]},
                             {root: ("Course", outer, False), child: ("Week", root, False), leaf: ("Exercises", child, True)})
            self.assertEqual({s["id"]: (s["folder"], s["pinned"]) for s in tree["sessions"]},
                             {ids[0]: (root, False), ids[1]: (leaf, True)})
            for sid in ids:
                prefix = "sessions/" + sid + "/"
                self.assertEqual(json.loads(z.read(prefix + "management.json"))["session"]["id"], sid)
                self.assertIn(("lesson " + sid).encode(), z.read(prefix + "transcript.md"))
                self.assertIn(("lesson " + sid).encode(), z.read(prefix + "storage/items.jsonl"))
                self.assertTrue(z.read(prefix + "storage/objects.jsonl"))
                self.assertTrue(z.read(prefix + "storage/lists.jsonl"))
                resource, data = contents[sid]
                self.assertEqual(z.read(prefix + "resources/" + resource), data)
                self.assertFalse((self.root / "data/resources" / sid).exists())
        self.stop()
        self.start()
        self.assertEqual([f["id"] for f in self.api("GET", "/api/folders")], [outer])
        for sid in ids:
            self.api("GET", "/api/sessions/" + sid, expected=404)
        [listed] = self.api("GET", "/api/archives?kind=folder")["items"]
        self.assertEqual(listed.pop("restore"), {"can_preview": True, "reason_code": None})
        self.assertEqual(listed, archive)
        self.assertEqual(self.api("GET", "/api/storage")["bytes"]["archives"], archive["archive_bytes"])
        self.api("DELETE", path, expected=204)
        self.api("GET", path + "/download", expected=404)
        self.assertEqual(self.api("GET", "/api/storage")["bytes"]["archives"], 0)

    def test_folder_recovery_requires_verified_zip_before_applying_journals(self):
        root, sid = self.folder("Recovered"), self.create()
        self.api("POST", "/api/conversations/move", {"ids": [sid], "folder": root}, 204)
        result = self.api("POST", f"/api/folders/{root}/archive")
        aid = result["archive"]["archive_id"]
        self.stop()
        data = self.root / "data"
        marker = data / "resources" / sid / "pending-file"
        marker.parent.mkdir(parents=True)
        marker.write_bytes(b"unfinished cleanup")
        db = sqlite3.connect(data / "management.sqlite")
        with db:
            db.execute("INSERT INTO session_releases(id,pending) VALUES(?,?)",
                       (sid, json.dumps({"temp_dir": None, "archive_id": aid})))
        db.close()
        package = data / "archives" / (aid + ".zip")
        original = package.read_bytes()
        package.write_bytes(b"incomplete")
        self.start()
        self.assertTrue(marker.exists())
        self.api("DELETE", "/api/archives/" + aid, expected=409)
        self.stop()
        package.write_bytes(original)
        self.start()
        self.assertFalse(marker.exists())
        self.api("DELETE", "/api/archives/" + aid, expected=204)

    def test_busy_member_refuses_every_folder_mutation(self):
        root = self.folder("Team")
        child = self.folder("Active", root)
        idle, busy = sorted([self.create(model="slow", stream=True) for _ in range(2)])
        for sid, folder in [(idle, root), (busy, child)]:
            self.api("POST", "/api/conversations/move", {"ids": [sid], "folder": folder}, 204)
        path = "/api/folders/" + root
        self.api("POST", f"/api/sessions/{busy}/input", {"text": "wait"}, 202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        try:
            for method, url in [("POST", path + "/archive"), ("DELETE", path)]:
                error = self.api(method, url, expected=409)
                self.assertIn(busy, str(error))
                self.assertEqual(len(self.api("GET", "/api/folders")), 2)
                self.assertEqual(self.api("GET", path + "/preview")["sessions"], 2)
                self.assertEqual(self.api("GET", "/api/archives")["items"], [])
                self.api("GET", "/api/sessions/" + idle)
        finally:
            self.upstream.release.set()
        self.wait_finished(busy, drain_queue=True)
        self.assertEqual(set(self.api("DELETE", path)["session_ids"]), {idle, busy})

    def test_full_packages_and_authenticated_ranges(self):
        sid = self.create()
        session = f"/api/sessions/{sid}"
        self.api("POST", session + "/input", {"text": "retain this transcript"}, 202)
        self.wait_finished(sid)
        resources = self.root / "data" / "resources" / sid
        external = self.root / "external"
        external.mkdir()
        (external / "outside.txt").write_text("not inside the ZIP")
        folder = self.api("POST", session + "/library/folders/link", {"path":str(external)})["id"]
        (resources / "external-link").symlink_to(self.config)
        (resources / "excluded.tmp").write_text("temporary")
        self.stop()
        db = sqlite3.connect(self.root / "data" / "management.sqlite")
        with db:
            db.execute("""UPDATE sessions SET record=json_set(record,'$.session.shell_command.env.KEY','archive-secret') WHERE id=?""", [sid])
        db.close()
        self.start()
        ticket = self.api("POST", session + "/export")
        self.assertEqual(self.api("GET", "/api/archives")["items"], [])
        with self.download(ticket["download_url"], auth=False) as res:
            self.assertEqual(res.status, 200)
            self.assertIn(ticket["filename"], res.headers["Content-Disposition"])
            data = res.read()
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertIsNone(z.testzip())
            manifest = json.loads(z.read("manifest.json"))
            self.assertIn({"id":folder,"kind":"folder","path":str(external)}, manifest["external_links"])
            self.assertFalse(any(name.endswith("outside.txt") for name in z.namelist()))
            self.assertGreater(manifest["counts"]["entries"], 0)
            self.assertGreater(manifest["bytes"]["storage"], 0)
            self.assertFalse(json.loads(z.read("management.json"))["pinned"])
            self.assertIn(b"retain this transcript", z.read("transcript.md"))
            self.assertNotIn(b"archive-secret", z.read("management.json"))
            self.assertNotIn("resources/external-link", z.namelist())
            self.assertNotIn("resources/excluded.tmp", z.namelist())
            items = [json.loads(row) for row in z.read("storage/items.jsonl").splitlines()]
            self.assertTrue(any("retain this transcript" in str(row["value"]) for row in items))
        self.api("GET", session)
        self.api("GET", "/api/exports/" + ticket["export_id"], auth=False, expected=401)
        archive = self.api("DELETE", session + "?archive=true")
        self.api("GET", session, expected=404)
        path = "/api/archives/" + archive["archive_id"]
        self.assertEqual(len(self.api("GET", "/api/archives?kind=session&session_id=" + sid)["items"]), 1)
        self.assertGreaterEqual(self.api("GET", "/api/storage")["bytes"]["archives"], archive["archive_bytes"])
        with self.download(path + "/download") as res:
            self.assertEqual(hashlib.sha256(res.read()).hexdigest(), archive["sha256"])
            tag = res.headers["ETag"]
        grant = self.api("POST", path + "/download-grant")["download_url"]
        with self.download(grant, auth=False, Range="bytes=0-2") as res:
            self.assertEqual((res.status, res.read()), (206, b"PK\x03"))
        with self.download(path + "/download", Range="bytes=0-2") as res:
            self.assertEqual((res.status, res.read()), (206, b"PK\x03"))
        with self.download(path + "/download", **{"If-None-Match": tag}) as res:
            self.assertEqual(res.status, 304)
        self.stop()
        self.start()
        self.api("GET", "/api/exports/" + ticket["export_id"], expected=404)
        self.assertEqual(self.api("GET", path)["archive_bytes"], archive["archive_bytes"])
        self.api("DELETE", path, expected=204)
        self.api("GET", path, expected=404)

    def test_selective_cleanup_and_usage(self):
        sid = self.create(model="sampled", stream=True)
        path = "/api/sessions/" + sid
        cleanup = path + "/library/cleanup"
        option = {"unused_hidden": True, "missing_links": False, "archive": True}
        self.assertFalse(self.api("POST", cleanup, option).get("archive"))
        raw = b"owned hidden file"
        req = self.operator_request("POST", path + "/resources?temporary=true", raw,
            {"Authorization": "Bearer test-secret", "Content-Type": "application/octet-stream"})
        with urllib.request.urlopen(req) as res:
            resource = json.load(res)["id"]
        self.api("POST", cleanup, {**option, "dry_run": True})
        self.assertEqual(self.api("GET", "/api/archives")["items"], [])
        result = self.api("POST", cleanup, option)
        archive = result["archive"]["archive_id"]
        with self.download(f"/api/archives/{archive}/download") as res, zipfile.ZipFile(io.BytesIO(res.read())) as z:
            self.assertEqual(z.read("resources/" + resource), raw)
        self.api("GET", path + f"/resources/{resource}/meta", expected=404)
        text = "expired transcript"
        self.api("POST", path + "/input", {"text": text}, 202)
        self.wait_finished(sid)
        self.api("POST", path + "/context/clear")
        self.stop()
        self.start()
        result = self.api("POST", "/api/storage/prune", {"sessions": [sid], "archive": True})
        [history] = result["archives"]
        self.assertEqual(history["batch_id"], result["batch_id"])
        with self.download("/api/archives/" + history["archive_id"] + "/download") as res, zipfile.ZipFile(io.BytesIO(res.read())) as z:
            self.assertIn(text.encode(), z.read("transcript.md"))
            self.assertIn("storage/events.jsonl", z.namelist())
        self.api("DELETE", path, expected=204)
        db = sqlite3.connect(self.root / "data" / "management.sqlite")
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                db.execute("BEGIN IMMEDIATE")
                future = pool.submit(self.api, "POST", "/api/storage/prune-usage", {"archive": True})
                time.sleep(0.15)
                db.commit()
                usage = future.result(timeout=5)
        finally:
            db.close()
        self.assertGreater(usage["calls"], 0)
        self.assertGreater(usage["stream_samples"], 0)
        with self.download("/api/archives/" + usage["archive"]["archive_id"] + "/download") as res, zipfile.ZipFile(io.BytesIO(res.read())) as z:
            for table in ("calls", "stream_samples"):
                self.assertEqual(len(z.read(f"usage/{table}.jsonl").splitlines()), usage[table])
        self.assertEqual(self.api("POST", "/api/storage/prune-usage", {"archive": True})["archive"], None)

    def test_failed_archive_preserves_source_and_running_session(self):
        sid = self.create(model="slow", stream=True)
        session = f"/api/sessions/{sid}"
        archives = self.root / "data" / "archives"
        if archives.is_dir():
            archives.rmdir()
        archives.write_text("injected archive directory failure")
        self.api("POST", session + "/archive", expected=500)
        self.assertEqual(self.api("GET", "/api/archives")["items"], [])
        archives.unlink()
        self.api("POST", session + "/input", {"text": "survived failed archive"}, 202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        try:
            for operation in ("archive", "export"):
                self.api("POST", session + "/" + operation, expected=409)
        finally:
            self.upstream.release.set()
        self.wait_finished(sid)
        archive = self.api("POST", session + "/archive")
        with self.download("/api/archives/" + archive["archive_id"] + "/download") as res:
            with zipfile.ZipFile(io.BytesIO(res.read())) as package:
                self.assertIn(b"survived failed archive", package.read("transcript.md"))

    def test_restart_recovers_committed_release_and_unindexed_package(self):
        sid = self.create()
        session = f"/api/sessions/{sid}"
        data = self.root / "data"
        manifest = self.api("POST", session + "/archive")
        aid = manifest["archive_id"]
        detail = f"/api/archives/{aid}"
        self.stop()
        source = data / "resources" / sid
        source.mkdir(parents=True)
        (source / "unfinished-cleanup").write_text("release on restart")
        db = sqlite3.connect(data / "management.sqlite")
        with db:
            db.execute("UPDATE archives SET pending=? WHERE id=?", [json.dumps({"temp_dir": None}), aid])
        db.close()
        self.start()
        self.assertFalse(source.exists())
        self.assertEqual(self.api("GET", detail)["sha256"], manifest["sha256"])
        self.api("GET", session, expected=404)
        self.stop()
        db = sqlite3.connect(data / "management.sqlite")
        with db:
            db.execute("DELETE FROM archives WHERE id=?", [aid])
        db.close()
        self.start()
        self.assertEqual(self.api("GET", detail)["sha256"], manifest["sha256"])
        self.api("GET", session, expected=404)

    def test_missing_packages_do_not_block_startup_or_deletion(self):
        sid = self.create()
        path = f"/api/sessions/{sid}"
        export = self.api("POST", path + "/export")
        archive = self.api("POST", path + "/archive")["archive_id"]
        self.stop()
        data = self.root / "data"
        (data / ".exports" / (export["export_id"] + ".zip")).unlink()
        (data / "archives" / (archive + ".zip")).unlink()
        bad = data / "archives" / f"{uuid.uuid4()}.zip"
        bad.write_bytes(b"unfinished")
        self.start()
        self.assertTrue(bad.exists())
        self.api("DELETE", f"/api/archives/{archive}", expected=204)
        self.assertEqual(self.api("GET", "/api/archives")["total"], 0)

    def test_damaged_pending_archive_preserves_source_and_allows_other_releases(self):
        data = self.root / "data"
        cases = []
        for _ in range(2):
            sid = self.create()
            aid = self.api("POST", f"/api/sessions/{sid}/archive")["archive_id"]
            cases.append((sid, aid))
        self.stop()
        db = sqlite3.connect(data / "management.sqlite")
        with db:
            for sid, aid in cases:
                source = data / "resources" / sid
                source.mkdir(parents=True)
                (source / "keep").write_text("source data")
                db.execute("UPDATE archives SET pending=? WHERE id=?", ['{"temp_dir":null}', aid])
        db.close()
        broken, good = cases
        (data / "archives" / (broken[1] + ".zip")).write_bytes(b"corrupt")
        self.start()
        self.assertTrue((data / "resources" / broken[0] / "keep").is_file())
        self.assertFalse((data / "resources" / good[0]).exists())
        self.api("DELETE", "/api/archives/" + broken[1], expected=409)
        self.create()

    def test_export_eviction_and_expiry_ignore_missing_files(self):
        sid = self.create()
        exports = []
        for _ in range(17):
            exports.append(self.api("POST", f"/api/sessions/{sid}/export")["export_id"])
        files = self.root / "data" / ".exports"
        self.assertEqual(len(list(files.glob("*.zip"))), 16)
        self.assertFalse((files / (exports[0] + ".zip")).exists())
        self.stop()
        (files / (exports[1] + ".zip")).unlink()
        self.start()
        self.assertEqual(list(files.glob("*.zip")), [])
        self.api("GET", f"/api/sessions/{sid}")

    def test_concurrent_archive_batches_release_each_history_once(self):
        sids = [self.create(), self.create()]
        for sid in sids:
            session = f"/api/sessions/{sid}"
            self.api("POST", session + "/input", {"text": "old history"}, 202)
            self.wait_finished(sid)
            self.api("POST", session + "/context/clear")
        def prune(ids):
            return self.api("POST", "/api/storage/prune", {"sessions":ids,"archive":True})
        with ThreadPoolExecutor(max_workers=2) as pool:
            batches = list(pool.map(prune, [sids, sids[::-1]]))
        retained = [a for batch in batches for a in batch["archives"]]
        self.assertCountEqual([a["session_id"] for a in retained], sids)
        for batch in batches:
            for record in batch["archives"]:
                self.assertEqual(record["batch_id"],batch["batch_id"])
        self.assertEqual(self.api("GET", "/api/archives")["total"], len(retained))

    def test_cold_cleanup_preview_does_not_create_library_or_aliases(self):
        sid = self.create()
        self.stop()
        directory = self.root / "data" / "resources" / sid
        metadata = [directory / ".library.json", directory / ".env-aliases.json"]
        for file in metadata:
            file.unlink(missing_ok=True)
        self.start()
        self.api("POST", "/api/storage/prune", {"sessions":[sid],"dry_run":True,"archive":True})
        self.assertFalse(any(file.exists() for file in metadata))
        self.assertEqual(self.api("GET", "/api/archives")["total"], 0)
