"""Real session runs against a local upstream that records every request."""
import base64
import hashlib
import json
import random
import shutil
import struct
import zlib
import threading
import time
import uuid
from unittest import skipUnless

from wish_test.server import ServerTestCase
from wish_test.upstream import Upstream


def responses_events(reply_id):
    return [
        {"type": "response.created", "response": {"id": reply_id}},
        {"type": "response.content_part.added", "item_id": "a", "part": {"type": "output_text", "text": ""}},
        {"type": "response.output_text.delta", "item_id": "a", "delta": "answer"},
        {"type": "response.output_item.done", "item": {"type": "message", "id": "a", "status": "completed"}},
        {"type": "response.completed", "response": {"id": reply_id, "status": "completed"}},
    ]


class IncrementalUpstream(Upstream):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/files":
            self.server.requests.append((self.path, raw))
            return self.reply({"id": "file-one"})
        self.server.body_bytes = len(raw)
        if self.path == "/upload/finalize":
            self.server.requests.append((self.path, raw))
            return self.reply({"file": {"uri": "https://files.example/fixture"}})
        if self.path == "/upload/start":
            self.server.requests.append((self.path, json.loads(raw)))
            self.send_response(200)
            self.send_header("X-Goog-Upload-URL", f"http://127.0.0.1:{self.server.server_port}/upload/finalize")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.loads(raw)
        self.server.requests.append((self.path, body))
        if getattr(self.server, "tool_once", False):
            self.server.tool_once = False
            if self.path == "/claude":
                return self.reply({"id": "msg-tool", "stop_reason": "tool_use", "content": [
                    {"type": "tool_use", "id": "tool-one", "name": "shell", "input": {"command": "pwd"}}]})
            return self.reply({"id": "resp-tool", "status": "completed", "output": [
                {"type": "function_call", "call_id": "tool-one", "name": "shell", "arguments": '{"command":"pwd"}'}]})
        if self.path == "/conversations":
            return self.reply({"id": "conv-stored"})
        if self.path == "/bedrock":
            return self.reply({"output": {"message": {"role": "assistant", "content": [{"text": "answer"}]}},
                               "stopReason": "end_turn"})
        if body.get("stream"):
            if self.path.startswith("/mistral"):
                events = [
                    {"type": "conversation.response.started", "conversation_id": "conv-one"},
                    {"type": "message.output.delta", "content": "answer"},
                    {"type": "conversation.response.done"},
                ]
            elif self.path.startswith("/interactions"):
                events = [{"type": "interaction.completed", "interaction": {"id": "int-one", "status": "completed",
                           "steps": [{"type": "model_output", "content": [{"type": "text", "text": "answer"}]}]}}]
            elif self.path == "/claude":
                events = [
                    {"type": "message_start", "message": {"id": "msg-one"}},
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "answer"}},
                    {"type": "content_block_stop", "index": 0},
                    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                    {"type": "message_stop"},
                ]
            else:
                events = responses_events("resp-one")
                if body.get("conversation"):
                    for e in events:
                        if "response" in e:
                            e["response"]["conversation"] = {"id": body["conversation"]}
            if getattr(self.server, "hold_stream", False):
                self.server.hold_stream = False
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write("".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events[:3]).encode())
                self.wfile.flush()
                self.server.sent.set()
                self.server.release.wait(6)
                return
            data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/cache" or self.path.endswith("/cachedContents"):
            return self.reply({"name": "cachedContents/fixture"})
        if self.path == "/ark-cache":
            return self.reply({"id": "prefix-one"})
        if (getattr(self.server, "refuse_file", False) and "file-one" in raw.decode()):
            return self.reply({"error": {"code": "invalid_file", "message": "file not found"}}, 400)
        if self.path.startswith("/generate"):
            return self.reply({"candidates": [{"content": {"role": "model", "parts": [{"text": "answer"}]},
                                               "finishReason": "STOP"}]})
        if self.path == "/chat":
            return self.reply({"choices": [{"message": {"role": "assistant", "content": "answer"}, "finish_reason": "stop"}]})
        previous = body.get("previous_response_id")
        if previous and getattr(self.server, "expired", False):
            self.server.expired = False
            return self.reply({"error": {"code": "previous_response_not_found", "message": "Previous response not found"}}, 400)
        if self.path.startswith("/mistral"):
            return self.reply({"conversation_id": "conv-one", "outputs": [{"type": "message.output", "content": "answer"}]})
        if self.path == "/claude":
            self.server.request_headers.append(self.headers["anthropic-beta"])
            return self.reply({"id": "msg-one", "content": [{"type": "text", "text": "answer"}], "stop_reason": "end_turn"})
        if self.path == "/interactions":
            return self.reply({"id": "int-one", "status": "completed",
                               "steps": [{"type": "model_output", "content": [{"type": "text", "text": "answer"}]}]})
        return self.reply({"id": "resp-one", "conversation": {"id": body.get("conversation")}, "store": not getattr(self.server, "stateless", False), "status": "completed", "output": [{"type": "message", "role": "assistant",
                          "content": [{"type": "output_text", "text": "answer"}]}]})

    def do_GET(self):
        if self.path == "/http-only":
            self.server.requests.append(("/upgrade-denied", {}))
            return self.reply({"error": "upgrade blocked"}, getattr(self.server, "upgrade_status", 403))
        if self.path != "/socket":
            return super().do_GET()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1(key.encode()).digest()).decode())
        self.end_headers()
        self.close_connection = True
        self.server.requests.append(("/upgrade", {}))
        while head := self.rfile.read(2):
            if len(head) < 2 or head[0] & 15 == 8:
                return
            length = head[1] & 127
            if length in (126, 127):
                count = 2 if length == 126 else 8
                length = int.from_bytes(self.rfile.read(count), "big")
            mask = self.rfile.read(4)
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(self.rfile.read(length)))
            self.server.requests.append(("/socket", json.loads(data)))
            events = responses_events("socket-one")
            if getattr(self.server, "hold_socket", False):
                self.server.hold_socket = False
                events = events[:3]
            if getattr(self.server, "audio_call", False):
                self.server.audio_call = False
                item = {"type": "function_call", "id": "fc_0", "call_id": "call_0", "name": "perceive"}
                events = [events[0], {"type": "response.output_item.added", "item": item},
                          {"type": "response.output_item.done", "item": dict(item, status="completed",
                           arguments=json.dumps({"path": "/workspace/signal.wav"}))}, events[-1]]
            elif getattr(self.server, "reject_audio", False):
                self.server.reject_audio = False
                events = [{"type": "error", "code": "audio_input_not_supported", "message": "modality unavailable"}]
            if getattr(self.server, "expire_socket", False) and "previous_response_id" in self.server.requests[-1][1]:
                self.server.expire_socket = False
                events = [{"type": "error", "code": "previous_response_not_found", "message": "previous response not found"}]
            mode = getattr(self.server, 'native', None)
            if mode:
                frame = json.loads(data)
                parent = frame.get('previous_response_id')
                ack = {"previous_response_id": parent, "id": "steer_1"}
                if frame['type'] == 'response.steer':
                    events = [{"type": "response.steer.accepted", "steer": ack}]
                    if mode == 'reject':
                        events = [{"type": "response.steer.failed", "steer": {"previous_response_id":parent},
                                   "error":{"code":"steering_not_supported"}}]
                    elif mode == 'tool':
                        call = {"type":"function_call", "id":"fc_1", "name":"edit", "call_id":"call_1", "arguments":"{}"}
                        events += [responses_events(parent)[3], {"type":"response.output_item.added", "item":call},
                                   {"type":"response.output_item.done", "item":dict(call,status="completed")},
                                   responses_events(parent)[4],
                                   {"type":"response.steer.pending", "steer":ack, "reason":"waiting_for_required_input",
                                    "required_input":[{"type":"function_call_output", "call_id":"call_1", "name":"edit"}]}]
                    elif mode != 'lost':
                        terminal = responses_events(parent)[4]
                        if mode != 'normal':
                            terminal = {"type":"response.incomplete", "response":{"id":parent,"status":"incomplete",
                                        "incomplete_details":{"reason":"steered"}}}
                        successor = responses_events('successor' if parent=='socket-one' else 'second')
                        successor[0]['response']['previous_response_id'] = 'foreign' if mode=='foreign' else parent
                        successor[2]['delta'] = 'corrected' if parent=='socket-one' else 'final'
                        if mode=='twice' and parent=='socket-one':
                            successor=successor[:3]
                        events += [responses_events(parent)[3],terminal,*successor]
                elif parent and mode == 'tool':
                    events = responses_events('tool-successor')
                    events[2]['delta'] = 'corrected'
            for event in events:
                payload = json.dumps(event).encode()
                size = bytes([len(payload)]) if len(payload) < 126 else b"\x7e" + struct.pack(">H", len(payload))
                self.wfile.write(b"\x81" + size + payload)
            if mode == 'lost' and frame['type']=='response.steer':
                return
            if events[-1]["type"] == "response.output_text.delta":
                self.server.sent.set()


class IncrementalTests(ServerTestCase):
    upstream_handler = IncrementalUpstream
    image = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"

    def session(self, protocol, path, incremental=None, resources=None, stream=False, model="example"):
        snapshot = self.api("GET", "/api/config")
        provider = {"protocol": protocol, "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
                    "path": path, "auth": "none", "incremental": incremental, "resources": resources}
        snapshot["config"]["providers"]["subject"] = provider
        self.api("PUT", "/api/config", snapshot)
        config = {"model": model, "stream": stream, "tools": [], "run": {"tools": "Serial"}}
        if protocol == "anthropic_messages":
            config["max_output_tokens"] = 100
        return self.api("POST", "/api/sessions", {"provider": "subject", "cwd": str(self.root),
                        "config": config}, 201)["session"]["id"]

    def turn(self, sid, text, image=False):
        blocks = [{"Text": {"text": text}}]
        if image:
            blocks.append({"Image": {"data_base64": self.image, "mime_type": "image/png"}})
        self.api("POST", f"/api/sessions/{sid}/messages", {"User": {"content": blocks}}, 201)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        result = self.wait_finished(sid)
        self.assertEqual(result["status"]["last_operation"]["outcome"], "Completed", result["status"])

    def test_buffered_continuations(self):
        for protocol, mode, path, field, identifier in [
            ("openai_responses", "responses", "/responses", "previous_response_id", "resp-one"),
            ("plaintext_responses", "ark_responses", "/ark", "previous_response_id", "resp-one"),
            ("anthropic_messages", "anthropic_threads", "/claude", "thread", {"type": "continue", "previous_message_id": "msg-one"}),
            ("google_interactions", "google_interactions", "/interactions", "previous_interaction_id", "int-one"),
            ("mistral_conversations", "mistral_conversations", "/mistral", None, "conv-one"),
        ]:
            with self.subTest(protocol=protocol):
                sid = self.session(protocol, path, mode)
                self.turn(sid, "first-prompt", image=True)
                self.turn(sid, "second-prompt")
                url, body = self.upstream.requests[-1]
                if field:
                    self.assertEqual(body[field], identifier)
                else:
                    self.assertEqual(url, "/mistral/conv-one")
                self.assertIn("second-prompt", json.dumps(body))
                self.assertNotIn("first-prompt", json.dumps(body))
                self.assertNotIn(self.image, json.dumps(body))
                if path == "/claude":
                    self.assertNotIn("system", body)
                    self.assertNotIn("tools", body)
                    self.assertIn("message-threads-2026-08-12", self.upstream.request_headers[-1])

    def test_expired_replays_full_input_once(self):
        sid = self.session("openai_responses", "/responses", "responses")
        self.turn(sid, "first-prompt", image=True)
        self.upstream.expired = True
        self.turn(sid, "second-prompt")
        bodies = [body for path, body in self.upstream.requests if path == "/responses"]
        self.assertEqual(len(bodies), 3)
        self.assertIn("previous_response_id", bodies[1])
        self.assertNotIn("previous_response_id", bodies[2])
        self.assertIn("first-prompt", json.dumps(bodies[2]))
        self.assertIn("data:image/", json.dumps(bodies[2]))

    def test_immediate_delivery_restarts_only_the_stream(self):
        self.assertTrue(self.api("GET", "/api/version")["immediate_input"])
        sid = self.session("openai_responses", "/responses", "responses", stream=True)
        self.upstream.hold_stream = True
        self.upstream.sent = threading.Event()
        self.upstream.release = threading.Event()
        self.addCleanup(self.upstream.release.set)
        path = f"/api/sessions/{sid}"
        self.api("POST", path + "/input", {"text": "initial"}, 202)
        self.assertTrue(self.upstream.sent.wait(2))
        self.api("POST", path + "/input", {"text": "ordinary"}, 202)
        time.sleep(.15)
        self.assertEqual(len(self.upstream.requests), 1)
        correction = {"text": "correction", "mode": "immediate", "request_id": str(uuid.uuid4())}
        receipt = self.api("POST", path + "/input", correction, 202)
        self.assertEqual(receipt["entry"], self.api("POST", path + "/input", correction, 202)["entry"])
        self.api("POST", path + "/input", dict(correction, mode="steer"), 409)
        status = self.wait_finished(sid, drain_queue=True, timeout=3)["status"]
        self.assertEqual(status["last_operation"]["outcome"], "Completed", status)
        self.assertEqual(len(self.upstream.requests), 2)
        body = self.upstream.requests[-1][1]
        self.assertNotIn("previous_response_id", body)
        wire = json.dumps(body["input"])
        for item in ("initial", "answer", "ordinary", "correction"):
            self.assertEqual(wire.count('"'+item+'"'), 1, wire)
        self.assertLess(wire.index('"answer"'),wire.index('"correction"'))
        for kind in ("ResponseInterrupted", "Finished", "ChatRunSettled"):
            results = self.api("POST", path + "/history/query", {"filter": {"event_types": [kind]}, "page": {"limit": 20}})
            self.assertEqual(len(results["items"]), 1, kind)

    def test_socket_immediate_forks_from_local_context_without_reusing_a_partial_parent(self):
        sid = self.session("codex_responses", "/socket", "responses_websocket", stream=True)
        self.upstream.sent = threading.Event()
        self.upstream.hold_socket = True
        path = f"/api/sessions/{sid}"
        self.api("POST", path + "/input", {"text": "initial"}, 202)
        self.assertTrue(self.upstream.sent.wait(3))
        # Don't race the server's write against the client's first decoded chunk.
        time.sleep(.15)
        data = {"text": "redirect", "mode": "immediate", "request_id": str(uuid.uuid4())}
        receipt = self.api("POST", path + "/input", data, 202)
        status = self.wait_finished(sid, drain_queue=True, timeout=4)["status"]
        self.assertEqual(status["last_operation"]["outcome"], "Completed", status)
        self.assertEqual(receipt["entry"], self.api("POST", path + "/input", data, 202)["entry"])
        self.turn(sid, "follow-up")
        self.assertEqual([p for p, _ in self.upstream.requests], ["/upgrade", "/socket", "/upgrade", "/socket", "/socket"])
        _, retry = self.upstream.requests[-2]
        self.assertNotIn("previous_response_id", retry)
        for item in ("initial", "answer", "redirect"):
            self.assertEqual(json.dumps(retry["input"]).count(json.dumps(item)), 1, retry)
        _, followup = self.upstream.requests[-1]
        self.assertEqual(followup["previous_response_id"], "socket-one")
        self.assertNotIn("redirect", json.dumps(followup["input"]))

    def native_steer(self, mode):
        sid = self.session("openai_responses", "/socket", "responses_websocket", stream=True, model="gpt-6-astra")
        self.upstream.sent = threading.Event()
        self.upstream.hold_socket = True
        self.upstream.native = mode
        path = f"/api/sessions/{sid}"
        self.api("POST", path+"/input", {"text":"initial"},202)
        self.assertTrue(self.upstream.sent.wait(3))
        time.sleep(.1)
        correction = {"text":"redirect", "mode":"immediate", "request_id":str(uuid.uuid4())}
        self.api("POST",path+"/input",correction,202)
        status = self.wait_finished(sid,drain_queue=True,timeout=4)["status"]
        frames = [body for p,body in self.upstream.requests if p=="/socket"]
        self.assertEqual(frames[1], {"type":"response.steer", "previous_response_id":"socket-one", "input":"redirect"})
        self.assertEqual([text for _,text,_ in self.history_texts(sid,"User")],["initial","redirect"])
        if mode in ('lost','foreign'):
            self.assertNotEqual(status["last_operation"]["outcome"],"Completed")
            time.sleep(.15)
            self.assertEqual(len(self.upstream.requests),3)
            return
        self.assertEqual(status["last_operation"]["outcome"],"Completed",status)
        if mode=='reject':
            self.assertEqual(len(frames),3)
            self.assertEqual(json.dumps(frames[2]["input"]).count('"redirect"'),1)
            return
        self.assertEqual([text for _,text,_ in self.history_texts(sid,"Assistant")],["answer","corrected"])
        self.assertEqual(sum(p=="/upgrade" for p,_ in self.upstream.requests),1)
        self.assertEqual(len(frames),3 if mode=='tool' else 2)
        if mode=='tool':
            self.assertEqual(frames[-1]["previous_response_id"],"socket-one")
            self.assertEqual(frames[-1]["input"],[{"type":"function_call_output","call_id":"call_1","output":'{"status":"cancelled"}'}])
            self.assertEqual(len(self.history_texts(sid,"ToolResult")),1)
        for kind,n in (("TurnStarted",2),("Finished",1),("ChatRunSettled",1),("ToolStarted",0)):
            events=self.api("POST",path+"/history/query",{"filter":{"event_types":[kind]},"page":{"limit":10}})
            self.assertEqual(len(events["items"]),n,kind)

    def test_native_continuous_corrections(self):
        sid = self.session("openai_responses", "/socket", "responses_websocket", stream=True, model="gpt-6.3-astra")
        self.upstream.sent = threading.Event()
        self.upstream.hold_socket = True
        self.upstream.native = "twice"
        path = f"/api/sessions/{sid}"
        for text, mode in [("initial", "steer"), ("first update", "immediate"), ("last update", "immediate")]:
            self.upstream.sent.clear()
            body = {"text": text, "mode": mode, "request_id": str(uuid.uuid4())}
            receipt = self.api("POST", path + "/input", body, 202)
            if text != "last update":
                self.assertTrue(self.upstream.sent.wait(3))
                time.sleep(.1)
            self.assertEqual(self.api("POST", path + "/input", body, 202)["entry"], receipt["entry"])
        status = self.wait_finished(sid, drain_queue=True)["status"]
        self.assertEqual(status["last_operation"]["outcome"], "Completed", status)
        self.assertEqual([text for kind,text,_ in self.history_texts(sid) if kind in ("User","Assistant")],
                         ["initial", "answer", "first update", "corrected", "last update", "final"])
        self.assertEqual(len(self.api("GET", path + "/calls")["items"]), 3)
        self.turn(sid,"ordinary follow-up")
        self.assertEqual([p for p,_ in self.upstream.requests], ["/upgrade"] + ["/socket"] * 4)
        frames = [body for p,body in self.upstream.requests if p=="/socket"]
        self.assertEqual([v["type"] for v in frames], ["response.create", "response.steer", "response.steer", "response.create"])
        self.assertEqual([v.get("previous_response_id") for v in frames], [None, "socket-one", "successor", "second"])
        self.assertNotIn("update",json.dumps(frames[-1]["input"]))

    def test_native_steered(self): self.native_steer('steered')
    def test_native_completed(self): self.native_steer('normal')
    def test_native_pending(self): self.native_steer('tool')
    def test_native_lost(self): self.native_steer('lost')
    def test_native_wrong_parent(self): self.native_steer('foreign')
    def test_native_rejected(self): self.native_steer('reject')

    def test_socket_stays_open_across_runs(self):
        sid = self.session("codex_responses", "/socket", "responses_websocket", stream=True)
        self.turn(sid, "first-prompt", image=True)
        self.turn(sid, "next-prompt")
        self.assertEqual([path for path, _ in self.upstream.requests], ["/upgrade", "/socket", "/socket"])
        _, second = self.upstream.requests[-1]
        self.assertEqual(second["type"], "response.create")
        self.assertFalse(second["store"])
        self.assertEqual(second["previous_response_id"], "socket-one")
        self.assertNotIn("first-prompt", json.dumps(second))

    @skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires media workers')
    def test_socket_audio_refusal_retries_full_request_without_clip(self):
        import wave
        sid = self.session("codex_responses", "/socket", "responses_websocket", stream=True)
        with wave.open(str(self.root / "data" / "workspaces" / sid / "signal.wav"), 'wb') as sound:
            sound.setparams((1, 2, 16000, 0, 'NONE', ''))
            sound.writeframes(bytes(16000))
        self.upstream.audio_call = self.upstream.reject_audio = True
        self.turn(sid, "first-prompt")
        self.assertEqual([p for p, _ in self.upstream.requests], ["/upgrade", "/socket", "/socket", "/socket"])
        attempt, retry = [body for _, body in self.upstream.requests[-2:]]
        self.assertEqual(attempt["previous_response_id"], "socket-one")
        self.assertIn("audio_url", json.dumps(attempt))
        self.assertNotIn("previous_response_id", retry)
        self.assertNotIn("audio_url", json.dumps(retry))
        self.assertIn("first-prompt", json.dumps(retry))
        self.assertIn("audio input rejected by upstream", json.dumps(retry))

    def test_file_upload_is_reused(self):
        sid = self.session("deepseek_chat", "/chat", resources={"files": {"protocol": "deepseek", "path": "/files"}})
        self.turn(sid, "image input", image=True)
        self.turn(sid, "follow-up")
        self.assertEqual([path for path, _ in self.upstream.requests], ["/files", "/chat", "/chat"])
        self.assertIn(b"user_data", self.upstream.requests[0][1])
        for _, body in self.upstream.requests[1:]:
            self.assertIn("file-one", json.dumps(body))
            self.assertNotIn("data:image/", json.dumps(body))

    def test_gemini_fixed_prefix(self):
        sid = self.session("google_generate_content", "/generate", resources={"prefix": {"protocol": "gemini", "path": "/cache"}})
        self.turn(sid, "prefix" * 1024)
        self.turn(sid, "next")
        self.turn(sid, "third")
        paths = [path for path, _ in self.upstream.requests]
        self.assertEqual(paths.count("/cache"), 1)
        _, body = self.upstream.requests[-1]
        self.assertEqual(body["cachedContent"], "cachedContents/fixture")
        self.assertNotIn("prefix" * 1024, json.dumps(body))

    def test_streaming_continuations(self):
        for protocol, mode, path, key in [
            ("openai_responses", "responses", "/responses", "previous_response_id"),
            ("google_interactions", "google_interactions", "/interactions", "previous_interaction_id"),
            ("anthropic_messages", "anthropic_threads", "/claude", "thread"),
            ("mistral_conversations", "mistral_conversations", "/mistral", None),
        ]:
            with self.subTest(protocol=protocol):
                sid = self.session(protocol, path, mode, stream=True)
                self.turn(sid, "original marker")
                self.turn(sid, "continue marker")
                url, body = self.upstream.requests[-1]
                if key:
                    self.assertIn(key, body)
                else:
                    self.assertEqual(url, "/mistral/conv-one")
                self.assertNotIn("original marker", json.dumps(body))
                self.assertIn("continue marker", json.dumps(body))

    def test_fork_starts_an_independent_chain(self):
        sid = self.session("openai_responses", "/responses", "responses")
        self.turn(sid, "parent marker", image=True)
        child = self.api("POST", f"/api/sessions/{sid}/fork", expected=201)["session"]["id"]
        self.turn(child, "child marker")
        _, body = self.upstream.requests[-1]
        self.assertNotIn("previous_response_id", body)
        self.assertIn("parent marker", json.dumps(body))
        self.assertIn("data:image/", json.dumps(body))
        self.turn(sid, "parent continues")
        _, body = self.upstream.requests[-1]
        self.assertIn("previous_response_id", body)
        self.assertNotIn("child marker", json.dumps(body))

    def test_large_image_followup_wire_bytes(self):
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        rng = random.Random(11)
        pixels = b"".join(b"\0" + rng.randbytes(768) for _ in range(256))
        image = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">2I5B", 256, 256, 8, 2, 0, 0, 0))
                 + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))
        self.image = base64.b64encode(image).decode()
        sizes = []
        for mode in ["disabled", "responses"]:
            sid = self.session("openai_responses", "/responses", mode)
            self.turn(sid, "describe image", image=True)
            self.turn(sid, "next")
            sizes.append(self.upstream.body_bytes)
        self.assertGreater(sizes[0], 200_000)
        self.assertLess(sizes[1] * 20, sizes[0], sizes)

    def test_endpoint_reporting_stateless_keeps_full_history(self):
        self.upstream.stateless = True
        sid = self.session("openai_responses", "/responses", "responses")
        self.turn(sid, "first marker")
        self.turn(sid, "next")
        _, body = self.upstream.requests[-1]
        self.assertNotIn("previous_response_id", body)
        self.assertIn("first marker", json.dumps(body))

    def test_file_reference_wire_formats(self):
        for protocol, file_protocol, path, reference in [
            ("openai_responses", "openai", "/responses", '"file_id": "file-one"'),
            ("kimi_k2_chat", "kimi", "/chat", "ms://file-one"),
            ("anthropic_messages", "anthropic", "/claude", '"type": "file", "file_id": "file-one"'),
            ("google_generate_content", "gemini", "/generate", '"fileUri": "https://files.example/fixture"'),
            ("google_interactions", "gemini", "/interactions", '"uri": "https://files.example/fixture"'),
        ]:
            with self.subTest(protocol=protocol):
                upload = "/upload/start" if file_protocol == "gemini" else "/files"
                sid = self.session(protocol, path, resources={"files": {"protocol": file_protocol, "path": upload}})
                self.turn(sid, "with image", image=True)
                self.turn(sid, "next")
                _, body = self.upstream.requests[-1]
                wire = json.dumps(body)
                if file_protocol == "anthropic":
                    self.assertIn("files-api-2025-04-14", self.upstream.request_headers[-1])
                    self.assertIn({"type": "file", "file_id": "file-one"},
                                  [b.get("source") for m in body["messages"] for b in m["content"] if isinstance(b, dict)])
                else:
                    self.assertIn(reference, wire)
                self.assertNotIn(self.image, wire)

    def test_stale_file_retries_inline(self):
        self.upstream.refuse_file = True
        sid = self.session("deepseek_chat", "/chat", resources={"files": {"protocol": "deepseek", "path": "/files"}})
        self.turn(sid, "describe", image=True)
        self.assertEqual([p for p, _ in self.upstream.requests], ["/files", "/chat", "/chat"])
        self.assertIn("file-one", json.dumps(self.upstream.requests[1][1]))
        self.assertIn("data:image/", json.dumps(self.upstream.requests[2][1]))

    def test_ark_and_vertex_prefix_wire_formats(self):
        for model_wire, protocol, generate, cache in [
            ("plaintext_responses", "ark", "/ark", "/ark-cache"),
            ("google_vertex_generate_content", "vertex", "/generate", "/v1/projects/test/locations/global/cachedContents"),
        ]:
            with self.subTest(protocol=protocol):
                sid = self.session(model_wire, generate, resources={"prefix": {"protocol": protocol, "path": cache}})
                self.turn(sid, "prefix" * 1024)
                self.turn(sid, "next")
                calls = dict(self.upstream.requests)
                if protocol == "ark":
                    self.assertEqual(calls[cache]["caching"], {"type": "enabled", "prefix": True})
                    self.assertEqual(calls[generate]["previous_response_id"], "prefix-one")
                else:
                    self.assertEqual(calls[cache]["model"], "projects/test/locations/global/publishers/google/models/example")
                    self.assertEqual(calls[generate]["cachedContent"], "cachedContents/fixture")
                self.assertNotIn("prefix" * 1024, json.dumps(calls[generate]))

    def test_tool_result_continues_its_call(self):
        for protocol, path, mode, key in [
            ("anthropic_messages", "/claude", "anthropic_threads", "thread"),
            ("openai_responses", "/responses", "responses", "previous_response_id"),
        ]:
            with self.subTest(protocol=protocol):
                sid = self.session(protocol, path, mode)
                self.upstream.tool_once = True
                self.turn(sid, "tool marker", image=True)
                _, body = self.upstream.requests[-1]
                self.assertIn(key, body)
                if protocol == "anthropic_messages":
                    self.assertEqual(body["messages"][0]["content"][0]["tool_use_id"], "tool-one")
                    self.assertNotIn("tools", body)
                    self.assertNotIn("tool_choice", body)
                else:
                    self.assertEqual(body["input"][0]["call_id"], "tool-one")
                self.assertNotIn("tool marker", json.dumps(body))

    def test_existing_object_storage_images(self):
        digest = hashlib.sha256(base64.b64decode(self.image)).hexdigest()
        for model_wire, generate, uri in [
            ("qwen_chat", "/chat", "oss://test-bucket/image.png"),
            ("google_vertex_generate_content", "/generate", "gs://test-bucket/image.png"),
            ("bedrock_converse", "/bedrock", "s3://test-bucket/image.png"),
        ]:
            with self.subTest(protocol=model_wire):
                sid = self.session(model_wire, generate, resources={"image_locations": {digest.upper(): uri}})
                self.turn(sid, "with image", image=True)
                _, body = self.upstream.requests[-1]
                self.assertIn(uri, json.dumps(body))
                self.assertNotIn(self.image, json.dumps(body))

    def test_upgrade_declined_before_generation_uses_http(self):
        sid = self.session("codex_responses", "/http-only", "responses_websocket", stream=True)
        self.turn(sid, "first")
        self.turn(sid, "second")
        self.assertEqual([p for p, _ in self.upstream.requests],
                         ["/upgrade-denied", "/http-only", "/upgrade-denied", "/http-only"])
        _, body = self.upstream.requests[-1]
        self.assertNotIn("previous_response_id", body)
        self.assertIn("first", json.dumps(body))

    def test_transient_handshake_failure_falls_back_before_model_input(self):
        for status in [429, 503]:
            with self.subTest(status=status):
                self.upstream.upgrade_status = status
                self.upstream.requests.clear()
                sid = self.session("codex_responses", "/http-only", "responses_websocket", stream=True)
                self.turn(sid, "one generation")
                self.assertEqual([p for p, _ in self.upstream.requests], ["/upgrade-denied", "/http-only"])
                self.assertNotIn("type", self.upstream.requests[-1][1])

    def test_openai_conversation_object_is_created_once(self):
        for stream in [False, True]:
            with self.subTest(stream=stream):
                self.upstream.requests.clear()
                sid = self.session("openai_responses", "/responses", "openai_conversations", stream=stream)
                self.turn(sid, "first marker", image=True)
                self.turn(sid, "next")
                self.assertEqual([p for p, _ in self.upstream.requests], ["/conversations", "/responses", "/responses"])
                _, body = self.upstream.requests[-1]
                self.assertEqual(body["conversation"], "conv-stored")
                self.assertNotIn("previous_response_id", body)
                self.assertNotIn("first marker", json.dumps(body))

    def test_expired_socket_cursor_replays_on_a_new_connection(self):
        sid = self.session("codex_responses", "/socket", "responses_websocket", stream=True)
        self.turn(sid, "first", image=True)
        self.upstream.expire_socket = True
        self.turn(sid, "second")
        self.assertEqual([p for p, _ in self.upstream.requests],
                         ["/upgrade", "/socket", "/socket", "/upgrade", "/socket"])
        _, body = self.upstream.requests[-1]
        self.assertNotIn("previous_response_id", body)
        self.assertIn("data:image/", json.dumps(body))
