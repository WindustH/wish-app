import base64
from contextlib import closing
import hashlib
import json
import sqlite3
import threading
import time
import urllib.error
from urllib.parse import parse_qs, urlparse
import urllib.request

from wish_test.server import ServerTestCase

class OauthTests(ServerTestCase):
    def test_web_search_borrows_a_subscriptions_account(self):
        self.configure_search({"chatgpt": {"preset": "openai_codex_search", "auth_provider": "codex"}}, ["chatgpt"],
                              {"codex": self.codex_provider()})
        [status] = self.api("GET", "/api/search/providers")["providers"]
        self.assertEqual((status["id"], status["available"], status["auth_provider"]), ("chatgpt", True, "account:model-codex"))
        checked = self.api("POST", "/api/search/providers/chatgpt/check")
        self.assertEqual([hit["url"] for hit in checked["results"]], ["https://example.com/wish"])
        self.assertEqual(checked["results"][0]["site"], "example.com")
        [(path, headers, body)] = self.upstream.searches
        self.assertEqual(path, "/codex/alpha/search")
        self.assertEqual(headers["authorization"], "Bearer codex-token")
        self.assertEqual(headers["chatgpt-account-id"], "account-1")
        self.assertEqual(headers["originator"], "codex_cli_rs")
        self.assertTrue(headers["user-agent"].startswith("codex_cli_rs/"))
        self.assertEqual(body["commands"]["search_query"], [{"q": "Wish"}])
        self.assertTrue(body["model"])
        # The model service and search share an account, but their enabled states are independent.
        settings = self.api("GET", "/api/config")
        del settings["config"]["providers"]["codex"]
        self.api("PUT", "/api/config", settings)
        self.assertTrue(self.api("GET", "/api/search/providers")["available"])
        self.api("POST", "/api/search/providers/chatgpt/check")
        self.assertEqual(self.upstream.searches[-1][1]["authorization"], "Bearer codex-token")

    def test_google_subscription_login_renewal_catalog_and_buffered_call(self):
        env = self.configure_google_subscription()
        query = self.google_sign_in(browser=True)
        self.assertEqual(query["access_type"], ["offline"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertIn("/auth/callback", query["redirect_uri"][0])
        self.assertIn("https://www.googleapis.com/auth/aicode", query["scope"][0].split())
        grant = self.upstream.google_requests[0][2]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(grant["code_verifier"][0].encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(query["code_challenge"], [challenge])
        self.assertEqual(grant["redirect_uri"], query["redirect_uri"])
        saved = self.stored_account("google-plan")
        self.assertEqual(saved["credentials"]["project"], "project-test")
        self.assertEqual(saved["refresh_token"], "google-refresh")
        self.assertEqual(self.described_account("google-plan")["refresh_token"], "<redacted>")
        self.assertEqual(self.described_account("google-plan")["api_key"], "<redacted>")
        page = self.api("GET", "/api/providers/google-plan/models")
        self.assertEqual({item["id"] for item in page["items"]}, {"gemini-test", "claude-test"})
        catalog = next(row for row in self.upstream.google_requests if row[0].endswith(":fetchAvailableModels"))
        self.assertEqual(catalog[2], {"project": "project-test"})
        self.assertEqual(catalog[1]["authorization"], "Bearer google-access")
        # Expire the persisted access token and restart to run the existing renewal worker.
        self.stop()
        config = json.loads(self.config.read_text())
        config["accounts"][config["providers"]["google-plan"]["credential_id"]]["expires_at"] = 1
        self.config.write_text(json.dumps(config))
        self.start(extra_env=env)
        for _ in range(100):
            if self.stored_account("google-plan")["api_key"] == "google-renewed":
                break
            time.sleep(.025)
        else:
            self.fail("Google token was not renewed")
        self.assertEqual(self.stored_account("google-plan")["refresh_token"], "google-refresh")
        self.assertEqual(self.stored_account("google-plan")["credentials"]["project"], "project-test")
        sid = self.create(model="gemini-test", provider="google-plan")
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        finished = self.wait_finished(sid)
        self.assertEqual(finished["status"]["last_operation"]["outcome"], "Completed", finished)
        path, headers, body = self.upstream.google_requests[-1]
        self.assertEqual(path, "/v1internal:generateContent")
        self.assertEqual(headers["authorization"], "Bearer google-renewed")
        self.assertNotIn("x-goog-api-key", headers)
        self.assertNotIn("x-client-name", headers)
        self.assertNotIn("x-client-version", headers)
        self.assertNotIn("x-machine-session-id", headers)
        self.assertTrue(headers["user-agent"].startswith("antigravity/cli/1.5.17 (aidev_client;"))
        self.assertEqual(headers["user-agent"], catalog[1]["user-agent"])
        self.assertEqual(body["project"], "project-test")
        self.assertEqual(body["request"]["sessionId"], sid)
        self.assertEqual(body["model"], "gemini-test")
        self.assertTrue(body["requestId"].startswith("agent-"))

    def test_google_subscription_catalog_groups_reasoning_and_routes_calls(self):
        self.configure_google_subscription()
        self.google_sign_in()
        self.upstream.google_models = {
            "gemini-group-low": {"displayName": "Gemini Group (Low)", "supportsThinking": True},
            "gemini-group-medium": {"displayName": "Gemini Group (Medium)", "supportsThinking": True},
            "gemini-group-high": {"displayName": "Gemini Group (High)", "supportsThinking": True},
            "gemini-group-lite": {"supportsThinking": True},
            "gemini-group-image": {}, "claude-group-thinking": {"supportsThinking": True}}
        # A cold direct call resolves its deployment before anyone opens the picker.
        request = {"model": "gemini-group", "stream": False, "conversation": [
            {"User": {"content": [{"Text": {"text": "hi"}}]}}], "tools": [], "reasoning": {"effort": "low"}}
        self.api("POST", "/api/providers/google-plan/call", request)
        self.assertEqual(self.upstream.google_requests[-1][2]["model"], "gemini-group-low")
        page = self.api("GET", "/api/providers/google-plan/models")
        models = {m["id"]: m for m in page["items"]}
        self.assertEqual(set(models), {"gemini-group", "gemini-group-lite", "gemini-group-image", "claude-group"})
        self.assertEqual(models["gemini-group"]["name"], "Gemini Group")
        self.assertEqual(models["gemini-group"]["reasoning_efforts"], {"low":"low", "medium":"medium", "high":"high"})
        self.assertEqual(models["gemini-group"]["default_reasoning_effort"], "medium")
        self.assertTrue(models["gemini-group"]["reasoning_required"])
        self.assertEqual(models["claude-group"]["reasoning_efforts"], {"enabled":"enabled"})
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["google-plan"]["models"] = {
            "gemini-group-low": {"max_output_tokens": 1024}, "gemini-group-high": {"max_output_tokens": 1024}}
        self.api("PUT", "/api/config", settings)
        provider = self.api("GET", "/api/providers/google-plan")
        self.assertEqual(set(provider["models"]), {"gemini-group"})
        request["reasoning"] = {"effort": "high"}
        self.api("POST", "/api/providers/google-plan/call", request)
        sent = self.upstream.google_requests[-1][2]
        self.assertEqual(sent["model"], "gemini-group-high")
        self.assertEqual(sent["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH")
        request["reasoning"] = {"effort": "max"}
        before = len(self.upstream.google_requests)
        self.api("POST", "/api/providers/google-plan/call", request, expected=400)
        self.assertEqual(len(self.upstream.google_requests), before)

    def test_google_subscription_hides_disabled_and_merges_tier_routes(self):
        self.configure_google_subscription()
        self.stop()
        config = json.loads(self.config.read_text())
        config["providers"]["google-plan"].update(
            api_key="local-catalog-test", credentials={"project": "project-test"})
        self.config.write_text(json.dumps(config))
        self.start()
        self.upstream.google_models = {
            "gemini-4-hydrogen-high": {"displayName": "Gemini 4 Hydrogen (High)"},
            "gemini-4-hydrogen-tiered-high": {"displayName": "Gemini 4 Hydrogen (High)"},
            "gemini-4-hydrogen-xhigh": {"displayName": "Gemini 4 Hydrogen (XHigh)"},
            "gemini-4-hydrogen-tiered-xhigh": {"displayName": "Gemini 4 Hydrogen (XHigh)"},
            "gemini-4-hydrogen-low": {"displayName": "Gemini 4 Hydrogen (Low)", "disabled": True},
            "gemini-4-carbon-disabled": {"displayName": "Gemini 4 Carbon", "disabled": True},
            "gemini-hidden": {"disabled": True}, "gemini-legacy-disabled": {},
            "gemini-fallback-tiered-high": {"displayName": "Gemini Fallback (High)"},
            "gemini-empty-quota": {"disabled": False, "quotaInfo": {"remainingFraction": 0}},
        }
        page = self.api("GET", "/api/providers/google-plan/models")
        models = {m["id"]: m for m in page["items"]}
        self.assertEqual(set(models), {"gemini-4-hydrogen", "gemini-fallback", "gemini-empty-quota"})
        self.assertEqual(models["gemini-4-hydrogen"]["name"], "Gemini 4 Hydrogen")
        self.assertEqual(models["gemini-4-hydrogen"]["reasoning_efforts"], {"high":"high", "xhigh":"xhigh"})
        for model, effort, wire in [
            ("gemini-4-hydrogen", "high", "gemini-4-hydrogen-high"),
            ("gemini-4-hydrogen", "xhigh", "gemini-4-hydrogen-xhigh"),
            ("gemini-fallback", "high", "gemini-fallback-tiered-high"),
            ("gemini-4-hydrogen-tiered-high", "high", "gemini-4-hydrogen-tiered-high"),
        ]:
            for stream in [False, True]:
                sid = self.create(model=model, provider="google-plan", stream=stream)
                status = self.api("GET", f"/api/sessions/{sid}")["status"]
                status["config"]["reasoning"] = {"effort": effort}
                self.api("PATCH", f"/api/sessions/{sid}", {"config": status["config"]})
                self.enqueue(sid)
                self.api("POST", f"/api/sessions/{sid}/run", expected=202)
                outcome = self.wait_finished(sid)["status"]["last_operation"]["outcome"]
                self.assertEqual(outcome, "Completed")
                sent = self.upstream.google_requests[-1][2]
                self.assertEqual(sent["model"], wire)
                self.assertEqual(sent["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], effort.upper())

    def test_google_subscription_quota_and_search_share_account(self):
        self.configure_google_subscription()
        self.google_sign_in()
        reading = self.api("GET", "/api/providers/google-plan/account")
        self.assertEqual(reading["quotas"][0]["used_percent"], "25")
        self.assertIsNone(reading["quotas"][1]["used_percent"])
        self.assertTrue(reading["warnings"])
        settings = self.api("GET", "/api/config")
        account = settings["config"]["providers"]["google-plan"]["credential_id"]
        settings["config"]["search"] = {"order": ["google"], "providers": {"google": {
            "preset": "google_antigravity_search", "credential_id": account,
            "base_url": f"http://127.0.0.1:{self.upstream.server_port}"}}}
        self.api("PUT", "/api/config", settings)
        checked = self.api("POST", "/api/search/providers/google/check")
        self.assertEqual(checked["results"][0]["url"], "https://example.com/google")
        path, headers, body = self.upstream.google_requests[-1]
        self.assertEqual(headers["authorization"], "Bearer google-access")
        self.assertEqual(body["project"], "project-test")
        self.assertEqual(body["requestType"], "web_search")
        self.assertEqual(body["request"]["tools"], [{"googleSearch": {}}])

    def test_google_projectless_account_login_catalog_quota_and_generation(self):
        self.configure_google_subscription()
        # agy accepts an existing consumer tier without a Cloud Code project.
        self.upstream.google_script = {
            "/v1internal:loadCodeAssist": [{"currentTier": {"id": "g1-pro-tier"}}]}
        self.google_sign_in(browser=True)
        saved = self.stored_account("google-plan")
        self.assertFalse(saved.get("credentials", {}).get("project"))
        self.assertEqual(saved["refresh_token"], "google-refresh")
        self.assertFalse(any(p.endswith(":onboardUser") for p, _, _ in self.upstream.google_requests))
        page = self.api("GET", "/api/providers/google-plan/models")
        self.assertIn("gemini-test", [m["id"] for m in page["items"]])
        reading = self.api("GET", "/api/providers/google-plan/account")
        self.assertEqual(reading["quotas"][0]["used_percent"], "25")
        reply = self.api("POST", "/api/providers/google-plan/call", {"model": "gemini-test", "stream": False,
            "conversation": [{"User": {"content": [{"Text": {"text": "hi"}}]}}], "tools": []})
        self.assertIn("Google answer", json.dumps(reply))
        for path, headers, body in self.upstream.google_requests:
            if path.startswith("/v1internal:"):
                self.assertNotIn("project", body)
                self.assertEqual(headers["authorization"], "Bearer google-access")

    def test_google_projectless_onboarding_accepts_success_and_nondefault_free_tier(self):
        self.configure_google_subscription()
        self.upstream.google_script = {
            "/v1internal:loadCodeAssist": [
                {"allowedTiers": [{"id": "standard-tier", "isDefault": True}, {"id": "free-tier"}]},
                {"currentTier": {"id": "free-tier"}}],
            "/v1internal:onboardUser": [{"done": True, "response": {}}]}
        self.google_sign_in(browser=True)
        self.assertFalse(self.stored_account("google-plan").get("credentials", {}).get("project"))
        onboard = next(body for path, _, body in self.upstream.google_requests if path.endswith(":onboardUser"))
        self.assertEqual(onboard["tierId"], "free-tier")
        self.assertNotIn("cloudaicompanionProject", onboard)

    def test_google_project_onboarding_reloads_completed_operation_without_project(self):
        self.configure_google_subscription()
        self.upstream.google_script = {
            "/v1internal:loadCodeAssist": [
                {"allowedTiers": [{"id": "free-tier", "isDefault": True}]},
                {"cloudaicompanionProject": {"id": "project-after-enrollment"}}],
            "/v1internal:onboardUser": [{"done": True, "response": {}}]}
        self.google_sign_in(browser=True)
        self.assertEqual(self.stored_account("google-plan")["credentials"]["project"], "project-after-enrollment")
        self.assertEqual([p for p, _, _ in self.upstream.google_requests], [
            "/google/token", "/v1internal:loadCodeAssist", "/v1internal:onboardUser", "/v1internal:loadCodeAssist"])

    def test_google_project_onboarding_polls_named_operation_instead_of_reposting(self):
        self.configure_google_subscription()
        self.upstream.google_onboard = True
        self.upstream.google_script = {
            "/v1internal:onboardUser": [{"name": "operations/enrollment-1", "done": False}],
            "/v1internal/operations/enrollment-1": [{"done": True, "response": {
                "cloudaicompanionProject": {"id": "async-project"}}}]}
        self.google_sign_in()
        self.assertEqual(self.stored_account("google-plan")["credentials"]["project"], "async-project")
        calls = self.upstream.google_requests
        self.assertEqual(sum(p.endswith(":onboardUser") for p, _, _ in calls), 1)
        self.assertEqual(calls[-1][0], "/v1internal/operations/enrollment-1")
        self.assertEqual(calls[-1][1]["authorization"], "Bearer google-access")
        self.assertEqual(calls[-1][2], {})

    def test_google_onboarding_replaced_attempt_stops_polling(self):
        self.configure_google_subscription()
        self.upstream.google_onboard = True
        operation = "/v1internal/operations/pending-enrollment"
        self.upstream.google_script = {
            "/v1internal:onboardUser": [{"name": "operations/pending-enrollment"}],
            operation: [{"done": False}] * 20}
        path = "/api/providers/google-plan/google-login"
        query = parse_qs(urlparse(self.api("POST", path, {})["authorization_url"]).query)
        callback = query["redirect_uri"][0] + "?state=" + query["state"][0] + "&code=test-code"
        errors = []
        def complete():
            try:
                self.assertEqual(self.api("POST", path + "/complete", {"callback_url": callback}, 409)
                                 ["error"]["code"], "login.attempt_replaced")
            except Exception as error:
                errors.append(error)
        worker = threading.Thread(target=complete, daemon=True)
        worker.start()
        try:
            until = time.monotonic() + 4
            while not any(p == operation for p, _, _ in self.upstream.google_requests) and time.monotonic() < until:
                time.sleep(.025)
            self.assertTrue(any(p == operation for p, _, _ in self.upstream.google_requests))
            self.api("POST", path, {})
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            count = len(self.upstream.google_requests)
            time.sleep(1.2)
            self.assertEqual(len(self.upstream.google_requests), count)
            self.assertEqual(self.api("GET", path)["status"], "pending")
            self.assertFalse(self.stored_account("google-plan").get("api_key"))
        finally:
            worker.join(5)

    def test_google_project_onboarding_reports_operation_error_and_ineligibility(self):
        self.configure_google_subscription()
        self.upstream.google_onboard = True
        path = "/api/providers/google-plan/google-login"
        for script, untrusted, status_code, code in [
            ({"/v1internal:onboardUser": [{"name": "operations/denied"}],
              "/v1internal/operations/denied": [{"done": True, "error": {"code": 7,
                  "message": "Enrollment denied"}}]}, "Enrollment denied", 502, "login.enrollment_failed"),
            ({"/v1internal:onboardUser": [{"done": True, "error": {"code": 7,
                "message": "Account verification required"}}]}, "Account verification required", 502, "login.enrollment_failed"),
            ({"/v1internal:loadCodeAssist": [{"ineligibleTiers": [
                {"reasonMessage": "Subscription unavailable for this account"}]}]}, "Subscription unavailable", 400, "login.account_ineligible"),
            ({"/v1internal:onboardUser": [{"name": "https://invalid.example/steal"}]}, "invalid onboarding operation name", 502, "login.enrollment_failed"),
            ({"/v1internal:loadCodeAssist": [{"allowedTiers": [{"id": "standard-tier", "isDefault": True,
                "userDefinedCloudaicompanionProject": True}]}]}, "standard-tier", 400, "login.project_required")]:
            with self.subTest(code=code, vendor_fixture=untrusted):
                self.upstream.google_script = script
                query = parse_qs(urlparse(self.api("POST", path, {})["authorization_url"]).query)
                callback = query["redirect_uri"][0] + "?state=" + query["state"][0] + "&code=test-code"
                error = self.api("POST", path + "/complete", {"callback_url": callback}, status_code)["error"]
                self.assertEqual(error["code"], code)
                state = self.api("GET", path)
                self.assertEqual(state["status"], "failed")
                self.assertEqual(state["error_code"], code)
                self.assertEqual(state["error_details"], error.get("details"))
                self.assertEqual(state["error"], error["message"])
                for secret in (untrusted, "google-access", "invalid.example"):
                    self.assertNotIn(secret, json.dumps([error, state]))
                self.assertFalse(self.stored_account("google-plan").get("api_key"))

    def test_google_eligibility_never_echoes_vendor_reason_before_or_after_onboarding(self):
        self.configure_google_subscription()
        route = "/api/providers/google-plan/google-login"
        for after_onboarding in (False, True):
            with self.subTest(after_onboarding=after_onboarding):
                secret = "SYNTHETIC-PRIVATE-ELIGIBILITY-" + str(after_onboarding)
                rejection = {"ineligibleTiers": [{"reasonMessage": secret, "reason": secret}]}
                expected = ["/google/token", "/v1internal:loadCodeAssist"]
                if after_onboarding:
                    self.upstream.google_script = {
                        "/v1internal:loadCodeAssist": [
                            {"allowedTiers": [{"id": "free-tier"}]}, rejection],
                        "/v1internal:onboardUser": [{"done": True, "response": {}}]}
                    expected += ["/v1internal:onboardUser", "/v1internal:loadCodeAssist"]
                else:
                    self.upstream.google_script = {"/v1internal:loadCodeAssist": [rejection]}
                before = len(self.upstream.google_requests)
                query = parse_qs(urlparse(self.api("POST", route, {})["authorization_url"]).query)
                callback = query["redirect_uri"][0] + "?state=" + query["state"][0] + "&code=test-code"
                complete = self.api("POST", route + "/complete", {"callback_url": callback}, 400)
                status = self.api("GET", route)
                self.assertEqual(complete["error"]["code"], "login.account_ineligible")
                self.assertEqual(status["status"], "failed")
                self.assertEqual(status["error_code"], "login.account_ineligible")
                self.assertIsNone(complete["error"]["details"])
                self.assertIsNone(status["error_details"])
                self.assertEqual(status["error"], complete["error"]["message"])
                self.assertNotIn(secret, json.dumps([complete, status]))
                self.assertNotIn("google-access", json.dumps([complete, status]))
                self.assertEqual([p for p, _, _ in self.upstream.google_requests[before:]], expected)
                self.assertFalse(self.stored_account("google-plan").get("api_key"))
                self.assertFalse(self.stored_account("google-plan").get("refresh_token"))

    def test_google_project_onboarding_uses_configured_project_for_standard_tier(self):
        self.configure_google_subscription()
        settings = self.api("GET", "/api/config")
        account_id = settings["config"]["providers"]["google-plan"]["credential_id"]
        settings["config"]["accounts"][account_id]["credentials"] = {"project": "configured-project"}
        self.api("PUT", "/api/config", settings)
        self.upstream.google_script = {
            "/v1internal:loadCodeAssist": [{"allowedTiers": [{"id": "standard-tier", "isDefault": True,
                "userDefinedCloudaicompanionProject": True}]}, {"currentTier": {"id": "standard-tier"}}],
            "/v1internal:onboardUser": [{"done": True}]}
        self.google_sign_in()
        self.assertEqual(self.stored_account("google-plan")["credentials"]["project"], "configured-project")
        for path, _, body in self.upstream.google_requests:
            if path.endswith((":loadCodeAssist", ":onboardUser")):
                self.assertEqual(body["cloudaicompanionProject"], "configured-project")
                if path.endswith(":loadCodeAssist"):
                    self.assertEqual(body["metadata"], {"ideType": "ANTIGRAVITY"})
                else:
                    self.assertEqual(body["metadata"]["duetProject"], "configured-project")

    def test_google_subscription_stream_tools_signatures_and_onboarding(self):
        self.configure_google_subscription()
        self.upstream.google_onboard = True
        self.google_sign_in()
        self.assertEqual(self.stored_account("google-plan")["credentials"]["project"], "project-onboarded")
        onboarding = next(row[2] for row in self.upstream.google_requests if row[0].endswith(":onboardUser"))
        self.assertEqual(onboarding["tierId"], "FREE")
        sid = self.create(model="claude-test-thinking", provider="google-plan", stream=True, shell=True)
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        finished = self.wait_finished(sid)
        self.assertEqual(finished["status"]["last_operation"]["outcome"], "Completed", finished)
        calls = [row for row in self.upstream.google_requests if ":streamGenerateContent" in row[0]]
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(row[0] == "/v1internal:streamGenerateContent?alt=sse" for row in calls))
        request = calls[-1][2]["request"]
        self.assertEqual(request["generationConfig"]["thinkingConfig"]["thinkingBudget"], 16384)
        parts = [p for turn in request["contents"] for p in turn["parts"]]
        call = next(p for p in parts if "functionCall" in p)
        result = next(p for p in parts if "functionResponse" in p)
        self.assertEqual(call["thoughtSignature"], "tool-signature")
        self.assertEqual(call["functionCall"]["id"], result["functionResponse"]["id"])
        self.assertIn("google-tool", json.dumps(result))

    def test_google_subscription_switches_unsigned_history_to_claude_after_restart(self):
        self.configure_google_subscription()
        # Replay needs only local credentials, so this also exercises release binaries
        # where the debug-only OAuth endpoint overrides are intentionally unavailable.
        self.stop()
        config = json.loads(self.config.read_text())
        config["providers"]["google-plan"].update(
            api_key="google-access", credentials={"project": "project-test"})
        self.config.write_text(json.dumps(config))
        self.start()
        self.upstream.google_reasoning_replay = True
        for stream in [False, True]:
            with self.subTest(stream=stream):
                sid = self.create(model="gemini-test", provider="google-plan", stream=stream)
                self.enqueue(sid)
                self.api("POST", f"/api/sessions/{sid}/run", expected=202)
                self.assertEqual(self.wait_finished(sid)["status"]["last_operation"]["outcome"], "Completed")
                history = self.api("GET", f"/api/sessions/{sid}/history?limit=100")["items"]
                original = next(item for item in history if item["content"].get("value", {}).get("message", {})
                                .get("Reasoning", {}).get("plaintext") == "Unsigned Gemini summary.")
                sequence = original["record"]["sequence"]
                saved = self.api("GET", f"/api/sessions/{sid}/history/{sequence}")
                self.stop()
                self.start()
                config = self.api("GET", f"/api/sessions/{sid}")["status"]["config"]
                config["model"] = "claude-test-thinking"
                self.api("PATCH", f"/api/sessions/{sid}", {"config": config})
                for turn in range(2):
                    self.enqueue(sid)
                    self.api("POST", f"/api/sessions/{sid}/run", expected=202)
                    outcome = self.wait_finished(sid)["status"]["last_operation"]["outcome"]
                    self.assertEqual(outcome, "Completed", outcome)
                    request = self.upstream.google_requests[-1][2]["request"]
                    parts = [part for message in request["contents"] for part in message["parts"]]
                    self.assertFalse(any(part.get("text") == "Unsigned Gemini summary." for part in parts))
                    self.assertIn({"text": "Google answer"}, parts)
                    self.assertFalse(any(part.get("thoughtSignature") == "gemini-answer-signature" for part in parts))
                    if turn:
                        self.assertIn({"thought": True, "text": "Claude native thought.",
                                       "thoughtSignature": "claude-signature"}, parts)
                self.assertEqual(self.api("GET", f"/api/sessions/{sid}/history/{sequence}"), saved,
                                 "request filtering does not delete or rewrite stored reasoning")

    def test_google_subscription_scopes_signatures_when_switching_models(self):
        self.configure_google_subscription()
        self.stop()
        config = json.loads(self.config.read_text())
        config["providers"]["google-plan"].update(
            api_key="google-access", credentials={"project": "project-test"})
        self.config.write_text(json.dumps(config))
        self.start()
        self.upstream.google_signature_scope = True
        self.upstream.google_models = {model: {"displayName": model} for model in
                                      ["claude-test-thinking", "gemini-4-test", "gpt-oss-test"]}
        seen = set()

        def run(sid, model):
            config = self.api("GET", f"/api/sessions/{sid}")["status"]["config"]
            config["model"] = model
            self.api("PATCH", f"/api/sessions/{sid}", {"config": config})
            self.enqueue(sid)
            before = len(self.upstream.google_requests)
            self.api("POST", f"/api/sessions/{sid}/run", expected=202)
            outcome = self.wait_finished(sid)["status"]["last_operation"]["outcome"]
            self.assertEqual(outcome, "Completed", outcome)
            calls = [row[2]["request"] for row in self.upstream.google_requests[before:]
                     if "GenerateContent" in row[0] or "generateContent" in row[0]]
            self.assertEqual(len(calls), 2, "tool result continues with its native signature")
            for request in calls:
                parts = [part for turn in request["contents"] for part in turn["parts"]]
                proofs = [part["thoughtSignature"] for part in parts if "thoughtSignature" in part]
                self.assertTrue(all(proof.startswith(model + ":") or
                                    proof == "skip_thought_signature_validator" for proof in proofs))
                self.assertEqual(sum("functionCall" in p for p in parts),
                                 sum("functionResponse" in p for p in parts))
            last = [p for turn in calls[-1]["contents"] for p in turn["parts"]]
            self.assertTrue(any(p.get("thoughtSignature") == model + ":tool" for p in last))
            if (sid, model) in seen and model.startswith("gemini-"):
                first = [p for turn in calls[0]["contents"] for p in turn["parts"]]
                self.assertIn({"text": "", "thoughtSignature": model + ":answer"}, first,
                              "retain the signature on Gemini's terminal empty text part")
            seen.add((sid, model))
            return calls

        for stream in [False, True]:
            with self.subTest(stream=stream):
                sid = self.create(model="claude-test-thinking", provider="google-plan", stream=stream, shell=True)
                run(sid, "claude-test-thinking")
                run(sid, "claude-test-thinking")
                # Existing production histories have call ids, but no source_model field.
                self.stop()
                with closing(sqlite3.connect(self.root / "data" / "wish.sqlite")) as db, db:
                    changed = 0
                    for list_id, position, raw in db.execute("SELECT list, position, value FROM wish_items").fetchall():
                        value = json.loads(raw)
                        reasoning = value.get("message", {}).get("Reasoning") if isinstance(value, dict) else None
                        if reasoning is not None:
                            reasoning.pop("source_model", None)
                            db.execute("UPDATE wish_items SET value=? WHERE list=? AND position=?",
                                       (json.dumps(value).encode(), list_id, position))
                            changed += 1
                    self.assertGreater(changed, 0)
                self.start()
                history = self.api("GET", f"/api/sessions/{sid}/history?limit=100")["items"]
                saved = next(item for item in history if "Reasoning" in
                             item["content"].get("value", {}).get("message", {}))
                sequence = saved["record"]["sequence"]
                saved = self.api("GET", f"/api/sessions/{sid}/history/{sequence}")
                for model in ["gemini-4-test", "gemini-4-test", "gpt-oss-test", "gpt-oss-test",
                              "gemini-4-test", "claude-test-thinking"]:
                    calls = run(sid, model)
                    self.assertIn("Google answer", json.dumps(calls[0]), "keep earlier answers")
                self.assertEqual(self.api("GET", f"/api/sessions/{sid}/history/{sequence}"), saved)
                copy = self.api("POST", f"/api/sessions/{sid}/fork", expected=201)["session"]["id"]
                run(copy, "gemini-4-test")
                run(copy, "gpt-oss-test")

    def test_google_subscription_active_run_uses_renewed_credentials_at_next_call(self):
        self.configure_google_subscription()
        self.google_sign_in()
        entered, release = threading.Event(), threading.Event()
        self.upstream.google_call_gate = (entered, release)
        self.addCleanup(release.set)
        sid = self.create(model="gemini-test", provider="google-plan", stream=True, shell=True)
        self.api("POST", f"/api/sessions/{sid}/input", {"text":"go"}, expected=202)
        self.assertTrue(entered.wait(5))
        for token in ["renewal-one", "renewal-two"]:
            settings = self.api("GET", "/api/config")
            account = settings["config"]["providers"]["google-plan"]["credential_id"]
            settings["config"]["accounts"][account]["api_key"] = token
            settings["config"]["accounts"][account]["expires_at"] = int(time.time()) + 3600
            self.api("PUT", "/api/config", settings)
        # A later endpoint/account edit must not leak its new token into the old run.
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["google-plan"]["base_url"] += "/different-scope"
        settings["config"]["accounts"][account]["api_key"] = "different-scope-token"
        self.api("PUT", "/api/config", settings)
        release.set()
        result = self.wait_finished(sid, drain_queue=True)
        self.assertEqual(result["status"]["last_operation"]["outcome"], "Completed", result)
        calls = [row for row in self.upstream.google_requests if ":streamGenerateContent" in row[0]]
        self.assertEqual([row[1]["authorization"] for row in calls], ["Bearer google-access", "Bearer renewal-two"])
        self.assertEqual(len(calls), 2)  # No replay of the accepted call or its shell effect.

    def test_google_subscription_tps_joins_logical_model_and_legacy_deployments(self):
        self.configure_google_subscription()
        self.google_sign_in()
        self.upstream.google_models = {"gemini-group-high": {"supportsThinking": True}}
        sid = self.create(model="gemini-group", provider="google-plan", stream=True, shell=True)
        self.api("POST", f"/api/sessions/{sid}/input", {"text":"go"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        for _ in range(40):
            with self.management() as db:
                samples = db.execute("SELECT model,output_bytes FROM stream_samples WHERE session=?", (sid,)).fetchall()
            if samples and sum(row[1] for row in samples) > 0:
                break
            time.sleep(.025)
        self.assertTrue(samples)
        self.assertEqual({row[0] for row in samples}, {"gemini-group"})
        # Existing installations have samples recorded under the wire deployment name.
        with self.management() as db:
            db.execute("UPDATE stream_samples SET model='gemini-group-high' WHERE session=?", (sid,))
            db.commit()
        series = self.api("GET", f"/api/sessions/{sid}/usage/series?window=1d")
        self.assertEqual(len(series["groups"]), 1)
        group = series["groups"][0]
        self.assertEqual(group["model"], "gemini-group")
        self.assertGreater(group["window"]["tps"], 0)
        self.assertGreater(group["window"]["total_tokens"], 0)
        self.assertTrue(all(point["model"] == "gemini-group" for point in group["samples"]))
        usage = self.api("GET", f"/api/sessions/{sid}/usage")["statistics"]["totals"]
        self.assertEqual(usage["tokens"]["input_tokens"], 34)
        self.assertEqual(usage["cache"]["read_input_tokens"], 24)

    def test_google_subscription_callback_validation_and_failed_grant(self):
        self.configure_google_subscription()
        path = "/api/providers/google-plan/google-login"
        first = parse_qs(urlparse(self.api("POST", path, {})["authorization_url"]).query)
        query = parse_qs(urlparse(self.api("POST", path, {})["authorization_url"]).query)
        self.assertNotEqual(first["state"], query["state"])
        callback = query["redirect_uri"][0]
        for suffix in ("?state=wrong&code=bad", "?state=" + query["state"][0] + "&state=extra&code=bad"):
            self.api("POST", path + "/complete", {"callback_url": callback + suffix}, 400)
        self.api("POST", path + "/complete", {"callback_url": first["redirect_uri"][0] + "?state=" + first["state"][0] + "&code=old"}, 400)
        self.api("POST", "/api/providers/google-plan/chatgpt-login", {}, 400)
        self.assertEqual(self.api("GET", path)["status"], "pending")
        self.assertEqual(self.upstream.google_requests, [])
        denied = self.api("POST", path + "/complete", {"callback_url": callback + "?state=" + query["state"][0] + "&code=denied"}, 400)
        self.assertEqual(denied["error"]["code"], "login.token_exchange_failed")
        failed = self.api("GET", path)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_code"], "login.token_exchange_failed")
        self.assertEqual(failed["error_details"], denied["error"]["details"])
        self.assertNotIn("secret-grant-material", json.dumps(failed))
        from wish_test.contract import WIRE
        query = parse_qs(urlparse(self.api("POST", path, {})["authorization_url"]).query)
        callback = query["redirect_uri"][0] + "?state=" + query["state"][0] + "&error=access_denied&error_description=PRIVATE-REDIRECT"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with self.assertRaises(urllib.error.HTTPError) as rejected:
            opener.open(callback, timeout=5)
        self.assertEqual(rejected.exception.code, 400)
        html = rejected.exception.read()
        self.assertIn(b'authorization was declined', html)
        self.assertNotIn(b'PRIVATE-REDIRECT', html)
        failed = self.api("GET", path)
        wanted = WIRE["status"]["login_declined"]
        self.assertEqual(set(failed),set(wanted))
        self.assertEqual((failed["status"],failed["error_code"],failed["error_details"]),
                         (wanted["status"],wanted["error_code"],wanted["error_details"]))
        self.assertNotIn('PRIVATE-REDIRECT',json.dumps(failed))
        self.google_sign_in()
        self.assertEqual(self.stored_account("google-plan")["api_key"], "google-access")

    def test_google_subscription_rejects_in_band_errors_and_missing_envelope(self):
        self.configure_google_subscription()
        self.google_sign_in()
        for stream in (False, True):
            for model in ("in-band-error", "malformed-envelope"):
                sid = self.create(model=model, provider="google-plan", stream=stream)
                self.enqueue(sid)
                self.api("POST", f"/api/sessions/{sid}/run", expected=202)
                finished = self.wait_finished(sid)
                self.assertNotEqual(finished["status"]["last_operation"]["outcome"], "Completed", finished)

    def test_codex_chatgpt_browser_login_and_refresh(self):
        self.stop()
        config = json.loads(self.config.read_text())
        config["providers"]["codex-browser"] = {
            "preset": "openai_codex", "protocol": "codex_responses",
            "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
            "path": "/codex/responses", "auth": "bearer",
        }
        self.config.write_text(json.dumps(config))
        env = {"WISH_TEST_CODEX_ISSUER": f"http://127.0.0.1:{self.upstream.server_port}",
               "WISH_TEST_CODEX_CALLBACK_PORT": "0"}
        self.start(extra_env=env)
        started = self.api("POST", "/api/providers/account:model-codex-browser/chatgpt-login", {})
        auth_url = urlparse(started["authorization_url"])
        query = parse_qs(auth_url.query)
        self.assertEqual(auth_url.path, "/oauth/authorize")
        self.assertEqual(query["client_id"], ["app_EMoamEEZ73f0CkXaXp7hrann"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(self.api("GET", "/api/providers/account:model-codex-browser/chatgpt-login")["status"], "pending")
        callback = query["redirect_uri"][0]
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with self.assertRaises(urllib.error.HTTPError) as rejected:
            opener.open(callback + "?state=wrong&code=fake", timeout=5)
        with rejected.exception as response:
            self.assertEqual(response.code, 400)
        self.assertEqual(self.api("GET", "/api/providers/account:model-codex-browser/chatgpt-login")["status"], "pending")
        with opener.open(callback + "?state=" + query["state"][0] + "&code=fake", timeout=5) as reply:
            self.assertEqual(reply.status, 200)
        for _ in range(100):
            if self.api("GET", "/api/providers/account:model-codex-browser/chatgpt-login")["status"] == "complete":
                break
            time.sleep(.025)
        else:
            self.fail("ChatGPT login did not complete")
        saved = self.stored_account("codex-browser")
        self.assertEqual(saved["refresh_token"], "refresh-1")
        self.assertEqual(saved["credentials"]["account_id"], "account-test")
        description = self.described_account("codex-browser")
        self.assertEqual(description["api_key"], "<redacted>")
        self.assertEqual(description["refresh_token"], "<redacted>")
        self.assertEqual(self.upstream.oauth_grants[0][0], "authorization_code")
        verifier = self.upstream.oauth_grants[0][1]["code_verifier"][0]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(query["code_challenge"], [challenge])
        shared = self.api("GET", "/api/config")
        shared["config"]["providers"]["codex-twin"] = dict(shared["config"]["providers"]["codex-browser"])
        self.api("PUT", "/api/config", shared)
        self.stop()
        self.start(extra_env=env)
        for _ in range(100):
            saved = self.stored_account("codex-browser")
            if saved.get("refresh_token") == "refresh-2":
                break
            time.sleep(.05)
        else:
            self.fail("Codex refresh token was not rotated on restart")
        self.assertEqual([grant for grant, _ in self.upstream.oauth_grants], ["authorization_code", "refresh_token"])
        sid = self.api("POST", "/api/sessions", {"provider": "codex-browser", "cwd": str(self.root),
            "config": {"model": "codex-browser", "stream": True, "tools": [],
                       "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertEqual(self.wait_finished(sid)["status"]["last_operation"]["outcome"], "Completed")
        headers = [{k.lower(): v for k, v in raw.items()} for path, raw in self.upstream.request_headers
                   if path == "/codex/responses"]
        self.assertEqual(headers[-1]["chatgpt-account-id"], "account-test")
        self.assertTrue(headers[-1]["authorization"].startswith("Bearer header."))

    def test_copilot_github_sign_in_renewal_initiator_models_and_allowances(self):
        self.stop()
        mock = f"http://127.0.0.1:{self.upstream.server_port}"
        config = json.loads(self.config.read_text())
        config["providers"]["copilot"] = {
            "preset": "github_copilot", "protocol": "compatible_chat", "base_url": mock + "/copilot",
            "path": "/chat/completions", "auth": "bearer", "model_list": "github_copilot_models",
            "model_list_path": "/models", "account_state": "github_copilot_usage", "account_state_base_url": mock}
        self.config.write_text(json.dumps(config))
        self.start(extra_env={"WISH_TEST_GITHUB": mock})
        path = "/api/providers/copilot/copilot-login"
        self.assertEqual(self.api("GET", path)["status"], "idle")
        started = self.api("POST", path, {})
        self.assertEqual((started["user_code"], started["verification_uri"]), ("WISH-1234", "https://github.com/login/device"))
        for _ in range(200):
            if self.api("GET", path)["status"] == "complete":
                break
            time.sleep(.05)
        else:
            self.fail(self.api("GET", path))
        device, pending, approved = [request for request in self.upstream.github_requests if request[0].startswith("/login/")]
        self.assertEqual(device[2], {"client_id": ["Iv1.b507a08c87ecfe98"], "scope": ["read:user"]})
        self.assertEqual(device[1]["accept"], "application/json")
        self.assertEqual(approved[2]["grant_type"], ["urn:ietf:params:oauth:grant-type:device_code"])
        self.assertEqual(approved[2]["device_code"], ["device-1"])
        exchange = next(headers for path, headers, *_ in self.upstream.github_requests if path == "/copilot_internal/v2/token")
        self.assertEqual((exchange["editor-version"], exchange["copilot-integration-id"]), ("vscode/1.140.0", "vscode-chat"))
        self.assertNotIn("x-github-api-version", exchange)
        saved = self.stored_account("copilot")
        self.assertEqual((saved["api_key"], saved["refresh_token"]), ("copilot-session-1", "gho-test"))
        description = self.described_account("copilot")
        self.assertEqual((description["api_key"], description["refresh_token"]), ("<redacted>", "<redacted>"))
        # The first session ends within the renewal margin: a restart renews it, and the GitHub token stays.
        self.stop()
        self.start(extra_env={"WISH_TEST_GITHUB": mock})
        for _ in range(100):
            saved = self.stored_account("copilot")
            if saved["api_key"] == "copilot-session-2":
                break
            time.sleep(.05)
        else:
            self.fail("the Copilot session was not renewed on restart")
        self.assertEqual(saved["refresh_token"], "gho-test")
        sid = self.create(model="tool", shell=True, provider="copilot")
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "run it"}, expected=202)
        self.assertEqual(self.wait_finished(sid, drain_queue=True)["status"]["last_operation"]["outcome"], "Completed")
        calls = [{k.lower(): v for k, v in raw.items()} for path, raw in self.upstream.request_headers
                 if path == "/copilot/chat/completions"]
        # The turn the person started is billed to them; the call that carries the tool's result is the agent's.
        self.assertEqual([call["x-initiator"] for call in calls], ["user", "agent"])
        self.assertTrue(all(call["authorization"] == "Bearer copilot-session-2" for call in calls))
        self.assertEqual({(call["editor-version"], call["copilot-integration-id"], call["x-github-api-version"],
            call["openai-intent"]) for call in calls}, {("vscode/1.140.0", "vscode-chat", "2026-01-09", "conversation-panel")})
        self.assertNotIn("copilot-vision-request", calls[0])
        page = self.api("GET", "/api/providers/copilot/models")
        self.assertEqual([(m["id"], m["owner"], m["context_window"]) for m in page["items"]],
                         [("gpt-6-sol", "OpenAI", 400000), ("claude-opus-5.5", "Anthropic", 200000)])
        self.assertIn("claude-opus-5.5", page["warnings"][0])
        self.assertEqual(self.upstream.catalog_auth[-1], "Bearer copilot-session-2")
        reading = self.api("GET", "/api/providers/copilot/account")
        self.assertEqual((reading["protocol"], reading["plan_type"]), ("GitHubCopilotUsage", "individual"))
        chat, premium = reading["quotas"]
        self.assertEqual((chat["name"], chat["unlimited"]), ("chat", True))
        self.assertEqual((premium["limit"], premium["remaining"], premium["used_percent"], premium["resets_at"]),
                         ("300", "225", "25", "1793491200"))
        self.assertEqual(premium["window"], {"duration": 1, "unit": "months"})
        user = [headers for path, headers, *_ in self.upstream.github_requests if path == "/copilot_internal/user"]
        self.assertEqual(user[-1]["authorization"], "token gho-test")
        # Another provider cannot start a GitHub sign-in.
        self.api("POST", "/api/providers/mock/copilot-login", {}, expected=400)

    def test_magpie_gateway_preset_reads_every_account_it_holds(self):
        presets = {p["id"]: p for p in self.api("GET", "/api/provider-presets")["presets"]}
        magpie = presets["magpie"]
        self.assertEqual(magpie["protocols"], ["openai_responses", "anthropic_messages", "compatible_chat"])
        messages = magpie["variants"]["anthropic_messages"]
        self.assertEqual((messages["base_url"], messages["path"], messages["token_count"]),
                         ("http://127.0.0.1:3425/v1", "/messages", "anthropic_messages"))
        self.assertTrue(all(v["api_key"] == "magpie" and v["proxy_enabled"] is False and v["account_state"] == "magpie_quotas"
                            for v in magpie["variants"].values()))
        mock = f"http://127.0.0.1:{self.upstream.server_port}"
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["magpie"] = {**magpie["variants"]["compatible_chat"],
            "base_url": mock + "/v1", "model_list_base_url": mock + "/v1", "account_state_base_url": mock}
        self.api("PUT", "/api/config", settings)
        reading = self.api("GET", "/api/providers/magpie/account")
        self.assertEqual(self.upstream.account_auth, ["Bearer magpie"])
        self.assertEqual(reading["protocol"], "MagpieQuotas")
        self.assertEqual([(q["id"], q["name"], q["used_percent"], q["resets_at"], q["unlimited"]) for q in reading["quotas"]], [
            ("codex:me@example.com:5h", "Codex · plus · me@example.com · 5h", "12.5", "2026-10-09T14:30:00Z", None),
            ("codex:me@example.com:Weekly", "Codex · plus · me@example.com · Weekly", "40", None, None),
            ("copilot::Chat requests", "Copilot · Chat requests", "0", None, True)])
        self.assertEqual(reading["warnings"], ["Codex · other@example.com: signed out"])
        self.assertEqual(reading["balances"], [])
        self.assertEqual(self.api("GET", "/api/providers/magpie/models")["items"][0]["id"], "local-model")
        self.assertEqual(self.upstream.catalog_auth[-1], "Bearer magpie")
        sid = self.create(provider="magpie")
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "hello"}, expected=202)
        self.assertEqual(self.wait_finished(sid, drain_queue=True)["status"]["last_operation"]["outcome"], "Completed")
        self.assertEqual(self.upstream.request_headers[-1][0], "/v1/chat/completions")

    def test_codex_remote_login_pasted_redirect_and_retry(self):
        self.stop()
        config = json.loads(self.config.read_text())
        config["providers"]["codex-remote"] = {
            "preset": "openai_codex", "protocol": "codex_responses",
            "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
            "path": "/codex/responses", "auth": "bearer",
        }
        self.config.write_text(json.dumps(config))
        self.start(extra_env={"WISH_TEST_CODEX_ISSUER": f"http://127.0.0.1:{self.upstream.server_port}",
                              "WISH_TEST_CODEX_CALLBACK_PORT": "0"})
        path = "/api/providers/codex-remote/chatgpt-login"
        first = parse_qs(urlparse(self.api("POST", path, {})["authorization_url"]).query)
        second = parse_qs(urlparse(self.api("POST", path, {})["authorization_url"]).query)
        self.assertNotEqual(first["state"], second["state"])
        callback = second["redirect_uri"][0]
        complete = path + "/complete"
        self.api("POST", complete, {"callback_url": first["redirect_uri"][0] + "?state=" + first["state"][0] + "&code=old"}, 400)
        self.api("POST", complete, {"callback_url": callback + "?state=wrong&code=bad"}, 400)
        duplicate = self.api("POST", complete, {"callback_url": callback + "?state=" + second["state"][0] + "&state=extra&code=bad"}, 400)
        self.assertEqual(duplicate["error"]["code"], "login.duplicate_parameter")
        self.assertEqual(duplicate["error"]["details"], {"parameter":"state"})
        self.assertNotIn(second["state"][0], json.dumps(duplicate))
        self.assertEqual(self.api("GET", path)["status"], "pending")
        result = self.api("POST", complete, {"callback_url": callback + "?state=" + second["state"][0] + "&code=remote-code"})
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.api("GET", path)["status"], "complete")
        self.assertEqual(self.upstream.oauth_grants[0][1]["code"], ["remote-code"])
        self.assertEqual(self.stored_account("codex-remote")["refresh_token"], "refresh-1")
        self.assertEqual(self.described_account("codex-remote")["refresh_token"], "<redacted>")
