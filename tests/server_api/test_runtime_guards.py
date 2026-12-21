"""Regressions from the runtime audit: configuration traversal, alias bookkeeping, and HTTP
compression must not turn a settled result into a failure or change bytes the client asked for."""
import base64
import gzip
import http.client
import json
import sys
import time
import unittest
import urllib.request
from pathlib import Path
from wish_test.server import ServerTestCase


class RuntimeGuardTests(ServerTestCase):
    def api(self, method, path, body=None, expected=200, auth=True):
        headers = {"Content-Type": "application/json", "X-Wish-Api-Contract": "6"}
        if auth:
            headers["Authorization"] = "Bearer test-secret"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
            data=None if body is None else json.dumps(body).encode(), method=method, headers=headers)
        try:
            response = urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            data = response.read()
            self.assertEqual(response.status, expected, data)
            return json.loads(data) if data else None

    def terminal(self, sid, action, **arguments):
        body = {"action": action, **arguments}
        if action not in ("poll", "write"):
            return self.api("POST", f"/api/sessions/{sid}/terminal", body)
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/sessions/{sid}/terminal",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer test-secret",
                     "X-Wish-Api-Contract": "6"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=20) as response:
            return json.load(response)

    def exchange(self, method, path, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for name, value in {"Host": f"127.0.0.1:{self.port}", "Authorization": "Bearer test-secret",
                            "X-Wish-Api-Contract": "6", **(headers or {})}.items():
            connection.putheader(name, value)
        connection.endheaders()
        response = connection.getresponse()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()

    def test_json_compression_and_head_bypass(self):
        status, plain_headers, plain = self.exchange("GET", "/api/provider-presets")
        self.assertEqual(status, 200)
        self.assertNotIn("content-encoding", plain_headers)
        status, headers, body = self.exchange("GET", "/api/provider-presets",
                                              {"Accept-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-encoding"], "gzip")
        self.assertEqual(json.loads(gzip.decompress(body)), json.loads(plain))
        self.assertIn("accept-encoding", headers.get("vary", "").lower())
        status, headers, body = self.exchange("HEAD", "/api/provider-presets",
                                              {"Accept-Encoding": "gzip"})
        self.assertEqual((status, body), (200, b""))
        self.assertNotIn("content-encoding", headers)

    @unittest.skipUnless(sys.platform == "linux", "real Linux PTY lifecycle coverage")
    def test_terminal_close_kills_its_jobs_and_leaves_the_server_healthy(self):
        sid = self.create(shell=True)
        self.api("PUT", f"/api/sessions/{sid}/shell", {"program": "/bin/bash", "args": ["-lc"]})
        state = self.terminal(sid, "start", cols=80, rows=24)["terminal"]
        self.assertTrue(state["running"])
        marker = self.root / "terminal-pids"
        command = (f"stty -echo; sleep 60 & bg=$!; printf '%s %s' $$ $bg > {marker}; "
                   "printf 'READY\\n'; sleep 60\n")
        self.terminal(sid, "write", id=state["id"], data=base64.b64encode(command.encode()).decode())
        for _ in range(100):
            result = self.terminal(sid, "poll", id=state["id"], offset=0)
            decoded = base64.b64decode(result["data"]).decode(errors="replace")
            if "READY\r\n" in decoded or "READY\n" in decoded:
                break
        else:
            self.fail(f"terminal did not report its jobs: {decoded!r}")
        for _ in range(100):
            if marker.exists():
                break
            time.sleep(0.02)
        pids = [int(pid) for pid in marker.read_text().split()]
        closed = self.terminal(sid, "close", id=state["id"])["terminal"]
        self.assertFalse(closed["running"])
        for _ in range(100):
            alive = [pid for pid in pids
                     if Path(f"/proc/{pid}/stat").exists()
                     and Path(f"/proc/{pid}/stat").read_text().split(") ")[1].split()[0] != "Z"]
            if not alive:
                break
            time.sleep(0.02)
        self.assertFalse(alive, f"leftover terminal jobs: {alive}")
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["session"]["id"], sid)

    def test_config_save_scalar_secret_group_is_a_bad_request_not_a_crash(self):
        settings = self.api("GET", "/api/config")
        for field in ("fetch", "mcp", "search"):
            with self.subTest(field=field):
                self.api("PUT", "/api/config",
                         {"revision": settings["revision"], "config": {field: 0}}, expected=400)
        self.assertEqual(self.api("GET", "/api/config")["revision"], settings["revision"])

    def test_alias_bookkeeping_failure_keeps_a_completed_tool_result(self):
        other = self.create()
        sid = self.create(model="run-command", shell=True)
        aliases = self.root / "data" / "resources" / sid
        aliases.chmod(0o500)
        self.addCleanup(aliases.chmod, 0o700)
        self.api("POST", f"/api/sessions/{sid}/input", {"text": f"printf '%s' {other}"}, expected=202)
        result = self.wait_finished(sid, drain_queue=True)
        self.assertEqual(result["status"]["last_operation"]["outcome"], "Completed")
        entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        results = [e["message"]["ToolResult"] for e in entries if "ToolResult" in e["message"]]
        self.assertEqual(len(results), 1)
        text = json.dumps(results[0])
        self.assertIn(other, text)
        self.assertNotIn("alias", text.lower())
