import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

from wish_test.server import ServerTestCase
from wish_test.paths import ROOT

class IntegrationsTests(ServerTestCase):
    def test_first_tool_listing_uses_the_catalog_from_connect(self):
        self.configure_mcp({"fake": self.stdio_mcp()})
        sid = self.mcp_session()
        self.assertIn("fake (6 tools)", self.run_command(sid, "wish mcp list")[1])
        self.assertEqual(sum(event.get("method") == "tools/list" for event in self.mcp_events()), 1)

    def test_mcp_instances_belong_to_sessions_unless_shared(self):
        (self.root / "second").mkdir()
        self.configure_mcp({"fake": self.stdio_mcp(), "common": self.stdio_mcp(scope="shared")})
        first = self.mcp_session()
        second = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root / "second"),
            "tools": {"shell": True, "mcp": True}, "config": {"model": "run-command", "stream": False, "tools": [],
            "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        where = lambda sid, server: json.loads(self.run_command(sid, f"wish mcp call {server}/where")[1])
        one, two = where(first, "fake"), where(second, "fake")
        self.assertEqual((one["cwd"], two["cwd"]), (str(self.root), str(self.root / "second")))
        self.assertNotEqual(one["pid"], two["pid"])
        self.assertEqual(where(first, "fake")["pid"], one["pid"])
        self.assertEqual(where(first, "common")["pid"], where(second, "common")["pid"])
        # The tools are known already: listing them starts nothing new.
        started = sum(e.get("method") == "initialize" for e in self.mcp_events())
        third = self.mcp_session()
        self.assertIn("fake (6 tools)", self.run_command(third, "wish mcp list")[1])
        self.assertEqual(sum(e.get("method") == "initialize" for e in self.mcp_events()), started)
        # A deleted session's instances go with it; the others stay.
        self.api("DELETE", f"/api/sessions/{second}", expected=204)
        self.wait_gone(two["pid"])
        self.assertTrue(self.alive(one["pid"]))
        # Switching MCP off closes the session's own instances.
        self.api("PUT", f"/api/sessions/{first}/tools", {"mcp": False})
        self.wait_gone(one["pid"])

    def test_mcp_bridge_answers_a_sessions_own_token_only(self):
        self.configure_mcp({"fake": self.stdio_mcp()})
        sid, other = self.mcp_session(), self.mcp_session()
        environment = lambda sid: self.run_command(sid, 'printf "%s %s" "$WISH_SESSION" "$WISH_SESSION_TOKEN"')[1].split()
        self.assertEqual(environment(sid)[0], sid)
        token, other_token = environment(sid)[1], environment(other)[1]
        self.assertEqual(self.bridge(sid, token), 200)
        self.assertEqual(self.bridge(sid, None), 401)
        self.assertEqual(self.bridge(sid, "test-secret"), 401)
        self.assertEqual(self.bridge(sid, other_token), 401)
        self.assertEqual(self.bridge(other, token), 401)
        # The application's API does not take a session's token either.
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/sessions", headers={"Authorization": f"Bearer {token}"})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5)
        self.assertEqual(caught.exception.code, 401)

        # The switch keeps the initial prefix and tool definitions, then appends a notice.
        off = self.mcp_session(mcp=False)
        tools = self.api("GET", f"/api/sessions/{off}")["status"]["config"]["tools"]
        code, text = self.run_command(off, "wish mcp call fake/echo '{\"text\": \"hi\"}'")
        self.assertEqual((code, text.strip()), (2, "wish mcp: MCP is disabled for this session. The user can enable it in the session's settings."))
        instructions = self.system_prompt(self.upstream.requests[-1])
        self.assertNotIn("`wish mcp`", instructions)
        self.assertEqual(self.run_command(off, "wish mcp list")[0], 2)
        self.api("PUT", f"/api/sessions/{off}/tools", {"mcp": True})
        self.assertEqual(self.api("GET", f"/api/sessions/{off}")["status"]["config"]["tools"], tools)
        self.assertEqual(self.run_command(off, "wish mcp list")[0], 0)
        self.assertTrue(self.system_prompt(self.upstream.requests[-1]).startswith(instructions))
        self.assertIn("wish mcp: enabled", self.system_prompt(self.upstream.requests[-1]))
        # Outside a session's shell there is nothing to reach.
        result = subprocess.run([str(self.binary), "mcp", "list"], capture_output=True, text=True,
            env={k: v for k, v in os.environ.items() if not k.startswith("WISH_")})
        self.assertEqual(result.returncode, 2)
        self.assertIn("runs in the shell of a wish session", result.stderr)

    def test_mcp_call_stops_when_its_command_is_interrupted(self):
        self.configure_mcp({"fake": self.stdio_mcp()})
        sid = self.mcp_session()
        code, text = self.run_command(sid, """timeout 1 wish mcp call fake/sleep '{"seconds": 20}'; echo exit=$?""")
        self.assertIn("exit=124", text)
        for _ in range(100):
            if any("cancelled" in event for event in self.mcp_events()):
                break
            time.sleep(.05)
        else:
            self.fail(self.mcp_events())
        # A call that runs out of time is abandoned, the server is told, and the outcome is unknown.
        self.configure_mcp({"fake": self.stdio_mcp(timeout=1)})
        code, text = self.run_command(sid, """wish mcp call fake/sleep '{"seconds": 20}'""")
        self.assertEqual(code, 3, text)
        self.assertIn("may still take effect", text)

    def test_mcp_http_servers_go_through_wishs_client(self):
        from wish_test import mcp_server
        server = mcp_server.start_http(bare_notifications=True, sse=True, sessions=True)
        self.addCleanup(server.shutdown)
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["keyed"] = {"protocol": "openai_chat", "api_key": "plan-key",
            "base_url": f"http://127.0.0.1:{self.upstream.server_port}", "path": "/v1/chat/completions",
            "credentials": {}, "headers": {}}
        settings["config"]["mcp"] = {"servers": {"remote": {"transport": "http",
            "url": f"http://127.0.0.1:{server.server_port}/mcp", "headers": {"X-Test": "yes"}, "auth_provider": "keyed"}}}
        self.api("PUT", "/api/config", settings)
        sid = self.mcp_session()
        self.assertEqual(self.run_command(sid, """wish mcp call remote/echo '{"text": "over http"}'"""), (0, "echo: over http\n"))
        seen = server.headers_seen
        self.assertTrue(all(h["authorization"] == "Bearer plan-key" and h["x-test"] == "yes" for h in seen), seen)
        self.assertTrue(all("mcp-session-id" in h for h in seen[1:]), seen)
        # The server forgets the session: the next call starts a new one and still goes through.
        server.sessions.clear()
        self.assertEqual(self.run_command(sid, """wish mcp call remote/echo '{"text": "again"}'"""), (0, "echo: again\n"))
        self.assertEqual(sum(1 for h in server.headers_seen if "mcp-session-id" not in h), 2)
        # The settings page redacts the key-bearing values, and saving them back keeps them.
        settings = self.api("GET", "/api/config")
        self.assertEqual(settings["config"]["mcp"]["servers"]["remote"]["headers"], {"X-Test": "<redacted>"})
        self.api("PUT", "/api/config", settings)
        self.assertEqual(json.loads(self.config.read_text())["mcp"]["servers"]["remote"]["headers"], {"X-Test": "yes"})

    def test_mcp_settings_check_servers_and_refuse_bad_ones(self):
        failing = {"transport": "stdio", "command": sys.executable,
                   "args": ["-c", "import sys; sys.stderr.write('boom: no config\\n'); sys.exit(1)"]}
        self.configure_mcp({"fake": self.stdio_mcp(), "broken": failing})
        checked = self.api("POST", "/api/mcp/servers/fake/check")
        self.assertEqual(checked["server"], {"name": "fake-mcp", "version": "1.0.0"})
        self.assertEqual(len(checked["tools"]), 6)
        self.assertIn("fake-mcp starting", checked["stderr"])
        error = self.api("POST", "/api/mcp/servers/broken/check", expected=502)["error"]
        self.assertEqual(error["code"], "mcp.connect_failed")
        self.assertNotIn("boom: no config", json.dumps(error))
        self.assertEqual(error["details"], {"kind": "connect"})
        servers = {s["id"]: s for s in self.api("GET", "/api/mcp/servers")}
        self.assertEqual(len(servers["fake"]["tools"]), 6)
        self.assertEqual(servers["broken"]["error_code"], "mcp.connect_failed")
        self.assertEqual(servers["broken"]["error_details"], {"kind": "connect"})
        self.assertNotIn("boom", servers["broken"]["error"])
        self.assertIsNone(servers["fake"]["error_code"])
        settings = self.api("GET", "/api/config")
        self.assertEqual(settings["config"]["mcp"]["servers"]["fake"]["env"], {"FAKE_MCP_LOG": "<redacted>"})
        for servers, field, reason in [
            ({"a/b": self.stdio_mcp()}, "mcp.servers", "invalid_id"),
            ({"x": {"transport": "http"}}, "mcp.url", "url_invalid"),
            ({"x": {"transport": "stdio"}}, "mcp.command", "required"),
            ({"x": {"transport": "http", "url": "http://127.0.0.1/", "auth_provider": "absent"}}, "mcp.auth_provider", "not_found"),
            ({"x": {"transport": "http", "url": "http://127.0.0.1/", "headers": {"Mcp-Session-Id": "1"}}}, "mcp.headers", "reserved_header"),
        ]:
            settings = self.api("GET", "/api/config")
            settings["config"]["mcp"] = {"servers": servers}
            failure = self.api("PUT", "/api/config", settings, expected=400)["error"]
            self.assertEqual(failure["code"], "config.invalid_field")
            self.assertEqual((failure["details"]["field"], failure["details"]["reason"]), (field, reason))

    def test_mcp_instances_close_when_idle_changed_or_the_server_stops(self):
        wrapper = lambda **extra: self.stdio_mcp(command="sh", args=["-c", f'"{sys.executable}" "{(ROOT / "wish_test/mcp_server.py")}"; true'], **extra)
        self.configure_mcp({"fake": wrapper(idle_timeout=1)})
        sid = self.mcp_session()
        where = lambda: json.loads(self.run_command(sid, "wish mcp call fake/where")[1])["pid"]
        first = where()
        # The server runs under a shell of its own; closing the instance ends both.
        self.wait_gone(first)
        second = where()
        self.assertNotEqual(first, second)
        # A changed configuration closes the instance it no longer describes.
        self.configure_mcp({"fake": wrapper(idle_timeout=0, env={"FAKE_MCP_LOG": str(self.mcp_log), "CHANGED": "1"})})
        self.wait_gone(second)
        third = where()
        time.sleep(6)
        self.assertTrue(self.alive(third))
        self.stop()
        self.wait_gone(third, 5)
