"""Local model/protocol fixture; never contacts a paid provider."""
import base64
from http.server import BaseHTTPRequestHandler
import json
import re
from pathlib import Path
import shlex
import time
from urllib.parse import parse_qs

class Upstream(BaseHTTPRequestHandler):
    @staticmethod
    def group_to_answer(content):
        """The group a mock member answers a message in: one the user posted there, or one that
        writes @ - tests decide who talks, so sessions do not answer one another forever."""
        text = content if isinstance(content, str) else "".join(p.get("text", "") for p in content)
        found = re.match(r'\[Group "(.+)" · from (.+)\]\n', text)
        if found and (found.group(2) == "the user" or "@" in text[found.end():]):
            return found.group(1)
        return None
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def reply(self, value, status=200):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/v1internal/operations/"):
            from wish_test.google_subscription import handle
            if handle(self, b""):
                return
        if "/search?" in self.path:
            self.server.searches.append((self.path, {k.lower(): v for k, v in self.headers.items()}, None))
            if self.path.startswith("/html-only/"):
                data = b"<html><body>Forbidden</body></html>"
                self.send_response(403)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif self.path.startswith("/brave/"):
                self.reply({"type": "search", "web": {"results": [{"title": "Brave result", "url": "https://brave.example.com/a",
                    "description": "From Brave.", "page_age": "2026-09-28T10:00:00", "profile": {"name": "Example"}}]}})
            else:
                self.reply({"query": "Wish", "results": [{"title": "SearXNG result", "url": "https://searx.example.com/a",
                    "content": "From the engines.", "publishedDate": None}], "unresponsive_engines": [["startpage", "CAPTCHA"]]})
            return
        if self.path.partition("?")[0] == "/backend-api/codex/models":
            self.server.codex_catalog_request = (self.path, {k.lower(): v for k, v in self.headers.items()})
            self.reply({"models": self.server.codex_models})
            return
        if self.path == "/v1/models":
            self.server.catalog_auth.append(self.headers.get("Authorization"))
            if self.headers.get("Authorization") == "Bearer refused-key":
                self.reply({"error": {"message": "Incorrect API key provided", "type": "invalid_request_error"}}, 401)
                return
            self.reply({"object": "list", "data": [{"id": "local-model", "object": "model"}]})
            return
        if self.path == "/api/monitor/usage/quota/limit":
            self.reply({"success": True, "code": 200, "data": {"level": "max", "limits": [
                {"type": "TOKENS_LIMIT", "unit": 6, "number": 1, "percentage": 9, "nextResetTime": 1790587039983},
                {"type": "TIME_LIMIT", "unit": 5, "number": 1, "usage": 4000, "currentValue": 4, "remaining": 3996,
                 "percentage": 1, "usageDetails": [{"modelCode": "search-prime", "usage": 4}, {"modelCode": "zread", "usage": 0}]}]}})
            return
        if self.path == "/user/balance":
            self.server.account_auth.append(self.headers.get("Authorization"))
            self.reply({"is_available": True, "balance_infos": [
                {"currency": "CNY", "total_balance": "3.51", "granted_balance": "0.00", "topped_up_balance": "3.51"}]})
            return
        if self.path == "/v1/magpie/quotas":
            self.server.account_auth.append(self.headers.get("Authorization"))
            self.reply({"object": "list", "data": [
                {"provider": "codex", "name": "Codex", "kind": "subscription", "plan": "plus", "user": "me@example.com",
                 "windows": [{"name": "5h", "used": 12.5, "remaining": 87.5, "resetsAt": "2026-10-09T14:30:00Z"},
                             {"name": "Weekly", "used": 40, "remaining": 60}]},
                {"provider": "codex", "name": "Codex", "kind": "subscription", "user": "other@example.com",
                 "windows": [], "error": "signed out"},
                {"provider": "copilot", "name": "Copilot", "kind": "subscription", "windows": [
                    {"name": "Chat requests", "unlimited": True, "used": 0, "remaining": 100}]},
                {"provider": "deepseek", "name": "DeepSeek", "kind": "balance", "windows": [], "balance": "¥12.34"}]})
            return
        if self.path.startswith("/copilot_internal/"):
            headers = {k.lower(): v for k, v in self.headers.items()}
            self.server.github_requests.append((self.path, headers))
            if headers.get("authorization") != "token gho-test":
                self.reply({"message": "Bad credentials"}, 401)
            elif self.path == "/copilot_internal/v2/token":
                self.server.copilot_sessions += 1
                # The first session ends within the renewal margin, so a restart renews it.
                lifetime = 60 if self.server.copilot_sessions == 1 else 1800
                self.reply({"token": f"copilot-session-{self.server.copilot_sessions}",
                            "expires_at": int(time.time()) + lifetime, "refresh_in": lifetime - 300})
            else:
                self.reply({"copilot_plan": "individual", "access_type_sku": "monthly_subscriber",
                            "quota_reset_date": "2026-11-01", "quota_snapshots": {
                                "chat": {"unlimited": True, "entitlement": 0, "percent_remaining": 100},
                                "completions": {"unlimited": False, "entitlement": 0, "quota_remaining": 0},
                                "premium_interactions": {"unlimited": False, "entitlement": "300",
                                    "quota_remaining": "225", "percent_remaining": 75, "quota_reset_at": 1793491200}}})
            return
        if self.path == "/copilot/models":
            self.server.catalog_auth.append(self.headers.get("Authorization"))
            self.reply({"object": "list", "data": [
                {"id": "gpt-6-sol", "name": "GPT-6 Sol", "vendor": "OpenAI", "model_picker_enabled": True,
                 "capabilities": {"type": "chat", "limits": {"max_context_window_tokens": 400000, "max_output_tokens": 128000}},
                 "policy": {"state": "enabled"}},
                {"id": "claude-opus-5.5", "name": "Claude Opus 5.5", "vendor": "Anthropic", "model_picker_enabled": True,
                 "capabilities": {"type": "chat", "limits": {"max_context_window_tokens": 200000}},
                 "policy": {"state": "unconfigured", "terms": "Enable access"}},
                {"id": "gpt-4.1-2025-04-14", "model_picker_enabled": False, "capabilities": {"type": "chat"}},
                {"id": "text-embedding-3-small", "capabilities": {"type": "embeddings"}}]})
            return
        self.send_error(404)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        from wish_test.google_subscription import handle as google_subscription
        if google_subscription(self, raw):
            return
        if self.path.startswith("/login/"):
            form = parse_qs(raw.decode())
            self.server.github_requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, form))
            if self.path == "/login/device/code":
                self.reply({"device_code": "device-1", "user_code": "WISH-1234", "verification_uri": "https://github.com/login/device",
                            "expires_in": 900, "interval": 0})
            elif sum(path == "/login/oauth/access_token" for path, *_ in self.server.github_requests) == 1:
                # GitHub answers a pending code with 200 and an error.
                self.reply({"error": "authorization_pending", "error_description": "The authorization request is still pending."})
            else:
                self.reply({"access_token": "gho-test", "token_type": "bearer", "scope": "read:user"})
            return
        if self.path == "/oauth/token":
            body = parse_qs(raw.decode()) if self.headers.get("Content-Type", "").startswith("application/x-www-form-urlencoded") else json.loads(raw)
            grant = body.get("grant_type")
            grant = grant[0] if isinstance(grant, list) else grant
            self.server.oauth_grants.append((grant, body))
            def jwt(claims):
                payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
                return "header." + payload + ".signature"
            self.reply({
                "access_token": jwt({"exp": int(time.time()) + (15 if grant == "authorization_code" else 3600)}),
                "refresh_token": "refresh-2" if grant == "refresh_token" else "refresh-1",
                "id_token": jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "account-test"}}),
            })
            return
        body = json.loads(raw)
        if self.path in ("/v1/tools/fetch", "/reader", "/jina/"):
            self.server.searches.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            page = {"title": "Reader fixture", "content": "甲乙" * 11000 + "END"}
            self.reply({"reader_result": page} if self.path == "/reader" else {"data": page} if self.path == "/jina/" else page)
            return
        if self.path == "/web_search":
            self.server.searches.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            self.reply({"search_result": [{"title": "ZAI result", "content": "A page excerpt", "link": "https://example.com/zai", "media": "Example", "publish_date": "2026-10-25"}]})
            return
        if self.path.endswith("/search"):
            self.server.searches.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            if self.path.startswith("/mm/"):
                self.reply({"base_resp": {"status_code": 2056, "status_msg": "usage limit exceeded, wait for the next window"}})
                return
            if self.path.startswith("/down/"):
                data = json.dumps({"detail": {"error": "This request exceeds your plan's set usage limit."}}).encode()
                self.send_response(432)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if self.path.endswith("/v1/tools/search"):
                self.reply({"results": [
                    {"rerank_score": 2.4, "title": "Wish docs", "url": "https://docs.example.com/wish", "snippet": "A line for display.",
                     "summary": "A summary written for models.", "content": "", "site_name": "Example Docs", "site_icon": None,
                     "date": "2026-06-01T00:00:00+00:00", "authority": 3},
                    {"rerank_score": 1.0, "title": "Elsewhere", "url": "https://other.example.org/", "snippet": "Off the allowed domain.",
                     "summary": "Off the allowed domain.", "content": "", "site_name": None, "site_icon": None, "date": None,
                     "authority": -1}]})
                return
            if self.path.endswith("/alpha/search"):
                if "response_length" in body:
                    self.send_error(400, "Unknown parameter: response_length")
                    return
                self.reply({"output": "digest for GPT", "encrypted_output": "opaque", "results": [
                    {"type": "text_result", "ref_id": "turn0search0", "domain": "example.com", "title": "Wish on the web",
                     "snippet": "What the page says.", "url": "https://example.com/wish"},
                    {"type": "image_result", "ref_id": "turn0image0", "url": "https://example.com/wish.png"}]})
                return
            self.reply({"query": body["query"], "results": [
                {"title": "Wish docs", "url": "https://docs.example.com/wish", "content": "Configure Wish.",
                 "published_date": "Tue, 11 Mar 2025 17:00:00 GMT", "score": 0.9},
                {"title": "Elsewhere", "url": "https://other.example.org/", "content": "Not on the allowed domain."}]})
            return
        self.server.requests.append(body)
        self.server.request_headers.append((self.path, dict(self.headers)))
        if self.path.endswith(":countTokens"):
            self.server.google_counts.append((self.path, self.headers.get("x-goog-api-key"), body))
            self.reply({"totalTokens": 17})
            return
        if self.path.endswith("/input_tokens"):
            self.reply({"input_tokens": 17})
            return
        if self.path.endswith("/compact"):
            self.reply({"output": [{"type": "compaction", "id": "compact-1", "encrypted_content": "opaque-context"}],
                        "usage": {"input_tokens": 17, "output_tokens": 3}})
            return
        if self.path == "/v1/responses":
            if "Write a self-contained handoff of that history" in raw.decode():
                self.server.handoff_requests.append(body)
                if self.server.fail_handoff:
                    data = json.dumps({"error": {"type": "internal_error", "message": "handoff failure fixture"}}).encode()
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                events = [
                    {"type": "response.content_part.added", "item_id": "handoff-1",
                     "part": {"type": "output_text", "text": ""}},
                    {"type": "response.output_text.delta", "item_id": "handoff-1",
                     "delta": "Handoff: the earlier goal was to preserve alpha."},
                    {"type": "response.output_item.done", "item": {"type": "message", "id": "handoff-1", "status": "completed"}},
                    {"type": "response.completed", "response": {"status": "completed",
                     "usage": {"input_tokens": 17, "output_tokens": 11}}},
                ]
                data = "".join("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n" for event in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    if self.server.handoff_hold:
                        first = data.index(b"\n\n") + 2
                        self.wfile.write(data[:first])
                        self.wfile.flush()
                        self.server.handoff_started.set()
                        self.server.handoff_release.wait(15)
                        self.wfile.write(data[first:])
                    else:
                        self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if body.get("model") == "handoff-slow-old":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                try:
                    events = [
                        {"type": "response.content_part.added", "item_id": "slow-msg",
                         "part": {"type": "output_text", "text": ""}},
                        {"type": "response.output_text.delta", "item_id": "slow-msg", "delta": "old answer"},
                    ]
                    for event in events:
                        self.wfile.write(("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n").encode())
                    self.wfile.flush()
                    self.server.partial_sent.set()
                    self.server.release.wait(15)
                    done = {"type": "response.completed", "response": {"status": "completed",
                            "usage": {"input_tokens": 17, "output_tokens": 3}}}
                    self.wfile.write(("event: response.completed\ndata: " + json.dumps(done) + "\n\n").encode())
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if body.get("model") == "handoff-tool-tail" and not any(
                    item.get("type") == "function_call_output" for item in body.get("input", [])):
                self.reply({"status": "completed", "output": [{"type": "function_call",
                            "call_id": "tail-call", "name": "shell",
                            "arguments": json.dumps({"command": "printf retained-tail"})}],
                            "usage": {"input_tokens": 17, "output_tokens": 3}})
                return
            self.reply({"status": "completed", "output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "responses answer"}]}],
                        "usage": {"input_tokens": 17, "output_tokens": 3}})
            return
        if self.path == "/codex/responses":
            if "Write a self-contained handoff of that history" in raw.decode():
                self.server.handoff_requests.append(body)
                events = [
                    {"type": "response.content_part.added", "item_id": "handoff-codex",
                     "part": {"type": "output_text", "text": ""}},
                    {"type": "response.output_text.delta", "item_id": "handoff-codex",
                     "delta": "Handoff: Codex preserved the earlier goal."},
                    {"type": "response.output_item.done", "item": {"type": "message", "id": "handoff-codex", "status": "completed"}},
                    {"type": "response.completed", "response": {"status": "completed",
                     "usage": {"input_tokens": 17, "output_tokens": 9}}},
                ]
                data = "".join("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n" for event in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if body.get("model") == "huge-reasoning":
                opaque = "x" * 2048
                events = []
                for index in range(800):
                    item_id = f"rs-{index}"
                    events.append({"type": "response.output_item.added", "item": {"type": "reasoning", "id": item_id}})
                    events.append({"type": "response.output_item.done", "item": {
                        "type": "reasoning", "id": item_id, "status": "completed",
                        "summary": [], "encrypted_content": opaque}})
                data = "".join("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n" for event in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data) + 128))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)
                self.close_connection = True
                return
            if any(item.get("type") == "compaction_trigger" for item in body.get("input", [])):
                events = [
                    {"type": "response.output_item.done", "item": {"type": "compaction", "id": "compact-1",
                     "encrypted_content": "opaque-context"}},
                    {"type": "response.completed", "response": {"status": "completed",
                     "usage": {"input_tokens": 17, "output_tokens": 3}}},
                ]
                data = "".join("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n" for event in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            replayed = [item for item in body["input"] if item.get("type") == "reasoning"]
            if replayed and any("summary" not in item for item in replayed):
                data = json.dumps({"error": {"code": "missing_required_parameter",
                    "message": "Missing required parameter: 'input[2].summary'."}}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            summary = "Brief reasoning summary." if body["model"] == "codex-summary" else ""
            reasoning = {"type": "reasoning", "id": "rs-1", "status": "completed",
                         "summary": ([{"type": "summary_text", "text": summary}] if summary else []),
                         "encrypted_content": "opaque-reasoning"}
            events = [{"type": "response.output_item.added", "item": {"type": "reasoning", "id": "rs-1"}}]
            if summary:
                events.append({"type": "response.reasoning_summary_text.delta", "item_id": "rs-1", "delta": summary})
            events.extend([
                {"type": "response.output_item.done", "item": reasoning},
                {"type": "response.content_part.added", "item_id": "msg-1",
                 "part": {"type": "output_text", "text": ""}},
                {"type": "response.output_text.delta", "item_id": "msg-1", "delta": "codex answer"},
                {"type": "response.output_item.done", "item": {"type": "message", "id": "msg-1", "status": "completed"}},
                {"type": "response.completed", "response": {"status": "completed",
                 "usage": {"input_tokens": 17, "output_tokens": 3}}},
            ])
            data = "".join("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n" for event in events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/replay/google_generate_content?alt=sse":
            chunks = [
                {"candidates": [{"content": {"parts": [{"thought": True, "text": "first thought",
                    "thoughtSignature": "first-signature"}]}}]},
                {"candidates": [{"content": {"parts": [{"thought": True, "text": "second thought",
                    "thoughtSignature": "second-signature"}]}}]},
                {"candidates": [{"content": {"parts": [{"text": "answer"}]}, "finishReason": "STOP"}]},
            ]
            data = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/replay/google_interactions" and body.get("model", "").startswith("multipart-thought"):
            interaction = {"status": "completed", "steps": [
                {"type": "thought", "signature": "opaque-signature", "summary": [
                    {"type": "text", "text": "First."},
                    {"type": "image", "mime_type": "image/png", "data": "aW1hZ2U="},
                    {"type": "text", "text": "Second."}]},
                {"type": "model_output", "content": [{"type": "text", "text": "answer"}]},
            ]}
            if body.get("stream"):
                event = {"type": "interaction.completed", "interaction": interaction}
                data = ("event: interaction.completed\ndata: " + json.dumps(event) + "\n\n").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.reply(interaction)
            return
        if self.path.startswith("/replay/"):
            protocol = self.path.removeprefix("/replay/")
            reasoning = "A short thought."
            signature = "opaque-signature"
            replies = {
                "openai_responses": {"status": "completed", "output": [
                    {"type": "reasoning", "encrypted_content": "opaque-reasoning",
                     "summary": [{"type": "summary_text", "text": reasoning}]},
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "answer"}]}]},
                "plaintext_responses": {"status": "completed", "output": [
                    {"type": "reasoning", "content": [{"type": "reasoning_text", "text": reasoning}],
                     "summary": []},
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "answer"}]}]},
                "zai_chat": {"choices": [{"message": {"content": "answer", "reasoning_content": reasoning},
                                         "finish_reason": "stop"}]},
                "anthropic_messages": {"content": [
                    {"type": "thinking", "thinking": reasoning, "signature": signature},
                    {"type": "text", "text": "answer"}], "stop_reason": "end_turn"},
                "google_generate_content": {"candidates": [{"content": {"parts": [
                    {"thought": True, "text": reasoning, "thoughtSignature": signature},
                    {"text": "answer"}]}, "finishReason": "STOP"}]},
                "google_interactions": {"status": "completed", "steps": [
                    {"type": "thought", "signature": signature,
                     "summary": [{"type": "text", "text": reasoning}]},
                    {"type": "model_output", "content": [{"type": "text", "text": "answer"}]}]},
                "bedrock_converse": {"output": {"message": {"content": [
                    {"reasoningContent": {"reasoningText": {"text": reasoning, "signature": signature}}},
                    {"text": "answer"}]}}, "stopReason": "end_turn"},
                "mistral_conversations": {"outputs": [{"type": "message.output", "content": [
                    {"type": "thinking", "thinking": [{"type": "text", "text": reasoning}]},
                    {"type": "text", "text": "answer"}]}]},
            }
            if protocol not in replies:
                self.send_error(404)
                return
            self.reply(replies[protocol])
            return
        if body.get("model") == "denied-model":
            data = json.dumps({"error": {"code": "model_not_found", "message": "model unavailable"}}).encode()
            self.send_response(404)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        messages = body.get("messages", [])
        standby_summary = any("Produce compact replacement context for one span" in json.dumps(message)
                              for message in messages)
        if self.server.hold_standby_summary and standby_summary:
            self.server.standby_summary_requests += 1
            self.server.standby_summary_started.set()
            if self.server.hold_first_span and self.server.hold_first_span not in messages[-1]['content']:
                self.server.standby_others_release.wait(15)
            else:
                self.server.standby_summary_release.wait(15)
        if standby_summary and self.server.fail_standby_summary and self.server.fail_standby_summary in messages[-1]['content']:
            return self.reply({'error': {'type': 'invalid_request_error', 'message': 'summary failure fixture'}}, 400)
        has_images = any(isinstance(m.get("content"), list) and any(b.get("type") == "image_url" for b in m["content"]) for m in messages)
        if body.get("model") in ["reject-image", "bad-image"] and has_images:
            data = json.dumps({"error": {"code": "image_input_not_supported" if body["model"] == "reject-image" else "invalid_image", "message": "does not support images" if body["model"] == "reject-image" else "invalid image data"}}).encode()
            self.send_response(400); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); return
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                if body["model"] == "retry-checkpoint" and not any(m["role"] == "tool" for m in messages):
                    delta = {"tool_calls":[{"index":0,"id":"once","type":"function","function":{"name":"shell","arguments":json.dumps({"command":"printf x >> retry-marker"})}}]}
                    for delta, reason in [(delta,None), ({},"tool_calls")]:
                        self.wfile.write(("data: " + json.dumps({"choices":[{"index":0,"delta":delta,"finish_reason":reason}]}) + "\n\n").encode())
                    self.wfile.write(b'data: [DONE]\n\n');self.wfile.flush();return
                for delta in [{"role": "assistant"}, {"content": "retained partial"}]:
                    self.wfile.write(("data: " + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}) + "\n\n").encode())
                    self.wfile.flush()
                if body["model"] == "naming-truncated" or (body["model"] == "retry-checkpoint" and getattr(self.server,"drop_checkpoint",False)):
                    return
                if body["model"] == "sampled":
                    time.sleep(2.2)
                if body["model"] == "slow" and "Generate a concise, descriptive title" not in json.dumps(messages):
                    self.server.partial_sent.set()
                    self.server.release.wait(15)
                self.wfile.write(b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if body["model"] == "background" and not any(m["role"] == "tool" for m in messages):
            message = {"role": "assistant", "content": None, "tool_calls": [{"id": "bg-call", "type": "function", "function": {"name": "shell", "arguments": json.dumps({"command": "wish task start -- 'sleep 0.5; printf background-done'"})}}]}
            finish = "tool_calls"
        elif body["model"] in ("ask", "ask-timeout", "ask-bad") and not any(m["role"] == "tool" for m in messages):
            form = {"questions": [
                {"type": "choice", "question": "Which database?", "header": "Database",
                 "options": [{"label": "SQLite"}, {"label": "PostgreSQL", "description": "a server"}]},
                {"type": "choice", "question": "Which platforms?", "options": ["Linux", "macOS", "Windows"], "multi_select": True},
                {"type": "text", "question": "Table prefix?", "placeholder": "app_"}]}
            if body["model"] == "ask-timeout":
                form["timeout_seconds"] = 1
            if body["model"] == "ask-bad":
                form = {"questions": [{"type": "choice", "question": "Only one?", "options": ["alone"]}]}
            message = {"role": "assistant", "tool_calls": [{"id": "ask-1", "type": "function", "function": {
                "name": "ask_user", "arguments": json.dumps(form)}}]}
            finish = "tool_calls"
        elif body["model"] == "fetch" and (not any(m["role"] == "tool" for m in messages) or "[Page incomplete:" in [m for m in messages if m["role"] == "tool"][-1]["content"]):
            results = [m for m in messages if m["role"] == "tool"]
            args = {"url": "https://example.com/article"} if not results else {"cursor": re.search(r"Continue with cursor ([^;]+);", results[-1]["content"]).group(1)}
            message = {"role": "assistant", "tool_calls": [{"id": f"fetch-{len(results)}", "type": "function", "function": {"name": "deepseek_fetch", "arguments": json.dumps(args)}}]}
            finish = "tool_calls"
        elif body["model"] == "search" and not any(m["role"] == "tool" for m in messages):
            tool = getattr(self.server, "search_tool", "tavily_search")
            arguments = {"query": "configure wish", "allowed_domains": ["example.com"]}
            if tool != "zai_search": arguments["recency"] = "month"
            if getattr(self.server, "search_service", None): arguments["service"] = self.server.search_service
            message = {"role": "assistant", "tool_calls": [{"id": "search-1", "type": "function", "function": {
                "name": tool, "arguments": json.dumps(arguments)}}]}
            finish = "tool_calls"
        elif body["model"] == "image" and not any(m["role"] == "tool" for m in messages):
            message = {"role": "assistant", "tool_calls": [{"id": f"view-{i}", "type": "function", "function": {
                "name": "perceive", "arguments": json.dumps({"path": path})}} for i, path in enumerate([self.server.image_path, self.server.image_path + ".missing"])]}
            finish = "tool_calls"
        elif body["model"] == "tool" and not any(m["role"] == "tool" for m in messages):
            message = {"role": "assistant", "tool_calls": [{"id": "shell-1", "type": "function", "function": {
                "name": "shell", "arguments": json.dumps({"command": "printf shell-ok", "timeout": 5})}}]}
            finish = "tool_calls"
        elif body["model"] == "preempt-tools" and messages[-1]["role"] == "user":
            content = messages[-1]["content"]
            text = content if isinstance(content, str) else "".join(p.get("text", "") for p in content)
            if text.startswith("["):
                if getattr(self.server, "preempt_hold", False):
                    self.server.preempt_entered.set()
                    self.server.preempt_release.wait(10)
                calls = json.loads(text)
                message = {"role":"assistant", "tool_calls":[{"id":f"preempt-{len(messages)}-{i}", "type":"function", "function":{"name":call["name"],"arguments":json.dumps(call["arguments"])}} for i,call in enumerate(calls)]}
                finish = "tool_calls"
            else:
                message, finish = {"role":"assistant", "content":"priority input received"}, "stop"
        elif body["model"] in ("session-request", "resource-request") and messages[-1]["role"] == "user":
            content = messages[-1]["content"]
            arguments = content if isinstance(content, str) else "".join(p.get("text", "") for p in content)
            message = {"role":"assistant", "tool_calls":[{"id":f"session-{len(messages)}", "type":"function", "function":{"name":"library" if body["model"] == "resource-request" else "session", "arguments":arguments}}]}
            finish = "tool_calls"
        elif body["model"] == "task-list" and messages[-1]["role"] == "user":
            message = {"role":"assistant", "tool_calls":[{"id":"task-direct", "type":"function", "function":{"name":"task", "arguments":json.dumps({"action":"list"})}}]}
            finish = "tool_calls"
        elif body["model"] == "edit-probe" and messages[-1]["role"] == "user":
            message = {"role": "assistant", "tool_calls": [{"id": "edit-1", "type": "function", "function": {
                "name": "shell", "arguments": json.dumps({"command": "printf 'secret-line\\n' > edited.txt", "edit": [str(Path(self.server.edit_root) / "edited.txt")]})}}]}
            finish = "tool_calls"
        elif body["model"] == "shell-probe" and messages[-1]["role"] == "user":
            message = {"role": "assistant", "tool_calls": [{"id": f"probe-{len(messages)}", "type": "function", "function": {
                "name": "shell", "arguments": json.dumps({"command": "printf probe-ok", "timeout": 5})}}]}
            finish = "tool_calls"
        elif body["model"] in ("run-command","simple-command") and messages[-1]["role"] == "user":
            # The user's words are the command: lets a test run anything in the session's shell.
            # What a group tells it is no command, and gets no answer.
            content = messages[-1]["content"]
            command = content if isinstance(content, str) else "".join(p.get("text", "") for p in content)
            if command.startswith('[Group "'):
                message, finish = {"role": "assistant", "content": "noted"}, "stop"
            else:
                message = {"role": "assistant", "tool_calls": [{"id": f"run-{len(messages)}", "type": "function", "function": {
                    "name": "shell", "arguments": json.dumps({"command": command, "timeout": 30})}}]}
                finish = "tool_calls"
        elif body["model"] == "history-route" and not any(m["role"] == "tool" for m in messages):
            message = {"role":"assistant", "tool_calls":[{"id":"history-1", "type":"function", "function":{"name":"history_query","arguments":"{}"}}]}
            finish = "tool_calls"
        elif body["model"] == "atomic-tool" and not any(m["role"] == "tool" for m in messages):
            message = {"role": "assistant", "tool_calls": [{"id": "atomic-1", "type": "function", "function": {
                "name": "shell", "arguments": json.dumps({"command": "printf atomic-shell-ok", "timeout": 5})}}]}
            finish = "tool_calls"
        elif body["model"] == "member" and messages[-1]["role"] == "user":
            # A member of a group speaks there from its shell, as a person would, when it has
            # something to say; otherwise it lets the message be.
            group = self.group_to_answer(messages[-1]["content"])
            if group:
                command = f"wish session send {shlex.quote(group)} 'hello from upstream'"
                message = {"role": "assistant", "tool_calls": [{"id": f"send-{len(messages)}", "type": "function", "function": {
                    "name": "shell", "arguments": json.dumps({"command": command, "timeout": 30})}}]}
                finish = "tool_calls"
            else:
                message, finish = {"role": "assistant", "content": "noted"}, "stop"
        elif body["model"] == "member" and messages[-1]["role"] == "tool":
            message, finish = {"role": "assistant", "content": "sent"}, "stop"
        else:
            message, finish = {"role": "assistant", "content": "hello from upstream"}, "stop"
        usage = {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16}
        if body["model"] == "growing-context":
            # Every user message adds to the reported input, so a later turn reaches a trigger.
            usage["prompt_tokens"] = 12 * sum(m["role"] == "user" for m in messages)
        data = json.dumps({"choices": [{"index": 0, "message": message, "finish_reason": finish}],
                           "usage": usage}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
