"""Responses follow-ups against a scripted local provider, including stateless history replay."""
import json
from queue import Queue, Empty

from wish_test.server import ServerTestCase
from wish_test.upstream import Upstream


def message(index, phase):
    return {"type": "message", "id": f"msg-{index}", "role": "assistant", "phase": phase,
            "content": [{"type": "output_text", "text": f"reply {index}"}]}


class ResponsesUpstream(Upstream):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        try:
            result = self.server.steps.get_nowait()
        except Empty:
            self.reply({"error": {"message": "unexpected follow-up"}}, 400)
            return
        if callable(result):
            result = result()
        try:
            if isinstance(result, list):
                data = "".join(f"data: {json.dumps(event)}\n\n" for event in result).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.reply(result)
        except (BrokenPipeError, ConnectionResetError):
            pass  # The interrupt test cancels a request while the upstream is waiting.


class ResponsesContinuationTests(ServerTestCase):
    upstream_handler = ResponsesUpstream

    def setUp(self):
        super().setUp()
        self.upstream.steps = Queue()

    def start_run(self, sid):
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)

    def outcome(self, sid):
        return self.wait_finished(sid, drain_queue=True)["status"]["last_operation"]["outcome"]

    def held_response(self, response):
        def respond():
            self.upstream.partial_sent.set()
            self.upstream.release.wait(5)
            return response
        return respond

    def test_codex_stream_partial_answer_then_final_replays_each_item_phase(self):
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["codex"] = self.codex_provider()
        self.api("PUT", "/api/config", settings)
        sid = self.create(provider="codex", stream=True)
        first, second, third = [message(i, phase) for i, phase in enumerate(
            ["partial_answer", "commentary", "future_phase"])]
        events = []
        for item, phase_source in [(first, "added"), (second, "done"), (third, "terminal")]:
            added = {**item, "content": []}
            done = {**item, "status": "completed"}
            if phase_source != "added":
                del added["phase"]
            if phase_source != "done":
                del done["phase"]
            events.append({"type": "response.output_item.added", "item": added})
            # Codex's partial-answer fixture sends text directly after the message announcement.
            if phase_source != "added":
                events.append({"type": "response.content_part.added", "item_id": item["id"],
                               "part": {"type": "output_text"}})
            events.extend([
                {"type": "response.output_text.delta", "item_id": item["id"], "delta": item["content"][0]["text"]},
                {"type": "response.output_item.done", "item": done},
            ])
        events.append({"type": "response.completed", "response": {"id": "r1", "end_turn": False, "output": [third]}})
        self.upstream.steps.put(events)
        final = message(3, "final_answer")
        terminal = [{"type": "response.completed", "response": {"status": "completed", "output": [final], "end_turn": True}}]
        self.upstream.steps.put(terminal)
        path = f"/api/sessions/{sid}"
        source = "selection_for_continued_reply"
        stream = self.sse(path + "/events")
        self.next_frame(stream, "snapshot")
        ref = {"id": "e" * 64, "session": sid, "source": source, "label": "sel", "text": "selected"}
        self.api("POST", path + "/input", {"text": f"answer <reply-{ref['id']}>",
                 "references": [ref]}, expected=202)
        events, outcome = self.events_until_finished(stream)
        stream.close()
        self.assertEqual(outcome, "Completed")
        self.assertEqual([e["ResponseAccepted"]["stop_reason"] for e in events if "ResponseAccepted" in e],
                         ["Continue", "Stop"])
        self.assertEqual([e["Finished"] for e in events if "Finished" in e], ["Completed"])
        links = self.api("POST", path + "/history/replies", {"source": source})["items"]
        self.assertEqual(len(links), 1)
        reply = self.api("GET", path + f"/history/{links[0]['reply']}")[0]
        self.assertEqual(reply["content"]["value"]["message"]["Assistant"]["phase"], "final_answer")
        self.assertEqual(len(self.upstream.requests), 2)
        expected = [(m["phase"], m["content"]) for m in (first, second, third)]
        def replay():
            return [(m.get("phase"), m["content"]) for m in self.upstream.requests[-1]["input"]
                    if m.get("role") == "assistant"]
        self.assertEqual(replay(), expected)
        # Reopen the database before the next user input to exercise persisted phases, including final_answer.
        self.stop()
        self.start()
        self.upstream.steps.put(terminal)
        self.start_run(sid)
        self.assertEqual(self.outcome(sid), "Completed")
        self.assertEqual(replay(), [*expected, (final["phase"], final["content"])])

    def test_buffered_follow_up_consumes_queued_input_and_missing_end_turn_finishes(self):
        sid = self.create(provider="responses")
        self.upstream.steps.put(self.held_response({"status": "completed", "end_turn": False,
                                                    "output": [message(0, "partial_answer")]}))
        self.upstream.steps.put({"status": "completed", "output": [message(1, "final_answer")]})
        self.start_run(sid)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        self.api("POST", f"/api/sessions/{sid}/messages",
                 {"User": {"content": [{"Text": {"text": "additional constraint"}}]}}, 201)
        self.upstream.release.set()
        self.assertEqual(self.outcome(sid), "Completed")
        self.assertEqual(len(self.upstream.requests), 2)
        tail = self.upstream.requests[1]["input"][-2:]
        self.assertEqual([item["role"] for item in tail], ["assistant", "user"])
        self.assertEqual(tail[0]["phase"], "partial_answer")
        self.assertIn("additional constraint", str(tail[1]["content"]))

    def test_interrupt_during_follow_up(self):
        sid = self.create(provider="responses")
        self.upstream.steps.put({"status": "completed", "end_turn": False, "output": [message(0, "partial_answer")]})
        self.upstream.steps.put(self.held_response({"status": "completed", "end_turn": False, "output": []}))
        self.start_run(sid)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        self.assertTrue(self.api("POST", f"/api/sessions/{sid}/interrupt")["requested"])
        self.assertEqual(self.outcome(sid), "Interrupted")
        self.upstream.release.set()
        self.assertEqual(len(self.upstream.requests), 2)
        entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        self.assertEqual([e["message"]["Assistant"]["phase"] for e in entries if "Assistant" in e["message"]], ["partial_answer"])
