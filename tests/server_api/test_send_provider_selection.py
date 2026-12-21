"""Send contracts for unavailable configured providers, before and after acceptance."""
import hashlib
import json
import urllib.request
import uuid

from wish_test.server import ServerTestCase


UNAVAILABLE = "session.provider_unavailable"


class SendProviderSelectionTests(ServerTestCase):
    def add_selected_provider(self):
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["selected"] = dict(settings["config"]["providers"]["mock"])
        self.api("PUT", "/api/config", settings)

    def make_provider_unavailable(self, reason):
        settings = self.api("GET", "/api/config")
        providers = settings["config"]["providers"]
        if reason == "disabled":
            providers["selected"]["enabled"] = False
        else:
            del providers["selected"]
        self.api("PUT", "/api/config", settings)

    def expect_code(self, method, path, body, status, code):
        error = self.api(method, path, body, expected=status)["error"]
        self.assertEqual(error["code"], code)
        self.assertIsNone(error["details"])

    def queue(self, path):
        return self.api("GET", path + "/queue")["items"]

    def test_existing_input_rejects_disabled_or_deleted_provider_but_not_all_404s_or_409s(self):
        self.add_selected_provider()
        selected = self.create(provider="selected")
        path = f"/api/sessions/{selected}"
        self.enqueue(selected)
        queue = self.queue(path)
        request = {"request_id": str(uuid.uuid4()), "text": "still an unsent local draft"}
        for reason in ("disabled", "deleted"):
            with self.subTest(reason=reason):
                self.make_provider_unavailable(reason)
                self.expect_code("POST", path + "/input", request, 409, UNAVAILABLE)
                self.expect_code("POST", path + "/run", {}, 409, UNAVAILABLE)
                self.assertEqual(self.queue(path), queue)
                self.assertEqual(self.upstream.requests, [])
        self.expect_code("POST", f"/api/sessions/{uuid.uuid4()}/input", request, 404, "request.not_found")
        # Changing a selection explicitly still has a generic provider lookup error, not /input's code.
        config = self.api("GET", path)["status"]["config"]
        self.expect_code("PATCH", path, {"provider": "selected", "config": config}, 404, "request.not_found")
        self.api("PATCH", path, {"provider": "mock", "config": config})
        receipt = self.api("POST", path + "/input", request, expected=202)
        self.wait_finished(selected, drain_queue=True)
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertEqual(self.api("POST", path + "/input", request, expected=202)["entry"], receipt["entry"])
        self.expect_code("POST", path + "/input", {**request, "text": "different input"}, 409, "request.conflict")
        self.assertEqual(len(self.upstream.requests), 1)

    def test_first_input_provider_404_retains_staged_attachment_and_repair_submits_once(self):
        self.add_selected_provider()
        request_id = str(uuid.uuid4())
        path = f"/api/sessions/{request_id}"
        attachment = b"synthetic draft content\n"
        digest = hashlib.sha256(attachment).hexdigest()
        upload = self.operator_request(
            "POST", f"/api/session-drafts/{request_id}/resources", data=attachment,
            headers={"Authorization": "Bearer test-secret", "Content-Type": "application/octet-stream"},
        )
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(upload, timeout=5) as response:
            self.assertEqual(json.load(response)["id"], digest)
        placeholder = f"<file-{digest}>"
        input_body = {
            "provider": "selected", "cwd": str(self.root),
            "config": {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"}},
            "first_input": {"request_id": request_id, "text": "draft " + placeholder, "attachments": [
                {"kind": "file", "name": "fixture.txt", "id": digest, "placeholder": placeholder},
            ]},
        }
        for reason in ("disabled", "deleted"):
            with self.subTest(reason=reason):
                self.make_provider_unavailable(reason)
                self.expect_code("POST", "/api/sessions", input_body, 404, UNAVAILABLE)
                self.expect_code("GET", path, None, 404, "request.not_found")
                self.assertEqual(self.upstream.requests, [])
        input_body["provider"] = "mock"
        accepted = self.api("POST", "/api/sessions", input_body, expected=201)
        self.assertEqual(accepted["session"]["id"], request_id)
        self.wait_finished(request_id, drain_queue=True)
        self.assertEqual((self.root / "data" / "resources" / request_id / digest).read_bytes(), attachment)
        replay = self.api("POST", "/api/sessions", input_body, expected=201)
        self.assertEqual(replay["first_input_entry"], accepted["first_input_entry"])
        users = [e["message"]["User"] for e in self.api("GET", path + "/entries")["items"] if "User" in e["message"]]
        self.assertEqual([user["metadata"]["input_request_id"] for user in users], [request_id])
        self.assertEqual(len(self.upstream.requests), 1)
        input_body["first_input"]["text"] = "different draft"
        self.expect_code("POST", "/api/sessions", input_body, 409, "request.conflict")

    def test_upstream_model_404_is_not_provider_selection_failure(self):
        sid = self.create(model="denied-model")
        path = f"/api/sessions/{sid}"
        events = self.sse(path + "/events")
        self.next_frame(events, "snapshot")
        self.api("POST", path + "/input", {"text": "probe a synthetic missing model"}, expected=202)
        outcome = self.next_frame(events, "operation_finished")["outcome"]["Failed"]
        self.assertEqual(outcome["code"], "upstream.failed")
        self.assertEqual(outcome["details"]["status"], 404)
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertEqual(self.api("GET", path)["status"]["queue_count"], 0)

    def test_accepted_while_running_survives_scheduler_failure_and_replays_same_receipt(self):
        self.add_selected_provider()
        sid = self.create(model="slow", stream=True, provider="selected")
        path = f"/api/sessions/{sid}"
        events, global_events = self.sse(path + "/events"), self.sse("/api/events")
        self.next_frame(events, "snapshot")
        self.next_frame(global_events, "snapshot")
        self.api("POST", path + "/input", {"text": "hold active call"}, expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        body = {"request_id": str(uuid.uuid4()), "text": "keep queued once"}
        accepted = self.api("POST", path + "/input", body, expected=202)
        status = self.api("GET", path)["status"]
        self.assertTrue(status["running"])
        self.assertEqual(status["queue_count"], 1)
        queue = self.queue(path)
        self.assertEqual(queue[-1], accepted["entry"])
        # Start a new scheduler epoch only after config deletion. The blocked model cannot consume
        # the accepted queue entry; interrupt stops the old call before starting the new scheduler.
        self.make_provider_unavailable("deleted")
        self.assertTrue(self.api("POST", path + "/interrupt", {})["requested"])
        self.assertEqual(self.next_frame(events, "operation_finished")["outcome"], "Interrupted")
        ending = self.next_frame(events, "operation_failed")
        global_ending = self.next_frame(global_events, "session_failed")
        self.assertEqual(global_ending["id"], sid)
        self.assertEqual(global_ending["ending"], ending)
        self.assertEqual(ending["error_code"], UNAVAILABLE)
        self.assertIsNone(ending["error_details"])
        self.assertNotIn("request_id", ending)
        self.assertEqual(self.queue(path), queue)
        self.assertEqual(len(self.upstream.requests), 1)
        self.upstream.release.set()
        self.stop()
        self.start()
        with self.sse(path + "/events") as reconnect:
            snapshot = self.next_frame(reconnect, "snapshot")
            self.assertEqual(snapshot["data"]["status"]["queue_count"], 1)
            self.assertNotIn("last_operation", snapshot["data"]["status"])
            self.assertEqual(self.queue(path), queue)
            self.assertEqual(self.api("POST", path + "/input", body, expected=202), accepted)
            self.assertEqual(self.next_frame(reconnect, "operation_failed")["error_code"], UNAVAILABLE)
        self.assertEqual(self.queue(path), queue)
        self.assertEqual(len(self.upstream.requests), 1)
        config = {**self.api("GET", path)["status"]["config"], "model": "test", "stream": False}
        self.api("PATCH", path, {"provider": "mock", "config": config})
        self.api("POST", path + "/run", expected=202)  # Continue original queue; do not send again.
        self.wait_finished(sid, drain_queue=True)
        self.assertEqual(len(self.upstream.requests), 2)
        messages = self.upstream.requests[-1]["messages"]
        self.assertEqual(sum(m.get("content") == body["text"] for m in messages if m["role"] == "user"), 1)

    def test_valid_pending_selection_allows_send_after_previous_provider_is_deleted(self):
        self.add_selected_provider()
        sid = self.create(model="slow", stream=True, provider="selected")
        path = f"/api/sessions/{sid}"
        self.api("POST", path + "/input", {"text": "hold active call"}, expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        config = {**self.api("GET", path)["status"]["config"], "model": "test"}
        self.api("PATCH", path, {"provider": "mock", "config": config})
        self.assertTrue(self.api("GET", path)["status"]["selection_pending"])
        self.make_provider_unavailable("deleted")
        self.stop()
        self.upstream.release.set()
        self.start()
        self.api("POST", path + "/input", {"text": "use pending configured provider"}, expected=202)
        final = self.wait_finished(sid, drain_queue=True)
        self.assertEqual(final["session"]["provider"], "mock")
        self.assertFalse(final["status"].get("selection_pending", False))
        self.assertEqual([req["model"] for req in self.upstream.requests], ["slow", "test"])
