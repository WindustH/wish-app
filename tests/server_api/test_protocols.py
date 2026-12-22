import http.client
import json
import sqlite3

from wish_test.server import ServerTestCase

class ProtocolsTests(ServerTestCase):
    def test_opencode_go_headers_follow_session_across_calls(self):
        self.stop()
        config = json.loads(self.config.read_text())
        config["providers"]["go"] = {
            "preset": "opencode_go", "protocol": "openai_chat",
            "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
            "path": "/v1/chat/completions", "auth": "none", "headers": {},
        }
        self.config.write_text(json.dumps(config))
        self.start()
        ids = []
        for _ in range(2):
            result = self.api("POST", "/api/sessions", {"provider": "go", "cwd": str(self.root),
                "config": {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)
            sid = result["session"]["id"]
            ids.append(sid)
            for _ in range(2):
                self.enqueue(sid)
                self.api("POST", f"/api/sessions/{sid}/run", expected=202)
                self.assertEqual(self.wait_finished(sid)["status"]["last_operation"]["outcome"], "Completed")
        headers = [{k.lower(): v for k, v in raw.items()} for path, raw in self.upstream.request_headers
                   if path == "/v1/chat/completions"]
        self.assertEqual([h["x-opencode-session"] for h in headers], [ids[0], ids[0], ids[1], ids[1]])
        self.assertTrue(all(h["user-agent"].startswith("wish/") for h in headers))

    def test_large_opaque_reasoning_keeps_sse_and_history_small(self):
        self.stop()
        config = json.loads(self.config.read_text())
        config["providers"]["codex-large"] = {
            "protocol": "codex_responses", "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
            "path": "/codex/responses", "auth": "none",
        }
        self.config.write_text(json.dumps(config))
        self.start()
        sid = self.api("POST", "/api/sessions", {"provider": "codex-large", "cwd": str(self.root),
            "config": {"model": "huge-reasoning", "stream": True, "tools": [],
                       "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        self.enqueue(sid)
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        self.addCleanup(connection.close)
        connection.request("GET", f"/api/sessions/{sid}/events", headers={"Authorization": "Bearer test-secret", "X-Wish-Api-Contract": "6"})
        stream = connection.getresponse()
        self.assertEqual(stream.status, 200)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        seen = set()
        for _ in range(20000):
            line = stream.readline()
            self.assertTrue(line, "SSE closed before the operation finished")
            if not line.startswith(b"data: "):
                continue
            self.assertLess(len(line), 1 << 20)
            self.assertNotIn(b"encrypted_content", line)
            self.assertNotIn(b"ciphertext", line)
            frame = json.loads(line[6:])
            seen.add(frame["type"])
            if frame["type"] == "operation_finished":
                self.assertIn("StreamFailed", frame["outcome"])
                break
        else:
            self.fail("SSE did not report the completed operation")
        stream.close()
        self.assertIn("session_event", seen)
        state = self.api("GET", f"/api/sessions/{sid}")
        self.assertIn("StreamFailed", state["status"]["last_operation"]["outcome"])
        self.assertLess(len(json.dumps(state)), 1 << 20)
        timeline = self.api("GET", f"/api/sessions/{sid}/history?include_outcomes=true&limit=5")
        self.assertLess(len(json.dumps(timeline)), 1 << 20)
        self.assertTrue(any("StreamFailed" in item["content"]["value"].get("Finished", {})
                            for item in timeline["items"] if item["content"]["kind"] == "event"))

        # An older index may still contain a full stored outcome. Reads must project it too.
        self.stop()
        with sqlite3.connect(self.root / "data" / "management.sqlite") as db:
            record = json.loads(db.execute("SELECT record FROM sessions WHERE id=?", (sid,)).fetchone()[0])
            record["status"]["last_operation"]["outcome"]["StreamFailed"]["blocks"] = ["x" * (2 << 20)]
            db.execute("UPDATE sessions SET record=? WHERE id=?", (json.dumps(record), sid))
        self.start()
        self.assertLess(len(json.dumps(self.api("GET", f"/api/sessions/{sid}"))), 1 << 20)
        listing = self.api("GET", "/api/sessions?limit=10")
        self.assertLess(len(json.dumps(listing)), 1 << 20)

    def test_chat_instruction_roles_follow_each_vendor(self):
        snapshot = self.api("GET", "/api/config")
        mock = snapshot["config"]["providers"]["mock"]
        # Where each vendor takes instructions: the official wire keeps both roles anywhere;
        # DeepSeek, Zhipu and Kimi refuse `developer` but take `system` anywhere; the rest take one
        # leading `system` message and later instructions as user input.
        placements = {"openai_chat": "native", "deepseek_chat": "system", "zai_chat": "system",
                      "kimi_k2_chat": "system", "kimi_k3_chat": "system", "qwen_chat": "leading",
                      "minimax_chat": "leading", "mimo_chat": "leading", "tokenhub_chat": "leading",
                      "mistral_chat": "leading", "compatible_chat": "leading"}
        for protocol in placements:
            snapshot["config"]["providers"][f"roles-{protocol}"] = dict(mock, protocol=protocol)
        self.api("PUT", "/api/config", snapshot)
        def text(role, value):
            return {role: {"content": [{"Text": {"text": value}}]}}
        conversation = [text("System", "system rule"),
                        {"Developer": {"fixed": True, "content": [{"Text": {"text": "pinned rule"}}]}},
                        text("User", "hi"), text("Assistant", "hello"),
                        {"Developer": {"fixed": False, "content": [{"Text": {"text": "later rule"}}]}},
                        text("User", "ok?")]
        expected = {
            "native": [("system", "system rule"), ("developer", "pinned rule"), ("user", "hi"),
                       ("assistant", "hello"), ("developer", "later rule"), ("user", "ok?")],
            "system": [("system", "system rule"), ("system", "pinned rule"), ("user", "hi"),
                       ("assistant", "hello"), ("system", "later rule"), ("user", "ok?")],
            "leading": [("system", "system rule\n\npinned rule"), ("user", "hi"),
                        ("assistant", "hello"), ("user", "later rule"), ("user", "ok?")],
        }
        for protocol, placement in placements.items():
            with self.subTest(protocol=protocol):
                self.api("POST", f"/api/providers/roles-{protocol}/call",
                         {"model": "test", "stream": False, "tools": [], "conversation": conversation})
                messages = self.upstream.requests[-1]["messages"]
                self.assertEqual([(m["role"], m["content"]) for m in messages], expected[placement])

    def test_direct_model_modes(self):
        request = {"model": "test", "stream": False, "tools": [], "conversation": [{"User": {"content": [{"Text": {"text": "hello"}}]}}]}
        result = self.api("POST", "/api/providers/mock/call", request)
        self.assertIn("hello from upstream", json.dumps(result))
        request["stream"] = True
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request("POST", "/api/providers/mock/call", json.dumps(request), {"Content-Type": "application/json", "Authorization": "Bearer test-secret", "X-Wish-Api-Contract": "6"})
        response = connection.getresponse()
        data = response.read().decode()
        connection.close()
        self.assertEqual(response.status, 200)
        self.assertIn("event: model_event", data)
        self.assertIn("retained partial", data)
        self.assertIn("event: done", data)

    def test_codex_reasoning_replay_keeps_required_summary(self):
        self.stop()
        config = json.loads(self.config.read_text())
        config["providers"]["codex"] = {
            "protocol": "codex_responses", "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
            "path": "/codex/responses", "auth": "none",
        }
        self.config.write_text(json.dumps(config))
        self.start()
        for model, expected_summary in [("codex-empty-summary", []),
                                        ("codex-summary", [{"type": "summary_text", "text": "Brief reasoning summary."}])]:
            sid = self.api("POST", "/api/sessions", {"provider": "codex", "cwd": str(self.root),
                "config": {"model": model, "stream": True, "tools": [], "run": {"tools": "Serial"}}}, 201)["session"]["id"]
            for _ in range(2):
                self.enqueue(sid)
                self.api("POST", f"/api/sessions/{sid}/run", expected=202)
                outcome = self.wait_finished(sid)
                self.assertEqual(outcome["status"]["last_operation"]["outcome"], "Completed")
            requests = [body for body in self.upstream.requests if body.get("model") == model]
            self.assertEqual(len(requests), 2)
            replayed = [item for item in requests[1]["input"] if item.get("type") == "reasoning"]
            self.assertEqual(replayed, [{"type": "reasoning", "summary": expected_summary,
                                         "encrypted_content": "opaque-reasoning"}])

    def test_reasoning_replay_shapes_across_protocols(self):
        protocols = ["openai_responses", "plaintext_responses", "zai_chat", "anthropic_messages",
                     "google_generate_content", "google_interactions", "bedrock_converse",
                     "mistral_conversations"]
        self.stop()
        config = json.loads(self.config.read_text())
        for protocol in protocols:
            config["providers"][protocol] = {
                "protocol": protocol, "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
                "path": f"/replay/{protocol}", "auth": "none",
            }
        self.config.write_text(json.dumps(config))
        self.start()
        requests = {}
        for protocol in protocols:
            with self.subTest(protocol=protocol):
                sid = self.api("POST", "/api/sessions", {"provider": protocol, "cwd": str(self.root),
                    "config": {"model": "test", "stream": False, "max_output_tokens": 2048,
                               "tools": [], "run": {"tools": "Serial"}}}, 201)["session"]["id"]
                for _ in range(2):
                    self.enqueue(sid)
                    self.api("POST", f"/api/sessions/{sid}/run", expected=202)
                    outcome = self.wait_finished(sid)
                    self.assertEqual(outcome["status"]["last_operation"]["outcome"], "Completed")
                requests[protocol] = [body for (path, _), body in zip(self.upstream.request_headers,
                    self.upstream.requests) if path == f"/replay/{protocol}"][1]
        reasoning = "A short thought."
        signature = "opaque-signature"
        for protocol in ["openai_responses", "plaintext_responses"]:
            item = next(item for item in requests[protocol]["input"] if item.get("type") == "reasoning")
            self.assertIn("summary", item)
            if protocol == "openai_responses":
                self.assertEqual(item["encrypted_content"], "opaque-reasoning")
            else:
                self.assertEqual(item["content"], [{"type": "reasoning_text", "text": reasoning}])
        chat = next(message for message in requests["zai_chat"]["messages"]
                    if message.get("role") == "assistant")
        self.assertEqual(chat["reasoning_content"], reasoning)
        anthropic = next(message for message in requests["anthropic_messages"]["messages"]
                         if message.get("role") == "assistant")["content"][0]
        self.assertEqual(anthropic, {"type": "thinking", "thinking": reasoning, "signature": signature})
        google = next(message for message in requests["google_generate_content"]["contents"]
                      if message.get("role") == "model")["parts"][0]
        self.assertEqual(google, {"thought": True, "text": reasoning, "thoughtSignature": signature})
        interaction = next(step for step in requests["google_interactions"]["input"]
                           if step.get("type") == "thought")
        self.assertEqual(interaction["signature"], signature)
        self.assertEqual(interaction["summary"], [{"type": "text", "text": reasoning}])
        bedrock = next(message for message in requests["bedrock_converse"]["messages"]
                       if message.get("role") == "assistant")["content"][0]["reasoningContent"]
        self.assertEqual(bedrock, {"reasoningText": {"text": reasoning, "signature": signature}})
        mistral = next(entry for entry in requests["mistral_conversations"]["inputs"]
                       if entry.get("role") == "assistant")["content"][0]
        self.assertEqual(mistral["type"], "thinking")
        self.assertEqual(mistral["thinking"], [{"type": "text", "text": reasoning}])

    def test_switch_reasoning_formats_keeps_answers_without_foreign_opaque_blocks(self):
        self.stop()
        config = json.loads(self.config.read_text())
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        for protocol in ("anthropic_messages", "google_generate_content", "openai_responses",
                         "zai_chat", "bedrock_converse"):
            config["providers"][protocol] = {"protocol": protocol, "base_url": base,
                "path": f"/replay/{protocol}", "auth": "none"}
        self.config.write_text(json.dumps(config))
        self.start()

        def run(sid):
            self.enqueue(sid)
            self.api("POST", f"/api/sessions/{sid}/run", expected=202)
            self.assertEqual(self.wait_finished(sid)["status"]["last_operation"]["outcome"], "Completed")

        def make(provider):
            return self.api("POST", "/api/sessions", {"provider": provider, "cwd": str(self.root),
                "config": {"model": "test", "stream": False, "max_output_tokens": 2048,
                           "tools": [], "run": {"tools": "Serial"}}}, 201)["session"]["id"]

        def switch(sid, provider):
            config = self.api("GET", f"/api/sessions/{sid}")["status"]["config"]
            self.api("PATCH", f"/api/sessions/{sid}", {"provider": provider, "config": config})

        def last_request(protocol):
            return next(body for (path, _), body in reversed(list(zip(
                self.upstream.request_headers, self.upstream.requests))) if path == f"/replay/{protocol}")

        # A Claude proof must not be emitted as a Gemini thought signature or Responses ciphertext.
        sid = make("anthropic_messages")
        run(sid)
        switch(sid, "google_generate_content")
        run(sid)
        parts = next(m["parts"] for m in last_request("google_generate_content")["contents"]
                     if m.get("role") == "model")
        self.assertIn({"text": "answer"}, parts)
        self.assertFalse(any(p.get("thoughtSignature") == "opaque-signature" for p in parts))
        switch(sid, "openai_responses")
        run(sid)
        self.assertFalse(any(i.get("encrypted_content") == "opaque-signature"
                             for i in last_request("openai_responses")["input"]))

        # The Gemini proof must not masquerade as a Claude thinking signature.
        sid = make("google_generate_content")
        run(sid)
        switch(sid, "anthropic_messages")
        run(sid)
        blocks = [b for m in last_request("anthropic_messages")["messages"]
                  if m["role"] == "assistant" for b in m["content"]]
        self.assertTrue(any(b.get("text") == "answer" for b in blocks))
        self.assertFalse(any(b.get("signature") == "opaque-signature" for b in blocks))

        # Responses ciphertext has no meaning on Bedrock; plain-text vendors still see the answer.
        sid = make("openai_responses")
        run(sid)
        switch(sid, "bedrock_converse")
        run(sid)
        blocks = [b for m in last_request("bedrock_converse")["messages"]
                  if m["role"] == "assistant" for b in m["content"]]
        self.assertTrue(any(b.get("text") == "answer" for b in blocks))
        self.assertFalse(any("redactedContent" in b.get("reasoningContent", {}) for b in blocks))
        switch(sid, "zai_chat")
        run(sid)
        self.assertTrue(any(m.get("content") == "answer" for m in last_request("zai_chat")["messages"]))

    def test_legacy_reasoning_without_kind_is_readable_but_opaque_data_is_not_replayed(self):
        self.stop()
        config = json.loads(self.config.read_text())
        config["providers"]["google-replay"] = {
            "protocol": "google_generate_content", "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
            "path": "/replay/google_generate_content", "auth": "none",
        }
        self.config.write_text(json.dumps(config))
        self.start()
        sid = self.api("POST", "/api/sessions", {"provider": "google-replay", "cwd": str(self.root),
            "config": {"model": "test", "stream": False, "tools": [],
                       "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertEqual(self.wait_finished(sid)["status"]["last_operation"]["outcome"], "Completed")
        self.stop()
        with sqlite3.connect(self.root / "data" / "wish.sqlite") as db:
            rows = db.execute("SELECT list, position, value FROM wish_items").fetchall()
            updated = 0
            for list_id, position, raw in rows:
                value = json.loads(raw)
                message = value.get("message", {}) if isinstance(value, dict) else {}
                reasoning = message.get("Reasoning") if isinstance(message, dict) else None
                if reasoning is None:
                    continue
                self.assertEqual(reasoning.pop("opaque_kind", None), "GoogleSignature")
                reasoning["signature"] = "unknown-format-signature"
                db.execute("UPDATE wish_items SET value=? WHERE list=? AND position=?",
                           (json.dumps(value).encode(), list_id, position))
                updated += 1
            self.assertGreater(updated, 0)
        self.start()
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        finished = self.wait_finished(sid)
        self.assertEqual(finished["status"]["last_operation"].get("outcome"), "Completed", finished["status"]["last_operation"])
        parts = [p for m in self.upstream.requests[-1]["contents"] if m["role"] == "model"
                 for p in m["parts"]]
        self.assertTrue(any(p.get("text") == "answer" for p in parts))
        self.assertFalse(any(p.get("thoughtSignature") == "unknown-format-signature" for p in parts))
        # The session still loads and its historical reasoning remains inspectable.
        reasoning = self.api("POST", f"/api/sessions/{sid}/history/query", {
            "filter": {"kind": "message", "message_types": ["reasoning"]},
        })["items"]
        self.assertTrue(reasoning)
        stored = self.api("GET", f"/api/sessions/{sid}/history/{reasoning[0]['record']['sequence']}")
        self.assertIn("unknown-format-signature", json.dumps(stored))

    def test_google_tool_json_schema(self):
        self.stop()
        config = json.loads(self.config.read_text())
        config["providers"]["google-replay"] = {
            "protocol": "google_generate_content", "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
            "path": "/replay/google_generate_content", "auth": "none",
        }
        self.config.write_text(json.dumps(config))
        self.start()
        sid = self.create(model="gemini-4-helium", provider="google-replay", shell=True)
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        status = self.wait_finished(sid)["status"]
        self.assertEqual(status["last_operation"]["outcome"], "Completed")
        declarations = self.upstream.requests[-1]["tools"][0]["functionDeclarations"]
        schemas = {d["name"]: d["parametersJsonSchema"] for d in declarations}
        self.assertTrue(all("parameters" not in d for d in declarations))
        self.assertFalse(schemas["perceive"]["additionalProperties"])
        self.assertFalse(schemas["shell"]["additionalProperties"])
        self.assertEqual(schemas["shell"]["properties"]["timeout"]["exclusiveMinimum"], 0)

    def test_google_stream_keeps_each_signed_thought_part(self):
        self.stop()
        config = json.loads(self.config.read_text())
        config["providers"]["google-replay"] = {
            "protocol": "google_generate_content", "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
            "path": "/replay/google_generate_content", "auth": "none",
        }
        self.config.write_text(json.dumps(config))
        self.start()
        sid = self.api("POST", "/api/sessions", {"provider": "google-replay", "cwd": str(self.root),
            "config": {"model": "two-signed-thoughts", "stream": True, "tools": [],
                       "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        for _ in range(2):
            self.enqueue(sid)
            self.api("POST", f"/api/sessions/{sid}/run", expected=202)
            outcome = self.wait_finished(sid)
            self.assertEqual(outcome["status"]["last_operation"]["outcome"], "Completed")
        requests = self.upstream.requests
        self.assertEqual(len(requests), 2)
        model_turn = next(message for message in requests[1]["contents"] if message.get("role") == "model")
        thoughts = [part for part in model_turn["parts"] if part.get("thought") is True]
        self.assertEqual(thoughts, [
            {"thought": True, "text": "first thought", "thoughtSignature": "first-signature"},
            {"thought": True, "text": "second thought", "thoughtSignature": "second-signature"},
        ])

    def test_interactions_replays_original_thought_summary_parts(self):
        self.stop()
        config = json.loads(self.config.read_text())
        config["providers"]["interactions-replay"] = {
            "protocol": "google_interactions", "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
            "path": "/replay/google_interactions", "auth": "none",
        }
        self.config.write_text(json.dumps(config))
        self.start()
        sid = self.api("POST", "/api/sessions", {"provider": "interactions-replay", "cwd": str(self.root),
            "config": {"model": "multipart-thought", "stream": False, "tools": [],
                       "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        for _ in range(2):
            self.enqueue(sid)
            self.api("POST", f"/api/sessions/{sid}/run", expected=202)
            outcome = self.wait_finished(sid)
            self.assertEqual(outcome["status"]["last_operation"]["outcome"], "Completed")
        requests = [body for body in self.upstream.requests if body.get("model") == "multipart-thought"]
        self.assertEqual(len(requests), 2)
        thought = next(step for step in requests[1]["input"] if step.get("type") == "thought")
        self.assertEqual(thought, {"type": "thought", "signature": "opaque-signature", "summary": [
            {"type": "text", "text": "First."},
            {"type": "image", "mime_type": "image/png", "data": "aW1hZ2U="},
            {"type": "text", "text": "Second."},
        ]})

    def test_interactions_stream_replays_original_thought_summary_parts(self):
        self.stop()
        config = json.loads(self.config.read_text())
        config["providers"]["interactions-replay"] = {
            "protocol": "google_interactions", "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
            "path": "/replay/google_interactions", "auth": "none",
        }
        self.config.write_text(json.dumps(config))
        self.start()
        sid = self.api("POST", "/api/sessions", {"provider": "interactions-replay", "cwd": str(self.root),
            "config": {"model": "multipart-thought-stream", "stream": True, "tools": [],
                       "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        for _ in range(2):
            self.enqueue(sid)
            self.api("POST", f"/api/sessions/{sid}/run", expected=202)
            outcome = self.wait_finished(sid)
            self.assertEqual(outcome["status"]["last_operation"]["outcome"], "Completed")
        requests = [body for body in self.upstream.requests if body.get("model") == "multipart-thought-stream"]
        self.assertEqual(len(requests), 2)
        thought = next(step for step in requests[1]["input"] if step.get("type") == "thought")
        self.assertEqual(thought, {"type": "thought", "signature": "opaque-signature", "summary": [
            {"type": "text", "text": "First."},
            {"type": "image", "mime_type": "image/png", "data": "aW1hZ2U="},
            {"type": "text", "text": "Second."},
        ]})

    def test_official_code_agent_identifiers(self):
        self.stop()
        config = json.loads(self.config.read_text())
        upstream = f"http://127.0.0.1:{self.upstream.server_port}"
        config["providers"].update({
            "openai-agent": {"preset": "openai", "protocol": "openai_responses",
                             "base_url": upstream, "path": "/replay/openai_responses", "auth": "none"},
            "codex-agent": {"preset": "openai_codex", "protocol": "codex_responses",
                            "base_url": upstream, "path": "/codex/responses", "auth": "none",
                            "credentials": {"account_id": "test-account"},
                            "headers": {"User-Agent": "codex_cli_rs/0.156.1"},
                            "compaction": "openai_responses_streamed"},
            "claude-agent": {"preset": "anthropic", "protocol": "anthropic_messages",
                             "base_url": upstream, "path": "/replay/anthropic_messages", "auth": "none"},
        })
        self.config.write_text(json.dumps(config))
        self.start()
        for provider, model, stream in [("openai-agent", "openai-agent", False),
                                        ("codex-agent", "codex-agent", True),
                                        ("claude-agent", "claude-agent", False)]:
            sid = self.api("POST", "/api/sessions", {"provider": provider, "cwd": str(self.root),
                "config": {"model": model, "stream": stream, "max_output_tokens": None if stream else 2048,
                           "reasoning": {"effort": "ultra"} if provider == "codex-agent" else None,
                           "tools": [], "run": {"tools": "Serial"}}}, 201)["session"]["id"]
            for _ in range(2):
                self.enqueue(sid)
                self.api("POST", f"/api/sessions/{sid}/run", expected=202)
                outcome = self.wait_finished(sid)
                self.assertEqual(outcome["status"]["last_operation"]["outcome"], "Completed")
            paired = [(body, {k.lower(): v for k, v in raw.items()})
                      for (_, raw), body in zip(self.upstream.request_headers, self.upstream.requests)
                      if body.get("model") == model]
            self.assertEqual(len(paired), 2)
            for body, headers in paired:
                if provider == "claude-agent":
                    self.assertTrue(headers["user-agent"].startswith("wish/"))
                    self.assertEqual(headers["x-app"], "cli")
                    self.assertEqual(headers["x-claude-code-session-id"], sid)
                    self.assertEqual(json.loads(body["metadata"]["user_id"])["session_id"], sid)
                else:
                    self.assertEqual(headers["user-agent"], "codex_cli_rs/0.172.0")
                    self.assertEqual(headers["originator"], "codex_cli_rs")
                    self.assertEqual(body["client_metadata"]["session_id"], sid)
                    self.assertEqual(body["client_metadata"]["thread_id"], sid)
                    self.assertEqual(body["prompt_cache_key"], sid)
                    if provider == "codex-agent":
                        self.assertEqual(headers["session-id"], sid)
                        self.assertEqual(headers["thread-id"], sid)
                        self.assertEqual(headers["x-client-request-id"], sid)
                        self.assertEqual(body["reasoning"]["effort"], "ultra")

        self.api("POST", "/api/providers/codex-agent/compact", {
            "model": "codex-agent", "conversation": [{"User": {"content": [{"Text": {"text": "hello"}}]}}],
        })
        body, raw_headers = next((body, raw) for (_, raw), body in zip(
            self.upstream.request_headers, self.upstream.requests)
            if any(item.get("type") == "compaction_trigger" for item in body.get("input", [])))
        headers = {key.lower(): value for key, value in raw_headers.items()}
        self.assertEqual(body["client_metadata"]["session_id"], headers["session-id"])
        self.assertEqual(body["client_metadata"]["thread_id"], headers["thread-id"])
        self.assertEqual(body["prompt_cache_key"], headers["session-id"])
