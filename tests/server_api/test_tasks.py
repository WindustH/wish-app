import base64
import hashlib
import json
from pathlib import Path
import shlex
import time
import urllib.error
from urllib.parse import urlencode
import urllib.request

from wish_test.server import ServerTestCase

class TasksTests(ServerTestCase):
    def test_mcp_servers_are_reached_through_the_shell_and_never_enter_the_tool_list(self):
        self.configure_mcp({"fake": self.stdio_mcp()})
        sid = self.mcp_session()
        tools = self.api("GET", f"/api/sessions/{sid}")["status"]["config"]["tools"]
        shell_start = next(tool for tool in tools if tool["name"] == "shell")
        self.assertNotIn("wish mcp", shell_start["description"])
        self.assertNotIn("fake", json.dumps(tools))

        code, text = self.run_command(sid, "wish mcp list")
        self.assertEqual(code, 0, text)
        # The agent instructions say how to reach the servers, and name none of them.
        instructions = self.system_prompt(self.upstream.requests[-1])
        self.assertIn("# Wish commands", instructions)
        self.assertIn("`wish mcp`", instructions)
        self.assertNotIn("fake", instructions)
        self.assertIn("fake (6 tools)\n  echo - Echo the text back.\n  add - Add two numbers.", text)
        self.assertNotIn("Second line", text)
        code, text = self.run_command(sid, "wish mcp describe fake/echo")
        self.assertEqual(code, 0, text)
        self.assertIn("Second line of the description.", text)
        self.assertIn('"required": [\n    "text"\n  ]', text)

        self.assertEqual(self.run_command(sid, """wish mcp call fake/echo '{"text": "hi"}'"""), (0, "echo: hi\n"))
        self.assertEqual(self.run_command(sid, """printf '{"a": 2, "b": 3}' | wish mcp call fake/add"""), (0, '{"sum": 5}\n'))
        code, text = self.run_command(sid, """wish mcp call --json fake/add '{"a": 1, "b": 1}'""")
        self.assertEqual(json.loads(text)["structuredContent"], {"sum": 2})
        self.assertEqual(self.run_command(sid, "wish mcp call fake/fail"), (1, "it failed\n"))
        code, text = self.run_command(sid, "wish mcp call fake/image")
        self.assertEqual(code, 0, text)
        path = text.split(" saved to ")[1].strip().rstrip("]")
        self.assertTrue(path.endswith(".png") and Path(path).read_bytes().startswith(b"\x89PNG"), text)
        code, text = self.run_command(sid, "wish mcp call fake/missing")
        self.assertEqual(code, 2, text)
        self.assertIn("The MCP server rejected the request", text)
        code, text = self.run_command(sid, "wish mcp call nothing/echo")
        self.assertEqual((code, text.strip()), (2, "wish mcp: MCP server or tool not found"))

        # Servers coming and going leave the model's request as it was.
        self.configure_mcp({"fake": self.stdio_mcp(), "other": self.stdio_mcp()})
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["status"]["config"]["tools"], tools)
        before = len(self.upstream.requests)
        self.run_command(sid, "wish mcp list other")
        requests = self.upstream.requests[before:]
        self.assertEqual({json.dumps(r["tools"]) for r in requests}, {json.dumps(self.upstream.requests[before - 1]["tools"])})
        self.assertEqual({self.system_prompt(r) for r in requests}, {instructions})

        # Without a shell there is nothing to run `wish mcp` in, and the instructions leave it out.
        before = len(self.upstream.requests)
        plain = self.create()
        self.api("POST", f"/api/sessions/{plain}/input", {"text": "hello"}, expected=202)
        for _ in range(200):
            if len(self.upstream.requests) > before:
                break
            time.sleep(.025)
        request = self.upstream.requests[-1]
        self.assertNotIn("shell_start", json.dumps(request.get("tools", [])))
        self.assertIn("# Script environment", self.system_prompt(request))
        self.assertNotIn("wish mcp", self.system_prompt(request))

    def test_skills_are_found_through_the_shell_and_never_named_to_the_model(self):
        own, shared, project = self.root / "skills", self.root / "shared", self.root / "project"
        self.write_skill(own / "websearch", "name: websearch\ndescription: Online web search.", "Search widely.")
        self.write_skill(own / "configuration" / "nvim", "name: nvim\ndescription: Configure Neovim plugins and keymaps.", "Use lazy.nvim.")
        self.write_skill(own / "configuration" / "editors" / "helix", "name: helix\ndescription: Configure Helix.")
        self.write_skill(shared / "deploy", "name: deploy\ndescription: >\n  Ship the service\n  to production.", "Run scripts/run.sh first.", ["scripts/run.sh", "docs/notes.md"])
        self.write_skill(shared / "proxy", 'name: proxy\ndescription: "配置代理服务器与订阅"', "先检查订阅。")
        # A later directory's skill of a name is kept out; two in one directory keep each other out.
        self.write_skill(shared / "websearch", "name: websearch\ndescription: Shared search.")
        self.write_skill(shared / "a" / "dup", "name: dup\ndescription: First copy.", "First.")
        self.write_skill(shared / "b" / "dup", "name: dup\ndescription: Second copy.", "Second.")
        # The project's own skill of a name comes first.
        self.write_skill(project / ".agents" / "skills" / "websearch", "name: websearch\ndescription: Project search rules.", "Only search the docs site.")
        snapshot = self.api("GET", "/api/config")
        snapshot["config"]["skills"] = {"dirs": [str(shared)], "disabled": []}
        self.api("PUT", "/api/config", snapshot)
        sid = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(project), "tools": {"shell": True},
            "config": {"model": "run-command", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)["session"]["id"]

        code, text = self.run_command(sid, "wish skill list")
        self.assertEqual(code, 0, text)
        self.assertIn("deploy - Ship the service to production.\n", text)
        self.assertIn("websearch - Project search rules.\n", text)
        self.assertIn("configuration/\n  editors/\n    helix - Configure Helix.\n  nvim - Configure Neovim plugins and keymaps.\n", text)
        self.assertNotIn("dup", text)
        self.assertNotIn("Shared search", text)
        self.assertIn("5 skills.", text)
        # The instructions say how to find skills, and name none of them.
        instructions = self.system_prompt(self.upstream.requests[-1])
        self.assertIn("`wish skill`", instructions)
        for name in ("websearch", "nvim", "helix", "deploy", "proxy"):
            self.assertNotIn(name, instructions)

        code, text = self.run_command(sid, "wish skill find neovim keymaps")
        self.assertEqual((code, text.splitlines()[0]), (0, "nvim - Configure Neovim plugins and keymaps."))
        code, text = self.run_command(sid, "wish skill find 代理配置")
        self.assertEqual((code, text.splitlines()[0]), (0, "proxy - 配置代理服务器与订阅"))
        self.assertEqual(self.run_command(sid, "wish skill find zzzz")[0], 1)
        code, text = self.run_command(sid, "wish skill show deploy")
        self.assertEqual(code, 0, text)
        self.assertIn(f"Directory: {shared / 'deploy'}\nFiles: docs/notes.md, scripts/run.sh\n", text)
        self.assertTrue(text.rstrip().endswith("Run scripts/run.sh first."), text)
        self.assertIn("Only search the docs site.", self.run_command(sid, "wish skill show websearch")[1])
        self.assertEqual(self.run_command(sid, "wish skill show missing")[0], 1)
        self.assertEqual(self.run_command(sid, "wish skill show dup")[0], 1)

        # A skill switched off is gone wherever it is, and settings still see it.
        snapshot = self.api("GET", "/api/config")
        snapshot["config"]["skills"]["disabled"] = ["deploy"]
        self.api("PUT", "/api/config", snapshot)
        self.assertNotIn("deploy", self.run_command(sid, "wish skill list")[1])
        self.assertEqual(self.run_command(sid, "wish skill show deploy")[0], 1)
        listed = self.api("GET", "/api/skills")
        scoped = self.api("GET", "/api/skills?" + urlencode({"cwd": str(project)}))
        usable = {v["name"]:v for v in scoped["skills"] if v["standing"] == "used" and not v["disabled"]}
        self.assertEqual(usable["websearch"]["source"], "project")
        self.assertEqual(usable["websearch"]["description"], "Project search rules.")
        self.assertNotIn("dup", usable)
        self.assertNotIn("deploy", usable)
        self.api("GET", "/api/skills?cwd=relative", expected=400)
        self.assertEqual(listed["dir"], str(own))
        rows = {(row["source"], row["path"]): row for row in listed["skills"]}
        mine, theirs = "wish", str(shared)
        self.assertEqual({key: row["standing"] for key, row in rows.items()}, {
            (mine, "websearch"): "used", (mine, "configuration/nvim"): "used", (mine, "configuration/editors/helix"): "used",
            (theirs, "websearch"): "shadowed", (theirs, "deploy"): "used", (theirs, "proxy"): "used",
            (theirs, "a/dup"): "conflict", (theirs, "b/dup"): "conflict"})
        self.assertEqual(rows[(mine, "configuration/editors/helix")], {"name": "helix", "description": "Configure Helix.",
            "category": "configuration/editors", "path": "configuration/editors/helix",
            "dir": str(own / "configuration" / "editors" / "helix"), "source": "wish", "disabled": False, "standing": "used"})
        self.assertTrue(rows[(theirs, "deploy")]["disabled"])
        self.assertEqual([root["source"] for root in listed["roots"]], ["wish", str(shared)])
        self.assertEqual(self.api("GET", "/api/skills/deploy")["files"], ["docs/notes.md", "scripts/run.sh"])
        self.assertEqual(self.api("GET", "/api/skills/dup?" + urlencode({"dir": str(shared / "b" / "dup")}))["body"], "Second.")

        # The session's switch decides what the command may read, and says who can change it.
        self.api("PUT", f"/api/sessions/{sid}/tools", {"skills": False, "sessions": True})
        code, text = self.run_command(sid, "wish skill list 2>&1")
        self.assertEqual(code, 2)
        self.assertIn("Skills are disabled for this session", text)

    def test_sessions_are_managed_through_the_shell(self):
        config = json.loads(self.config.read_text())
        config["defaults"] = {"provider": "mock", "model": "test", "cwd": str(self.root), "stream": False}
        self.config.write_text(json.dumps(config))
        self.stop(); self.start()
        boss = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root), "name": "Boss", "tools": {"shell": True},
            "config": {"model": "run-command", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root), "name": "Zed", "tools": {"shell": True},
            "config": {"model": "member", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)["session"]["id"]
        code, text = self.run_command(boss, "wish session list")
        self.assertEqual(code, 0, text)
        table = json.loads(text)
        peers = {row["name"]: row for row in self.peer_rows(table)}
        self.assertEqual(peers["Boss"]["id"], table["me"])
        self.assertEqual(peers["Boss"]["flags"], "you")
        self.assertIn("Zed", peers)
        instructions = self.system_prompt(self.upstream.requests[-1])
        self.assertIn("`wish session`", instructions)
        for name in ("Boss", "Zed"):
            self.assertNotIn(name, instructions)
        # Making a session: on the defaults, in the maker's directory, with its instructions.
        code, text = self.run_command(boss, "wish session create Helper --instructions 'Summarize what you are told.' --no-shell")
        self.assertEqual(code, 0, text)
        self.assertIn("Created session Helper", text)
        helper, = (item["session"] for item in self.api("GET", f"/api/sessions?parent={boss}")["items"])
        self.assertEqual((helper["name"], helper["parent_id"]), ("Helper", boss))
        self.assertEqual((helper["created_by"], helper["provider"], helper["cwd"], helper["tools"]["shell"]), (boss, "mock", str(self.root), False))
        status = self.api("GET", f"/api/sessions/{helper['id']}")["status"]
        self.assertEqual((status["config"]["model"], status["custom_instructions"]), ("test", "Summarize what you are told."))
        code, text = self.run_command(boss, "wish session show Helper")
        self.assertEqual(code, 0, text)
        shown = json.loads(text)
        self.assertEqual(shown["instructions"], status["custom_instructions"])
        self.assertEqual(shown["created_by"], shown["me"])
        code, text = self.run_command(boss, "wish session send Helper 'Please summarize: the sky is blue.'")
        self.assertEqual(code, 0, text)
        self.assertIn("Sent to session Helper", text)
        self.wait_finished(helper["id"])
        self.assertEqual(self.history_texts(helper["id"], "Assistant")[-1][1], "hello from upstream")
        received = [r for r in self.history_texts(helper["id"], "User") if r[2].get("source") == "session_message"]
        self.assertEqual(received[0][2]["from"]["id"], boss)
        self.assertIn("Please summarize: the sky is blue.", received[0][1])
        self.assertNotEqual(self.run_command(boss, "wish session group create Team Helper Zed")[0], 0)
        # What a session may change: itself and what it made, not what the user made.
        code, text = self.run_command(boss, "wish session config Helper --name Summarizer --model slow")
        self.assertIn("$WISH_SESSION_ID_", text)
        self.assertEqual((code, self.expand_model_text(boss, text.strip())), (0, f"Configured session Summarizer [{helper['id']}]."))
        self.assertEqual(self.api("GET", f"/api/sessions/{helper['id']}")["status"]["config"]["model"], "slow")
        self.assertEqual(self.run_command(boss, "wish session config Zed --name Nope")[0], 1)
        self.assertEqual(self.run_command(boss, "wish session delete Zed")[0], 1)
        self.assertEqual(self.run_command(boss, "wish session delete Boss")[0], 1)
        self.assertEqual(self.run_command(boss, "wish session delete Zed --force")[0], 1)
        self.api("PUT", f"/api/sessions/{helper['id']}/tools", {"shell":True})
        self.api("POST", f"/api/sessions/{helper['id']}/tasks", {"action":"execute","operation":{
            "operation":"start","command":"sleep 30","timeout":0}})
        rc, message = self.run_command(boss, "wish session delete Summarizer 2>&1")
        self.assertEqual(rc, 1)
        self.assertIn("session has running work; stop it before deleting", message)
        self.assertEqual(self.run_command(boss, "wish session delete Summarizer --force")[0], 0)
        self.api("GET", f"/api/sessions/{helper['id']}", expected=404)
        # During its own turn a session renames itself as the user could, but its instructions wait.
        code, text = self.run_command(boss, "wish session config Boss --name Chief")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.api("GET", f"/api/sessions/{boss}")["session"]["name"], "Chief")
        code, text = self.run_command(boss, "wish session config Chief --instructions 'Be brief.' 2>&1")
        self.assertEqual(code, 1)
        self.assertIn("only while the session is idle", text)
        # The switch decides what the command may do, and says who can change it.
        self.api("PUT", f"/api/sessions/{boss}/tools", {"sessions": False})
        code, text = self.run_command(boss, "wish session list 2>&1")
        self.assertEqual(code, 2)
        self.assertIn("Session management is disabled", text)

    def test_configured_shell_applies_to_next_command_and_persists(self):
        catalog = self.api("GET", "/api/shells")
        self.assertEqual(catalog["default"], {"name": "sh", "program": "/bin/sh", "args": ["-c"]})
        self.assertTrue(all(Path(item["program"]).is_absolute() for item in catalog["installed"]))
        self.assertIn("sh", [item["name"] for item in catalog["installed"]])
        # A stand-in shell that reports the arguments it was started with.
        fake = self.root / "fake-shell"
        fake.write_text("#!/bin/sh\nprintf fake-shell:\nprintf '%s|' \"$@\"\n")
        fake.chmod(0o755)

        def probe(sid):
            self.api("POST", f"/api/sessions/{sid}/messages", {"User": {"content": [{"Text": {"text": "probe"}}]}}, 201)
            self.api("POST", f"/api/sessions/{sid}/run", expected=202)
            self.assertEqual(self.wait_finished(sid)["status"]["last_operation"]["outcome"], "Completed")
            entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
            return [e["message"]["ToolResult"] for e in entries if "ToolResult" in e["message"]][-1]["content"]["output"]

        sid = self.create(model="shell-probe", shell=True)
        self.assertIn("probe-ok", json.dumps(probe(sid)))

        settings = self.api("GET", "/api/config")
        self.assertEqual(settings["config"]["shell"], {"program": "", "args": None})
        for program, args in [("fake-shell", None), (str(self.root / "missing"), None), (str(self.root), None)]:
            settings["config"]["shell"] = {"program": program, "args": args}
            error = self.api("PUT", "/api/config", settings, expected=400)
            self.assertIn("shell program", error["error"]["message"])
        (self.root / "plain").write_text("not executable")
        settings["config"]["shell"] = {"program": str(self.root / "plain"), "args": None}
        self.api("PUT", "/api/config", settings, expected=400)

        # Saving reaches the session that is already open, at its next command.
        settings["config"]["shell"] = {"program": str(fake), "args": None}
        settings = self.api("PUT", "/api/config", settings)
        self.assertIn("fake-shell:-c|printf probe-ok|", json.dumps(probe(sid)))
        settings["config"]["shell"]["args"] = ["--flag"]
        settings = self.api("PUT", "/api/config", settings)
        self.assertIn("fake-shell:--flag|printf probe-ok|", json.dumps(probe(sid)))

        self.stop()
        self.start()
        self.assertEqual(self.api("GET", "/api/config")["config"]["shell"], {"program": str(fake), "args": ["--flag"]})
        self.assertIn("fake-shell:--flag|printf probe-ok|", json.dumps(probe(sid)))

    def test_session_shell_overrides_configured_shell_and_persists(self):
        def fake_shell(name):
            path = self.root / name
            path.write_text(f"#!/bin/sh\nprintf {name}:\nprintf '%s|' \"$@\"\n")
            path.chmod(0o755)
            return str(path)
        configured, own = fake_shell("configured-shell"), fake_shell("own-shell")

        def probe(sid):
            self.api("POST", f"/api/sessions/{sid}/messages", {"User": {"content": [{"Text": {"text": "probe"}}]}}, 201)
            self.api("POST", f"/api/sessions/{sid}/run", expected=202)
            self.assertEqual(self.wait_finished(sid)["status"]["last_operation"]["outcome"], "Completed")
            entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
            return json.dumps([e["message"]["ToolResult"] for e in entries if "ToolResult" in e["message"]][-1]["content"]["output"])

        settings = self.api("GET", "/api/config")
        settings["config"]["shell"] = {"program": configured, "args": None}
        settings = self.api("PUT", "/api/config", settings)
        mine, other = self.create(model="shell-probe", shell=True), self.create(model="shell-probe", shell=True)

        described = self.api("PUT", f"/api/sessions/{mine}/shell", {"program": own, "args": None})
        self.assertEqual(described["session"]["shell_command"], {"program": own, "args": None})
        self.assertIn("own-shell:-c|", probe(mine))
        self.assertIn("configured-shell:-c|", probe(other))
        # The session reports the context size compaction compares, once a call completed.
        self.assertIsInstance(self.api("GET", f"/api/sessions/{mine}")["status"]["context_tokens"], int)

        # A configured change reaches sessions that follow it, not one with its own shell.
        settings["config"]["shell"]["args"] = ["--flag"]
        settings = self.api("PUT", "/api/config", settings)
        self.assertIn("own-shell:-c|", probe(mine))
        self.assertIn("configured-shell:--flag|", probe(other))

        for program in ["relative/sh", str(self.root / "missing")]:
            error = self.api("PUT", f"/api/sessions/{mine}/shell", {"program": program, "args": None}, expected=400)
            self.assertIn("shell program", error["error"]["message"])

        self.stop()
        self.start()
        self.assertEqual(self.api("GET", f"/api/sessions/{mine}")["session"]["shell_command"], {"program": own, "args": None})
        self.assertIn("own-shell:-c|", probe(mine))
        # JSON null returns the session to the configured shell (api() sends no body for None).
        reset = self.operator_request("PUT", f"/api/sessions/{mine}/shell", data=b"null",
            headers={"Content-Type": "application/json", "Authorization": "Bearer test-secret"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(reset, timeout=5) as response:
            self.assertNotIn("shell_command", json.loads(response.read())["session"])
        self.assertIn("configured-shell:--flag|", probe(mine))

    def test_shell_edit_keeps_unchecked_diff_out_of_model_context(self):
        sid = self.create(model="edit-probe", shell=True)
        tools = {t["name"]: t for t in self.api("GET", f"/api/sessions/{sid}")["status"]["config"]["tools"]}
        self.assertNotIn("shell_edit",tools)
        self.assertIn("edit", tools["shell"]["input_schema"]["properties"])
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertEqual(self.wait_finished(sid)["status"]["last_operation"]["outcome"], "Completed")
        self.assertEqual((self.root / "edited.txt").read_text(), "secret-line\n")
        result = next(e["message"]["ToolResult"] for e in self.api("GET", f"/api/sessions/{sid}/entries")["items"]
            if "ToolResult" in e["message"])
        self.assertEqual(result["name"], "shell")
        task_result=result["content"]["output"]
        summary = task_result["edits"][0]
        self.assertEqual((summary["path"], summary["changed"]), (str(self.root / "edited.txt"), True))
        self.assertNotIn("diff", summary)
        task=self.api("POST",f"/api/sessions/{sid}/tasks",{"action":"show","task_id":task_result["execution_id"]})
        self.assertIn("+secret-line",task["edits"][0]["diff"])
        # The follow-up request carries the tool result without the diff text.
        followup = self.upstream.requests[-1]
        self.assertEqual(followup["messages"][-1]["role"], "tool")
        self.assertIn("edited.txt", json.dumps(followup))
        self.assertNotIn("+secret-line", json.dumps(followup))

    def test_background_completion_wakes_session(self):
        sid = self.create(model="background", shell=True)
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        for _ in range(200):
            requests = self.upstream.requests
            if len(requests) >= 3 and "Background task " in json.dumps(requests[-1]):
                break
            time.sleep(.025)
        else:
            self.fail("background completion did not reach the model")
        self.assertEqual(sum("background_execution_finished" in json.dumps(e) for e in self.api("GET", f"/api/sessions/{sid}/entries")["items"]), 1)

    def test_live_tool_preview_is_bounded_reconnectable_and_transient(self):
        sid = self.create(model="simple-command", shell=True)
        path = f"/api/sessions/{sid}"
        events = self.sse(path+"/events")
        self.next_frame(events, "snapshot")
        gate = self.root / "finish-preview"
        command = ("printf start; printf '%03000d' 1; sleep .2; printf '末尾' >&2; "
                   f"while [ ! -f {shlex.quote(str(gate))} ]; do sleep .04; done; printf done # " + "x"*500)
        self.api("POST",path+"/input",{"text":command},expected=202)
        try:
            shown = {}
            for _ in range(100):
                event = self.next_frame(events,"session_event")["event"]
                if "ToolStarted" in event:
                    call = event["ToolStarted"]["call_id"]
                if "ToolPreview" in event:
                    self.assertEqual(call,event["ToolPreview"]["call_id"])
                    shown.update(event["ToolPreview"])
                    if "末尾" in shown.get("output","") and "1" in shown["output"]:
                        break
                self.assertNotIn("ToolFinished",event)
            self.assertEqual(shown["instruction"],command[:320]+"…")
            self.assertLessEqual(len(shown["output"]),481)
            self.assertNotIn("start",shown["output"])
            self.assertNotIn("done",shown["output"])
            snapshot=self.next_frame(self.sse(path+"/events"),"snapshot")
            [started]=[e["ToolStarted"] for e in snapshot["live_events"] if "ToolStarted" in e]
            self.assertEqual(started["call_id"],call)
            self.assertEqual(started["preview"]["output"],shown["output"])
            self.assertEqual(started["preview"]["instruction"],shown["instruction"])
        finally:
            gate.touch()
        self.wait_finished(sid,drain_queue=True)
        self.assertNotIn("ToolStarted",json.dumps(self.next_frame(self.sse(path+"/events"),"snapshot")["live_events"]))
        self.assertNotIn("ToolPreview",json.dumps(self.api("GET",path+"/history")))
        result = next(e["message"]["ToolResult"] for e in self.api("GET",path+"/entries")["items"] if "ToolResult" in e["message"])
        self.assertTrue(result["content"]["output"]["text"].endswith("done"))
        self.assertNotIn("ToolPreview",json.dumps(self.upstream.requests[-1]))

    def test_shell_model_result_is_plain_text_and_failure_retains_diagnostics(self):
        sid = self.create(model="simple-command", shell=True)
        code, text = self.run_command(sid, "printf 'first\\n\"second\"'")
        self.assertEqual(code, 0)
        model_text = [m["content"] for m in self.upstream.requests[-1]["messages"] if m["role"] == "tool"][-1]
        self.assertEqual(model_text, 'first\n"second"')
        code, text = self.run_command(sid, "printf diagnostic >&2; exit 7")
        self.assertEqual((code, text), (7, "diagnostic"))
        model_text = [m["content"] for m in self.upstream.requests[-1]["messages"] if m["role"] == "tool"][-1]
        self.assertEqual(model_text, "Command failed (exit code 7).\n\ndiagnostic")
        self.assertNotIn("encoding", model_text)

    def test_task_cli_and_persistent_registry(self):
        sid=self.create(model="simple-command",shell=True)
        code,text=self.run_command(sid,"wish task --output-json start --interactive -- cat")
        self.assertEqual(code,0,text)
        task=json.loads(text)["execution_id"]
        code,text=self.run_command(sid,"wish task list --json")
        self.assertEqual(code,0,text)
        table = json.loads(text)
        self.assertEqual(table["columns"], ["id", "status", "mode", "command"])
        self.assertIn(task, [row[0] for row in table["items"]])
        code,text=self.run_command(sid,f"wish task write {task} hello --close")
        self.assertEqual(code,0,text)
        self.wait_finished(sid,drain_queue=True)
        code,text=self.run_command(sid,f"wish task poll {task}")
        self.assertEqual(code,0,text)
        self.assertEqual(text.strip(),"hello")
        self.stop();self.start()
        tasks=self.api("GET",f"/api/sessions/{sid}/tasks")["tasks"]
        self.assertEqual(next(item for item in tasks if item["task_id"]==task)["process"]["status"],"exited")
        other=self.create(shell=True)
        self.api("POST",f"/api/sessions/{other}/tasks",{"action":"show","task_id":task},expected=404)
        self.api("POST",f"/api/sessions/{sid}/task",{"action":"list"},expected=401,auth=False)
        self.api("POST",f"/api/sessions/{sid}/tasks",{"action":"remove","task_id":task})
        self.assertNotIn(task,[item["task_id"] for item in self.api("GET",f"/api/sessions/{sid}/tasks")["tasks"]])

    def test_running_shell_can_be_transferred_to_background(self):
        sid=self.create(model="simple-command",shell=True)
        self.api("POST",f"/api/sessions/{sid}/input",{"text":"sleep 1; printf transferred"},expected=202)
        task=None
        for _ in range(100):
            tasks=self.api("GET",f"/api/sessions/{sid}/tasks")["tasks"]
            task=next((item for item in tasks if item["command"]=="sleep 1; printf transferred"),None)
            if task:break
            time.sleep(.02)
        self.assertIsNotNone(task)
        task_id=task["task_id"]
        self.assertFalse(task["background"])
        self.api("POST",f"/api/sessions/{sid}/tasks",{"action":"background","task_id":task_id})
        self.wait_finished(sid,drain_queue=True)
        for _ in range(100):
            item=self.api("POST",f"/api/sessions/{sid}/tasks",{"action":"show","task_id":task_id})
            if item["process"]["status"]!="running":break
            time.sleep(.02)
        self.assertEqual(item["process"]["exit_code"],0)
        self.wait_finished(sid,drain_queue=True)
        entries=self.all_items(f"/api/sessions/{sid}/entries")
        notices=[entry for entry in entries if entry["message"].get("Developer",{}).get("metadata",{}).get("execution_id")==task_id]
        self.assertEqual(len(notices),1)

    def test_shell_can_background_itself_through_task_cli(self):
        sid = self.create(model="simple-command", shell=True)
        code, text = self.run_command(sid, 'wish task background self; sleep .2; printf "self-detached %s" "$WISH_SESSION_ID_0"')
        for _ in range(100):
            tasks = self.api("GET", f"/api/sessions/{sid}/tasks")["tasks"]
            task = next(item for item in tasks if "self-detached" in item["command"])
            if task["process"]["status"] != "running":
                break
            time.sleep(.02)
        self.assertTrue(task["background"])
        self.assertEqual(task["process"]["exit_code"], 0)
        output = self.api("POST", f"/api/sessions/{sid}/tasks", {
            "action": "execute", "operation": {"operation": "poll", "execution_id": task["task_id"]}})
        self.assertTrue(output["text"].endswith("self-detached " + sid))
        for _ in range(100):
            notices = [e["message"]["Developer"] for e in self.all_items(f"/api/sessions/{sid}/entries")
                if e["message"].get("Developer",{}).get("metadata",{}).get("execution_id") == task["task_id"]]
            if notices:
                break
            time.sleep(.02)
        self.assertEqual(len(notices), 1)
        self.assertIn("$WISH_SESSION_ID_0", json.dumps(notices[0]["content"]))
        self.assertNotIn(sid, json.dumps(notices[0]["content"]))
        self.assertIn(sid, json.dumps(notices[0]["metadata"]["completion"]["result"]))

    def test_preemption_short_commands_finish_inline_during_grace(self):
        for before_spawn in [True, False]:
            with self.subTest(before_spawn=before_spawn):
                sid = self.preempt_session()
                self.upstream.preempt_hold = before_spawn
                self.upstream.preempt_entered.clear(); self.upstream.preempt_release.clear()
                self.preempt_calls(sid, [{"name":"shell","arguments":{
                    "command":"sleep 0.35; printf quick-result > quick.txt; cat quick.txt",
                    "edit":[str(self.root / "quick.txt")], "check_diff":True}}])
                if before_spawn:
                    self.assertTrue(self.upstream.preempt_entered.wait(3))
                else:
                    self.wait_shell_tasks(sid)
                self.api("POST", f"/api/sessions/{sid}/input", {"text":"respond now"}, expected=202)
                self.upstream.preempt_release.set()
                view = self.wait_finished(sid, drain_queue=True)
                [task] = self.wait_shell_tasks(sid)
                self.assertEqual(task["process"]["status"], "exited")
                self.assertFalse(task["background"])
                self.assertEqual((self.root / "quick.txt").read_text(), "quick-result")
                entries = self.all_items(f"/api/sessions/{sid}/entries")
                [result] = [e["message"]["ToolResult"]["content"] for e in entries if "ToolResult" in e["message"]]
                self.assertEqual(result["output"]["return_reason"], "exited")
                self.assertEqual(result["output"]["text"], "quick-result")
                self.assertFalse(result["output"]["yielded_for_input"])
                self.assertEqual(len(result["output"]["edits"]), 1)
                self.assertFalse(view["status"]["background_tools"])
                self.assertFalse(any(e.get("type", "").startswith("background_execution_") for e in self.application_events(sid)))

    def test_preemption_handles_input_before_spawn_and_queue_ingress(self):
        for before_spawn in [True, False]:
            with self.subTest(before_spawn=before_spawn):
                sid = self.preempt_session()
                self.upstream.preempt_hold = before_spawn
                self.upstream.preempt_entered.clear(); self.upstream.preempt_release.clear()
                self.preempt_calls(sid, [{"name":"shell","arguments":{"command":"sleep 10; printf original"}}])
                if before_spawn:
                    self.assertTrue(self.upstream.preempt_entered.wait(3))
                    self.assertEqual(self.api("GET", f"/api/sessions/{sid}/tasks")["tasks"], [])
                else:
                    self.wait_shell_tasks(sid)
                # Neither path asks the frontend to background anything.
                arrived = time.monotonic()
                if before_spawn:
                    self.api("POST", f"/api/sessions/{sid}/input", {"text":"respond now"}, expected=202)
                else:
                    self.api("POST", f"/api/sessions/{sid}/messages", {"User":{"metadata":None,"content":[{"Text":{"text":"respond now"}}]}}, expected=201)
                self.upstream.preempt_release.set()
                self.wait_shell_tasks(sid)
                time.sleep(.25)
                self.assertFalse(self.wait_shell_tasks(sid)[0]["background"], "new input must allow a brief foreground grace period")
                view = self.wait_finished(sid, drain_queue=True)
                self.assertGreaterEqual(time.monotonic() - arrived, .9)
                self.assertEqual(view["status"]["queue_count"], 0)
                tasks = self.wait_shell_tasks(sid)
                self.assertTrue(tasks[0]["background"])
                self.assertEqual(tasks[0]["process"]["status"], "running")
                self.assertIn("priority input received", json.dumps(self.api("GET", f"/api/sessions/{sid}/entries")))

    def test_preemption_parallel_on_off_and_serial_deferral(self):
        for enabled in [False, True]:
            sid = self.preempt_session(enabled, "Parallel")
            self.preempt_calls(sid, [{"name":"shell","arguments":{"command":"sleep 10"}} for _ in range(2)])
            self.wait_shell_tasks(sid, 2)
            self.api("POST", f"/api/sessions/{sid}/input", {"text":"respond now"}, expected=202)
            if enabled:
                self.wait_finished(sid, drain_queue=True)
                self.assertTrue(all(t["background"] for t in self.wait_shell_tasks(sid,2)))
            else:
                time.sleep(.15)
                view = self.api("GET", f"/api/sessions/{sid}")
                self.assertEqual(view["status"]["queue_count"], 1)
                self.assertFalse(any(t["background"] for t in self.wait_shell_tasks(sid,2)), "legacy client flag must not override backend policy")
                self.api("POST", f"/api/sessions/{sid}/interrupt")
                self.wait_finished(sid, drain_queue=True)
        sid = self.preempt_session(True, "Serial")
        self.preempt_calls(sid, [
            {"name":"shell","arguments":{"command":"sleep 10"}},
            {"name":"shell","arguments":{"command":"touch must-not-run"}},
            {"name":"ask_user","arguments":{"questions":[{"type":"text","question":"Should not open"}]}}])
        self.wait_shell_tasks(sid)
        self.api("POST", f"/api/sessions/{sid}/input", {"text":"respond now"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.assertFalse((self.root/"must-not-run").exists())
        self.assertFalse(self.api("GET", f"/api/sessions/{sid}")["status"]["pending_questions"])
        entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        results = [e["message"]["ToolResult"] for e in entries if "ToolResult" in e["message"]]
        self.assertEqual(len(results),3)
        self.assertEqual([r["content"]["output"].get("status") for r in results[1:]], ["deferred","deferred"])

    def test_preemption_direct_question_completion_and_shutdown(self):
        sid = self.preempt_session()
        self.preempt_calls(sid, [{"name":"ask_user","arguments":{"questions":[{"type":"text","question":"Still open?"}]}}])
        [form] = self.wait_question(sid)
        self.api("POST", f"/api/sessions/{sid}/input", {"text":"respond now"}, expected=202)
        view = self.wait_finished(sid, drain_queue=True)
        self.assertEqual(len(view["status"]["background_tools"]),1)
        self.assertEqual(view["status"]["pending_questions"][0]["call_id"],form["call_id"])
        # Switching off does not revoke the already-transferred job or its form.
        config = view["status"]["config"]
        config["run"]["background_tools_on_input"] = False
        self.api("PATCH", f"/api/sessions/{sid}", {"config":config})
        self.api("POST", f"/api/sessions/{sid}/answer", {"call_id":form["call_id"],"answers":[{"text":"Keep this answer"}]})
        for _ in range(150):
            view = self.api("GET", f"/api/sessions/{sid}")
            if not view["status"]["background_tools"] and not view["status"]["pending_questions"]: break
            time.sleep(.02)
        self.wait_finished(sid, drain_queue=True)
        events = self.application_events(sid)
        completions = [e for e in events if e.get("type")=="background_tool_finished"]
        self.assertEqual(len(completions),1)
        self.assertIn("Keep this answer", json.dumps(completions))
        entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        self.assertEqual(sum("ToolResult" in e["message"] for e in entries),1,"no duplicate tool result for original call")
        self.stop(); self.start()
        self.assertEqual(len([e for e in self.application_events(sid) if e.get("type")=="background_tool_finished"]),1)

    def test_preemption_crash_settles_background_tool_without_reexecution(self):
        self.check_detached_shutdown(crash=True)

    def test_preemption_shutdown_settles_background_tool_without_reexecution(self):
        self.check_detached_shutdown(crash=False)

    def check_detached_shutdown(self, crash):
        sid = self.preempt_session()
        self.preempt_calls(sid, [{"name":"ask_user","arguments":{"questions":[{"type":"text","question":"Crash probe"}]}}])
        self.wait_question(sid)
        self.api("POST", f"/api/sessions/{sid}/input", {"text":"respond now"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        if crash:
            self.process.kill(); self.process.wait()
        else:
            self.stop()
        self.start()
        view = self.api("GET", f"/api/sessions/{sid}")
        self.assertFalse(view["status"]["background_tools"])
        self.assertFalse(view["status"]["pending_questions"])
        completions = [e for e in self.application_events(sid) if e.get("type")=="background_tool_finished"]
        self.assertEqual(len(completions),1)
        self.assertEqual(completions[0]["result"]["status"],"unknown")
        self.stop(); self.start()
        self.assertEqual(len([e for e in self.application_events(sid) if e.get("type")=="background_tool_finished"]),1)

    def test_preemption_grace_does_not_delay_timeout_interrupt_or_manual_background(self):
        for action in ["timeout", "interrupt", "background"]:
            with self.subTest(action=action):
                sid = self.preempt_session()
                arguments = {"command":"sleep 10; touch must-not-finish"}
                if action == "timeout":
                    arguments["timeout"] = .3
                self.preempt_calls(sid, [{"name":"shell", "arguments":arguments}])
                [task] = self.wait_shell_tasks(sid)
                self.api("POST", f"/api/sessions/{sid}/input", {"text":"respond now"}, expected=202)
                if action == "interrupt":
                    self.api("POST", f"/api/sessions/{sid}/interrupt")
                elif action == "background":
                    self.api("POST", f"/api/sessions/{sid}/tasks", {"action":"background", "task_id":task["task_id"]})
                self.wait_finished(sid, drain_queue=True, timeout=.8)
                current = self.api("POST", f"/api/sessions/{sid}/tasks", {"action":"show", "task_id":task["task_id"]})
                self.assertEqual(current["background"], action == "background")
                self.assertEqual(current["process"]["status"], "running" if action == "background" else "killed")
                self.assertFalse((self.root / "must-not-finish").exists())

    def test_expired_timeout_is_not_backgrounded_during_sigterm_grace(self):
        sid = self.preempt_session()
        self.preempt_calls(sid, [{"name": "shell", "arguments": {
            "command": "trap '' TERM; printf ready; sleep 4; touch must-not-survive-timeout",
            "timeout": .3}}])
        self.wait_shell_tasks(sid)
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "respond now"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        [task] = self.wait_shell_tasks(sid)
        self.assertEqual(task["process"]["status"], "killed")
        self.assertFalse(task["background"])
        self.assertIn("hard timeout", task["process"]["error"])
        entries = self.all_items(f"/api/sessions/{sid}/entries")
        [result] = [e["message"]["ToolResult"]["content"]["output"] for e in entries if "ToolResult" in e["message"]]
        self.assertEqual(result["return_reason"], "timeout")
        self.assertFalse(result["success"])
        self.assertFalse(result["yielded_for_input"])
        self.assertIn("ready", result["text"])
        self.assertFalse((self.root / "must-not-survive-timeout").exists())
        self.assertFalse(any(e.get("type", "").startswith("background_execution_") for e in self.application_events(sid)))

    def test_perceive_image_is_protected_while_sibling_tool_is_pending(self):
        from wish_test.image import PNG
        image = self.root / 'view.png'
        image.write_bytes(PNG)
        for background_enabled in [False, True]:
            with self.subTest(background_enabled=background_enabled):
                sid = self.preempt_session(background_enabled, "Parallel")
                base = f'/api/sessions/{sid}'
                self.preempt_calls(sid, [
                    {"name": "perceive", "arguments": {"path": str(image)}},
                    {"name": "ask_user", "arguments": {"questions": [{"type": "text", "question": "Keep the batch open"}]}}])
                [form] = self.wait_question(sid)
                for _ in range(150):
                    finished = self.api('POST', base + '/history/query', {
                        'filter': {'kind': 'event', 'event_types': ['ToolFinished']},
                        'page': {'limit': 10, 'order': 'oldest_first'}})['items']
                    if finished: break
                    time.sleep(.02)
                self.assertTrue(finished, 'perceive must settle while the question remains open')
                [resource] = self.api('GET', base + '/resources?include_hidden=true')['items']
                self.api('DELETE', base + '/resources/' + resource['id'], expected=409)
                # Protection belongs to the retained image, not the entire long-lived batch.
                unrelated = self.root / 'unrelated.txt'
                unrelated.write_text('removable')
                other = self.api('POST', base + '/resources/link', {'path': str(unrelated)})
                self.api('DELETE', base + '/resources/' + other['id'])
                self.api('POST', base + '/answer', {'call_id': form['call_id'], 'answers': [{'text': 'done'}]})
                self.wait_finished(sid, drain_queue=True)
                self.api('DELETE', base + '/resources/' + resource['id'], expected=409)
                self.api('POST', base + '/context/clear')
                self.api('DELETE', base + '/resources/' + resource['id'])

    def test_preemption_preserves_shell_hard_timeout(self):
        sid = self.preempt_session()
        self.preempt_calls(sid, [{"name":"shell","arguments":{"command":"sleep 10; touch timed-out-command-ran", "timeout":1.0}}])
        [task] = self.wait_shell_tasks(sid)
        self.api("POST", f"/api/sessions/{sid}/input", {"text":"respond now"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        for _ in range(200):
            task = self.api("POST", f"/api/sessions/{sid}/tasks", {"action":"show","task_id":task["task_id"]})
            if task["process"]["status"] != "running": break
            time.sleep(.02)
        self.assertEqual(task["process"]["status"],"killed")
        self.assertIn("hard timeout",task["process"]["error"])
        self.assertFalse((self.root/"timed-out-command-ran").exists())

    def test_preemption_shell_recovery_delivers_once(self):
        sid = self.preempt_session()
        self.preempt_calls(sid, [{"name":"shell","arguments":{"command":"sleep 30", "timeout":40}}])
        [task] = self.wait_shell_tasks(sid)
        self.api("POST", f"/api/sessions/{sid}/input", {"text":"respond now"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        events = self.application_events(sid)
        self.assertEqual(sum(e.get("type")=="background_execution_started" for e in events), 1)
        # Graceful shutdown terminates processes; reopening settles a notification not delivered
        # before shutdown. Both paths must leave exactly one durable delivery.
        self.stop(); self.start()
        self.api("GET", f"/api/sessions/{sid}")
        completed = [e for e in self.application_events(sid) if e.get("type")=="background_execution_finished"]
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["id"], task["task_id"])
        self.stop(); self.start()
        self.assertEqual(sum(e.get("type")=="background_execution_finished" for e in self.application_events(sid)), 1)

    def test_preemption_completion_does_not_detach_next_tool(self):
        sid = self.preempt_session(mode="Parallel")
        self.preempt_calls(sid, [
            {"name":"shell","arguments":{"command":"sleep 2; printf done", "timeout":10}},
            {"name":"ask_user","arguments":{"questions":[{"type":"text","question":"Background question"}]}}
        ])
        self.wait_shell_tasks(sid)
        [form] = self.wait_question(sid)
        self.api("POST", f"/api/sessions/{sid}/input", {"text":"respond now"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.preempt_calls(sid, [{"name":"shell","arguments":{"command":"sleep 30", "timeout":40}}])
        tasks = self.wait_shell_tasks(sid, count=2)
        foreground = next(task for task in tasks if task["command"]=="sleep 30")
        self.api("POST", f"/api/sessions/{sid}/answer", {"call_id":form["call_id"],"answers":[{"text":"answered"}]})
        for _ in range(200):
            events = self.application_events(sid)
            if any(e.get("type")=="background_execution_finished" for e in events) and any(e.get("type")=="background_tool_finished" for e in events): break
            time.sleep(.02)
        else: self.fail("background completions not delivered")
        current = self.api("POST", f"/api/sessions/{sid}/tasks", {"action":"show","task_id":foreground["task_id"]})
        self.assertEqual(current["process"]["status"], "running")
        self.assertFalse(current["background"], "completion input must not cause a backgrounding cascade")

    def test_preemption_defaults_are_snapshotted_and_legacy_is_off(self):
        defaults = self.api("GET", "/api/defaults")["session_config"]
        self.assertTrue(defaults["run"]["background_tools_on_input"])
        old = self.create()
        self.assertFalse(self.api("GET", f"/api/sessions/{old}")["status"]["config"]["run"]["background_tools_on_input"])
        new = self.api("POST", "/api/sessions", {"provider":"mock","cwd":str(self.root),"config":{**defaults,"model":"test","tools":[]}},201)["session"]["id"]
        config = self.api("GET", "/api/config")
        config["config"]["defaults"]["run"]["background_tools_on_input"] = False
        self.api("PUT", "/api/config",config)
        self.assertTrue(self.api("GET", f"/api/sessions/{new}")["status"]["config"]["run"]["background_tools_on_input"])
        self.stop(); self.start()
        self.assertFalse(self.api("GET", "/api/defaults")["session_config"]["run"]["background_tools_on_input"])
        self.assertTrue(self.api("GET", f"/api/sessions/{new}")["status"]["config"]["run"]["background_tools_on_input"])

    def test_new_input_detaches_foreground_shell_before_it_finishes(self):
        sid = self.create(model="simple-command", shell=True)
        settings = self.api("GET", f"/api/sessions/{sid}")["status"]["config"]
        settings["run"]["background_tools_on_input"] = True
        self.api("PATCH", f"/api/sessions/{sid}", {"config":settings})
        self.api("POST", f"/api/sessions/{sid}/input", {"text":"sleep 10; printf original"}, expected=202)
        for _ in range(100):
            tasks = self.api("GET", f"/api/sessions/{sid}/tasks")["tasks"]
            task = next((item for item in tasks if item["command"] == "sleep 10; printf original"), None)
            if task: break
            time.sleep(.02)
        self.assertIsNotNone(task)
        self.api("POST", f"/api/sessions/{sid}/input", {"text":"printf next"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        current = self.api("POST", f"/api/sessions/{sid}/tasks", {"action":"show", "task_id":task["task_id"]})
        self.assertTrue(current["background"])
        self.assertEqual(current["process"]["status"], "running")
        entries = self.api("GET", f"/api/sessions/{sid}/entries?limit=1000")["items"]
        self.assertTrue(any(item["message"].get("ToolResult",{}).get("content",{}).get("output",{}).get("text") == "next" for item in entries))
        self.api("POST", f"/api/sessions/{sid}/tasks", {"action":"execute", "operation":{"operation":"kill", "execution_id":task["task_id"]}})

    def test_task_direct_tool_delivery_and_command_question_cancellation(self):
        sid = self.create(model="task-list", shell=True)
        self.api("PUT", f"/api/sessions/{sid}/tools", {"task_delivery":"tool"})
        task = self.api("POST", f"/api/sessions/{sid}/tasks", {
            "action":"execute", "operation":{"operation":"start", "command":"printf example", "timeout":5},
        })
        self.api("POST", f"/api/sessions/{sid}/input", {"text":"list tasks"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        entries=self.api("GET",f"/api/sessions/{sid}/entries")["items"]
        result=next(item["message"]["ToolResult"] for item in entries if "ToolResult" in item["message"])
        self.assertEqual(result["name"],"task")
        table = result["content"]["output"]
        self.assertEqual(table["columns"], ["id", "status", "mode", "command"])
        self.assertEqual(table["items"], [[task["execution_id"], "exited:0", "fg", "printf example"]])
        reply = next(m for m in self.upstream.requests[-1]["messages"] if m.get("tool_call_id") == "task-direct")
        self.assertEqual(json.loads(reply["content"])["output"], table, reply)
        sid = self.create(model="simple-command", shell=True)
        self.api("PUT",f"/api/sessions/{sid}/tools",{"ask_user_delivery":"command"})
        command="wish ask_user --json "+shlex.quote(json.dumps({"questions":[{"type":"text","question":"Wait?"}]}))
        self.api("POST",f"/api/sessions/{sid}/input",{"text":command},expected=202)
        self.wait_question(sid)
        self.api("POST",f"/api/sessions/{sid}/interrupt")
        self.wait_finished(sid)
        for _ in range(100):
            pending=self.api("GET",f"/api/sessions/{sid}")["status"]["pending_questions"]
            if not pending:break
            time.sleep(.02)
        self.assertEqual(pending,[])
        history=self.api("GET",f"/api/sessions/{sid}/history?limit=1000")["items"]
        events=[item["content"]["value"].get("Application",{}) for item in history if item["content"]["kind"]=="event"]
        self.assertTrue(any(item.get("type")=="command_tool_use" and item.get("name")=="ask_user" for item in events))
        self.assertFalse(any(item.get("type")=="command_tool_result" for item in events))

    def test_fork_inherits_legacy_images_library_and_shell(self):
        sid = self.create(shell=True)
        path = f"/api/sessions/{sid}"
        encoded = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
        self.api("POST", path + "/messages", {"User":{"content":[{"Image":{"mime_type":"image/png", "data_base64":encoded}}]}}, 201)
        self.api("POST", path + "/run", expected=202)
        self.wait_finished(sid, drain_queue=True)
        source = self.root / "outside-history.txt"
        source.write_text("library only")
        linked = self.api("POST", path + "/resources/link", {"path":str(source)})["id"]
        self.api("PATCH", path + f"/resources/{linked}/library", {"pinned":True, "visible":True})
        shell = {"program":"/bin/sh", "args":["-e", "-c"]}
        self.api("PUT", path + "/shell", shell)
        self.stop()
        directory = self.root / "data" / "resources" / sid
        (directory / ".env-aliases.json").unlink()
        self.start()
        fork = self.api("POST", path + "/fork", expected=201)["session"]
        copy = fork["id"]
        target = directory.parent / copy
        image_id = hashlib.sha256(base64.b64decode(encoded)).hexdigest()
        self.assertEqual((target / image_id).read_bytes(), (directory / image_id).read_bytes())
        # The catalog is a storage detail. Verify the pinned linked item via the public view.
        entries = self.api("GET", f"/api/sessions/{copy}/resources")["items"]
        self.assertTrue(any(item["id"] == linked and item["pinned"] for item in entries), entries)
        self.assertEqual(fork["shell_command"], shell)
        self.api("POST", f"/api/sessions/{copy}/run", expected=202)
        self.assertEqual(self.wait_finished(copy, drain_queue=True)["status"]["last_operation"]["outcome"], "Completed")
        self.assertIn("image_url", json.dumps(self.upstream.requests[-1]))

    def test_task_empty_optional_arguments_and_actionable_errors(self):
        sid = self.create(shell=True)
        path = f"/api/sessions/{sid}/tasks"
        self.assertEqual(self.api("POST", path, {})["tasks"], [])
        started = self.api("POST", path, {"action":"execute", "operation":{
            "operation":"start", "command":"printf fallback", "timeout":"", "interactive":None, "encoding":""}})
        task_id = started["execution_id"]
        for _ in range(100):
            result = self.api("POST", path, {"action":"execute", "operation":{
                "operation":"poll", "execution_id":task_id, "offset":None, "wait_ms":"", "max_bytes":None}})
            if result["process"]["status"] != "running": break
            time.sleep(.02)
        self.assertEqual(result["text"], "fallback")
        error = self.api("POST", path, {"action":"show", "task_id":"does-not-exist"}, expected=404)["error"]["message"]
        self.assertIn("wish task list", error)
        error = self.api("POST", path, {"action":"execute", "operation":{"operation":"start"}}, expected=400)["error"]["message"]
        self.assertIn("command", error)
        self.assertIn("Example", error)

    def test_sidebar_task_pages_and_counts(self):
        sid = self.create(shell=True)
        path = f'/api/sessions/{sid}/tasks'
        page = path + '?view=background'
        self.assertEqual(self.api('GET', path + '?view=running_count'), {'running': 0})
        def start(command):
            result = self.api('POST', path, {'action':'execute', 'operation':{
                'operation':'start', 'timeout':0, 'command':command}})
            return result['execution_id']
        finished = [start(f'printf marker-{i}') for i in range(3)]
        live = start('sleep 30')
        for _ in range(100):
            ids = self.api('GET', path + '?view=finished_ids')['ids']
            if set(ids) == set(finished): break
            time.sleep(.025)
        self.assertCountEqual(ids, finished)
        self.assertEqual(self.api('GET', path + '?view=running_count'), {'running': 1})
        first = self.api('GET', page + '&limit=2')
        second = self.api('GET', page + '&start=2&limit=2')
        self.assertEqual(first['revision'], second['revision'])
        self.assertEqual(first['tasks'][0]['task_id'], live)
        self.assertEqual((first['matched'],first['matched_running'],len(first['tasks'])), (4,1,2))
        self.assertCountEqual([row['task_id'] for row in first['tasks']+second['tasks']], finished+[live])
        self.assertFalse({'edits','output_path'} & set(first['tasks'][0]))
        probe = self.api('GET', page+'&limit=0')
        self.assertEqual(probe, {'total':4, 'running':1, 'revision':first['revision']})
        self.assertEqual(self.api('GET', page+'&filter=finished&query=MARKER-1')['tasks'][0]['task_id'], finished[1])
        self.assertEqual(self.api('GET', page+'&filter=running&query=marker')['matched'], 0)
        self.api('GET', page+'&limit=101', expected=400)
        self.api('POST', path, {'action':'remove','task_id':finished[0]})
        self.assertNotEqual(probe['revision'],self.api('GET',page+'&limit=0')['revision'])
        self.api('POST', path, {'action':'execute','operation':{'operation':'kill','execution_id':live}})
        self.assertEqual(self.api('GET', path+'?view=running_count'), {'running':0})
