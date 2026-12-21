import base64
import hashlib
import json
from pathlib import Path
import time
import urllib.error
import urllib.request

from wish_test.server import ServerTestCase

class ImagesTests(ServerTestCase):
    def test_first_input_accepts_image_bytes_despite_wrong_extension(self):
        import uuid
        data = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC")
        digest = hashlib.sha256(data).hexdigest()
        token = f"<image-{digest}>"
        body = {"provider": "mock", "cwd": str(self.root), "config": {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"}},
            "first_input": {"request_id": str(uuid.uuid4()), "text": token, "attachments": [{"kind": "image",
                "name": "image.jpg", "placeholder": token, "data_base64": base64.b64encode(data).decode()}]}}
        accepted = self.api("POST", "/api/sessions", body, expected=201)
        sid = accepted["session"]["id"]
        self.wait_finished(sid, drain_queue=True)
        entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        message = next(e["message"]["User"] for e in entries if "User" in e["message"])
        self.assertEqual(next(block["ImageRef"] for block in message["content"] if "ImageRef" in block)["mime_type"], "image/png")
        self.assertEqual(message["metadata"]["attachments"][0]["id"], digest)
        self.assertEqual(message["metadata"]["attachments"][0]["dimensions"], [1, 1])

    def test_inline_images_preserve_order_and_unique_references(self):
        sid = self.create()
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC")
        attachments = []
        for index in range(3):
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/sessions/{sid}/resources", data=png + bytes([index]),
                headers={"Authorization": "Bearer test-secret", "X-Wish-Api-Contract": "6", "Content-Type": "application/octet-stream"}, method="POST")
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as response:
                resource = json.load(response)
            attachments.append({"id": resource["id"], "kind": "image", "name": f"{index}.png", "placeholder": f"<image-{resource['id']}>"})
        text = f"text1{attachments[0]['placeholder']}text2 text3{attachments[1]['placeholder']}{attachments[2]['placeholder']}text4"
        result = self.api("POST", f"/api/sessions/{sid}/input", {"text": text, "attachments": attachments}, expected=202)
        entry = self.api("GET", f"/api/sessions/{sid}/entries?start={result['entry']}&limit=1")["items"][0]["message"]["User"]
        self.assertEqual([next(iter(block)) for block in entry["content"]], ["Text", "Text", "ImageRef", "Text", "Text", "ImageRef", "Text", "ImageRef", "Text"])
        self.assertEqual([b["Text"]["text"] for b in entry["content"] if "Text" in b and not b["Text"]["text"].startswith("Image read and stored at ")], ["text1", "text2 text3", "text4"])
        self.assertEqual(entry["metadata"]["input_text"], text)
        self.assertEqual([p.get("index") for p in entry["metadata"]["input_parts"] if p["type"] == "attachment"], [0, 1, 2])
        for _ in range(200):
            if self.upstream.requests:
                break
            time.sleep(.025)
        request = self.upstream.requests[-1]
        content = next(message["content"] for message in request["messages"] if message["role"] == "user")
        self.assertEqual([b["type"] for b in content], ["text", "text", "image_url", "text", "text", "image_url", "text", "image_url", "text"])
        markers = [b["text"] for b in content if b["type"] == "text" and b["text"].startswith("Image read and stored at ")]
        self.assertEqual(len(markers), 3)
        env = self.api("GET", f"/api/sessions/{sid}/environment")
        for attachment, marker in zip(attachments, markers):
            key = next(key for key,value in env.items() if value == attachment["id"])
            self.assertIn("$" + key, marker)
            self.assertNotIn(attachment["id"], marker)
        self.api("POST", f"/api/sessions/{sid}/input", {"text": text, "attachments": [attachments[0], attachments[0]]}, expected=400)

    def test_inline_file_reference_preserves_order_and_checks_digest(self):
        sid = self.create()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/sessions/{sid}/resources", data=b"file bytes",
            headers={"Authorization": "Bearer test-secret", "X-Wish-Api-Contract": "6", "Content-Type": "application/octet-stream"}, method="POST")
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as response:
            resource = json.load(response)
        attachment = {"id": resource["id"], "kind": "file", "name": "test.txt", "placeholder": f"<file-{resource['id']}>"}
        text = f"before{attachment['placeholder']}after"
        result = self.api("POST", f"/api/sessions/{sid}/input", {"text": text, "attachments": [attachment]}, expected=202)
        entry = self.api("GET", f"/api/sessions/{sid}/entries?start={result['entry']}&limit=1")["items"][0]["message"]["User"]
        blocks = [block["Text"]["text"] for block in entry["content"]]
        self.assertEqual(blocks[0], "before")
        self.assertEqual(blocks[2], "after")
        self.assertIn("[File $WISH_RESOURCE_ID_0]", blocks[1])
        self.assertNotIn(resource['id'], blocks[1])
        self.assertIn(f"[File {resource['id']}]", self.expand_model_text(sid, blocks[1]))
        self.assertIn("test.txt", blocks[1])
        self.assertEqual([part["type"] for part in entry["metadata"]["input_parts"]], ["text", "attachment", "text"])
        attachment["placeholder"] = "<file-" + "0" * 64 + ">"
        self.api("POST", f"/api/sessions/{sid}/input", {"text": text, "attachments": [attachment]}, expected=400)

    def test_session_scoped_attachment(self):
        sid = self.create()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/sessions/{sid}/resources", data=b"file bytes",
            headers={"Authorization": "Bearer test-secret", "X-Wish-Api-Contract": "6", "Content-Type": "application/octet-stream"}, method="POST")
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as response:
            resource = json.load(response)
        meta = self.api("GET", f"/api/sessions/{sid}/resources/{resource['id']}/meta")
        self.assertEqual(meta["byte_count"], len(b"file bytes"))
        self.assertNotIn("path", meta)
        other = self.create()
        self.api("POST", f"/api/sessions/{other}/input", {"text": "file", "attachments": [{"id": resource["id"], "kind": "file", "name": "test.txt"}]}, expected=404)
        result = self.api("POST", f"/api/sessions/{sid}/input", {"text": "file", "attachments": [{"id": resource["id"], "kind": "file", "name": "test.txt"}]}, expected=202)
        entry = self.api("GET", f"/api/sessions/{sid}/entries?start={result['entry']}&limit=1")["items"][0]["message"]["User"]
        self.assertEqual(entry["metadata"]["attachments"][0]["byte_count"], len(b"file bytes"))
        for _ in range(200):
            page = self.api("GET", f"/api/sessions/{sid}/history")
            if "test.txt" in json.dumps(page):
                break
            time.sleep(.025)
        else:
            self.fail("attachment did not enter accepted history")

    def test_perceive_image_native_input_and_tool_pairing(self):
        data = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC")
        image = self.root / "sample.png"
        image.write_bytes(data)
        self.upstream.image_path = str(image)
        sid = self.create(model="image", shell=True)
        self.assertIn("perceive", [t["name"] for t in self.api("GET", f"/api/sessions/{sid}")["status"]["config"]["tools"]])
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        state = self.wait_finished(sid)
        self.assertEqual(state["status"]["last_operation"]["outcome"], "Completed")
        request = self.upstream.requests[-1]
        messages = request["messages"]
        results = [i for i,m in enumerate(messages) if m["role"] == "tool"]
        images = [(i,b) for i,m in enumerate(messages) if isinstance(m.get("content"),list) for b in m["content"] if b.get("type") == "image_url"]
        self.assertEqual(len(results), 2)
        self.assertEqual(len(images), 1)
        self.assertGreater(images[0][0], max(results))
        self.assertEqual(images[0][1]["image_url"]["url"], "data:image/png;base64," + base64.b64encode(data).decode())
        self.assertEqual(messages[results[0]]["content"], "")
        self.assertNotIn("Image read and stored at", json.dumps(messages))
        self.assertNotIn(str(self.root / "data" / "resources"), json.dumps(messages))
        self.assertTrue(messages[results[1]]["content"].startswith("Failed:"))
        entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        success = next(entry["message"]["ToolResult"]["content"] for entry in entries
                       if entry["message"].get("ToolResult", {}).get("content", {}).get("status") == "success")
        self.assertEqual(success["output"]["path"], str(image))
        self.assertEqual(success["model_text"], "")
        self.stop(); self.start()
        self.assertIn(hashlib.sha256(data).hexdigest(), json.dumps(self.api("GET", f"/api/sessions/{sid}/history")))

    def test_perceive_image_expands_resource_aliases_for_normalized_and_linked_files(self):
        encoded = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
        source = self.root / "linked.png"
        source.write_bytes(base64.b64decode(encoded))
        for linked in [False, True]:
            with self.subTest(linked=linked):
                sid = self.create(model="image", shell=True)
                path = f"/api/sessions/{sid}"
                if linked:
                    self.api("POST", path + "/resources/link", {"path":str(source)})
                    self.enqueue(sid)
                else:
                    self.api("POST", path + "/messages", {"User":{"content":[{"Image":{
                        "mime_type":"image/png", "data_base64":encoded}}]}}, 201)
                env = self.api("GET", path + "/environment")
                self.upstream.image_path = "$WISH_RESOURCE_ROOT/${WISH_RESOURCE_ID_0}"
                self.api("POST", path + "/run", expected=202)
                state = self.wait_finished(sid, drain_queue=True)
                self.assertEqual(state["status"]["last_operation"]["outcome"], "Completed")
                result = next(m["content"] for m in self.upstream.requests[-1]["messages"] if m["role"] == "tool")
                self.assertEqual(result, "")
                entries = self.api("GET", path + "/entries")["items"]
                success = next(e["message"]["ToolResult"]["content"] for e in entries
                    if e["message"].get("ToolResult",{}).get("content",{}).get("status") == "success")
                expected = str(source) if linked else str(Path(env["WISH_RESOURCE_ROOT"]) / env["WISH_RESOURCE_ID_0"])
                self.assertEqual(success["output"]["path"], expected)

    def test_perceive_image_omission_uses_original_path_without_resource_notice(self):
        data = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC")
        image = self.root / "sample.png"
        image.write_bytes(data)
        self.upstream.image_path = str(image)
        config = self.api("GET", "/api/config")
        config["config"]["providers"]["mock"]["models"] = {"image": {"input_modalities": ["text"]}}
        self.api("PUT", "/api/config", config)
        sid = self.create(model="image", shell=True)
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.wait_finished(sid, drain_queue=True)
        messages = self.upstream.requests[-1]["messages"]
        wire = json.dumps(messages)
        self.assertNotIn("image_url", wire)
        self.assertNotIn(str(self.root / "data" / "resources"), wire)
        self.assertNotIn("Image read and stored at", wire)
        explanation = next(m["content"] for m in messages if m["role"] in ["system", "developer"] and "not included:" in str(m["content"]))
        self.assertIn(str(image), str(explanation))
        self.assertIn("model does not support images", str(explanation))
        self.assertEqual(next(m["content"] for m in messages if m["role"] == "tool"), "")

    def test_perceive_image_unsupported_format_explains_conversion(self):
        image = self.root / "misnamed.png"
        data = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00heicmif1"
        image.write_bytes(data)
        self.upstream.image_path = str(image)
        sid = self.create(model="image", shell=True)
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.wait_finished(sid, drain_queue=True)
        messages = self.upstream.requests[-1]["messages"]
        result = next(m["content"] for m in messages if m["role"] == "tool")
        self.assertIn("HEIF/HEIC", result)
        self.assertIn("converting", result)
        self.assertIn("Supported decoders:", result)
        self.assertIn("PNG", result)
        self.assertEqual(image.read_bytes(), data)
        self.assertFalse(any(b.get("type") == "image_url" for m in messages
            if isinstance(m.get("content"), list) for b in m["content"]))

    def test_image_capability_projection_and_rejection(self):
        encoded = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC'
        config = self.api("GET", "/api/config")
        config["config"]["providers"]["mock"]["models"] = {"text-only": {"input_modalities": ["text"]}}
        self.api("PUT", "/api/config", config)
        for model in ["text-only", "reject-image", "bad-image"]:
            sid = self.create(model=model)
            self.api("POST", f"/api/sessions/{sid}/messages", {"User": {"content": [{"Image": {"mime_type": "image/png", "data_base64": encoded}}]}}, 201)
            start = len(self.upstream.requests)
            self.api("POST", f"/api/sessions/{sid}/run", expected=202)
            self.wait_finished(sid)
            requests = self.upstream.requests[start:]
            self.assertEqual(len(requests), 2 if model == "reject-image" else 1)
            wire = json.dumps(requests[-1])
            if model != "bad-image":
                self.assertNotIn("image_url", wire)
                self.assertIn("Not included:", wire)
                self.assertIn("Image stored at", wire)
            timeline = self.api("GET", f"/api/sessions/{sid}/history?limit=100")["items"]
            notices = [item["content"]["value"].get("Application", {}) for item in timeline
                       if item["content"]["kind"] == "event"]
            image_notes = [note for note in notices if note.get("type") == "image_delivery"]
            self.assertTrue(image_notes)
            self.assertTrue(all(note["path"].startswith(str(self.root)) for note in image_notes))
            if model != "bad-image":
                self.assertIn("Not included:", json.dumps(image_notes))
            self.assertIn(hashlib.sha256(base64.b64decode(encoded)).hexdigest(), json.dumps(self.api("GET", f"/api/sessions/{sid}/entries")))
            self.assertTrue(any((self.root / "data" / "resources" / sid).iterdir()))

    def test_image_delivery_history_is_per_image_and_survives_restart(self):
        import struct
        import zlib
        def png(rgb):
            def chunk(kind, data):
                return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
            return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
                    + chunk(b"IDAT", zlib.compress(b"\x00" + rgb)) + chunk(b"IEND", b""))
        config = self.api("GET", "/api/config")
        config["config"]["providers"]["mock"]["models"] = {"test": {"input_modalities": ["text"]}}
        self.api("PUT", "/api/config", config)
        sid = self.create()
        path = f"/api/sessions/{sid}"
        self.api("POST", path + "/messages", {"User": {"content": [
            {"Image": {"mime_type": "image/png", "data_base64": base64.b64encode(png(rgb)).decode()}}
            for rgb in [b"\xff\x00\x00", b"\x00\xff\x00"]]}}, 201)
        def run():
            self.api("POST", path + "/run", expected=202)
            self.wait_finished(sid, drain_queue=True)
        def notes():
            timeline = self.api("GET", path + "/history?limit=100&order=asc")["items"]
            return [item["content"]["value"]["Application"] for item in timeline
                    if item["content"]["value"].get("Application", {}).get("type") == "image_delivery"]
        retained = self.api("GET", path + "/entries")["items"][-1]["message"]["User"]["content"]
        self.assertEqual(sum("Image read and stored at " in block.get("Text", {}).get("text", "") for block in retained), 2)
        self.assertEqual(notes(), [])
        self.api("GET", path + "/context/inspect")
        self.assertEqual(notes(), [])
        run()
        original = notes()
        self.assertEqual(len(original), 2)
        self.assertEqual(len({note["path"] for note in original}), 2)
        for restart in [False, True]:
            if restart:
                self.stop(); self.start()
            self.enqueue(sid)
            run()
            self.assertEqual(notes(), original)
