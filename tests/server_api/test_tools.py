import contextlib
import json
import sqlite3
import urllib.error
import urllib.request

from wish_test.server import ServerTestCase

class ToolsTests(ServerTestCase):
    def test_coding_plan_reading_names_monthly_tool_calls_and_their_split(self):
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["plan"] = {**settings["config"]["providers"]["mock"],
            "auth": "bearer", "api_key": "plan-key", "account_state": "zai_coding_plan_monitor",
            "account_state_base_url": f"http://127.0.0.1:{self.upstream.server_port}"}
        self.api("PUT", "/api/config", settings)
        reading = self.api("GET", "/api/providers/plan/account")
        weekly, calls = reading["quotas"]
        self.assertEqual((reading["plan_type"], reading["warnings"]), ("max", []))
        self.assertEqual((weekly["unit"], weekly["window"]), ("tokens", {"duration": 10080, "unit": "minutes"}))
        self.assertEqual((calls["unit"], calls["window"]), ("requests", {"duration": 1, "unit": "months"}))
        self.assertEqual((calls["used"], calls["limit"]), ("4", "4000"))
        self.assertEqual(calls["parts"], [{"id": "search-prime", "used": "4"}, {"id": "zread", "used": "0"}])
        self.assertEqual(weekly["parts"], [])

    def test_ask_user_form_is_answered_and_returned_to_the_model(self):
        sid = self.create(model="ask")
        self.api("PUT", f"/api/sessions/{sid}/tools", {"ask_user_delivery": "tool"})
        config = self.api("GET", f"/api/sessions/{sid}")["status"]["config"]
        self.assertIn("ask_user", [tool["name"] for tool in config["tools"]])
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "set up storage"}, expected=202)
        [form] = self.wait_question(sid)
        self.assertEqual((form["call_id"], form["timed_out"], form["timeout_seconds"]), ("ask-1", False, None))
        database, platforms, prefix = form["questions"]
        self.assertEqual((database["type"], database["header"], database["multi_select"], database["allow_other"]), ("choice", "Database", False, True))
        self.assertEqual([option["label"] for option in platforms["options"]], ["Linux", "macOS", "Windows"])
        self.assertEqual((prefix["type"], prefix["placeholder"]), ("text", "app_"))
        self.assertTrue(self.api("GET", f"/api/sessions/{sid}")["status"]["running"])
        answer = lambda answers, expected: self.api("POST", f"/api/sessions/{sid}/answer", {"call_id": "ask-1", "answers": answers}, expected=expected)
        answer([{"selected": ["MySQL"]}, {"skipped": True}, {"skipped": True}], 400)
        answer([{"selected": ["SQLite", "PostgreSQL"]}, {"skipped": True}, {"skipped": True}], 400)
        answer([{"selected": ["SQLite"]}], 400)
        answer([{"skipped": True}, {"skipped": True}, {"text": "  "}], 400)
        self.api("POST", f"/api/sessions/{sid}/answer", {"call_id": "missing", "skip": True}, expected=404)
        answer([{"skipped": True}, {"skipped": True}, {"text": "x" * (16 * 1024 + 1)}], 400)
        delivered = answer([{"selected": ["SQLite"]}, {"selected": ["Linux", "macOS"], "other": "maybe Windows later"}, {"skipped": True}], 200)
        self.assertEqual(delivered, {"delivered": "now"})
        result = self.wait_finished(sid)
        self.assertEqual(result["status"]["last_operation"]["outcome"], "Completed")
        self.assertEqual(result["status"]["pending_questions"], [])
        output = self.tool_result(self.upstream.requests[-1])
        self.assertEqual(output, "1. Which database?\n- SQLite\n\n2. Which platforms?\n- Linux\n- macOS\nmaybe Windows later\n\n3. Table prefix?\nSkipped by user.")

    def test_ask_user_timeout_continues_and_a_late_answer_arrives_as_a_message(self):
        sid = self.create(model="ask-timeout")
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "set up storage"}, expected=202)
        result = self.wait_finished(sid, drain_queue=True)
        self.assertEqual(result["status"]["last_operation"]["outcome"], "Completed")
        self.assertTrue(self.tool_result(self.upstream.requests[-1]).startswith("timed_out:"))
        [form] = result["status"]["pending_questions"]
        self.assertTrue(form["timed_out"])
        requests = len(self.upstream.requests)
        delivered = self.api("POST", f"/api/sessions/{sid}/answer", {"call_id": "ask-1", "answers": [
            {"selected": ["PostgreSQL"]}, {"skipped": True}, {"text": "app_"}]})
        self.assertEqual(delivered, {"delivered": "later"})
        result = self.wait_finished(sid, drain_queue=True)
        self.assertEqual(result["status"]["pending_questions"], [])
        self.assertGreater(len(self.upstream.requests), requests)
        late = json.dumps(self.upstream.requests[-1]["messages"])
        self.assertIn("answered the questions you asked earlier", late)
        self.assertIn("PostgreSQL", late)
        history = self.api("GET", f"/api/sessions/{sid}/history?limit=40&order=asc")["items"]
        notes = [item["content"]["value"]["message"] for item in history
                 if item["content"]["kind"] == "message" and "Developer" in item["content"]["value"]["message"]]
        metadata = notes[-1]["Developer"]["metadata"]
        self.assertEqual(metadata["source"], "ask_user_answer")
        # The notice carries the questions, so it reads on its own like a background report.
        self.assertEqual([q["question"] for q in metadata["questions"]],
                         ["Which database?", "Which platforms?", "Table prefix?"])
        self.assertEqual(metadata["answers"][0]["selected"], ["PostgreSQL"])

    def test_ask_user_is_cancelled_by_an_interrupt_and_can_be_skipped(self):
        sid = self.create(model="ask")
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "first"}, expected=202)
        self.wait_question(sid)
        self.api("POST", f"/api/sessions/{sid}/interrupt")
        result = self.wait_finished(sid)
        self.assertEqual(result["status"]["pending_questions"], [])
        entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        [cancelled] = [e["message"]["ToolResult"] for e in entries if "ToolResult" in e["message"]]
        self.assertEqual(cancelled["content"], {
            "status": "cancelled", "model_text": "Cancelled. The operation did not complete.",
        })
        other = self.create(model="ask")
        self.api("POST", f"/api/sessions/{other}/input", {"text": "second"}, expected=202)
        self.wait_question(other)
        self.api("POST", f"/api/sessions/{other}/answer", {"call_id": "ask-1", "skip": True})
        self.wait_finished(other)
        self.assertTrue(self.tool_result(self.upstream.requests[-1]).startswith("skipped:"))

    def test_ask_user_refuses_a_malformed_form(self):
        sid = self.create(model="ask-bad")
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "go"}, expected=202)
        result = self.wait_finished(sid, drain_queue=True)
        self.assertEqual(result["status"]["last_operation"]["outcome"], "Completed")
        message = next(m for m in self.upstream.requests[-1]["messages"] if m["role"] == "tool")["content"]
        self.assertTrue(message.startswith("Failed:"))
        self.assertIn("2 to 8 options", message)

    def test_optional_tools_switch_per_session(self):
        delivery = {key: "command" for key in ("task_delivery", "web_fetch_delivery", "web_search_delivery", "ask_user_delivery", "history_search_delivery", "sessions_delivery")}
        delivery["elicit"] = True
        delivery["elicit_delivery"] = "command"
        delivery["history_search"] = True
        delivery["library"] = True
        delivery["library_delivery"] = "command"
        delivery["browser"] = False
        delivery["browser_delivery"] = "command"
        delivery["image_generate"] = False
        delivery["image_generate_delivery"] = "tool"
        delivery["context"] = False
        delivery["script_permissions"] = dict(resources=7, shell=7, workspace=63, mcp=False, skills=False, directories=[])
        self.assertEqual(self.api("GET", "/api/defaults")["defaults"]["tools"], {**delivery, "shell": True, "ask_user": True, "mcp": True, "web_search": True, "web_fetch": True, "skills": True, "sessions": True})
        created = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root), "tools": {"ask_user": False},
            "config": {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)
        sid = created["session"]["id"]
        names = lambda view: {tool["name"] for tool in view["status"]["config"]["tools"]}
        self.assertEqual(created["session"]["tools"], {**delivery, "shell": False, "ask_user": False, "mcp": True, "web_search": False, "web_fetch": False, "skills": True, "sessions": True})
        self.assertFalse({"ask_user", "shell"} & names(created))
        switched = self.api("PUT", f"/api/sessions/{sid}/tools", {"shell": True, "ask_user": True})
        self.assertEqual(switched["session"]["tools"], {**delivery, "shell": True, "ask_user": True, "mcp": True, "web_search": False, "web_fetch": False, "skills": True, "sessions": True})
        self.assertIn("shell", names(switched))
        self.assertNotIn("ask_user", names(switched))
        switched = self.api("PUT", f"/api/sessions/{sid}/tools", {"shell": False})
        self.assertEqual(switched["session"]["tools"], {**delivery, "shell": False, "ask_user": True, "mcp": True, "web_search": False, "web_fetch": False, "skills": True, "sessions": True})
        self.assertNotIn("shell", names(switched))
        req = self.operator_request("PUT", f"/api/sessions/{sid}/tools",
            json.dumps({"unrecognized_tool": True}).encode(),
            {"Content-Type": "application/json", "Authorization": "Bearer test-secret"})
        with self.assertRaises(urllib.error.HTTPError) as refused:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5)
        with refused.exception as response:
            self.assertEqual(response.code, 422)
        self.stop(); self.start()
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["session"]["tools"], {**delivery, "shell": False, "ask_user": True, "mcp": True, "web_search": False, "web_fetch": False, "skills": True, "sessions": True})
        slow = self.create(model="slow", stream=True)
        self.api("POST", f"/api/sessions/{slow}/input", {"text": "first"}, expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        self.api("PUT", f"/api/sessions/{slow}/tools", {"shell": True}, expected=409)
        self.upstream.release.set()
        self.wait_finished(slow)

    def test_atomic_subtools_schema_and_execution(self):
        sid = self.create(model="atomic-tool", shell=True)
        self.api("PUT", f"/api/sessions/{sid}/tools", {"history_search_delivery":"tool"})
        session = self.api("GET", f"/api/sessions/{sid}")
        tools = {t["name"]: t for t in session["status"]["config"]["tools"]}
        self.assertIn("shell", tools)
        self.assertNotIn("shell_poll", tools)
        self.assertNotIn("shell_write", tools)
        self.assertNotIn("shell_kill", tools)
        self.assertNotIn("history_search", tools)
        self.assertIn("history_read", tools)
        self.assertIn("history_query", tools)
        self.assertIn("perceive", tools)

        self.assertEqual(tools["shell"]["input_schema"]["required"], ["command"])
        self.assertNotIn("view_image", tools)
        self.assertEqual(tools["perceive"]["input_schema"]["required"], ["path"])
        history = tools["history_read"]["input_schema"]
        self.assertNotIn("sequence", history.get("required", []))
        self.assertEqual(history["properties"]["sequence"]["type"], "integer")
        self.assertIn("latest", history["properties"]["anchor"]["enum"])

        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        result = self.wait_finished(sid)
        self.assertEqual(result["status"]["last_operation"]["outcome"], "Completed")
        entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        tool_results = [e["message"]["ToolResult"] for e in entries if "ToolResult" in e["message"]]
        self.assertEqual(len(tool_results), 1)
        self.assertEqual(tool_results[0]["name"], "shell")
        self.assertIn("atomic-shell-ok", json.dumps(tool_results))

    def test_tool_execution_defaults_and_session_override(self):
        effective = self.api("GET", "/api/defaults")
        self.assertEqual(effective["session_config"]["run"]["tools"], "Parallel")
        config = self.api("GET", "/api/config")
        config["config"]["defaults"]["run"] = {"tools": "Serial"}
        self.api("PUT", "/api/config", config)
        self.assertEqual(self.api("GET", "/api/defaults")["session_config"]["run"]["tools"], "Serial")
        sid = self.create()
        session = self.api("GET", f"/api/sessions/{sid}")
        settings = session["status"]["config"]
        settings["run"]["tools"] = "Parallel"
        self.api("PATCH", f"/api/sessions/{sid}", {"config": settings})
        self.stop()
        self.start()
        self.assertEqual(self.api("GET", "/api/defaults")["session_config"]["run"]["tools"], "Serial")
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["status"]["config"]["run"]["tools"], "Parallel")

    def test_parallel_tool_calls_without_text_share_one_assistant_message(self):
        # A turn that only called tools (no assistant text) must render as ONE assistant
        # message carrying every call, followed by its tool replies: OpenAI-compatible
        # upstreams reject a second assistant message before the replies ("insufficient
        # tool messages following tool_calls").
        tools = [{"name": "shell_start", "description": "run a shell command",
                  "input_schema": {"type": "object", "properties": {"command": {"type": "string"}},
                                   "required": ["command"]}}]
        def use(call_id, command):
            return {"ToolUse": {"call_id": call_id, "name": "shell_start", "arguments": {"command": command}}}
        def result(call_id):
            return {"ToolResult": {"call_id": call_id, "name": "shell_start",
                                   "content": {"status": "success", "output": {"exit_code": 0}}}}
        def user(text):
            return {"User": {"content": [{"Text": {"text": text}}]}}
        calls = [use("call_a", "pwd"), use("call_b", "ls"), result("call_a"), result("call_b")]
        request = {"model": "test", "stream": False, "tools": tools, "max_output_tokens": 16,
                   "conversation": [user("Run two shell commands."), *calls, user("continue")]}
        self.api("POST", "/api/providers/mock/call", request)
        messages = self.upstream.requests[-1]["messages"]
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "tool", "tool", "user"])
        self.assertIsNone(messages[1]["content"])
        self.assertEqual([call["id"] for call in messages[1]["tool_calls"]], ["call_a", "call_b"])
        self.assertEqual([m["tool_call_id"] for m in messages[2:4]], ["call_a", "call_b"])

        # The text-led form keeps merging the calls that follow it into the same turn.
        request["conversation"] = [user("Run two shell commands."),
                                   {"Assistant": {"content": [{"Text": {"text": "I will run both commands."}}]}},
                                   *calls, user("continue")]
        self.api("POST", "/api/providers/mock/call", request)
        messages = self.upstream.requests[-1]["messages"]
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "tool", "tool", "user"])
        self.assertEqual(messages[1]["content"], "I will run both commands.")
        self.assertEqual([call["id"] for call in messages[1]["tool_calls"]], ["call_a", "call_b"])

    def test_resource_switch_delivery_and_permission(self):
        names = lambda view: {tool["name"] for tool in view["status"]["config"]["tools"]}
        for enabled, shell, delivery in ((True, True, "command"), (True, True, "tool"),
                                         (False, True, "tool"), (False, False, "command"),
                                         (True, False, "command")):
            with self.subTest(enabled=enabled, shell=shell, delivery=delivery):
                view = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root),
                    "tools": {"library": enabled, "shell": shell, "library_delivery": delivery},
                    "config": {"model": "resource-request", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)
                sid = view["session"]["id"]
                path = f"/api/sessions/{sid}"
                self.assertEqual("library" in names(view), enabled and delivery == "tool")
                self.assertEqual("`wish library`" in json.dumps(self.active_messages(sid)), enabled and shell and delivery == "command")
                instructions = json.dumps(self.active_messages(sid))
                self.assertNotIn("wish library website", instructions)
                self.assertNotIn("(库)", json.dumps(self.active_messages(sid), ensure_ascii=False))
                if enabled and shell:
                    source = instructions if delivery == "command" else next(t["description"] for t in view["status"]["config"]["tools"] if t["name"] == "library")
                    self.assertIn("Wish Library", source)
                    self.assertIn("Add a website only once", source)
                self.assertEqual("[label](/absolute/path/file)" in instructions, enabled and shell)
                self.assertEqual("[label]($WISH_WORKSPACE/file)" in instructions, enabled and not shell)
                self.assertEqual("#line=42" in instructions, enabled)
                self.assertEqual("#page=3" in instructions, enabled)
                self.assertEqual("#time=12.5" in instructions, enabled)
                result = self.session_tool(sid, {"action": "list"})
                self.assertEqual(result["status"], "success" if enabled else "failed", result)
                if not enabled:
                    self.assertIn("disabled", json.dumps(result))
        command = self.create(model="simple-command", shell=True)
        code, output = self.run_command(command, "wish library website 'http://localhost:5173/demo' --name 'Listening Room'")
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output)["url"], "http://localhost:5173/demo")
        [entry] = self.api("GET", f"/api/sessions/{command}/resources")["items"]
        code, shown = self.run_command(command, "wish library show "+entry["id"])
        self.assertEqual(json.loads(shown)["url"],"http://localhost:5173/demo")
        code, mention = self.run_command(command, "wish library mention "+entry["id"])
        alias=json.loads(mention)["mention"]["id"]
        self.assertEqual(self.api("GET",f"/api/sessions/{command}/environment")[alias.lstrip("$")],entry["id"])
        self.assertEqual(self.api("GET", f"/api/sessions/{command}/resources")["total"],1)
        self.assertEqual(entry["mime_type"], "application/vnd.wish.website")
        self.api("PUT", f"/api/sessions/{command}/tools", {"library": False})
        code, output = self.run_command(command, "wish library list")
        self.assertNotEqual(code, 0, output)
        self.assertIn("disabled", output)
        self.api("PUT", path + "/tools", {"library": False, "library_delivery": "tool"})
        self.assertEqual(self.session_tool(sid, {"action": "list"})["status"], "failed")
        self.assertIn("library / wish library: Wish command in script -> disabled", json.dumps(self.active_messages(sid)))
        self.stop(); self.start()
        settings = self.api("GET", path)["session"]["tools"]
        self.assertFalse(settings["library"])
        self.assertEqual(settings["library_delivery"], "tool")

    def test_resource_older_records_preserve_delivery(self):
        sid = self.create(shell=True)
        config = self.api("GET", "/api/config")["config"]
        self.stop()
        with contextlib.closing(sqlite3.connect(self.root / "data" / "management.sqlite")) as db:
            record = json.loads(db.execute("SELECT record FROM sessions WHERE id=?", (sid,)).fetchone()[0])
            record["session"]["tools"].pop("library", None)
            record["session"]["tools"].pop("library_delivery", None)
            db.execute("UPDATE sessions SET record=? WHERE id=?", (json.dumps(record), sid))
            db.commit()
        for key in ("library", "library_delivery"):
            config["defaults"]["tools"].pop(key, None)
        self.config.write_text(json.dumps(config))
        self.start()
        for settings in (self.api("GET", f"/api/sessions/{sid}")["session"]["tools"],
                         self.api("GET", "/api/defaults")["defaults"]["tools"]):
            self.assertTrue(settings["library"])
            self.assertEqual(settings["library_delivery"], "command")
        self.stop()
        config["defaults"]["tools"].update(library=False, library_delivery="tool")
        self.config.write_text(json.dumps(config))
        self.start()
        new = self.create(shell=True)
        settings = self.api("GET", f"/api/sessions/{new}")["session"]["tools"]
        self.assertFalse(settings["library"])
        self.assertEqual(settings["library_delivery"], "tool")
        self.assertTrue(self.api("GET", f"/api/sessions/{sid}")["session"]["tools"]["library"])

    def test_peer_prose_preserves_unknown_variables_and_shares_resource_paths(self):
        sender = self.create(model="session-request")
        target = self.create()
        source = self.root / 'shared "file".txt'
        source.write_text("shared content")
        resource = self.api("POST", f"/api/sessions/{sender}/resources/link", {"path":str(source)})["id"]
        examples = ["$WISH_URL $WISH_SESSION $WISH_SESSION_TOKEN $WISH_TASK_ID $WISH_UNKNOWN", "${FOO", "${WISH_UNKNOWN", "WISH_TMPDIR", "WISH_RESOURCE_ROOT"]
        for text in examples:
            result = self.session_tool(sender, {"action":"send", "target":target, "input":{"text":text}})
            self.assertEqual(result["status"], "success", result)
            self.wait_finished(target, drain_queue=True)
            messages = [row[1] for row in self.history_texts(target, "User") if row[2].get("source") == "session_message"]
            self.assertEqual(messages[-1].split("\n", 1)[1], text)
        result = self.session_tool(sender, {"action":"send", "target":target, "input":{"text":"Read $WISH_RESOURCE_ROOT/$WISH_RESOURCE_ID_0"}})
        self.assertEqual(result["status"], "success", result)
        self.wait_finished(target, drain_queue=True)
        env = self.api("GET", f"/api/sessions/{target}/environment")
        self.assertEqual(env["WISH_RESOURCE_ID_0"], resource)
        self.assertEqual(self.api("GET", f"/api/sessions/{target}/resources/{resource}/meta")["byte_count"], len("shared content"))
        message = [row[1] for row in self.history_texts(target, "User") if row[2].get("source") == "session_message"][-1]
        self.assertTrue(message.endswith("Read $WISH_RESOURCE_ROOT/$WISH_RESOURCE_ID_0"), message)
        self.assertNotIn(sender, message)

    def test_delivery_defaults_are_snapshotted_per_session(self):
        fields = ("task_delivery", "web_fetch_delivery", "web_search_delivery", "ask_user_delivery", "sessions_delivery")
        initial = self.api("GET", "/api/defaults")["defaults"]["tools"]
        self.assertTrue(all(initial[field] == "command" for field in fields))
        settings = self.api("GET", "/api/config")
        for field in fields:
            settings["config"]["defaults"]["tools"].pop(field)
        self.api("PUT", "/api/config", settings)
        self.assertEqual(self.api("GET", "/api/defaults")["defaults"]["tools"], initial)
        old = self.create(shell=True)
        before = self.api("GET", f"/api/sessions/{old}")["session"]["tools"]
        settings = self.api("GET", "/api/config")
        for field in fields:
            settings["config"]["defaults"]["tools"][field] = "tool" if before[field] == "command" else "command"
        changed = {field: settings["config"]["defaults"]["tools"][field] for field in fields}
        self.api("PUT", "/api/config", settings)
        self.assertEqual(self.api("GET", f"/api/sessions/{old}")["session"]["tools"], before)
        new = self.create(shell=True)
        actual = self.api("GET", f"/api/sessions/{new}")["session"]["tools"]
        self.assertEqual({field: actual[field] for field in fields}, changed)
        self.stop(); self.start()
        self.assertEqual(self.api("GET", f"/api/sessions/{old}")["session"]["tools"], before)
        self.assertEqual(self.api("GET", f"/api/sessions/{new}")["session"]["tools"], actual)
        self.api("PUT", f"/api/sessions/{old}/tools", {"task_delivery": changed["task_delivery"]})
        self.assertEqual(self.api("GET", f"/api/sessions/{old}")["session"]["tools"]["task_delivery"], changed["task_delivery"])

    def test_delivery_changes_preserve_prefix_and_alternative_routes_execute(self):
        sid = self.create(model="task-list", shell=True)
        path = f"/api/sessions/{sid}"
        active = lambda: next(g for g in self.api("GET", path + "/generations")["items"] if g["status"] == "Active")
        original = active()
        initial = self.active_messages(sid)[0]
        # Command delivery does not prevent an otherwise legal direct task call.
        self.assertNotIn("task", {t["name"] for t in self.api("GET", path)["status"]["config"]["tools"]})
        self.api("POST", path + "/input", {"text":"list tasks"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        results = [e["message"]["ToolResult"]["content"] for e in self.api("GET", path + "/entries")["items"] if "ToolResult" in e["message"]]
        self.assertEqual(results[-1]["status"], "success")
        direct = self.api("PUT", path + "/tools", {"task_delivery":"tool"})
        tools = direct["status"]["config"]["tools"]
        self.assertIn("task", {t["name"] for t in tools})
        self.assertEqual(active()["id"], original["id"])
        self.assertEqual(self.active_messages(sid)[0], initial)
        self.api("POST", path + "/input", {"text":"list again"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        prompt = self.system_prompt(self.upstream.requests[-1])
        self.assertIn("Wish command in shell -> direct tool", prompt)
        command = self.api("PUT", path + "/tools", {"task_delivery":"command"})
        self.assertEqual(command["status"]["config"]["tools"], tools)
        self.stop(); self.start()
        self.assertEqual(self.api("GET", path)["status"]["config"]["tools"], tools)
        self.assertEqual(self.active_messages(sid)[0], initial)
        self.api("POST", path + "/input", {"text":"list once more"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.assertIn("direct tool -> Wish command in shell", self.system_prompt(self.upstream.requests[-1]))
        self.api("POST", path + "/context/clear")
        self.assertNotEqual(active()["id"], original["id"])
        self.assertNotIn("task", {t["name"] for t in self.api("GET", path)["status"]["config"]["tools"]})
        self.assertNotIn("Tool availability changed", json.dumps(self.active_messages(sid)))
        # A disabled capability is still rejected through its unadvertised route.
        self.api("PUT", path + "/tools", {"shell":False})
        self.api("POST", path + "/input", {"text":"list disabled"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        results = [e["message"]["ToolResult"]["content"] for e in self.api("GET", path + "/entries")["items"] if "ToolResult" in e["message"]]
        self.assertEqual(results[-1]["status"], "failed")
        self.assertIn("disabled", results[-1]["message"])

    def test_command_mode_accepts_unadvertised_web_and_question_tools(self):
        self.upstream.search_tool = "zai_search"
        settings = self.api("GET", "/api/config")
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        settings["config"]["accounts"]["reader"] = {"api_key":"reader-secret"}
        settings["config"]["fetch"] = {"order":["reader"], "providers":{"reader":{"preset":"deepseek_fetch","credential_id":"reader","base_url":base}}}
        settings["config"]["search"] = {"order":["reader"], "providers":{"reader":{"preset":"zai_search","credential_id":"reader","base_url":base}}}
        self.api("PUT", "/api/config", settings)
        for model, capability in [("fetch","web_fetch"),("search","web_search"),("ask-bad","ask_user")]:
            created = self.api("POST", "/api/sessions", {"provider":"mock","cwd":str(self.root),
                "tools":{"shell":True,capability:True,capability+"_delivery":"command"},
                "config":{"model":model,"stream":False,"tools":[],"run":{"tools":"Parallel"}}}, 201)
            sid = created["session"]["id"]
            self.assertNotIn(capability, {tool["name"] for tool in created["status"]["config"]["tools"]})
            self.api("POST", f"/api/sessions/{sid}/input", {"text":"try the capability"}, expected=202)
            self.wait_finished(sid, drain_queue=True)
            results = [e["message"]["ToolResult"]["content"] for e in self.api("GET", f"/api/sessions/{sid}/entries")["items"] if "ToolResult" in e["message"]]
            self.assertTrue(results)
            if model == "ask-bad":
                self.assertIn("options", results[0]["message"])
                self.assertNotIn("unknown tool", results[0]["message"])
            else:
                self.assertTrue(all(result["status"] == "success" for result in results), results)
