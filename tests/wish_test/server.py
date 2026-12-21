"""Shared current-server fixture. No test methods live in this module.

Subclasses own isolated configs, databases, ports and mock upstreams. The binary is
built once per Python process; cleanup runs even when a test or setup fails.
"""
import contextlib
import http.client
from http.server import ThreadingHTTPServer
import json
import os
import re
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from urllib.parse import parse_qs, urlencode, urlparse, urlsplit
import urllib.request

from functools import lru_cache
from .paths import APP
from .upstream import Upstream

def paired_operator(path, headers=None):
    """Use Core's current operator contract without rewriting scoped or signed requests."""
    headers = dict(headers or {})
    route = urlsplit(path)
    if route.path == "/api/version":
        headers.setdefault("X-Wish-Api-Contract", "6")
        return path, headers
    if not route.path.startswith("/api/") or "signature" in parse_qs(route.query):
        return path, headers
    if re.match(r"^/api/sessions/[^/]+/(commands|task|mcp|skills|peers)(?:/|$)", route.path):
        return path, headers
    if re.fullmatch(r"/api/sessions/[^/]+/(parent|archive)", route.path):
        bearer = next((value for name, value in headers.items() if name.lower() == "authorization"), None)
        if bearer and bearer != "Bearer test-secret":
            return path, headers
    if route.path.endswith(("/terminal/socket", "/browser/socket")):
        return path, headers
    headers.setdefault("X-Wish-Api-Contract", "6")
    return path, headers


@lru_cache(maxsize=1)
def build_server():
    result = subprocess.run(
        ["cargo", "build", "--locked", "--offline", "--manifest-path", str(APP / "Cargo.toml")],
        env={**os.environ, "CARGO_INCREMENTAL": "0"}, text=True, capture_output=True, timeout=300,
    )
    if result.returncode:
        raise RuntimeError(result.stdout + result.stderr)
    return APP / "target/debug/wish"

class ServerTestCase(unittest.TestCase):
    upstream_handler = Upstream

    @classmethod
    def setUpClass(cls):
        cls.binary = build_server()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="wish-http-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.scratch_root = self.root / "tmp"
        self.scratch_root.mkdir()
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), self.upstream_handler)
        self.upstream.requests = []
        self.upstream.preempt_entered = threading.Event()
        self.upstream.preempt_release = threading.Event()
        self.addCleanup(self.upstream.preempt_release.set)
        self.upstream.edit_root = str(self.root)
        self.upstream.request_headers = []
        self.upstream.catalog_auth = []
        self.upstream.account_auth = []
        self.upstream.google_counts = []
        self.upstream.google_requests = []
        self.upstream.google_onboard = False
        self.upstream.oauth_grants = []
        self.upstream.github_requests = []
        self.upstream.copilot_sessions = 0
        self.upstream.searches = []
        self.upstream.handoff_requests = []
        self.upstream.fail_handoff = False
        self.upstream.handoff_hold = False
        self.upstream.handoff_started = threading.Event()
        self.upstream.handoff_release = threading.Event()
        self.addCleanup(self.upstream.handoff_release.set)
        self.upstream.fail_standby_summary = None
        self.upstream.hold_standby_summary = False
        self.upstream.standby_summary_requests = 0
        self.upstream.hold_first_span = None
        self.upstream.standby_others_release = threading.Event()
        self.addCleanup(self.upstream.standby_others_release.set)
        self.upstream.standby_summary_started = threading.Event()
        self.upstream.standby_summary_release = threading.Event()
        self.addCleanup(self.upstream.standby_summary_release.set)
        self.upstream.partial_sent = threading.Event()
        self.upstream.release = threading.Event()
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.addCleanup(self.upstream.server_close)
        self.addCleanup(self.upstream.shutdown)
        self.addCleanup(self.upstream.release.set)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"listen": f"127.0.0.1:{self.port}", "data_dir": str(self.root / "data"),
            "bearer_token_env": "WISH_TEST_TOKEN", "providers": {"mock": {
                "protocol": "openai_chat", "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
                "path": "/v1/chat/completions", "auth": "none"}, "responses": {
                "protocol": "openai_responses", "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
                "path": "/v1/responses", "auth": "none", "token_count": "openai_responses", "compaction": "openai_responses"}}}))
        self.process = None
        self.addCleanup(self.stop)
        self.start()

    def start(self, extra_env=None):
        self.log = open(self.root / "server.log", "ab")
        self.addCleanup(self.log.close)
        env = dict(os.environ, WISH_TEST_TOKEN="test-secret", NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
        env.update(TMPDIR=str(self.scratch_root), TMP=str(self.scratch_root), TEMP=str(self.scratch_root))
        env.update(extra_env or {})
        self.process = subprocess.Popen([str(self.binary), "--config", str(self.config)],
            env=env, stdout=self.log, stderr=self.log)
        for _ in range(200):
            try:
                self.api("GET", "/health")
                return
            except (OSError, urllib.error.URLError):
                if self.process.poll() is not None:
                    self.fail((self.root / "server.log").read_text())
                time.sleep(.025)
        self.fail("server failed to start")

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                code = self.process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
                self.fail("graceful shutdown timed out")
            self.assertEqual(code, 0, (self.root / "server.log").read_text())

    def api(self, method, path, body=None, expected=200, auth=True):
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = "Bearer test-secret"
        req = self.operator_request(method, path, None if body is None else json.dumps(body).encode(), headers)
        try:
            response = urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            data = response.read()
            self.assertEqual(response.status, expected, data)
            return json.loads(data) if data else None

    def operator_request(self, method, path, data=None, headers=None):
        path, headers = paired_operator(path, headers)
        return urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data,
                                      method=method, headers=headers)

    def upload_resource(self, sid, data, name=None):
        path = f"/api/sessions/{sid}/resources"
        if name is not None:
            path += "?" + urlencode({"name": name})
        req = self.operator_request("POST", path, data, {
            "Authorization": "Bearer test-secret", "Content-Type": "application/octet-stream"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as response:
            self.assertEqual(response.status, 200)
            return json.load(response)

    def peer_rows(self, table):
        self.assertEqual(table["columns"], ["id", "name", "model", "phase", "parent", "flags"])
        return [dict(zip(table["columns"], row, strict=True)) for row in table["items"]]

    def create(self, model="test", stream=False, shell=False, provider="mock"):
        result = self.api("POST", "/api/sessions", {"provider": provider, "cwd": str(self.root), "tools": {"shell": shell},
            "metadata": {"project": "test"}, "config": {"model": model, "stream": stream, "tools": [], "run": {"tools": "Serial"}}}, 201)
        return result["session"]["id"]

    def expand_model_text(self, session, text):
        """Resolve model-visible aliases only when inspecting filesystem/API results.

        Tool input/output stays untouched so alias round-trip tests exercise the server.
        Missing aliases fail instead of hiding a broken registration contract.
        """
        environment = self.api("GET", f"/api/sessions/{session}/environment")
        return re.sub(r"\$\{(WISH_[A-Z0-9_]+)\}|\$(WISH_[A-Z0-9_]+)",
                      lambda match: environment[match[1] or match[2]], text)

    def model_path(self, session, text):
        return Path(self.expand_model_text(session, text))

    def enqueue(self, sid):
        return self.api("POST", f"/api/sessions/{sid}/messages", {"User": {"content": [{"Text": {"text": "remember alpha"}}], "metadata": {"tag": "original"}}}, 201)

    def wait_finished(self, sid, *, drain_queue=False, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = self.api("GET", f"/api/sessions/{sid}")
            status = result["status"]
            # Accepted input may still be queued before the worker marks itself running.
            queue_drained = not drain_queue or status["queue_count"] == 0
            if not status["running"] and queue_drained:
                return result
            time.sleep(.025)
        self.fail("session did not finish")

    def upstream_compacted_session(self, tools=None):
        config = {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"},
                  "compaction": {"trigger_tokens": 1000, "target_tokens": 500, "segment_tokens": 1}}
        sid = self.api("POST", "/api/sessions", {"provider": "responses", "cwd": str(self.root),
            "config": config, **({"tools": tools} if tools is not None else {})}, 201)["session"]["id"]
        self.api("POST", f"/api/sessions/{sid}/messages", {"Developer": {
            "fixed": True, "content": [{"Text": {"text": "Pinned policy for this session."}}]}}, 201)
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.wait_finished(sid)
        self.api("POST", f"/api/sessions/{sid}/compact", expected=202)
        operation = self.wait_finished(sid)["status"]["last_operation"]
        self.assertEqual(operation.get("outcome"), "Completed", operation)
        return sid, config

    def active_messages(self, sid):
        generations = self.api("GET", f"/api/sessions/{sid}/generations")["items"]
        active = next(g for g in generations if g["status"] == "Active")
        ids = self.api("GET", f"/api/sessions/{sid}/generations/{active['id']}/entries")["items"]
        entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        return [entries[index]["message"] for index in ids]

    def raw(self, method, path, headers):
        path, headers = paired_operator(path, headers)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method, headers=headers)
        try:
            response = urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            response.read()
            return response.status, {k.lower(): v for k, v in response.headers.items()}

    def sse(self, path):
        path, headers = paired_operator(path, {"Authorization": "Bearer test-secret"})
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("GET", path, headers=headers)
        stream = connection.getresponse()
        self.assertEqual(stream.status, 200)
        return stream

    def next_frame(self, stream, wanted):
        for _ in range(1000):
            line = stream.readline()
            if not line:
                self.fail(f"stream closed before {wanted}")
            if line.startswith(b"data: "):
                frame = json.loads(line[6:])
                if frame["type"] == wanted:
                    return frame
        self.fail(f"no {wanted} frame")

    def events_until_finished(self, stream):
        """The session events a stream delivers until the operation ends, and how it ended."""
        events = []
        for _ in range(1000):
            line = stream.readline()
            if not line:
                self.fail("stream closed before the operation finished")
            if line.startswith(b"data: "):
                frame = json.loads(line[6:])
                if frame["type"] == "operation_finished":
                    return events, frame["outcome"]
                if frame["type"] == "session_event":
                    events.append(frame["event"])
        self.fail("no operation_finished frame")

    def wait_question(self, sid):
        for _ in range(400):
            pending = self.api("GET", f"/api/sessions/{sid}")["status"]["pending_questions"]
            if pending:
                return pending
            time.sleep(.025)
        self.fail("no question was asked")

    def tool_result(self, request, call_id="ask-1"):
        message = next(m for m in request["messages"] if m["role"] == "tool" and m["tool_call_id"] == call_id)
        return message["content"]

    def configure_mcp(self, servers):
        settings = self.api("GET", "/api/config")
        settings["config"]["mcp"] = {"servers": servers}
        return self.api("PUT", "/api/config", settings)

    def stdio_mcp(self, **extra):
        self.mcp_log = self.root / "mcp.log"
        server = {"transport": "stdio", "command": sys.executable,
                  "args": [str(Path(__file__).with_name("mcp_server.py"))], "env": {"FAKE_MCP_LOG": str(self.mcp_log)}}
        return dict(server, **extra)

    def mcp_events(self):
        if not self.mcp_log.exists():
            return []
        return [json.loads(line) for line in self.mcp_log.read_text().splitlines()]

    def mcp_session(self, mcp=True):
        return self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root), "tools": {"shell": True, "mcp": mcp},
            "config": {"model": "run-command", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)["session"]["id"]

    @staticmethod
    def system_prompt(request):
        """The text of a recorded chat request's system messages."""
        parts = [m["content"] for m in request["messages"] if m["role"] == "system"]
        return "\n".join(p if isinstance(p, str) else "".join(x.get("text", "") for x in p) for p in parts)

    def all_items(self, path):
        items, start = [], 0
        while True:
            page = self.api("GET", f"{path}?start={start}&limit=1000")
            items.extend(page["items"])
            if page.get("next") is None:
                return items
            start = page["next"]

    def run_command(self, sid, command):
        """Runs a command in the session's shell through the model; returns its exit code and output."""
        results = lambda: [e["message"]["ToolResult"] for e in self.all_items(f"/api/sessions/{sid}/entries")
                           if "ToolResult" in e["message"]]
        before = len(results())
        self.api("POST", f"/api/sessions/{sid}/input", {"text": command}, expected=202)
        for _ in range(1200):
            status = self.api("GET", f"/api/sessions/{sid}")["status"]
            if not status["running"] and len(results()) > before and "last_operation" in status:
                break
            time.sleep(.025)
        else:
            self.fail(f"the command did not finish: {status.get('last_operation')}, {status.get('queue_count')} queued, {status['phase']}")
        self.assertEqual(status["last_operation"]["outcome"], "Completed", status)
        # The command's own result: a group message that arrived meanwhile may have had a turn after it.
        content = results()[before]["content"]
        output = content["output"] if "output" in content else json.loads(content["message"])
        return output["process"]["exit_code"], output["text"]

    def bridge(self, sid, token, path="servers"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/sessions/{sid}/mcp/{path}",
            headers={"Authorization": f"Bearer {token}"} if token else {})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as response:
                return response.status
        except urllib.error.HTTPError as error:
            return error.code

    def alive(self, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        # A zombie is gone for every purpose here.
        status = Path(f"/proc/{pid}/stat")
        return not (status.exists() and status.read_text().split(") ")[1].startswith("Z"))

    def wait_gone(self, pid, seconds=15):
        for _ in range(int(seconds / .1)):
            if not self.alive(pid):
                return
            time.sleep(.1)
        self.fail(f"process {pid} is still running")

    def write_skill(self, directory, front_matter, body="", files=()):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "SKILL.md").write_text(f"---\n{front_matter}\n---\n\n{body}\n")
        for name in files:
            (directory / name).parent.mkdir(parents=True, exist_ok=True)
            (directory / name).write_text("#!/bin/sh\n")

    def history_texts(self, sid, kind=None):
        """Each history message of a session as (type, text, metadata), oldest first."""
        items = self.api("GET", f"/api/sessions/{sid}/history?limit=200&order=asc")["items"]
        rows = []
        for item in items:
            if item["content"]["kind"] != "message":
                continue
            [(message_type, message)] = item["content"]["value"]["message"].items()
            content = message.get("content")
            text = "".join(block.get("Text", {}).get("text", "") for block in content) if isinstance(content, list) else ""
            rows.append((message_type, text, message.get("metadata")))
        return [row for row in rows if kind is None or row[0] == kind]

    def application_events(self, sid):
        items = self.api("POST", f"/api/sessions/{sid}/history/query", {"filter": {"kind": "event", "event_types": ["Application"]}, "page": {"limit": 200, "order": "oldest_first"}})["items"]
        read = [self.api("GET", f"/api/sessions/{sid}/history/{item['record']['sequence']}") for item in items]
        # Instruction snapshots are timeline events, separate from session/group actions.
        events = [item[0]["content"]["value"]["Application"] for item in read]
        return [event for event in events if event.get("type") != "model_instruction"]

    def listing(self, folder=None, **query):
        """A folder's listing as (kind, id, pinned) rows; the root without one."""
        params = {"limit": 50, **({"folder": folder} if folder else {}), **query}
        items = self.api("GET", "/api/conversations?" + urlencode(params))["items"]
        return [(item["kind"], (item.get("folder") or item.get("group") or item.get("session"))["id"], item["pinned"]) for item in items]

    def format_version(self):
        return json.loads((self.root / "data" / "format.json").read_text())["version"]

    def as_before_migrations(self, **tools):
        """Stops the server and turns the data directory back into one from before migrations."""
        self.stop()
        (self.root / "data" / "format.json").unlink()
        config = json.loads(self.config.read_text())
        config.setdefault("defaults", {})["tools"] = {"shell": True, "ask_user": True, "mcp": False}
        config.pop("search", None)
        self.config.write_text(json.dumps(config))
        with sqlite3.connect(self.root / "data" / "management.sqlite") as db:
            for sid, record in db.execute("SELECT id, record FROM sessions").fetchall():
                value = json.loads(record)
                value["session"]["tools"].pop("web_search", None)
                value["session"]["tools"].update(tools)
                db.execute("UPDATE sessions SET record=? WHERE id=?", (json.dumps(value), sid))

    def run_binary(self):
        return subprocess.run([str(self.binary), "--config", str(self.config)], capture_output=True, text=True,
            timeout=20, env=dict(os.environ, WISH_TEST_TOKEN="test-secret"))

    def configure_search(self, providers, order, extra_providers=None):
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"].update(extra_providers or {})
        settings["config"]["search"] = {"order": order, "providers": providers}
        return self.api("PUT", "/api/config", settings)

    def stored_account(self, provider):
        config = json.loads(self.config.read_text())
        return config["accounts"][config["providers"][provider]["credential_id"]]

    def described_account(self, provider):
        config = self.api("GET", "/api/config")["config"]
        return config["accounts"][config["providers"][provider]["credential_id"]]

    def codex_provider(self):
        return {"preset": "openai_codex", "protocol": "codex_responses", "auth": "bearer", "api_key": "codex-token",
                "credentials": {"account_id": "account-1"}, "base_url": f"http://127.0.0.1:{self.upstream.server_port}/codex",
                "path": "/responses"}

    def exchange(self, method, path, headers=None, body=None):
        """One request with optional header overrides; returns status, headers, body."""
        path, headers = paired_operator(path, headers)
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            data = b"" if body is None else json.dumps(body).encode()
            for name, value in {"Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json", **(headers or {})}.items():
                connection.putheader(name, value)
            connection.putheader("Content-Length", str(len(data)))
            connection.endheaders(data)
            response = connection.getresponse()
            return response.status, {name.lower(): value for name, value in response.getheaders()}, response.read()
        finally:
            connection.close()

    def without_token(self, **changes):
        self.stop()
        config = json.loads(self.config.read_text())
        config.pop("bearer_token_env")
        config.update(changes)
        self.config.write_text(json.dumps(config))
        self.start()

    def management(self):
        return contextlib.closing(sqlite3.connect(self.root / "data" / "management.sqlite"))

    def configure_google_subscription(self):
        self.stop()
        config = json.loads(self.config.read_text())
        mock = f"http://127.0.0.1:{self.upstream.server_port}"
        config["providers"]["google-plan"] = {
            "preset": "google_antigravity", "protocol": "google_antigravity_generate_content",
            "base_url": mock, "path": "/v1internal:generateContent", "auth": "bearer",
            "model_list": "google_antigravity_models", "model_list_path": "/v1internal:fetchAvailableModels",
            "account_state": "google_antigravity_quota", "account_state_base_url": mock}
        self.config.write_text(json.dumps(config))
        env = {"WISH_TEST_GOOGLE_ISSUER": mock + "/google", "WISH_TEST_GOOGLE_CLOUDCODE": mock,
               "WISH_TEST_GOOGLE_CALLBACK_PORT": "0"}
        self.start(extra_env=env)
        return env

    def google_sign_in(self, code="test-code", browser=False):
        path = "/api/providers/google-plan/google-login"
        query = parse_qs(urlparse(self.api("POST", path, {})["authorization_url"]).query)
        redirect = query["redirect_uri"][0] + "?" + urlencode({"state": query["state"][0], "code": code})
        if browser:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(redirect, timeout=5) as reply:
                self.assertEqual(reply.status, 200)
        else:
            self.api("POST", path + "/complete", {"callback_url": redirect})
        self.assertEqual(self.api("GET", path)["status"], "complete")
        return query

    def session_tool(self, sid, arguments):
        self.api("POST", f"/api/sessions/{sid}/input", {"text":json.dumps(arguments)}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        return [item["message"]["ToolResult"]["content"] for item in entries if "ToolResult" in item["message"]][-1]

    def preempt_session(self, enabled=True, mode="Serial"):
        sid = self.create(model="preempt-tools", shell=True)
        config = self.api("GET", f"/api/sessions/{sid}")["status"]["config"]
        config["run"] = {"tools":mode,"background_tools_on_input":enabled}
        self.api("PATCH", f"/api/sessions/{sid}", {"config":config})
        return sid

    def preempt_calls(self, sid, calls):
        self.api("POST", f"/api/sessions/{sid}/input", {"text":json.dumps(calls)}, expected=202)

    def wait_shell_tasks(self, sid, count=1):
        for _ in range(150):
            tasks = self.api("GET", f"/api/sessions/{sid}/tasks")["tasks"]
            if len(tasks) >= count: return tasks
            time.sleep(.02)
        self.fail("shell tasks never registered")
