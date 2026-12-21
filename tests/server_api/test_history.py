import json
import shlex
import subprocess
import time
import urllib.error
import urllib.request

from wish_test.server import ServerTestCase

class HistoryTests(ServerTestCase):
    def test_session_history_tools_and_restart(self):
        self.api("GET", "/api/providers", expected=401, auth=False)
        self.api("GET", "/api/sessions/missing", expected=404)
        sid = self.create(model="tool", shell=True)
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        result = self.wait_finished(sid)
        self.assertEqual(result["status"]["last_operation"]["outcome"], "Completed")
        entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        tools = [e["message"]["ToolResult"] for e in entries if "ToolResult" in e["message"]]
        self.assertEqual(len(tools), 1)
        self.assertIn("shell-ok", json.dumps(tools))
        self.api("POST", f"/api/sessions/{sid}/history/search", {"query": {"text": "alpha"}}, expected=405)
        queried = self.api("POST", f"/api/sessions/{sid}/history/query", {"filter": {"message_types": ["user"]}, "page": {"limit": 10}})
        self.assertEqual(len(queried["items"]), 1)
        sequence = queried["items"][0]["record"]["sequence"]
        expanded = self.api("GET", f"/api/sessions/{sid}/history/{sequence}")
        self.assertEqual(expanded[0]["content"]["value"]["message"]["User"]["metadata"], {"tag": "original"})
        self.assertEqual(len(self.api("GET", f"/api/sessions/{sid}/calls")["items"]), 2)
        self.api("GET", f"/api/sessions/{sid}/generations/0/entries?limit=1")
        self.stop()
        self.start()
        self.assertEqual(self.api("GET", "/api/sessions")["items"][0]["session"]["id"], sid)
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["status"]["metadata"], {"project": "test"})
        self.assertEqual(len(self.api("GET", f"/api/sessions/{sid}/calls")["items"]), 2)

    def test_failed_outcome_remains_in_timeline_after_success_and_restart(self):
        sid = self.create(model="denied-model", stream=False)
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "fail"}, expected=202)
        state = self.wait_finished(sid)
        config = state["status"]["config"]
        config["model"] = "test"
        self.api("PATCH", f"/api/sessions/{sid}", {"config": config})
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "succeed"}, expected=202)
        self.wait_finished(sid)
        self.stop(); self.start()
        path = f"/api/sessions/{sid}/history?include_outcomes=true&limit=1&order=asc"
        records = []
        after = ""
        for _ in range(30):
            page = self.api("GET", path + after)
            records.extend(page["items"])
            if page["next"] is None: break
            after = "&after=" + str(page["next"]["after_sequence"])
        failures = [r for r in records if r["content"]["kind"] == "event" and "Failed" in r["content"]["value"].get("Finished", {})]
        self.assertEqual(len(failures), 1)
        diagnostic = failures[0]["content"]["value"]["Finished"]["Failed"]
        self.assertEqual(diagnostic["code"], "upstream.failed")
        self.assertEqual(diagnostic["details"], {"status": 404, "retry_after_ms": None})
        self.assertNotIn("model unavailable", json.dumps(failures))
        self.assertNotIn("denied-model", json.dumps(failures))
        seqs = [r["record"]["sequence"] for r in records]
        self.assertEqual(seqs, sorted(set(seqs)))
        timeline = self.api("GET", f"/api/sessions/{sid}/history")["items"]
        self.assertTrue(timeline)
        for row in timeline:
            content = row["content"]
            if content["kind"] != "message":
                self.assertEqual(content["kind"], "event")
                self.assertIn(content["value"]["Application"]["type"], {"model_instruction", "custom_instructions_changed"})

    def test_codex_naming_streams_both_modes_without_changing_history(self):
        settings = self.api("GET", "/api/config")
        settings["config"]["providers"]["codex"] = self.codex_provider()
        self.api("PUT", "/api/config", settings)
        sid = self.create(provider="codex", stream=True)
        path = f"/api/sessions/{sid}"
        entry = self.enqueue(sid)["entry"]
        before = self.api("GET", path + "/entries")
        history = self.api("GET", path + "/history")
        for mode in ({"mode": "first_message", "entry": entry}, {"mode": "context"}):
            named = self.api("POST", path + "/generate-name", mode)
            self.assertEqual(named["name"], "codex answer")
            self.assertTrue(self.upstream.requests[-1]["stream"])
            self.assertEqual(self.api("GET", path + "/entries"), before)
            self.assertEqual(self.api("GET", path + "/history"), history)

    def test_manual_naming_keeps_context_and_tool_history(self):
        sid = self.create(model="tool", shell=True)
        path = f"/api/sessions/{sid}"
        self.enqueue(sid)
        self.api("POST", path + "/run", expected=202)
        self.wait_finished(sid)
        before = self.api("GET", path + "/entries")
        history = self.api("GET", path + "/history")
        self.api("POST", path + "/generate-name", {"mode": "context"})
        sent = self.upstream.requests[-1]
        self.assertTrue(sent.get("tools"))
        self.assertEqual(sent["tool_choice"], "none")
        self.assertTrue(any(m["role"] == "tool" for m in sent["messages"]))
        self.assertIn("wish mcp", sent["messages"][0]["content"])
        self.assertIn("Generate a concise", sent["messages"][-1]["content"])
        self.assertEqual(self.api("GET", path + "/entries"), before)
        self.assertEqual(self.api("GET", path + "/history"), history)

    def test_extension_discovery_instructions_follow_effective_delivery(self):
        settings = self.api("GET", "/api/config")
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        settings["config"]["accounts"]["reader"] = {"api_key": "fixture-key"}
        settings["config"]["search"] = {"order": ["reader"], "providers": {"reader": {
            "preset": "zai_search", "credential_id": "reader", "base_url": base,
        }}}
        self.api("PUT", "/api/config", settings)
        disabled = {key: False for key in ("image_generate", "web_fetch", "web_search")}
        for shell, command, direct in ((True, True, False), (True, False, True), (True, True, True), (False, True, False), (True, False, False)):
            with self.subTest(shell=shell, command=command, direct=direct):
                result = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root),
                    "tools": {**disabled, "shell": shell, "image_generate": command, "image_generate_delivery": "command",
                        "web_search": direct, "web_search_delivery": "tool"}, "config": {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"}}}, 201)
                sid = result["session"]["id"]
                instructions = self.active_messages(sid)[0]["System"]["content"][0]["Text"]["text"]
                self.assertEqual("wish image_generate" in instructions, command and shell)
                self.assertEqual("wish <command> list" in instructions, command and shell)
                self.assertEqual("image_generate {prompt" in instructions, command and not shell)
                self.assertEqual("`extension_tools` tags: search" in instructions, direct)
                for obsolete in ("wish extension", "You are the agent", "sidebar", "Discover tool names"):
                    self.assertNotIn(obsolete, instructions)
                if shell and command and direct:
                    path = f"/api/sessions/{sid}"
                    self.api("PUT", path + "/tools", {"image_generate_delivery": "tool"})
                    self.api("POST", path + "/input", {"text": "hello"}, expected=202)
                    self.wait_finished(sid, drain_queue=True)
                    prompt = self.system_prompt(self.upstream.requests[-1])
                    self.assertIn("`extension_tools` tags: search, image", prompt)
                    self.api("POST", path + "/context/clear")
                    refreshed = json.dumps(self.active_messages(sid))
                    self.assertNotIn("wish extension", refreshed)

    def test_system_instructions_are_persisted_before_model_calls(self):
        sid = self.create(shell=True)
        path = f"/api/sessions/{sid}"
        old = next(g for g in self.api("GET", path + "/generations")["items"] if g["status"] == "Active")
        stored = self.api("GET", path + f"/generations/{old['id']}/structure")
        text = stored["items"][0]["message"]["System"]["content"][0]["Text"]["text"]
        self.assertIn("wish mcp", text)
        self.assertIn("wish session", text)
        timeline = self.api("GET", path + "/history")
        self.assertFalse(any("initial_tools" in item for item in timeline["items"]))
        self.api("POST", path + "/input", {"text": "hello"}, expected=202)
        for _ in range(200):
            if self.upstream.requests:
                break
            time.sleep(.025)
        self.wait_finished(sid)
        self.assertTrue(self.upstream.requests, self.api("GET", path)["status"])
        sent = self.upstream.requests[-1]
        self.assertEqual(sent["messages"][0]["content"], text)
        self.api("PUT", path + "/tools", {"shell": False})
        changed = next(g for g in self.api("GET", path + "/generations")["items"] if g["status"] == "Active")
        self.assertEqual(changed["id"], old["id"])
        self.api("POST", path + "/context/clear")
        changed = next(g for g in self.api("GET", path + "/generations")["items"] if g["status"] == "Active")
        self.assertNotEqual(changed["id"], old["id"])
        self.assertIn("wish mcp", json.dumps(self.api("GET", path + f"/generations/{old['id']}/structure")))
        self.assertNotIn("wish mcp", json.dumps(self.api("GET", path + f"/generations/{changed['id']}/structure")["items"]))

    def test_generation_structure_preserves_membership_and_filters_before_pagination(self):
        messages = [{("Developer" if i % 3 == 0 else "User"): {"content": [{"Text": {"text": f"# raw {i}\n**literal**"}}]}} for i in range(65)]
        sid = self.api("POST", "/api/sessions", {"provider": "mock", "cwd": str(self.root), "tools": {"shell": False}, "config": {"model": "test", "stream": False, "tools": [], "run": {"tools": "Parallel"}}, "initial_messages": messages}, 201)["session"]["id"]
        path = f"/api/sessions/{sid}"
        generations = self.api("GET", path + "/generations")["items"]
        active = next(g for g in generations if g["status"] == "Active")
        base = path + f"/generations/{active['id']}/structure"
        first = self.api("GET", base + "?limit=20")
        self.assertEqual(first["positions"], list(range(20)))
        self.assertEqual(first["count"], 67)
        ids = self.api("GET", path + f"/generations/{active['id']}/entries?limit=100")["items"]
        self.assertEqual([entry["id"] for entry in first["items"]], ids[:20])
        descending = self.api("GET", base + "?limit=20&order=desc")
        self.assertEqual(descending["positions"], list(range(66, 46, -1)))
        self.assertEqual([entry["id"] for entry in descending["items"]], ids[-20:][::-1])
        second = self.api("GET", base + f"?limit=20&order=desc&start={descending['next']}")
        self.assertEqual(second["positions"], list(range(46, 26, -1)))
        filtered = self.api("GET", base + "?limit=20&kind=Developer&origin=Imported")
        self.assertEqual(len(filtered["items"]), 20)
        self.assertGreater(filtered["positions"][-1], 20)
        self.assertEqual(filtered["items"][0]["message"]["Developer"]["content"][0]["Text"]["text"], "# raw 0\n**literal**")
        rest = self.api("GET", base + f"?limit=20&kind=Developer&origin=Imported&start={filtered['next']}")
        self.assertEqual(len(rest["items"]), 2)
        self.assertIsNone(rest["next"])
        query = base + "?limit=20&kind=Developer&origin=Imported&order=desc"
        latest = self.api("GET", query)
        earliest = self.api("GET", query + f"&start={latest['next']}")
        self.assertEqual(latest["positions"] + earliest["positions"], (filtered["positions"] + rest["positions"])[::-1])
        self.assertIsNone(earliest["next"])
        self.assertEqual(self.api("GET", base + "?origin=Input")["items"], [])
        self.api("GET", base + "?kind=invalid", expected=400)
        self.api("GET", base + "?limit=101", expected=400)
        self.api("POST", path + "/context/clear")
        sealed = self.api("GET", base)
        self.assertEqual(sealed["generation"]["status"], "Sealed")
        self.assertEqual(sealed["count"], 67)
        current = next(g for g in self.api("GET", path + "/generations")["items"] if g["status"] == "Active")
        self.assertNotEqual(current["id"], active["id"])
        self.assertEqual(self.api("GET", path + f"/generations/{current['id']}/structure")["count"], 2)
        self.assertEqual(self.upstream.requests, [])

    def test_request_instructions_are_visible_in_timeline_without_entering_context(self):
        sid = self.create(shell=True)
        path = f"/api/sessions/{sid}"
        self.api("POST", path + "/input", {"text": "hello"}, expected=202)
        for _ in range(200):
            if self.upstream.requests:
                break
            time.sleep(.025)
        self.wait_finished(sid)
        timeline = self.api("GET", path + "/history?limit=100")
        notes = [item["content"]["value"].get("Application", {}) for item in timeline["items"] if item["content"]["kind"] == "event"]
        instructions = [note for note in notes if note.get("type") == "model_instruction"]
        self.assertTrue(instructions)
        self.assertIn("shell", json.dumps(instructions))
        preview = self.api("GET", path + "/context/inspect")
        self.assertNotIn("model_instruction", json.dumps(preview["request"]["conversation"]))
        self.assertEqual(len(self.upstream.requests), 1)
        # Each run builds a new SessionModel; the observation identity belongs to the session.
        for restart in [False, True]:
            if restart:
                self.stop()
                self.start()
            self.api("POST", path + "/input", {"text": "continue"}, expected=202)
            self.wait_finished(sid)
            timeline = self.api("GET", path + "/history?limit=100")
            repeated = [item["content"]["value"].get("Application", {}) for item in timeline["items"] if item["content"]["kind"] == "event"]
            self.assertEqual([note for note in repeated if note.get("type") == "model_instruction"], instructions)

    def test_request_context_history_records_transitions_across_generations(self):
        sid = self.create(shell=True)
        path = f"/api/sessions/{sid}"

        def run():
            self.api("POST", path + "/input", {"text": "continue"}, expected=202)
            self.wait_finished(sid, drain_queue=True)

        def notes():
            page = self.api("GET", path + "/history?limit=100&order=asc")
            return [item["content"]["value"]["Application"] for item in page["items"]
                if item["content"]["kind"] == "event"
                and item["content"]["value"].get("Application", {}).get("type") == "model_instruction"]

        run()
        initial = notes()
        self.api("POST", path + "/context/clear")
        run()
        self.assertEqual(notes(), initial)  # Generation changes alone do not change instructions.
        for enabled in [False, True]:
            self.api("PUT", path + "/tools", {"shell": enabled})
            self.api("POST", path + "/context/clear")
            run()
        tools = [note for note in notes() if note["key"] == "可用工具定义"]
        self.assertEqual(len(tools), 3)
        self.assertEqual(tools[0]["instruction"], tools[2]["instruction"])
        self.assertNotEqual(tools[0]["instruction"], tools[1]["instruction"])

        def add_instruction():
            self.api("POST", path + "/messages", {"User": {
                "metadata": {"source": "wish_request_fixture", "instruction_title": "Fixture instruction"},
                "content": [{"Text": {"text": "request instruction"}}]}}, 201)
            run()

        add_instruction()
        self.api("POST", path + "/context/clear")
        run()
        self.stop()
        self.start()
        run()
        removed = [note for note in notes() if note["key"] == "Fixture instruction"]
        self.assertEqual([note["operation"] for note in removed], ["set", "remove"])
        add_instruction()
        transitions = [note for note in notes() if note["key"] == "Fixture instruction"]
        self.assertEqual([note["operation"] for note in transitions], ["set", "remove", "set"])
        self.assertEqual(transitions[0]["instruction"]["content"], transitions[2]["instruction"]["content"])

    def test_context_inspection_is_projected_and_read_only(self):
        sid = self.create(shell=True)
        path = f"/api/sessions/{sid}"
        original = self.api("GET", path + "/history")
        self.assertIn("# Wish commands", json.dumps(original))
        self.assertIn("# Wish commands", json.dumps(original))
        self.enqueue(sid)
        before = self.api("GET", path + "/history")
        preview = self.api("GET", path + "/context/inspect")
        self.assertEqual(preview["provider"], "mock")
        request = preview["request"]
        self.assertEqual(request["model"], "test")
        self.assertIn("# Wish commands", request["conversation"][0]["System"]["content"][0]["Text"]["text"])
        self.assertIn("shell", [tool["name"] for tool in request["tools"]])
        self.assertNotIn("remember alpha", json.dumps(request["conversation"]))
        self.assertEqual(before, self.api("GET", path + "/history"))
        self.assertEqual(self.upstream.requests, [])
        self.api("PUT", path + "/tools", {"shell": False})
        disabled = self.api("GET", path + "/context/inspect")["request"]
        self.assertEqual(disabled["conversation"], request["conversation"])  # Prefix stays cached until generation switch.
        self.assertNotIn("shell", [tool["name"] for tool in disabled["tools"]])
        self.assertIn("# Wish commands", json.dumps(self.api("GET", path + "/history")))
        page = self.api("POST", path + "/history/query", {"page": {"limit": 1, "order": "oldest_first", "cursor": None}})
        self.assertEqual(len(page["items"]), 1)
        seq = page["items"][0]["record"]["sequence"]
        self.assertEqual(self.api("GET", path + f"/history/{seq}")[0]["record"]["sequence"], seq)
        second = self.api("POST", path + "/history/query", {"page": {"limit": 1, "order": "oldest_first", "cursor": page["next"]}})
        self.assertGreater(second["items"][0]["record"]["sequence"], seq)

    def test_management_configuration_and_timeline(self):
        config = self.api("GET", "/api/config")
        original = json.loads(json.dumps(config))
        config["config"]["defaults"].update(provider="mock", model="test", cwd=str(self.root), stream=False)
        config["config"]["providers"]["mock"]["models"] = {"test": {"context_window_tokens": 10000}}
        config["config"]["providers"]["mock"]["display_name"] = "My provider"
        self.api("PUT", "/api/config", config)
        self.assertEqual(self.api("GET", "/api/config")["config"]["providers"]["mock"]["display_name"], "My provider")
        provider = next(p for p in self.api("GET", "/api/providers")["items"] if p["id"] == "mock")
        self.assertEqual(provider["display_name"], "My provider")
        self.api("PUT", "/api/config", original, expected=409)
        self.assertEqual(self.api("GET", "/api/defaults")["defaults"]["model"], "test")
        sid = self.create()
        self.api("PATCH", f"/api/sessions/{sid}", {"name": "searchable session", "metadata": {"tags": ["work"]}})
        self.assertEqual(len(self.api("GET", "/api/sessions?tag=work&query=searchable")["items"]), 1)
        queued = self.enqueue(sid)["entry"]
        self.api("DELETE", f"/api/sessions/{sid}/queue/{queued}", expected=204)
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["status"]["queue_count"], 0)
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "auto-run alpha"}, expected=202)
        for _ in range(200):
            state = self.api("GET", f"/api/sessions/{sid}")
            if not state["status"]["running"] and state["status"].get("last_operation"):
                break
            time.sleep(.025)
        else:
            self.fail("auto-run did not finish")
        page = self.api("GET", f"/api/sessions/{sid}/history?limit=1")
        self.assertEqual(len(page["items"]), 1)
        sequence = page["items"][0]["record"]["sequence"]
        earlier = self.api("GET", f"/api/sessions/{sid}/history?before={sequence}&limit=1")
        self.assertLess(earlier["items"][0]["record"]["sequence"], sequence)
        usage = self.api("GET", f"/api/sessions/{sid}/usage")
        self.assertEqual(usage["statistics"]["totals"]["tokens"]["input_tokens"], 12)
        clone = self.api("POST", f"/api/sessions/{sid}/fork", expected=201)["session"]["id"]
        self.assertIn("hello from upstream", json.dumps(self.api("GET", f"/api/sessions/{clone}/history")))
        self.api("POST", f"/api/sessions/{sid}/context/clear")
        self.assertIn("hello from upstream", json.dumps(self.api("GET", f"/api/sessions/{sid}/history")))
        self.api("DELETE", f"/api/sessions/{clone}", expected=204)
        self.api("GET", f"/api/sessions/{clone}", expected=404)
        self.stop()
        self.start()
        self.assertEqual(self.api("GET", "/api/defaults")["defaults"]["model"], "test")
        self.assertEqual(self.api("GET", "/api/sessions")["items"][0]["session"]["name"], "searchable session")

    def test_storage_lists_what_each_session_keeps(self):
        talked, quiet = self.create(), self.create()
        self.upload_resource(talked, b"x" * 5000)
        self.api("POST", f"/api/sessions/{talked}/input", {"text": "hello"}, expected=202)
        self.wait_finished(talked, drain_queue=True)
        found = self.api("GET", "/api/storage/sessions")
        rows = {row["id"]: row for row in found["sessions"]}
        self.assertEqual(set(rows), {talked, quiet})
        busy, idle = rows[talked], rows[quiet]
        self.assertEqual(busy["messages"], {"user": 1, "assistant": 1, "tool_calls": 0})
        self.assertEqual(idle["messages"], {"user": 0, "assistant": 0, "tool_calls": 0})
        self.assertGreaterEqual(busy["bytes"]["attachments"], 5000)
        files = [path for path in (self.root / "data/resources" / quiet).rglob("*") if path.is_file()]
        self.assertEqual(idle["bytes"]["attachments"], sum(path.stat().st_size for path in files))
        self.assertEqual(self.api("GET", f"/api/sessions/{quiet}/resources")["items"], [])
        self.assertGreater(busy["bytes"]["history"], idle["bytes"]["history"])
        for row in rows.values():
            self.assertEqual(row["bytes"]["total"], row["bytes"]["history"] + row["bytes"]["attachments"] + row["bytes"]["shell"])
        self.assertEqual(found["bytes"]["total"], sum(row["bytes"]["total"] for row in rows.values()))
        self.assertEqual(busy["model"], "test")
        self.api("DELETE", f"/api/sessions/{talked}", expected=204)
        self.assertEqual([row["id"] for row in self.api("GET", "/api/storage/sessions")["sessions"]], [quiet])

    def display_history(self, sid):
        req = self.operator_request('GET', f'/api/sessions/{sid}/history?limit=200', headers={
            'Authorization': 'Bearer test-secret', 'Accept': 'application/json; resources=status'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as response:
            return json.load(response)['items']

    def test_prune_only_shell_keeps_model_and_display_snapshot(self):
        import sqlite3
        import contextlib
        sid = self.create(model='simple-command', shell=True)
        base = f'/api/sessions/{sid}'
        def prune(**opts):
            return self.api('POST', '/api/storage/prune', {'sessions':[sid], 'scope':'shell', **opts})
        body = 'the quick brown fox jumps over the lazy dog'
        self.assertEqual(self.run_command(sid, f"printf '{body}'; exit 7"), (7,body))
        model = [m['content'] for m in self.upstream.requests[-1]['messages'] if m['role']=='tool'][-1]
        self.assertEqual(model, 'Command failed (exit code 7).\n\n'+body)
        self.assertEqual(prune(dry_run=True)['files'], 0)
        with contextlib.closing(sqlite3.connect(self.root / 'data/wish.sqlite')) as db:
            [data] = [json.loads(row[0])['message']['ToolResult']['content'] for row in db.execute(
                "SELECT value FROM wish_items WHERE instr(CAST(value AS TEXT),'text_from_model')>0")
                if 'ToolResult' in json.loads(row[0]).get('message', {})]
        self.assertEqual(data['model_text'],model)
        self.assertNotIn('text',data['output'])
        task = data['output']['execution_id']
        directory = self.root / 'data/shell' / sid / task
        self.api('POST',base+'/context/clear')
        self.assertEqual(self.run_command(sid,'printf current'),(0,'current'))
        previous = self.api('GET',base+'/history')
        for extra in ({'archive':True},{'attachments_only':True}):
            self.api('POST','/api/storage/prune',{'scope':'shell','sessions':[sid],**extra},expected=400)
        req = self.operator_request('POST','/api/storage/prune',json.dumps({'sessions':[sid],'scope':'workspace'}).encode(),{'Authorization':'Bearer test-secret','Content-Type':'application/json'})
        with self.assertRaises(urllib.error.HTTPError) as response:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5)
        self.assertEqual(response.exception.code,422)
        response.exception.close()
        self.assertEqual(prune(before=1)['files'],0)
        preview = prune(dry_run=True)
        self.assertEqual((preview['scope'],preview['messages'],preview['events'],preview['files'],preview['bytes']['total']),('shell',0,0,1,len(body)))
        self.assertTrue((directory/'output.log').is_file())
        self.assertEqual(prune(),preview)
        self.assertEqual(prune()['files'],0)
        self.assertTrue((directory/'task.json').is_file())
        self.assertFalse((directory/'output.log').exists())
        self.assertEqual(self.api('GET',base+'/history'),previous)
        self.stop(); self.start()
        [entry] = [item for item in self.display_history(sid) if item.get('output_missing')]
        content = entry['content']['value']['message']['ToolResult']['content']
        self.assertEqual(content['output']['text'],body)
        self.assertEqual(content['model_text'],model)
        result = self.api('POST',base+'/tasks',{'action':'execute','operation':{'operation':'poll','execution_id':task,'offset':0,'max_bytes':16,'wait_ms':0,'encoding':'utf8'}})
        self.assertTrue(result['output_missing'])

    def test_prune_history_then_files(self):
        sid = self.create(model='run-command',shell=True)
        base = f'/api/sessions/{sid}'
        resource = self.upload_resource(sid,b'kept for later')['id']
        self.api('POST',base+'/input',{'text':'printf sample', 'attachments':[{'kind':'file','id':resource,'name':'file.txt'}]},expected=202)
        self.wait_finished(sid,drain_queue=True)
        self.api('PATCH',base+'/resources/'+resource+'/library',{'visible':False})
        self.api('POST',base+'/context/clear')
        def prune(scope, **opts):
            return self.api('POST','/api/storage/prune',{'sessions':[sid],'scope':scope,**opts})
        result = prune('history')
        self.assertGreater(result['messages'],0)
        self.assertEqual(result['files'],0)
        self.assertEqual(prune('shell',before=1,dry_run=True)['files'],0)
        self.assertEqual(prune('shell')['files'],1)
        self.api('GET',base+'/resources/'+resource+'/meta')
        self.assertEqual(prune('attachments')['files'],1)
        self.assertEqual(prune('attachments')['files'],0)

    def test_prune_attachments_only_keeps_history_and_command_output(self):
        sid = self.create(model="run-command", shell=True)
        base = f"/api/sessions/{sid}"
        def prune(**options):
            return self.api("POST", "/api/storage/prune", {"sessions": [sid], "attachments_only": True, **options})
        def turn(text, names):
            attachments = [{"id": ids[name], "name": name, "kind": "file"} for name in names]
            self.api("POST", base + "/input", {"text": text, "attachments": attachments}, expected=202)
            self.wait_finished(sid, drain_queue=True)
        def history():
            return self.api("GET", base + "/history?limit=200&order=asc")["items"]
        ids = {name: self.upload_resource(sid, name.encode())["id"] for name in
               ("old.txt", "visible.txt", "shared.txt", "active.txt", "recent.txt")}
        turn("printf before-cut", ["old.txt", "visible.txt", "shared.txt", "active.txt"])
        time.sleep(.02)
        cut = int(time.time() * 1000)
        time.sleep(.02)
        turn("printf after-cut", ["shared.txt", "recent.txt"])
        self.api("POST", base + "/context/clear")
        turn("printf active", ["active.txt"])
        for name, resource in ids.items():
            if name != "visible.txt":
                self.api("PATCH", f"{base}/resources/{resource}/library", {"visible": False})
        shell = self.root / "data/shell" / sid
        outputs = list(shell.iterdir())
        self.assertEqual(len(outputs), 3)
        previous = history()
        self.assertIn("old.txt", json.dumps(previous))
        self.api("POST", "/api/storage/prune", {"sessions": [sid], "archive": True, "attachments_only": True}, expected=400)
        self.assertTrue(self.api("POST", "/api/storage/prune", {"dry_run": True})["supports_attachments_only"])
        preview = prune(before=cut, dry_run=True)
        self.assertEqual((preview["files"], preview["messages"], preview["events"]), (1, 0, 0))
        self.assertEqual(preview["bytes"], {"history": 0, "files": 7, "total": 7})
        self.api("GET", f"{base}/resources/{ids['old.txt']}/meta")
        self.assertEqual(prune(before=cut), preview)
        self.assertEqual(prune(before=cut)["files"], 0)
        self.assertEqual(history(), previous)
        self.assertEqual([x for row in self.display_history(sid) for x in row.get('missing_attachments',[])], [ids['old.txt']])
        self.assertCountEqual(shell.iterdir(), outputs)
        for name, resource in ids.items():
            self.api("GET", f"{base}/resources/{resource}/meta", expected=404 if name == "old.txt" else 200)
        self.assertEqual(prune(dry_run=True)["files"], 2)

    def test_prune_releases_history_the_context_no_longer_uses(self):
        sid = self.create(model="run-command", shell=True)
        def upload(data):
            return self.upload_resource(sid, data)["id"]
        def history():
            return self.api("GET", f"/api/sessions/{sid}/history?limit=200&order=asc")["items"]
        def turn(command, attachments=()):
            replies = json.dumps(history()).count("hello from upstream")
            self.api("POST", f"/api/sessions/{sid}/input", {"text": command, "attachments": list(attachments)}, expected=202)
            for _ in range(400):
                if json.dumps(history()).count("hello from upstream") > replies and not self.api("GET", f"/api/sessions/{sid}")["status"]["running"]:
                    return
                time.sleep(.025)
            self.fail(f"turn {command!r} did not finish")
        def prune(**body):
            return self.api("POST", "/api/storage/prune", {"sessions": [sid], **body})
        executions = lambda: sorted(path.name for path in (self.root / "data" / "shell" / sid).iterdir())
        draft = upload(b"uploaded but never sent")
        attached = upload(b"attached file")
        hidden = upload(b"hidden attachment")
        turn("printf first-output")
        turn("echo attached #", [{"id": attached, "kind": "file", "name": "notes.txt"}, {"id": hidden, "kind": "file", "name": "hidden.txt"}])
        self.api("PATCH", f"/api/sessions/{sid}/resources/{hidden}/library", {"visible": False})
        time.sleep(.02)
        cut = int(time.time() * 1000)
        time.sleep(.02)
        turn("printf second-output")
        self.api("POST", f"/api/sessions/{sid}/context/clear")
        turn("printf kept-output")
        self.assertEqual(len(executions()), 4)
        kept = [item["record"]["sequence"] for item in history() if "kept-output" in json.dumps(item)]

        # A dry run measures and changes nothing.
        preview = prune(before=cut, dry_run=True)
        self.assertGreaterEqual(preview["messages"], 4)
        self.assertEqual(preview["files"], 3)
        self.assertGreater(preview["bytes"]["total"], 0)
        self.assertNotIn("database", preview)
        self.assertIn("first-output", json.dumps(history()))
        self.assertEqual(len(executions()), 4)
        self.assertEqual(prune(before=0, dry_run=True)["messages"], 0)

        # Only what is older than the cut goes, and only what the context does not use.
        released = prune(before=cut)
        self.assertEqual((released["messages"], released["files"]), (preview["messages"], preview["files"]))
        self.assertIn("after", released["database"])
        text = json.dumps(history())
        self.assertNotIn("first-output", text)
        self.assertNotIn("notes.txt", text)
        self.assertIn("second-output", text)
        self.assertIn("kept-output", text)
        self.api("GET", f"/api/sessions/{sid}/resources/{hidden}/meta", expected=404)
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}/resources/{attached}/meta")["name"], "notes.txt")
        self.api("GET", f"/api/sessions/{sid}/resources/{draft}/meta")
        self.assertEqual(len(executions()), 2)

        # Without a cut everything outside the context goes; what is in it keeps its place.
        released = prune()
        self.assertGreater(released["messages"], 0)
        text = json.dumps(history())
        self.assertNotIn("second-output", text)
        self.assertEqual([item["record"]["sequence"] for item in history() if "kept-output" in json.dumps(item)], kept)
        self.assertEqual(len(executions()), 1)
        self.assertNotIn("first-output", json.dumps(history()))
        self.assertTrue(self.api("GET", f"/api/sessions/{sid}/entries?limit=200")["items"])
        self.assertEqual(prune()["messages"], 0)

        # The session carries on.
        turn("printf later-output")
        self.assertIn("later-output", json.dumps(history()))
        everyone = self.api("POST", "/api/storage/prune", {"dry_run": True})
        self.assertEqual([item["id"] for item in everyone["sessions"]], [sid])

    def test_history_unadvertised_calls_obey_permission(self):
        for enabled in (True, False):
            sid = self.create(model="history-route", shell=True)
            self.api("PUT", f"/api/sessions/{sid}/tools", {"history_search":enabled, "history_search_delivery":"command"})
            self.enqueue(sid)
            self.api("POST", f"/api/sessions/{sid}/run", expected=202)
            self.wait_finished(sid, drain_queue=True)
            results = [m["content"] for m in self.upstream.requests[-1]["messages"] if m["role"] == "tool"]
            self.assertEqual(len(results), 1)
            self.assertEqual("disabled" in results[0], not enabled)

    def test_session_tool_routes_permissions_and_timeline(self):
        sid = self.create(model="session-request", shell=False)
        path = f"/api/sessions/{sid}"
        names = lambda view: {tool["name"] for tool in view["status"]["config"]["tools"]}
        self.assertIn("session", names(self.api("PUT", path + "/tools", {"sessions_delivery":"tool"})))
        self.assertNotIn("wish session", json.dumps(self.active_messages(sid)))
        result = self.session_tool(sid, {"action":"list"})
        self.assertEqual(result["status"], "success", result)
        created = self.session_tool(sid, {"action":"create", "input":{"name":"Direct child", "shell":False, "model":"test"}})
        child = created["output"]["id"]
        self.assertEqual(created["output"]["created_by"], sid)
        env = self.api("GET", path + "/environment")
        child_alias = next(key for key,value in env.items() if value == child)
        renamed = self.session_tool(sid, {"action":"configure", "target":"$" + child_alias, "input":{"name":"Renamed"}})
        self.assertEqual(renamed["status"], "success", renamed)
        other = self.create()
        denied = self.session_tool(sid, {"action":"delete", "target":other})
        self.assertEqual(denied["status"], "failed")
        self.api("GET", f"/api/sessions/{other}")
        refused = self.session_tool(sid, {"action":"create_group", "input":{"name":"Old group", "members":[child]}})
        self.assertEqual(refused["status"], "failed")
        sent = self.session_tool(sid, {"action":"send", "target":child, "input":{"text":"Hello from direct tool"}})
        self.assertEqual(sent["status"], "success", sent)
        self.assertEqual(sent["output"]["to"]["id"], child)
        self.assertNotIn("group", sent["output"])
        self.wait_finished(child)
        self.assertEqual(self.session_tool(sid, {"action":"delete", "target":child})["status"], "success")
        self.api("GET", f"/api/sessions/{child}", expected=404)
        disabled = self.api("PUT", path + "/tools", {"sessions":False})
        self.assertNotIn("session", names(disabled))
        result = self.session_tool(sid, {"action":"list"})
        self.assertEqual(result["status"], "failed")
        self.assertIn("disabled", json.dumps(result))
        self.api("PUT", path + "/tools", {"sessions":True, "shell":True, "sessions_delivery":"command"})
        # The alternative route stays callable, like other command-backed capabilities.
        fresh = self.create(model="session-request", shell=True)
        self.assertNotIn("session", names(self.api("GET", f"/api/sessions/{fresh}")))
        self.assertEqual(self.session_tool(fresh, {"action":"list"})["status"], "success")
        self.api("PUT", f"/api/sessions/{fresh}/tools", {"sessions_delivery":"tool"})
        self.assertIn("session", names(self.api("GET", f"/api/sessions/{fresh}")))
        malformed = self.session_tool(fresh, {"action":"send"})
        self.assertEqual(malformed["status"], "failed")
        self.assertIn("Example", json.dumps(malformed))
        self.assertEqual(self.session_tool(sid, {"action":"list"})["status"], "success")
        self.stop(); self.start()
        self.assertEqual(self.api("GET", path)["session"]["tools"]["sessions_delivery"], "command")

    def test_session_commands_have_paired_durable_timeline_events(self):
        sid = self.create(model="simple-command", shell=True)
        path = f"/api/sessions/{sid}"
        self.assertNotIn("session", {t["name"] for t in self.api("GET",path)["status"]["config"]["tools"]})
        for command in ["wish session list", "wish session show missing-session"]:
            self.run_command(sid, command)
        self.api("PUT", path + "/tools", {"sessions":False})
        self.assertNotEqual(self.run_command(sid, "wish session list")[0], 0)
        self.stop(); self.start()
        events = self.application_events(sid)
        calls = [e for e in events if e.get("type") == "command_tool_use"]
        results = [e for e in events if e.get("type") == "command_tool_result"]
        self.assertEqual(len(calls), 3)
        self.assertEqual(results, [])
        self.assertTrue(all(e["name"] == "session" and "call_id" not in e for e in calls))
        # Observations are not synthetic messages sent back to the model.
        self.assertNotIn("command_tool_use", json.dumps(self.active_messages(sid)))

    def test_history_cursor_excludes_later_compactions(self):
        config = {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"},
                  "compaction": {"trigger_tokens": 1000, "target_tokens": 500, "segment_tokens": 100}}
        target = self.api("POST", "/api/sessions", {
            "provider": "responses", "cwd": str(self.root), "config": config,
        }, 201)["session"]["id"]
        path = f"/api/sessions/{target}"
        self.enqueue(target)
        self.api("POST", path + "/run", expected=202)
        self.wait_finished(target)
        sid = self.create(model="simple-command", shell=True)

        def query(**kwargs):
            args = {"session": target, "filter": {}, "limit": 1, **kwargs}
            code, text = self.run_command(sid, "wish history query --json " + shlex.quote(json.dumps(args)))
            self.assertEqual(code, 0, text)
            return json.loads(text)

        first = query(anchor="start")
        self.assertIsNotNone(first["next"])
        self.api("POST", path + "/compact", expected=202)
        self.wait_finished(target)
        fresh = query()
        self.assertGreaterEqual(fresh["compaction_seq"], first["end_seq"])
        second = query(cursor=first["next"])
        self.assertEqual(second["items"][0][0], first["items"][0][0] + 1)
        for key in ("end_seq", "compactions", "compaction_seq"):
            self.assertEqual(second[key], first[key], key)

    def test_history_rejects_contradictory_order_and_direction(self):
        sid = self.create(model="simple-command", shell=True)
        for flags in ("--order oldest_first --before", "--order newest_first --after"):
            code, text = self.run_command(sid, "wish history query " + flags)
            self.assertNotEqual(code, 0, text)
            self.assertIn("direction", text)

    def test_history_delivery_modes_and_disable(self):
        sid = self.create(model="simple-command", shell=True)
        path = f"/api/sessions/{sid}"
        names = lambda view: {tool["name"] for tool in view["status"]["config"]["tools"]}
        history_tools = {"history_read", "history_query"}
        initial = self.api("GET", path)
        self.assertEqual(initial["session"]["tools"]["history_search_delivery"], "command")
        self.assertFalse(names(initial) & history_tools)
        self.assertNotIn("history_search", names(initial))
        code, text = self.run_command(sid, "wish history search alpha")
        self.assertNotEqual(code, 0)
        code, text = self.run_command(sid, "wish history query --json '{\"limit\":1}'")
        self.assertEqual(code, 0, text)
        page = json.loads(text)
        self.assertEqual(page["columns"], ["seq", "gen", "at", "type", "preview"])
        self.assertEqual(page["next"]["after_sequence"], page["items"][0][0])
        self.assertEqual(page["anchor_seq"], page["end_seq"])
        code, text = self.run_command(sid, "wish history read 0")
        self.assertEqual(code, 0, text)
        self.assertEqual(json.loads(text)["items"][0]["seq"], 0)
        prefix = self.api("GET", path + "/context/inspect")["request"]["conversation"][0]
        direct = self.api("PUT", path + "/tools", {"history_search_delivery":"tool"})
        self.assertTrue(history_tools <= names(direct))
        command = self.api("PUT", path + "/tools", {"history_search_delivery":"command"})
        self.assertTrue(history_tools <= names(command), "keep advertised tools for the active prefix")
        self.assertEqual(self.api("GET", path + "/context/inspect")["request"]["conversation"][0], prefix)
        disabled = self.api("PUT", path + "/tools", {"history_search":False})
        self.assertFalse(names(disabled) & history_tools)
        code, text = self.run_command(sid, "wish history query")
        self.assertNotEqual(code, 0)
        self.assertIn("disabled", text)
        config = self.api("GET", "/api/config")
        config["config"]["defaults"]["tools"]["history_search"] = False
        self.api("PUT", "/api/config", config)
        restored = self.api("PUT", path + "/tools", {"history_search":True, "shell":False, "history_search_delivery":"tool"})
        self.assertTrue(history_tools <= names(restored), "explicit direct delivery works without a shell")
        newer = self.create()
        self.assertFalse(self.api("GET", f"/api/sessions/{newer}")["session"]["tools"]["history_search"])
        self.assertTrue(self.api("GET", path)["session"]["tools"]["history_search"])
        history = json.dumps(self.api("GET", path + "/history?limit=1000"))
        self.assertIn("command_tool_use", history)
        self.assertIn("history_query", history)
        self.assertIn("Tool availability changed", history)
        self.stop(); self.start()
        self.assertTrue(history_tools <= names(self.api("GET", path)))

    def test_command_question_timeout_accepts_only_the_recorded_form_id(self):
        sid = self.create(model="simple-command", shell=True)
        url = f"/api/sessions/{sid}"
        form = {"questions":[{"type":"choice", "question":"Where?", "options":["Here", "There"]}], "timeout_seconds":1}
        self.api("POST", url+"/input", {"text":"wish ask_user --json "+shlex.quote(json.dumps(form))}, expected=202)
        done = self.wait_finished(sid, drain_queue=True)
        [pending] = done["status"]["pending_questions"]
        self.assertTrue(pending["timed_out"])
        events = self.application_events(sid)
        [question] = [e for e in events if e.get("name") == "ask_user"]
        [decision] = [e for e in events if e.get("type") == "command_question_finished"]
        key = question["question_id"]
        self.assertEqual((key,decision["question_id"],decision["status"]), (pending["call_id"],key,"timed_out"))
        stale = self.api("POST", url+"/answer", {"call_id":"cmd-123", "skip":True}, 404)
        self.assertEqual(stale["error"]["code"], "question.closed")
        result = self.api("POST", url+"/answer", {"call_id":key, "answers":[{"selected":["Here"]}]})
        self.assertEqual(result, {"delivered":"later"})
        self.assertEqual(self.wait_finished(sid, drain_queue=True)["status"]["pending_questions"], [])
        self.api("POST", url+"/answer", {"call_id":key,"skip":True}, 404)

    def test_command_capabilities_and_timeline_observations(self):
        settings = self.api("GET", "/api/config")
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        settings["config"]["accounts"]["reader"] = {"api_key": "reader-secret"}
        settings["config"]["fetch"] = {"order": ["reader"], "providers": {"reader": {"preset": "deepseek_fetch", "credential_id": "reader", "base_url": base}}}
        settings["config"]["search"] = {"order": ["reader"], "providers": {"reader": {"preset": "zai_search", "credential_id": "reader", "base_url": base}}}
        self.api("PUT", "/api/config", settings)
        sid = self.create(model="simple-command", shell=True)
        switches = {"web_fetch": True, "web_search": True, "ask_user": True,
                    "web_fetch_delivery":"command", "web_search_delivery":"command", "ask_user_delivery":"command", "task_delivery":"tool"}
        view = self.api("PUT", f"/api/sessions/{sid}/tools", switches)
        names = {tool["name"] for tool in view["status"]["config"]["tools"]}
        self.assertIn("task", names)
        self.assertFalse(names & {"web_fetch", "web_search"})
        self.assertNotIn("ask_user", names)  # New sessions default to command delivery.
        self.api("PUT", f"/api/sessions/{sid}/tools", {"web_fetch_delivery":"tool", "web_search_delivery":"tool", "ask_user_delivery":"tool"})
        code, text = self.run_command(sid, "wish web_fetch call deepseek_fetch --json " + shlex.quote(json.dumps({"url":"https://example.com/page"})) + " | python3 -c "+shlex.quote("import json,sys; print(json.load(sys.stdin)['title'])"))
        self.assertEqual(code, 0, text)
        self.assertEqual(text.strip(), "Reader fixture")
        code, text = self.run_command(sid, "wish web_fetch call deepseek_fetch --json " + shlex.quote(json.dumps({"url":"https://example.com/page"})))
        self.assertEqual(code, 0, text)
        page = json.loads(text)
        self.assertEqual(page["title"], "Reader fixture")
        self.assertEqual(page["url"], "https://example.com/page")
        self.assertTrue(page["content"])
        code, text = self.run_command(sid, "wish web_search call zai_search --json " + shlex.quote(json.dumps({"query":"fixture"})))
        self.assertEqual(code, 0, text)
        self.assertIn("https://example.com/zai", text)
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "wish ask_user --json " + shlex.quote(json.dumps({"questions":[{"type":"text","question":"Which name?"}]}))}, expected=202)
        [form] = self.wait_question(sid)
        self.api("POST", f"/api/sessions/{sid}/answer", {"call_id":form["call_id"], "answers":[{"text":"Chosen"}]})
        self.wait_finished(sid, drain_queue=True)
        history = self.api("GET", f"/api/sessions/{sid}/history?limit=1000")["items"]
        observations = [item["content"]["value"].get("Application", {}) for item in history if item["content"]["kind"] == "event"]
        uses = [item for item in observations if item.get("type") == "command_tool_use"]
        results = [item for item in observations if item.get("type") == "command_tool_result"]
        self.assertEqual({item["name"] for item in uses}, {"deepseek_fetch", "zai_search", "ask_user"})
        self.assertEqual(results, [])
        self.assertTrue(all("call_id" not in item for item in uses))
        [question] = [item for item in uses if item["name"] == "ask_user"]
        self.assertEqual(question["question_id"], form["call_id"])
        self.assertFalse(any("question_id" in item for item in uses if item["name"] != "ask_user"))
        [decision] = [item for item in observations if item.get("type") == "command_question_finished"]
        self.assertEqual((decision["question_id"],decision["status"]), (form["call_id"],"answered"))
        self.assertEqual(decision["answers"][0]["text"], "Chosen")
        # Disabling shell restores direct tools, so command-only configuration never strands them.
        view = self.api("PUT", f"/api/sessions/{sid}/tools", {"shell":False})
        self.assertTrue({"extension_tools","ask_user"} <= {tool["name"] for tool in view["status"]["config"]["tools"]})

    def test_environment_changes_preserve_prefix_until_generation_switch(self):
        sid = self.create(model="simple-command", shell=True)
        def active():
            return next(g for g in self.api("GET",f"/api/sessions/{sid}/generations")["items"] if g["status"]=="Active")
        def environment(messages):
            return next(message["System"] for message in messages if message.get("System",{}).get("metadata",{}).get("source")=="wish_environment")
        initial = environment(self.active_messages(sid))
        generation = active()["id"]
        self.assertIn(str(self.root),json.dumps(initial))
        self.assertIn("Shell type",json.dumps(initial))
        new = self.root / "new-working-directory"
        new.mkdir()
        self.api("PUT",f"/api/sessions/{sid}/cwd",{"cwd":str(new)})
        self.api("PUT",f"/api/sessions/{sid}/shell",{"program":"/bin/sh","args":["-e","-c"]})
        code,text=self.run_command(sid,"pwd")
        self.assertEqual((code,text.strip()),(0,str(new)))
        self.assertEqual(active()["id"],generation)
        self.assertEqual(environment(self.active_messages(sid)),initial)
        self.assertIn("Execution environment changed",json.dumps(self.active_messages(sid)))
        self.stop();self.start()
        self.assertEqual(environment(self.active_messages(sid)),initial)
        self.api("POST",f"/api/sessions/{sid}/context/clear")
        self.assertNotEqual(active()["id"],generation)
        latest=environment(self.active_messages(sid))
        self.assertIn(str(new),json.dumps(latest))
        self.assertIn('"-e"',latest["content"][0]["Text"]["text"])
        self.assertNotIn("Execution environment changed",json.dumps(self.active_messages(sid)))
        old_ids=self.api("GET",f"/api/sessions/{sid}/generations/{generation}/entries")["items"]
        entries=self.api("GET",f"/api/sessions/{sid}/entries")["items"]
        self.assertEqual(environment([entries[index]["message"] for index in old_ids]),initial)
        self.api("PUT",f"/api/sessions/{sid}/cwd",{"cwd":str(new / 'missing')},expected=400)
        self.assertEqual(self.api("GET",f"/api/sessions/{sid}")["session"]["cwd"],str(new))

    def test_command_help_and_concise_initial_instructions(self):
        for command in ("task", "web_search", "web_fetch", "image_generate", "ask_user", "mcp", "skill", "session"):
            result = subprocess.run([str(self.binary), command, "--help"], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("example", result.stdout.lower())
        sid = self.create(shell=True)
        prompt = json.dumps(self.active_messages(sid))
        self.assertIn("wish task", prompt)
        self.assertIn("--help", prompt)
        self.assertNotIn("wish task start", prompt)
        self.assertNotIn("wish mcp describe", prompt)
        self.assertNotIn("wish session create", prompt)

    def test_legacy_session_with_retired_history_search_tool_opens_and_lists_tasks(self):
        import contextlib
        import sqlite3

        sid = self.create(model="test", shell=True)
        self.api("PUT", f"/api/sessions/{sid}/tools", {"history_search_delivery": "tool"})
        self.stop()

        database = self.root / "data" / "wish.sqlite"
        retired = {
            "name": "history_search",
            "description": "Retired full-text history search tool",
            "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}},
        }
        with contextlib.closing(sqlite3.connect(database)) as db:
            rows = db.execute(
                "SELECT i.list, i.position, i.value FROM wish_items i "
                "JOIN wish_list_keys k ON k.id = i.list WHERE k.name LIKE '%/generations'"
            ).fetchall()
            self.assertGreater(len(rows), 0)
            for list_name, pos, raw in rows:
                gen = json.loads(raw)
                gen["config"]["tools"].append(retired)
                db.execute(
                    "UPDATE wish_items SET value=? WHERE list=? AND position=?",
                    (json.dumps(gen).encode(), list_name, pos),
                )
            db.commit()

        self.start()
        view = self.api("GET", f"/api/sessions/{sid}")
        tool_names = {tool["name"] for tool in view["status"]["config"]["tools"]}
        self.assertNotIn("history_search", tool_names)
        self.assertIn("history_read", tool_names)
        self.assertIn("history_query", tool_names)
        tasks = self.api("GET", f"/api/sessions/{sid}/tasks")
        self.assertIn("tasks", tasks)
