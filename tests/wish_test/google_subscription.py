"""Local Google OAuth and Cloud Code fixture; never contacts a real account."""
import json
from urllib.parse import parse_qs


def handle(handler, raw):
    path = handler.path
    if path != "/google/token" and not path.startswith(("/v1internal:", "/v1internal/operations/")):
        return False
    server = handler.server
    headers = {k.lower(): v for k, v in handler.headers.items()}
    body = parse_qs(raw.decode()) if path == "/google/token" else json.loads(raw) if raw else {}
    server.google_requests.append((path, headers, body))
    scripted = getattr(server, "google_script", {}).get(path)
    if scripted:
        handler.reply(scripted.pop(0))
        return True
    if path == "/google/token":
        if body.get("code") == ["denied"]:
            handler.reply({"error": "invalid_grant", "error_description": "secret-grant-material"}, 400)
        else:
            refresh = body.get("grant_type") == ["refresh_token"]
            result = {"access_token": "google-renewed" if refresh else "google-access", "expires_in": 3600}
            # Google normally keeps the original refresh token on renewal.
            if not refresh and body.get("code") != ["no-refresh"]:
                result["refresh_token"] = "google-refresh"
            handler.reply(result)
    elif path == "/v1internal:loadCodeAssist":
        handler.reply({"allowedTiers": [{"id": "FREE", "isDefault": True}]} if server.google_onboard
                      else {"cloudaicompanionProject": {"id": "project-test"}})
    elif path == "/v1internal:onboardUser":
        handler.reply({"done": True, "response": {"cloudaicompanionProject": "project-onboarded"}})
    elif path == "/v1internal:retrieveUserQuotaSummary":
        handler.reply({"groups": [{"displayName": "Gemini", "buckets": [
            {"bucketId": "gemini-weekly", "remainingFraction": .75, "window": "weekly", "resetTime": "2026-11-05T00:00:00Z"},
            {"bucketId": "unknown"}]}]})
    elif body.get("requestType") == "web_search":
        handler.reply({"response": {"candidates": [{"groundingMetadata": {
            "groundingChunks": [{"web": {"uri": "https://example.com/google", "title": "Grounded result"}}],
            "groundingSupports": [{"groundingChunkIndices": [0], "segment": {"text": "Source-backed summary"}}]}}]}})
    elif path == "/v1internal:fetchAvailableModels":
        handler.reply({"models": getattr(server, "google_models", {"gemini-test": {"displayName": "Gemini test", "maxInputTokens": 123456,
                                                  "maxOutputTokens": 8192},
                                   "claude-test-thinking": {"displayName": "Claude test"}})})
    else:
        contents = body["request"]["contents"]
        scoped = getattr(server, "google_signature_scope", False)
        if scoped:
            for turn in contents:
                for part in turn["parts"]:
                    proof = part.get("thoughtSignature", "")
                    if proof and proof != "skip_thought_signature_validator" and not proof.startswith(body["model"] + ":"):
                        handler.reply({"error": {"code": 400, "status": "INVALID_ARGUMENT",
                            "message": "Corrupted thought signature."}}, 400)
                        return True
        if "claude" in body["model"]:
            for index, turn in enumerate(contents):
                for offset, part in enumerate(turn["parts"]):
                    if part.get("thought") and not part.get("thoughtSignature"):
                        handler.reply({"error": {"code": 400, "status": "INVALID_ARGUMENT",
                            "message": f"messages.{index}.content.{offset}.thinking.signature: Field required"}}, 400)
                        return True
        tool = bool(body["request"].get("tools")) and not any(
            "functionResponse" in part for turn in (contents[-1:] if scoped else contents) for part in turn["parts"])
        gate = getattr(server, "google_call_gate", None)
        if tool and gate:
            gate[0].set()
            gate[1].wait(10)
        parts = ([{"functionCall": {"name": "shell", "id": "call-test", "args": {"command": "printf google-tool"}},
                   "thoughtSignature": "tool-signature"}] if tool else [{"text": "Google answer"}])
        if scoped:
            prefix = body["model"] + ":"
            parts[0]["thoughtSignature"] = prefix + ("tool" if tool else "answer")
            if tool:
                parts[0]["functionCall"]["id"] = f"call-{len(server.google_requests)}"
            elif body["model"].startswith("gemini-"):
                parts.append({"text": "", "thoughtSignature": parts[0].pop("thoughtSignature")})
            thought = {"thought": True, "text": "Native thought from " + body["model"]}
            if not body["model"].startswith("gemini-"):
                thought["thoughtSignature"] = prefix + "thought"
            parts.insert(0, thought)
        elif getattr(server, "google_reasoning_replay", False):
            if "claude" in body["model"]:
                parts.insert(0, {"thought": True, "text": "Claude native thought.",
                                 "thoughtSignature": "claude-signature"})
            else:
                if not tool:
                    parts[-1]["thoughtSignature"] = "gemini-answer-signature"
                parts.insert(0, {"thought": True, "text": "Unsigned Gemini summary."})
        reply = {"response": {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
                              "usageMetadata": {"promptTokenCount": 17, "cachedContentTokenCount": 12, "candidatesTokenCount": 3, "totalTokenCount": 20}}}
        if body["model"] == "in-band-error":
            reply = {"error": {"code": 403, "message": "subscription unavailable", "status": "PERMISSION_DENIED"}}
        elif body["model"] == "malformed-envelope":
            reply = {"unexpected": "body"}
        if ":streamGenerateContent" in path:
            data = ("data: " + json.dumps(reply) + "\n\n").encode()
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
        else:
            handler.reply(reply)
    return True
