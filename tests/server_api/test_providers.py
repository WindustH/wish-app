from datetime import datetime, timedelta, timezone
import json
import shlex
from urllib.parse import parse_qs, urlparse

from wish_test.server import ServerTestCase

class ProvidersTests(ServerTestCase):
    def test_public_model_presets_only_offer_integrations(self):
        presets = {p["id"]: p for p in self.api("GET", "/api/provider-presets")["presets"]}
        self.assertTrue({"openai_codex", "github_copilot", "google_antigravity", "aws_bedrock",
                         "anthropic", "openrouter", "magpie", "mistral", "deepseek", "opencode_go"} <= presets.keys())
        self.assertFalse({"ollama", "lm_studio", "vllm", "opencode_zen", "groq", "cerebras",
                          "stepfun_global", "volcengine_cn", "xai", "together"} & presets.keys())

    def test_retired_preset_preserves_saved_credentials_catalog_and_session_route(self):
        self.stop()
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        old = json.loads(self.config.read_text())
        old["defaults"] = {"provider": "team", "model": "local-model", "cwd": str(self.root), "stream": False}
        old["accounts"] = {"primary": {"preset": "opencode_zen", "api_key_env": "WISH_TEST_LEGACY_PROVIDER_KEY"},
                           "secondary": {"preset": "opencode_zen", "api_key": "backup-key"}}
        legacy = {"preset": "opencode_zen", "credential_ids": ["primary", "secondary"],
                  "protocol": "compatible_chat", "auth": "bearer", "proxy_enabled": False,
                  "base_url": base + "/v1", "path": "/chat/completions",
                  "model_list": "openai_models", "model_list_base_url": base, "model_list_path": "/v1/models",
                  "headers": {"x-custom": "original-header"}, "models": {"local-model": {"display_name": "Fixture"}}}
        old["providers"]["team"] = legacy
        self.config.write_text(json.dumps(old))
        env = {"WISH_TEST_LEGACY_PROVIDER_KEY": "primary-key"}
        self.start(env)
        sid = self.create(provider="team", model="local-model")

        # Save using only the redacted settings, then reopen the saved config and existing session.
        settings = self.api("GET", "/api/config")
        snapshot = settings["config"]
        self.assertEqual(snapshot["accounts"]["secondary"]["api_key"], "<redacted>")
        self.assertEqual(snapshot["providers"]["team"]["headers"]["x-custom"], "<redacted>")
        snapshot["providers"]["team"]["display_name"] = "Team model"
        self.api("PUT", "/api/config", settings)
        persisted = json.loads(self.config.read_text())
        self.assertEqual({field: persisted["providers"]["team"][field] for field in legacy}, legacy)
        self.assertEqual(persisted["accounts"]["secondary"]["api_key"], "backup-key")
        self.assertEqual(persisted["accounts"]["primary"]["api_key_env"], "WISH_TEST_LEGACY_PROVIDER_KEY")
        self.assertEqual(persisted["defaults"]["provider"], "team")
        self.stop()
        self.start(env)

        info = self.api("GET", "/api/providers/team")
        self.assertEqual((info["display_name"], info["brand"], info["max_output_tokens"]),
                         ("Team model", "OpenCode", 65536))
        self.assertEqual(info["credential_ids"], ["primary", "secondary"])
        models = self.api("GET", "/api/providers/team/models")["items"]
        self.assertEqual([model["id"] for model in models], ["local-model"])
        self.assertEqual(self.upstream.catalog_auth, ["Bearer primary-key"])
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "test"}, expected=202)
        self.assertEqual(self.wait_finished(sid, drain_queue=True)["status"]["last_operation"]["outcome"], "Completed")
        path, request_headers = self.upstream.request_headers[-1]
        headers = {key.lower(): value for key, value in request_headers.items()}
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(headers["authorization"], "Bearer primary-key")
        self.assertEqual(headers["x-custom"], "original-header")
        self.assertEqual(self.upstream.requests[-1]["model"], "local-model")

    def test_custom_local_provider_needs_no_account_or_preset(self):
        base = f"http://127.0.0.1:{self.upstream.server_port}/v1"
        local = {"protocol": "compatible_chat", "base_url": base, "path": "/chat/completions",
                 "auth": "none", "proxy_enabled": False, "model_list": "openai_models", "model_list_path": "/models"}
        draft = self.api("POST", "/api/provider-draft/models", {"id": "local", "provider": local})
        self.assertEqual(draft["items"][0]["id"], "local-model")
        self.assertEqual(self.upstream.catalog_auth, [None])
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["local"] = local
        self.api("PUT", "/api/config", settings)
        saved = self.api("GET", "/api/providers/local")
        self.assertIsNone(saved["preset"])
        self.assertEqual(saved["credential_ids"], [])
        sid = self.create(provider="local", model="local-model")
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "test"}, expected=202)
        self.assertEqual(self.wait_finished(sid, drain_queue=True)["status"]["last_operation"]["outcome"], "Completed")
        self.assertNotIn("authorization", {key.lower() for key in self.upstream.request_headers[-1][1]})

    def test_credentials_fill_base_url_placeholders(self):
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["regional"] = {**settings["config"]["providers"]["mock"],
            "base_url": f"http://{{region}}:{self.upstream.server_port}", "credentials": {"region": "127.0.0.1"}}
        self.api("PUT", "/api/config", settings)
        sid = self.api("POST", "/api/sessions", {"provider": "regional", "cwd": str(self.root),
            "config": {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "hello"}, expected=202)
        self.assertEqual(self.wait_finished(sid, drain_queue=True)["status"]["last_operation"]["outcome"], "Completed")
        self.assertEqual(len(self.upstream.requests), 1)

    def test_codex_catalog_identity_order_and_capabilities(self):
        presets = self.api("GET", "/api/provider-presets")["presets"]
        preset = next(p for p in presets if p["id"] == "openai_codex")["variants"]["codex_responses"]
        self.assertEqual(preset["headers"]["user-agent"], "codex_cli_rs/0.172.0")
        self.assertEqual(preset["headers"]["originator"], "codex_cli_rs")
        levels = ["low", "medium", "high", "xhigh", "max", "ultra"]
        self.upstream.codex_models = [
            {"slug": "legacy"}, {"slug": "hidden", "visibility": "hide"},
            {"slug": "z", "priority": 2},
            {"slug": "subscription-only", "supported_in_api": False, "visibility": "list", "priority": 2},
            {"slug": "a", "priority": 2},
            {"slug": "first", "display_name": "First", "priority": 1, "visibility": "list",
             "context_window": 500000, "default_reasoning_level": "low",
             "supported_reasoning_levels": [{"effort": level} for level in levels]},
        ]
        config = self.api("GET", "/api/config")
        config["config"]["providers"]["codex"] = {
            **self.codex_provider(), "model_list": preset["model_list"], "model_list_path": preset["model_list_path"],
            "model_list_base_url": f"http://127.0.0.1:{self.upstream.server_port}",
            # Previously saved preset headers must not override the catalog identity.
            "headers": {"User-Agent": "codex_cli_rs/0.156.1", "Session-ID": "{session}",
                        "Thread-ID": "{session}", "X-Client-Request-ID": "{session}", "X-Workspace": "local"},
        }
        self.api("PUT", "/api/config", config)
        page = self.api("GET", "/api/providers/codex/models")
        path, headers = self.upstream.codex_catalog_request
        self.assertEqual(parse_qs(urlparse(path).query), {"client_version": ["0.172.0"]})
        self.assertEqual(headers["user-agent"], preset["headers"]["user-agent"])
        self.assertEqual(headers["originator"], preset["headers"]["originator"])
        self.assertEqual(headers["chatgpt-account-id"], "account-1")
        self.assertEqual(headers["authorization"], "Bearer codex-token")
        self.assertEqual(headers["x-workspace"], "local")
        self.assertFalse({"session-id", "thread-id", "x-client-request-id"}.intersection(headers))
        self.assertEqual([m["id"] for m in page["items"]], ["first", "z", "subscription-only", "a", "legacy"])
        model = page["items"][0]
        self.assertEqual((model["name"], model["context_window"]), ("First", 500000))
        self.assertEqual(model["default_reasoning_effort"], "low")
        self.assertEqual(list(model["reasoning_efforts"].items()), [(level, level) for level in levels])
        self.assertTrue(model["supports_reasoning"])
        self.assertTrue(model["reasoning_required"])
        self.assertIsNone(page["items"][-1]["reasoning_efforts"])

    def test_account_reading_uses_its_own_path_on_the_configured_host(self):
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["balance"] = {**settings["config"]["providers"]["mock"],
            # A conversation base URL with a path of its own must not prefix the account path.
            "base_url": f"http://127.0.0.1:{self.upstream.server_port}/v1", "auth": "bearer", "api_key": "sk-balance",
            "account_state": "deepseek_user_balance",
            "account_state_base_url": f"http://127.0.0.1:{self.upstream.server_port}"}
        self.api("PUT", "/api/config", settings)
        reading = self.api("GET", "/api/providers/balance/account")
        self.assertEqual(reading["protocol"], "DeepseekUserBalance")
        self.assertEqual(reading["balances"][0]["total"], "3.51")
        self.assertEqual(self.upstream.account_auth, ["Bearer sk-balance"])
        provider = self.api("GET", "/api/providers/balance")
        self.assertEqual(provider["account_state"], "deepseek_user_balance")
        self.api("GET", "/api/providers/mock/account", expected=501)

    def test_disabled_legacy_service_can_keep_an_unset_environment_account(self):
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["later"] = {**settings["config"]["providers"]["mock"], "enabled": False, "api_key_env": "WISH_NONEXISTENT_ACCOUNT_TEST_KEY"}
        self.api("PUT", "/api/config", settings)
        self.stop(); self.start()
        settings = self.api("GET", "/api/config")
        self.assertTrue(settings["config"]["providers"]["later"]["credential_id"])
        settings["config"]["providers"]["later"]["enabled"] = True
        self.api("PUT", "/api/config", settings, expected=400)

    def test_shared_account_drafts_redaction_and_reference_validation(self):
        before = self.api("GET", "/api/config")
        provider = {**before["config"]["providers"]["mock"], "auth": "bearer", "credential_id": "shared", "model_list": "openai_models", "model_list_path": "/v1/models"}
        accounts = {"shared": {"name": "Shared", "api_key": "shared-secret"}}
        self.api("POST", "/api/provider-draft/models", {"id": "new", "provider": provider, "accounts": accounts})
        self.assertEqual(self.upstream.catalog_auth[-1], "Bearer shared-secret")
        self.assertEqual(self.api("GET", "/api/config"), before)
        before["config"]["accounts"] = accounts
        before["config"]["providers"]["new"] = provider
        self.api("PUT", "/api/config", before)
        saved = self.api("GET", "/api/config")
        self.assertEqual(saved["config"]["accounts"]["shared"]["api_key"], "<redacted>")
        self.assertIsNone(saved["config"]["providers"]["new"]["api_key"])
        self.api("PUT", "/api/config", saved)
        self.api("POST", "/api/provider-draft/models", {"id": "new", "provider": provider, "accounts": saved["config"]["accounts"]})
        self.assertEqual(self.upstream.catalog_auth[-1], "Bearer shared-secret")
        del saved["config"]["accounts"]["shared"]
        self.assertIn("unknown account shared", self.api("PUT", "/api/config", saved, expected=400)["error"]["message"])

    def test_existing_session_web_commands_follow_global_accounts(self):
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        settings = self.api("GET", "/api/config")
        settings["config"]["accounts"] = {"reader": {"api_key": "first-key"}, "other": {"api_key": "second-key"}}
        settings["config"]["fetch"] = {"order": ["reader"], "providers": {
            "reader": {"preset": "deepseek_fetch", "credential_id": "reader", "base_url": base}}}
        settings["config"]["search"] = {"order": ["reader"], "providers": {
            "reader": {"preset": "zai_search", "credential_id": "reader", "base_url": base}}}
        self.api("PUT", "/api/config", settings)
        sid = self.create(model="simple-command", shell=True)
        self.api("PUT", f"/api/sessions/{sid}/tools", {"web_search":True, "web_fetch":True})
        for account, key in [("reader", "first-key"), ("other", "second-key"), ("other", "renewed-key")]:
            settings = self.api("GET", "/api/config")
            settings["config"]["accounts"][account]["api_key"] = key
            for service in ("fetch", "search"):
                settings["config"][service]["providers"]["reader"]["credential_id"] = account
            self.api("PUT", "/api/config", settings)
            for command in ("wish web_search call zai_search --json " + shlex.quote(json.dumps({"query":"Wish"})),
                            "wish web_fetch call deepseek_fetch --json " + shlex.quote(json.dumps({"url":"https://example.com"}))):
                self.upstream.searches.clear()
                code, output = self.run_command(sid, command)
                self.assertEqual(code, 0, output)
                self.assertTrue(self.upstream.searches)
                self.assertEqual(self.upstream.searches[-1][1]["authorization"], f"Bearer {key}")

    def test_fetch_shared_accounts_adapters_and_snapshot_continuation(self):
        settings = self.api("GET", "/api/config")
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        settings["config"]["accounts"] = {"reader": {"api_key": "reader-secret"}}
        settings["config"]["fetch"] = {"order": ["deepseek"], "providers": {
            "deepseek": {"preset": "deepseek_fetch", "credential_id": "reader", "base_url": base},
            "zai": {"preset": "zai_reader", "credential_id": "reader", "base_url": base},
            "jina": {"preset": "jina_reader", "base_url": base + "/jina"}}}
        settings["config"]["search"] = {"order": ["zai"], "providers": {"zai": {"preset": "zai_search", "credential_id": "reader", "base_url": base}}}
        self.api("PUT", "/api/config", settings)
        for provider in ["deepseek", "zai", "jina"]:
            page = self.api("POST", f"/api/fetch/providers/{provider}/check", {})
            self.assertEqual(page["title"], "Reader fixture")
            self.assertTrue(page["content"].endswith("END"))
        for path, headers, body in self.upstream.searches[:2]:
            self.assertEqual(headers["authorization"], "Bearer reader-secret")
        self.assertNotIn("authorization", self.upstream.searches[2][1])
        result = self.api("POST", "/api/search/providers/zai/check")
        self.assertEqual(result["results"][0]["url"], "https://example.com/zai")
        self.assertEqual(self.upstream.searches[-1][2]["search_engine"], "search-prime")
        self.upstream.searches.clear()
        created = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root), "tools": {"web_fetch": True, "web_fetch_delivery": "tool"}, "config": {"model": "fetch", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)
        sid = created["session"]["id"]
        self.assertIn("extension_tools", {t["name"] for t in created["status"]["config"]["tools"]})
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "read it"}, expected=202)
        self.assertEqual(self.wait_finished(sid, drain_queue=True)["status"]["last_operation"]["outcome"], "Completed")
        results = [e["message"]["ToolResult"]["content"]["output"] for e in self.api("GET", f"/api/sessions/{sid}/entries")["items"] if "ToolResult" in e["message"]]
        self.assertEqual(len(results), 3)
        self.assertEqual("".join(result["content"] for result in results), "甲乙" * 11000 + "END")
        self.assertIsNone(results[-1]["next_cursor"])
        self.assertEqual(len(self.upstream.searches), 1)  # Continuation does not refetch.
        entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        persisted = [e["message"]["ToolResult"]["metadata"] for e in entries if "ToolResult" in e["message"]]
        self.assertEqual(persisted[0]["snapshot"], persisted[1]["snapshot"])

    def test_web_search_selects_services_explicitly_and_keeps_results_for_the_page(self):
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        self.configure_search({
            "spent": {"preset": "tavily", "api_key": "tvly-test", "base_url": base + "/down"},
            "free": {"preset": "tavily_keyless", "base_url": base},
        }, ["spent", "free"])
        self.assertTrue(self.api("GET", "/api/search/providers")["available"])
        settings = self.api("GET", "/api/config")
        self.assertEqual(settings["config"]["accounts"][settings["config"]["search"]["providers"]["spent"]["credential_id"]]["api_key"], "<redacted>")
        # A save that keeps the redacted key keeps the key itself.
        self.api("PUT", "/api/config", settings)
        created = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root), "tools": {"web_search": True, "web_search_delivery": "tool"},
            "config": {"model": "search", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)
        sid = created["session"]["id"]
        self.assertTrue(created["session"]["tools"]["web_search"])
        self.assertIn("extension_tools", {tool["name"] for tool in created["status"]["config"]["tools"]})
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "look it up"}, expected=202)
        self.assertEqual(self.wait_finished(sid, drain_queue=True)["status"]["last_operation"]["outcome"], "Completed")
        # An extension call selects one service; it does not silently switch providers on failure.
        self.assertEqual(len(self.upstream.searches), 1)
        [failed] = [e["message"]["ToolResult"]["content"] for e in self.api("GET", f"/api/sessions/{sid}/entries")["items"] if "ToolResult" in e["message"]]
        self.assertEqual(failed["status"], "failed")
        self.assertIn("usage limit", failed["message"])
        self.upstream.search_service = "free"
        sid = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root), "tools": {"web_search": True, "web_search_delivery": "tool"},
            "config": {"model": "search", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "use the free service"}, expected=202)
        self.assertEqual(self.wait_finished(sid, drain_queue=True)["status"]["last_operation"]["outcome"], "Completed")
        [first, second] = self.upstream.searches
        self.assertEqual(first[0], "/down/search")
        self.assertEqual(first[1]["authorization"], "Bearer tvly-test")
        self.assertEqual(first[2]["include_domains"], ["example.com"])
        self.assertEqual(first[2]["time_range"], "month")
        self.assertEqual(second[0], "/search")
        self.assertEqual(second[1]["x-tavily-access-mode"], "keyless")
        self.assertNotIn("authorization", second[1])
        self.assertTrue(second[1]["user-agent"].startswith("wish/"))
        # The model reads the results as text; the page keeps them, with who found them.
        tool = next(m for m in self.upstream.requests[-1]["messages"] if m["role"] == "tool")
        output = tool["content"]
        self.assertIn('Web search results for query: "configure wish"', output)
        self.assertIn("https://docs.example.com/wish", output)
        self.assertNotIn("other.example.org", output)
        [result] = [e["message"]["ToolResult"] for e in self.api("GET", f"/api/sessions/{sid}/entries")["items"]
                    if "ToolResult" in e["message"]]
        self.assertEqual(result["metadata"]["provider"], "free")
        self.assertEqual(result["metadata"]["provider_name"], "Tavily Free")
        self.assertEqual([hit["url"] for hit in result["metadata"]["results"]], ["https://docs.example.com/wish"])
        self.assertEqual(result["metadata"]["results"][0]["published"], "Tue, 11 Mar 2025 17:00:00 GMT")
        # The selected failing service preserves its actionable upstream error.
        self.upstream.search_service = None
        self.configure_search({"spent": {"preset": "tavily", "api_key": "tvly-test", "base_url": base + "/down"}}, ["spent"])
        again = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root), "tools": {"web_search": True, "web_search_delivery": "tool"},
            "config": {"model": "search", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        self.api("POST", f"/api/sessions/{again}/input", {"text": "again"}, expected=202)
        self.wait_finished(again, drain_queue=True)
        tool = [m for m in self.upstream.requests[-1]["messages"] if m["role"] == "tool"][-1]
        failure = tool["content"]
        self.assertTrue(failure.startswith("Failed:"))
        self.assertIn("spent: upstream error", failure)
        self.assertIn("usage limit", failure)

    def test_web_search_services_asked_by_query_string(self):
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        self.configure_search({
            "searx": {"preset": "searxng", "base_url": base + "/searx"},
            "html": {"preset": "searxng", "base_url": base + "/html-only"},
            "brave": {"preset": "brave", "api_key": "brave-key", "base_url": base + "/brave"},
        }, ["searx", "html", "brave"])
        found = self.api("POST", "/api/search/providers/searx/check")
        self.assertEqual([hit["url"] for hit in found["results"]], ["https://searx.example.com/a"])
        path, headers, _ = self.upstream.searches[-1]
        query = parse_qs(urlparse(path).query)
        self.assertEqual(urlparse(path).path, "/searx/search")
        self.assertEqual((query["q"], query["format"]), (["Wish"], ["json"]))
        self.assertIn("text/html", headers["accept"])
        error = self.api("POST", "/api/search/providers/html/check", expected=400)["error"]
        self.assertEqual(error["code"], "search.searxng_forbidden")
        self.assertEqual(error["details"], {"status":403})
        self.assertIn("search.formats", error["message"])
        found = self.api("POST", "/api/search/providers/brave/check")
        self.assertEqual(found["results"][0]["site"], "Example")
        self.assertEqual(found["results"][0]["published"], "2026-09-28")
        path, headers, _ = self.upstream.searches[-1]
        self.assertEqual(headers["x-subscription-token"], "brave-key")
        self.assertEqual(parse_qs(urlparse(path).query)["text_decorations"], ["false"])

    def test_web_search_reads_a_failure_inside_a_successful_reply(self):
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        minimax = {"preset": "minimax_token_global", "protocol": "minimax_chat", "auth": "bearer", "api_key": "sk-cp-test",
                   "base_url": base + "/v1", "path": "/chat/completions"}
        self.configure_search({"plan": {"preset": "minimax_coding_plan_search", "auth_provider": "minimax", "base_url": base + "/mm"}},
                              ["plan"], {"minimax": minimax})
        error = self.api("POST", "/api/search/providers/plan/check", expected=400)["error"]
        self.assertEqual(error["code"], "upstream.failed")
        self.assertEqual(error["details"], {"status":None,"retry_after_ms":None})
        self.assertNotIn("2056", json.dumps(error))
        self.assertNotIn("usage limit exceeded", json.dumps(error))
        [(path, headers, body)] = self.upstream.searches
        self.assertEqual(path, "/mm/v1/coding_plan/search")
        self.assertEqual(headers["authorization"], "Bearer sk-cp-test")
        self.assertEqual(body, {"q": "Wish"})

    def test_web_search_through_deepseek_borrows_its_key_and_filters_in_the_query(self):
        self.upstream.search_tool = "deepseek_search"
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        deepseek = {"preset": "deepseek", "protocol": "deepseek_chat", "auth": "bearer", "api_key": "sk-ds-test",
                    "base_url": base + "/v1", "path": "/chat/completions"}
        self.configure_search({"ds": {"preset": "deepseek_search", "auth_provider": "deepseek", "base_url": base + "/ds"}},
                              ["ds"], {"deepseek": deepseek})
        sid = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root), "tools": {"web_search": True, "web_search_delivery": "tool"},
            "config": {"model": "search", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "look it up"}, expected=202)
        self.assertEqual(self.wait_finished(sid, drain_queue=True)["status"]["last_operation"]["outcome"], "Completed")
        [(path, headers, body)] = self.upstream.searches
        self.assertEqual(path, "/ds/v1/tools/search")
        self.assertEqual(headers["authorization"], "Bearer sk-ds-test")
        # The domain and the month travel as operators, the start date in UTC.
        start = (datetime.now(timezone.utc) - timedelta(days=31)).date()
        self.assertIn(body["query"], [f"configure wish site:example.com after:{day}" for day in (start - timedelta(days=1), start)])
        self.assertTrue(1 <= body["count"] <= 50)
        # The model reads DeepSeek's summary; the page keeps the site and the date.
        tool = next(m for m in self.upstream.requests[-1]["messages"] if m["role"] == "tool")
        output = tool["content"]
        self.assertIn("A summary written for models.", output)
        self.assertNotIn("other.example.org", output)
        [result] = [e["message"]["ToolResult"] for e in self.api("GET", f"/api/sessions/{sid}/entries")["items"]
                    if "ToolResult" in e["message"]]
        [hit] = result["metadata"]["results"]
        self.assertEqual((hit["site"], hit["published"]), ("Example Docs", "2026-06-01"))

    def test_web_search_settings_refuse_what_could_never_search(self):
        codex = {"codex": self.codex_provider()}
        for providers, order, field, reason in [
            ({"x": {"preset": "openai_codex_search", "auth_provider": "mock"}}, ["x"], "search.auth_provider", "incompatible"),
            ({"x": {"preset": "openai_codex_search", "auth_provider": "absent"}}, ["x"], "search.auth_provider", "not_found"),
            ({"x": {"preset": "openai_codex_search"}}, ["x"], "search.auth_provider", "required"),
            ({"x": {"preset": "openai_codex_search", "auth_provider": "codex", "api_key": "k"}}, ["x"], "search.api_key", "borrowed_account"),
            ({"x": {"preset": "tavily"}}, ["x"], "search.api_key", "required"),
            ({"x": {"preset": "tavily", "auth_provider": "codex"}}, ["x"], "search.auth_provider", "not_supported"),
            ({"x": {"preset": "nonexistent"}}, ["x"], "search.preset", "not_found"),
            ({"x": {"preset": "tavily_keyless"}}, ["x", "y"], "search.order", "not_found"),
            ({"x": {"preset": "tavily_keyless", "base_url": "ftp://example.com"}}, ["x"], "search.base_url", "invalid_url"),
        ]:
            settings = self.api("GET", "/api/config")
            settings["config"]["providers"].update(codex)
            settings["config"]["search"] = {"order": order, "providers": providers}
            failure = self.api("PUT", "/api/config", settings, expected=400)["error"]
            self.assertEqual(failure["code"], "config.invalid_field")
            self.assertEqual(failure["details"], {"field":field,"reason":reason})

    def test_search_availability_reports_200_problem_and_check_refusal(self):
        settings = self.api('GET', '/api/config')
        settings['config']['search'] = {'order':['disabled', 'ready'], 'providers':{
            'disabled': {'preset':'tavily_keyless','enabled':False},
            'ready': {'preset':'tavily_keyless'},
        }}
        self.api('PUT', '/api/config', settings)
        status = self.api('GET', '/api/search/providers')
        [disabled, ready] = status['providers']
        self.assertFalse(disabled['available'])
        self.assertTrue(disabled['problem'])
        self.assertEqual((disabled['problem_code'], disabled['problem_details']), ('search.disabled',None))
        self.assertTrue(ready['available'])
        self.assertIsNone(ready['problem_code'])
        self.assertEqual(self.api('POST','/api/search/providers/disabled/check',expected=400)['error']['code'],'search.disabled')
        self.assertEqual(self.upstream.searches, [])

    def test_proxy_environment_reports_server_values_without_credentials(self):
        self.stop()
        self.start({"HTTPS_PROXY": "http://proxy-user:proxy-secret@127.0.0.1:9001/hidden?token=other-secret"})
        variables = {item["name"]: item for item in
            self.api("GET", "/api/proxy-environment")["variables"]}
        self.assertEqual(variables["HTTPS_PROXY"]["value"], "http://127.0.0.1:9001/")
        self.assertTrue(variables["HTTPS_PROXY"]["redacted"])
        self.assertEqual(variables["NO_PROXY"]["value"], "127.0.0.1,localhost")
        self.assertFalse(variables["NO_PROXY"]["redacted"])
        self.assertNotIn("proxy-secret", json.dumps(variables))
        self.assertNotIn("other-secret", json.dumps(variables))
        self.api("GET", "/api/proxy-environment", expected=401, auth=False)

    def test_provider_presets_and_secret_editing(self):
        presets = self.api("GET", "/api/provider-presets")["presets"]
        self.assertEqual(len(presets), 45)
        google = next(p for p in presets if p["id"] == "google_gemini")
        self.assertEqual(google["variants"]["google_generate_content"]["token_count"], "google_generate_content")
        self.assertEqual(google["variants"]["compatible_chat"]["auth"], "bearer")
        # Only OpenAI's own endpoint keeps the official chat variant; Mistral speaks its own.
        chat = {p["id"]: [key for key in p["variants"] if key.endswith("_chat")] for p in presets}
        self.assertEqual([preset for preset, keys in chat.items() if "openai_chat" in keys], ["openai"])
        self.assertEqual(chat["mistral"], ["mistral_chat"])
        self.assertEqual(chat["openrouter"], ["compatible_chat"])
        codex = next(p for p in presets if p["id"] == "openai_codex")
        self.assertEqual(codex["variants"]["codex_responses"]["compaction"], "openai_responses_streamed")
        snapshot = self.api("GET", "/api/config")
        for preset in presets:
            for protocol, config in preset["variants"].items():
                config.update(enabled=False, api_key="private-example", credentials={"account_id":"private-account"})
                snapshot["config"]["providers"][preset["id"]+"-"+protocol] = config
        saved = self.api("PUT", "/api/config", snapshot)
        self.assertNotIn("private-example", json.dumps(saved))
        self.assertNotIn("private-account", json.dumps(saved))
        self.api("PUT", "/api/config", saved)
        stored = json.loads(self.config.read_text())
        self.assertEqual(stored["accounts"][stored["providers"]["deepseek-deepseek_chat"]["credential_id"]]["api_key"], "private-example")

    def test_model_list_uses_provider_auth_for_local_catalog(self):
        snapshot = self.api("GET", "/api/config")
        endpoint = f"http://127.0.0.1:{self.upstream.server_port}"
        snapshot["config"]["providers"]["mock"]["model_list"] = "openai_models"
        snapshot["config"]["providers"]["mock"]["model_list_path"] = "/v1/models"
        snapshot["config"]["providers"]["keyed"] = {
            "protocol": "openai_chat", "base_url": endpoint, "path": "/v1/chat/completions",
            "auth": "bearer", "api_key": "catalog-secret", "model_list": "openai_models",
            "model_list_path": "/v1/models", "models": {}, "credentials": {},
            "credentials_env": {}, "headers": {}}
        self.api("PUT", "/api/config", snapshot)
        for provider, expected_auth in [("mock", None), ("keyed", "Bearer catalog-secret")]:
            page = self.api("GET", f"/api/providers/{provider}/models")
            self.assertEqual(page["items"][0]["id"], "local-model")
            self.assertEqual(self.upstream.catalog_auth[-1], expected_auth)
            self.assertEqual(self.api("GET", f"/api/providers/{provider}/models"), page)
        # Repeated picker reads share a page, but never across credentials.
        self.assertEqual(self.upstream.catalog_auth, [None, "Bearer catalog-secret"])
        updated = self.api("GET", "/api/config")
        updated["config"]["providers"]["keyed"]["api_key"] = "new-catalog-secret"
        self.api("PUT", "/api/config", updated)
        self.api("GET", "/api/providers/keyed/models")
        self.assertEqual(self.upstream.catalog_auth[-1], "Bearer new-catalog-secret")

    def test_a_provider_not_saved_yet_lists_its_models(self):
        endpoint = f"http://127.0.0.1:{self.upstream.server_port}"
        draft = {"preset": None, "enabled": True, "protocol": "openai_chat", "base_url": endpoint,
            "path": "/v1/chat/completions", "auth": "bearer", "api_key": "draft-secret", "model_list": "openai_models",
            "model_list_path": "/v1/models", "models": {}, "credentials": {}, "credentials_env": {}, "headers": {}}
        before = self.api("GET", "/api/config")
        page = self.api("POST", "/api/provider-draft/models", {"id": "draft", "provider": draft})
        self.assertEqual([item["id"] for item in page["items"]], ["local-model"])
        self.assertEqual(self.upstream.catalog_auth[-1], "Bearer draft-secret")
        # Nothing is saved, and a refused key says so before anything is.
        self.assertEqual(self.api("GET", "/api/config"), before)
        refused = self.api("POST", "/api/provider-draft/models", {"id": "draft", "provider": {**draft, "api_key": "refused-key"}}, expected=502)
        self.assertEqual(refused["error"]["code"], "upstream.failed")
        self.assertEqual(refused["error"]["details"]["status"], 401)
        self.assertNotIn("Incorrect API key", json.dumps(refused))
        # A provider without a model list cannot be asked for one.
        missing = self.api("POST", "/api/provider-draft/models", {"id": "draft", "provider": {**draft, "model_list_path": None}}, expected=400)
        self.assertEqual(missing["error"]["message"], "model_list_path is not configured")
        # A configured provider of the same id lends the secret the page sends back redacted.
        before["config"]["providers"]["saved"] = {**draft, "api_key": "stored-secret"}
        self.api("PUT", "/api/config", before)
        self.api("POST", "/api/provider-draft/models", {"id": "saved", "provider": self.api("GET", "/api/config")["config"]["providers"]["saved"]})
        self.assertEqual(self.upstream.catalog_auth[-1], "Bearer stored-secret")
        unknown = self.api("POST", "/api/provider-draft/models", {"id": "other", "provider": {**draft, "api_key": "<redacted>"}}, expected=400)
        self.assertEqual(unknown["error"]["message"], "redacted API key has no stored value")

    def test_google_native_token_count_endpoint(self):
        snapshot = self.api("GET", "/api/config")
        snapshot["config"]["providers"]["google-test"] = {
            "protocol": "google_generate_content", "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
            "path": "/v1beta/models/{model}:generateContent", "auth": "google_key",
            "api_key": "google-test-key", "token_count": "google_generate_content",
            "models": {}, "credentials": {}, "credentials_env": {}, "headers": {}}
        self.api("PUT", "/api/config", snapshot)
        request = {"model": "gemini-test", "stream": False, "tools": [],
                   "conversation": [{"User": {"content": [{"Text": {"text": "hello"}}]}}]}
        result = self.api("POST", "/api/providers/google-test/count-tokens", request)
        self.assertEqual(result["input_tokens"], 17)
        path, key, body = self.upstream.google_counts[-1]
        self.assertEqual(path, "/v1beta/models/gemini-test:countTokens")
        self.assertEqual(key, "google-test-key")
        self.assertEqual(body["generateContentRequest"]["model"], "models/gemini-test")
