import http.client
import json
import sqlite3
import time

from wish_test.server import ServerTestCase, paired_operator

class CompactionTests(ServerTestCase):
    def test_codex_refuses_buffered_upstream_compaction(self):
        settings = self.api("GET", "/api/config")
        codex = {**settings["config"]["providers"]["responses"], "protocol": "codex_responses", "token_count": None}
        settings["config"]["providers"]["codex"] = {**codex, "compaction": "openai_responses"}
        refused = self.api("PUT", "/api/config", settings, expected=501)
        self.assertEqual(refused["error"]["details"]["Unsupported"]["feature"], "upstream compaction")
        settings["config"]["providers"]["codex"] = {**codex, "compaction": "openai_responses_streamed"}
        self.api("PUT", "/api/config", settings)

    def test_standby_summary_belongs_to_its_own_call(self):
        sid = self.api("POST", "/api/sessions", {
            "provider": "mock", "cwd": str(self.root),
            "config": {"model": "test", "stream": True, "tools": [], "run": {"tools": "Serial"},
                       "compaction": {"trigger_tokens": 100000, "target_tokens": 50000, "segment_tokens": 1}},
        }, 201)["session"]["id"]
        for text in ["prepare enough history for standby", "close the first unit", "continue after the first boundary"]:
            self.api("POST", f"/api/sessions/{sid}/messages", {"User": {"content": [{"Text": {"text": text}}]}}, 201)
            self.api("POST", f"/api/sessions/{sid}/run", expected=202)
            self.assertEqual(self.wait_finished(sid)["status"]["last_operation"]["outcome"], "Completed")
        calls = self.api("GET", f"/api/sessions/{sid}/calls")["items"]
        summary_calls = [call["id"] for call in calls if call["purpose"] == "CompactionSummary"]
        self.assertEqual(len(summary_calls), 1)
        # A third turn can summarize what the second conversation call had already seen.
        observed_turn = [call for call in calls if call["purpose"] == "Conversation"][-2]
        summary_call = next(call for call in calls if call["purpose"] == "CompactionSummary")
        self.assertGreater(summary_call["input_entry_count"], 0)
        self.assertEqual(summary_call["input_entry_count"], observed_turn["input_entry_count"])
        summaries = [entry for entry in self.api("GET", f"/api/sessions/{sid}/entries")["items"]
                     if entry["origin"] == "Summary"]
        self.assertEqual([entry["model_call_id"] for entry in summaries], summary_calls)
        events = self.api("POST", f"/api/sessions/{sid}/history/query", {
            "filter": {"kind": "event", "event_types": ["CompactionSummary"]}})["items"]
        self.assertEqual([event["record"]["model_call_id"] for event in events], summary_calls)
        timeline = self.api("GET", f"/api/sessions/{sid}/history?limit=100")["items"]
        summary_events = [item for item in timeline
                          if "CompactionSummary" in item["content"]["value"]]
        self.assertEqual([item["record"]["sequence"] for item in summary_events],
                         [item["record"]["sequence"] for item in events])
        self.assertTrue(summary_events[0]["content"]["value"]["CompactionSummary"]["content"])
        self.stop()
        self.start()
        restored = self.api("GET", f"/api/sessions/{sid}/history?limit=100")["items"]
        self.assertEqual([item for item in restored if "CompactionSummary" in item["content"]["value"]],
                         summary_events)

    def test_input_queued_during_standby_summary_runs_at_once(self):
        self.upstream.hold_standby_summary = True
        sid = self.api("POST", "/api/sessions", {
            "provider": "mock", "cwd": str(self.root), "metadata": {},
            "config": {"model": "test", "stream": True, "tools": [], "run": {"tools": "Serial"},
                       "compaction": {"trigger_tokens": 100000, "target_tokens": 50000,
                                      "segment_tokens": 1}},
        }, 201)["session"]["id"]
        def send(text):
            self.api("POST", f"/api/sessions/{sid}/messages",
                     {"User": {"content": [{"Text": {"text": text}}]}}, 201)
        send("prepare enough history for standby")
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertEqual(self.wait_finished(sid)["status"]["phase"], "Idle")
        # Only the previous call's observed input is eligible; close a user/assistant pair first.
        send("establish a complete replay unit")
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.wait_finished(sid)
        send("continue after the first boundary")
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertTrue(self.upstream.standby_summary_started.wait(10))
        def answered(text):
            return any(text in json.dumps(request.get("messages", [])[-1:])
                       for request in self.upstream.requests)
        for _ in range(200):
            if self.api("GET", f"/api/sessions/{sid}")["status"]["phase"] == "Idle":
                break
            time.sleep(.025)
        else:
            self.fail("foreground turn did not finish while its summary was held")
        status = self.api("GET", f"/api/sessions/{sid}")["status"]
        self.assertTrue(status["running"])
        err = self.api("DELETE", f"/api/sessions/{sid}", expected=409)["error"]
        self.assertEqual(err["details"]["busy"], [{"kind":"run","id":sid,"label":"StandbyPreparing"}])
        started = status["running_since"]
        self.assertLessEqual(abs(started - time.time() * 1000), 30_000)
        # Input sent while the summary is still held is answered at once, beside the summary.
        send("third message during the summary")
        for _ in range(200):
            if answered("third message during the summary"):
                break
            time.sleep(.025)
        else:
            self.fail("queued input waited for the standby summary")
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["status"]["running_since"], started)
        self.assertEqual(self.api("GET", "/api/sessions")["items"][0]["status"]["running_since"], started)
        self.assertFalse(self.upstream.standby_summary_release.is_set())
        self.upstream.standby_summary_release.set()
        outcome = self.wait_finished(sid)
        self.assertEqual(outcome["status"]["phase"], "Idle")
        self.assertIsNone(outcome["status"].get("running_since"))
        self.assertEqual(outcome["status"]["last_operation"]["outcome"], "Completed")
        # The summary ran once and was committed; nothing was interrupted or redone.
        self.assertEqual(self.upstream.standby_summary_requests, 1)
        events = self.api("POST", f"/api/sessions/{sid}/history/query", {
            "filter": {"kind": "event",
                       "event_types": ["CompactionSummaryStarted", "CompactionSummary", "Finished"]},
            "page": {"limit": 100, "order": "oldest_first"},
        })["items"]
        kinds = [item["event_type"] for item in events]
        self.assertEqual(kinds.count("CompactionSummaryStarted"), 1)
        self.assertEqual(kinds.count("CompactionSummary"), 1)
        finished = [self.api("GET", f"/api/sessions/{sid}/history/{item['record']['sequence']}")
                    for item in events if item["event_type"] == "Finished"]
        self.assertNotIn("Interrupted", json.dumps(finished))

    def test_interrupt_while_awaiting_a_standby_summary_reaches_live_clients(self):
        self.upstream.hold_standby_summary = True
        sid = self.api("POST", "/api/sessions", {
            "provider": "mock", "cwd": str(self.root), "metadata": {},
            "config": {"model": "growing-context", "stream": False, "tools": [], "run": {"tools": "Serial"},
                       "compaction": {"trigger_tokens": 30, "target_tokens": 20, "segment_tokens": 1}},
        }, 201)["session"]["id"]
        def send(text):
            return self.api("POST", f"/api/sessions/{sid}/messages",
                     {"User": {"content": [{"Text": {"text": text}}]}}, 201)
        def answered():
            return sum(r.get("model") == "growing-context"
                       and "Produce compact replacement context" not in json.dumps(r)
                       for r in self.upstream.requests)
        send("prepare enough history for standby")
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertEqual(self.wait_finished(sid)["status"]["phase"], "Idle")
        # Finishing the third answer must not start a usage cutover without more input.
        send("continue after the first boundary")
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.wait_finished(sid)
        send("third message during the summary")
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertTrue(self.upstream.standby_summary_started.wait(10))
        for _ in range(200):
            if answered() == 3 and self.api("GET", f"/api/sessions/{sid}")["status"]["phase"] == "Idle":
                break
            time.sleep(.025)
        else:
            self.fail("foreground answer did not finish independently of the summary")
        # A fourth message now requires the cutover. Interrupting *this* foreground work must
        # publish Interrupted, unlike cancelling just the speculative summary after finish.
        fourth = send("start a fourth turn")["entry"]
        for _ in range(200):
            if self.api("GET", f"/api/sessions/{sid}")["status"]["phase"] == "Ready":
                break
            time.sleep(.025)
        else:
            self.fail("cutover did not wait for the in-flight summary")
        stream = self.sse(f"/api/sessions/{sid}/events")
        self.next_frame(stream, "snapshot")
        # Do not let the scheduler restart on this unconsumed input after the interrupt.
        self.api("DELETE", f"/api/sessions/{sid}/queue/{fourth}", expected=204)
        self.assertTrue(self.api("POST", f"/api/sessions/{sid}/interrupt")["requested"])
        events, outcome = self.events_until_finished(stream)
        self.assertEqual(outcome, "Interrupted")
        # The run's ending reaches live clients as it is recorded, not only on the next read.
        self.assertIn({"Finished": "Interrupted"}, events)
        self.assertEqual(self.wait_finished(sid)["status"]["phase"], "Suspended")

    def test_cancelling_standby_after_finish_does_not_finish_the_conversation_twice(self):
        self.upstream.hold_standby_summary = True
        self.addCleanup(self.upstream.standby_summary_release.set)
        sid = self.create(stream=True)
        config = self.api('GET', f'/api/sessions/{sid}')['status']['config']
        config['compaction'] = {'trigger_tokens':100000,'target_tokens':50000,'segment_tokens':1}
        self.api('PATCH', f'/api/sessions/{sid}', {'config': config})
        self.api('POST', f'/api/sessions/{sid}/input', {'text':'first message'}, expected=202)
        self.wait_finished(sid)
        self.api('POST', f'/api/sessions/{sid}/input', {'text':'second message'}, expected=202)
        self.wait_finished(sid)
        self.api('POST', f'/api/sessions/{sid}/input', {'text':'third message'}, expected=202)
        self.assertTrue(self.upstream.standby_summary_started.wait(10))
        for _ in range(200):
            if self.api('GET', f'/api/sessions/{sid}')['status']['phase'] == 'Idle': break
            time.sleep(.025)
        else: self.fail('foreground did not finish')
        def endings():
            return self.api('POST', f'/api/sessions/{sid}/history/query', {'filter':{'event_types':['Finished']}})['items']
        before = endings()
        self.assertTrue(before)
        self.assertTrue(self.api('POST', f'/api/sessions/{sid}/interrupt')['requested'])
        status = self.wait_finished(sid)['status']
        self.assertEqual((status['phase'], status['last_operation']['outcome']), ('Idle','Completed'))
        self.assertEqual(endings(), before)

    def test_failed_standby_summary_is_streamed_and_does_not_suspend_session(self):
        self.upstream.fail_standby_summary = True
        created = self.api("POST", "/api/sessions", {
            "provider": "mock", "cwd": str(self.root), "metadata": {},
            "config": {"model": "test", "stream": True, "tools": [],
                       "run": {"tools": "Serial"},
                       "compaction": {"trigger_tokens": 100000, "target_tokens": 50000,
                                      "segment_tokens": 1}},
        }, 201)
        sid = created["session"]["id"]
        self.api("POST", f"/api/sessions/{sid}/messages", {
            "User": {"content": [{"Text": {"text": "prepare enough history for standby"}}]}
        }, 201)
        # Only the previous call's observed input is eligible, not its output.
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertEqual(self.wait_finished(sid)["status"]["phase"], "Idle")
        self.api("POST", f"/api/sessions/{sid}/messages", {
            "User": {"content": [{"Text": {"text": "close the first unit"}}]}
        }, 201)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertEqual(self.wait_finished(sid)["status"]["phase"], "Idle")
        self.api("POST", f"/api/sessions/{sid}/messages", {
            "User": {"content": [{"Text": {"text": "continue after the first boundary"}}]}
        }, 201)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        # Model calls now allow five retries with 75–90 seconds of total backoff.
        outcome = self.wait_finished(sid, timeout=120)

        # The foreground answer completed; speculative maintenance may fail without changing that.
        self.assertEqual(outcome["status"]["phase"], "Idle")
        self.assertEqual(outcome["status"]["last_operation"]["outcome"], "Completed")
        self.assertFalse(outcome["status"]["standby_preparing"])

        summary_requests = [request for request in self.upstream.requests
                            if "Produce compact replacement context for one span" in json.dumps(request.get("messages", []))]
        # One logical standby call is retried by the model caller after HTTP 500 responses.
        self.assertGreaterEqual(len(summary_requests), 1)
        self.assertTrue(all(request["stream"] is True for request in summary_requests))
        # The summary repeats the latest completed conversation call's prompt, tools included, and
        # appends its instruction, but disables new tools while retaining the replay schemas.
        source = [request for request in self.upstream.requests
                  if request not in summary_requests and request.get("model") == "test"][-2]
        self.assertTrue(source.get("tools"))
        for request in summary_requests:
            self.assertEqual(request["messages"][:-1], source["messages"])
            self.assertEqual(request.get("tools"), source.get("tools"))
            self.assertEqual(request.get("tool_choice"), "none")
            self.assertIn("prepare enough history for standby", request["messages"][-1]["content"])
        failures = self.api("POST", f"/api/sessions/{sid}/history/query", {
            "filter": {"kind": "event", "event_types": ["CompactionSummaryFailed"]},
            "page": {"limit": 100, "order": "oldest_first"},
        })["items"]
        self.assertEqual(len(failures), 1)
        failure = self.api("GET", f"/api/sessions/{sid}/history/{failures[0]['record']['sequence']}")
        self.assertIn("standby summary failure fixture", json.dumps(failure))

    def test_count_and_upstream_compaction(self):
        request = {"model": "test", "stream": False, "tools": [], "conversation": [{"User": {"content": [{"Text": {"text": "alpha"}}]}}]}
        self.assertEqual(self.api("POST", "/api/providers/responses/count-tokens", request)["input_tokens"], 17)
        error = self.api("POST", "/api/providers/mock/count-tokens", request, expected=501)
        self.assertIn("Unsupported", error["error"]["details"])
        result = self.api("POST", "/api/providers/responses/compact", {"model": "test", "conversation": request["conversation"]})
        self.assertEqual(result["conversation"][0]["UpstreamCompaction"]["encrypted_content"], "opaque-context")
        config = {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"},
                  "compaction": {"trigger_tokens": 1000, "target_tokens": 500, "segment_tokens": 100}}
        sid = self.api("POST", "/api/sessions", {"provider": "responses", "cwd": str(self.root), "config": config}, 201)["session"]["id"]
        self.api("POST", f"/api/sessions/{sid}/messages", {"System": {"content": [{"Text": {"text": "fixed instructions"}}]}}, 201)
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.wait_finished(sid)
        self.api("POST", f"/api/sessions/{sid}/compact", expected=202)
        outcome = self.wait_finished(sid)
        self.assertEqual(outcome["status"]["last_operation"]["outcome"], "Completed")
        generations = self.api("GET", f"/api/sessions/{sid}/generations")["items"]
        active = next(g for g in generations if g["status"] == "Active")
        ids = self.api("GET", f"/api/sessions/{sid}/generations/{active['id']}/entries")["items"]
        entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        self.assertEqual([next(iter(entries[i]["message"])) for i in ids], ["System", "System", "System", "UpstreamCompaction", "Developer"])
        notice = entries[ids[-1]]["message"]["Developer"]
        self.assertFalse(notice["fixed"])
        self.assertEqual(notice["metadata"]["source"], "wish_compaction_continuation")
        self.assertIn("NOT a newly submitted message", json.dumps(notice["content"]))
        original_users = [entry for entry in entries if "User" in entry["message"]]
        self.assertTrue(original_users, "original user history must remain intact")
        self.assertEqual(notice["metadata"]["last_user_message"],
                         original_users[-1]["message"]["User"]["content"][0]["Text"]["text"])

    def test_upstream_compaction_handoff_to_non_responses_provider(self):
        sid, config = self.upstream_compacted_session()
        self.assertTrue(any("UpstreamCompaction" in message for message in self.active_messages(sid)))
        next_config = dict(config, model="handoff-new")
        staged = self.api("PATCH", f"/api/sessions/{sid}", {"provider": "mock", "config": next_config})
        self.assertTrue(staged["status"]["selection_pending"])
        self.stop()
        self.start()
        self.assertTrue(self.api("GET", f"/api/sessions/{sid}")["status"]["selection_pending"])
        with sqlite3.connect(self.root / "data" / "management.sqlite") as db:
            saved = json.loads(db.execute("SELECT record FROM sessions WHERE id=?", (sid,)).fetchone()[0])
        self.assertEqual(saved["session"]["provider"], "responses")
        listed = next(item for item in self.api("GET", "/api/sessions")["items"]
                      if item["session"]["id"] == sid)
        self.assertEqual(listed["session"]["provider"], "mock")
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        outcome = self.wait_finished(sid)
        self.assertEqual(outcome["status"]["last_operation"]["outcome"], "Completed")
        self.assertEqual(len(self.upstream.handoff_requests), 1)
        handoff_request = self.upstream.handoff_requests[0]
        self.assertTrue(handoff_request["stream"])
        self.assertEqual(handoff_request["max_output_tokens"], 8192)
        self.assertIn("opaque-context", json.dumps(handoff_request))

        # The encrypted item stays in place and carries the handoff for other providers.
        messages = self.active_messages(sid)
        self.assertEqual([next(iter(message)) for message in messages[:5]],
                         ["System", "System", "Developer", "UpstreamCompaction", "Developer"])
        self.assertTrue(messages[2]["Developer"]["fixed"])
        item = messages[3]["UpstreamCompaction"]
        self.assertEqual(item["encrypted_content"], "opaque-context")
        self.assertEqual(item["metadata"]["provider"], "responses")
        self.assertTrue(item["metadata"]["handoff"]["translated"])
        self.assertIn("Handoff: the earlier goal", json.dumps(item["metadata"]["handoff"]["content"]))
        self.assertIn("remember alpha", json.dumps(messages[4]))
        # Like a summary, the handoff is context, not conversation history.
        self.assertNotIn("earlier goal", json.dumps(self.api("GET", f"/api/sessions/{sid}/history?limit=1000")))
        new_requests = [request for request in self.upstream.requests if request.get("model") == "handoff-new"]
        self.assertGreaterEqual(len(new_requests), 1)
        self.assertIn("Handoff: the earlier goal", json.dumps(new_requests[0]))
        self.assertNotIn("opaque-context", json.dumps(new_requests[0]))
        calls = self.api("GET", f"/api/sessions/{sid}/calls")["items"]
        self.assertTrue(any(call["purpose"] == "CompactionTranslation" and call["model"] == "test"
                            and call["stream"] is True
                            for call in calls))
        # The handoff generation has to have a completed call before standby is eligible.
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertEqual(self.wait_finished(sid)["status"]["last_operation"]["outcome"], "Completed")
        generations = self.api("GET", f"/api/sessions/{sid}/generations")["items"]
        standby = next(g for g in generations if g["status"] == "Standby")
        ids = self.api("GET", f"/api/sessions/{sid}/generations/{standby['id']}/entries")["items"]
        entries = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        self.assertTrue(any("User" in entries[index]["message"]
                            and "retained partial" in json.dumps(entries[index]["message"])
                            for index in ids))
        # Local compaction keeps the item with the fixed prefix instead of summarizing it.
        self.assertTrue(any("UpstreamCompaction" in entries[index]["message"] for index in ids))
        # A fork keeps the item as context too: in its context, not in its history.
        clone = self.api("POST", f"/api/sessions/{sid}/fork", expected=201)["session"]["id"]
        cloned = self.active_messages(clone)
        self.assertTrue(any("UpstreamCompaction" in message
                            and message["UpstreamCompaction"]["metadata"]["handoff"]["translated"]
                            for message in cloned))
        clone_history = json.dumps(self.api("GET", f"/api/sessions/{clone}/history?limit=100"))
        self.assertNotIn("UpstreamCompaction", clone_history)
        self.assertNotIn("earlier goal", clone_history)
        self.assertIn("remember alpha", clone_history)
        self.api("DELETE", f"/api/sessions/{clone}", expected=204)

        # Switching back to the provider that made the item resumes from the encrypted history.
        self.api("PATCH", f"/api/sessions/{sid}", {"provider": "responses",
                                                   "config": dict(config, model="back-again")})
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertEqual(self.wait_finished(sid)["status"]["last_operation"]["outcome"], "Completed")
        back = [request for request in self.upstream.requests if request.get("model") == "back-again"]
        self.assertTrue(back)
        self.assertIn("opaque-context", json.dumps(back[-1]))
        self.assertNotIn("Handoff: the earlier goal", json.dumps(back[-1]))
        # Any other provider, even one that compacts upstream, reads the stored handoff; the
        # handoff is not requested again.
        snapshot = self.api("GET", "/api/config")
        snapshot["config"]["providers"]["responses-other"] = dict(snapshot["config"]["providers"]["responses"])
        self.api("PUT", "/api/config", snapshot)
        self.api("PATCH", f"/api/sessions/{sid}", {"provider": "responses-other",
                                                   "config": dict(config, model="other-account")})
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertEqual(self.wait_finished(sid)["status"]["last_operation"]["outcome"], "Completed")
        other = [request for request in self.upstream.requests if request.get("model") == "other-account"]
        self.assertTrue(other)
        self.assertIn("Handoff: the earlier goal", json.dumps(other[-1]))
        self.assertNotIn("opaque-context", json.dumps(other[-1]))
        self.assertEqual(len(self.upstream.handoff_requests), 1)
        self.api("POST", f"/api/sessions/{sid}/context/clear")
        cleared = self.active_messages(sid)
        self.assertEqual([next(iter(message)) for message in cleared], ["System", "System", "Developer"])
        self.assertTrue(cleared[2]["Developer"]["fixed"])

    def test_new_developer_requires_explicit_fixed_mark(self):
        config = {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"},
                  "compaction": {"trigger_tokens": 1000, "target_tokens": 500, "segment_tokens": 100}}
        sid = self.api("POST", "/api/sessions", {"provider": "responses", "cwd": str(self.root),
            "config": config}, 201)["session"]["id"]
        self.api("POST", f"/api/sessions/{sid}/messages", {"Developer": {
            "content": [{"Text": {"text": "This new instruction is not pinned."}}]}}, 201)
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.wait_finished(sid)
        stored = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        self.assertFalse(next(entry["message"]["Developer"]["fixed"] for entry in stored
                              if "Developer" in entry["message"]))
        self.api("POST", f"/api/sessions/{sid}/compact", expected=202)
        self.wait_finished(sid)
        messages = self.active_messages(sid)
        self.assertEqual([next(iter(message)) for message in messages],
                         ["System", "System", "UpstreamCompaction", "Developer"])
        continuation = messages[-1]["Developer"]
        self.assertFalse(continuation["fixed"])
        self.assertEqual(continuation["metadata"]["source"], "wish_compaction_continuation")
        self.assertEqual(continuation["metadata"]["last_user_message"], "remember alpha")

    def test_handoff_preserves_tool_tail_before_first_user_on_strict_wires(self):
        for protocol in ("google_generate_content", "anthropic_messages", "bedrock_converse"):
            with self.subTest(protocol=protocol):
                snapshot = self.api("GET", "/api/config")
                snapshot["config"]["providers"]["strict-tail"] = {
                    **snapshot["config"]["providers"]["mock"], "protocol": protocol,
                    "path": f"/replay/{protocol}", "auth": "none",
                }
                self.api("PUT", "/api/config", snapshot)
                sid, config = self.upstream_compacted_session(tools={"shell": True})
                config = dict(config, model="handoff-tool-tail", compaction=None)
                self.api("PATCH", f"/api/sessions/{sid}", {"config": config})
                self.api("POST", f"/api/sessions/{sid}/run", expected=202)
                self.assertEqual(self.wait_finished(sid)["status"]["last_operation"].get("outcome"), "Completed")
                before = self.active_messages(sid)
                self.assertIn("ToolUse", before[5])
                self.api("PATCH", f"/api/sessions/{sid}", {"provider": "strict-tail",
                    "config": dict(config, model="strict-tail", max_output_tokens=1024)})
                self.api("POST", f"/api/sessions/{sid}/messages", {"User": {
                    "content": [{"Text": {"text": "Continue once after migration."}}]}}, 201)
                self.api("POST", f"/api/sessions/{sid}/run", expected=202)
                result = self.wait_finished(sid)
                operation = result["status"]["last_operation"]
                self.assertEqual(operation.get("outcome"), "Completed", operation)
                self.assertFalse(result["status"].get("selection_pending", False))
                request = next(body for (path, _), body in zip(self.upstream.request_headers, self.upstream.requests)
                               if path == f"/replay/{protocol}")
                turns = request.get("contents", request.get("messages"))
                self.assertEqual(turns[0]["role"], "user")
                self.assertIn("Context compaction has just completed", json.dumps(turns[0]))
                self.assertIn("retained-tail", json.dumps(turns[1:]))
                self.assertEqual(json.dumps(turns).count("Continue once after migration."), 1)
                self.assertIn("Handoff: the earlier goal", json.dumps(request))
                self.assertNotIn("opaque-context", json.dumps(request))
                active = self.active_messages(sid)
                self.assertTrue(any(m.get("Developer", {}).get("metadata", {}).get("source") ==
                                    "wish_compaction_continuation" for m in active))
                self.assertTrue(any("UpstreamCompaction" in m for m in active))
                self.assertEqual(result["status"]["queue_count"], 0)

    def test_handoff_developer_renders_on_leading_instruction_protocol(self):
        snapshot = self.api("GET", "/api/config")
        strict = dict(snapshot["config"]["providers"]["mock"])
        strict.update(protocol="anthropic_messages",
                      base_url=f"http://127.0.0.1:{self.upstream.server_port}",
                      path="/replay/anthropic_messages", auth="none")
        snapshot["config"]["providers"]["strict-handoff"] = strict
        self.api("PUT", "/api/config", snapshot)
        sid, config = self.upstream_compacted_session()
        self.api("PATCH", f"/api/sessions/{sid}", {"provider": "strict-handoff",
            "config": dict(config, model="strict-handoff", max_output_tokens=1024)})
        self.api("POST", f"/api/sessions/{sid}/messages", {"User": {
            "content": [{"Text": {"text": "Continue on the new provider exactly once."}}]}}, 201)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        operation = self.wait_finished(sid)["status"]["last_operation"]
        self.assertEqual(operation.get("outcome"), "Completed", operation)
        request = next(body for (path, _), body in zip(self.upstream.request_headers, self.upstream.requests)
                       if path == "/replay/anthropic_messages")
        self.assertIn("Handoff: the earlier goal", json.dumps(request))
        self.assertNotIn("opaque-context", json.dumps(request))
        self.assertEqual(json.dumps(request["messages"]).count("Continue on the new provider exactly once."), 1)
        self.assertIn("Context compaction has just completed", json.dumps(request["system"]))
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["status"]["queue_count"], 0)
        active = self.active_messages(sid)
        self.assertEqual(json.dumps(active).count("Continue on the new provider exactly once."), 1)

    def test_anthropic_handoff_without_queued_user_input(self):
        snapshot = self.api("GET", "/api/config")
        strict = dict(snapshot["config"]["providers"]["mock"])
        strict.update(protocol="anthropic_messages",
                      base_url=f"http://127.0.0.1:{self.upstream.server_port}",
                      path="/replay/anthropic_messages", auth="none")
        snapshot["config"]["providers"]["strict-handoff"] = strict
        self.api("PUT", "/api/config", snapshot)
        sid, config = self.upstream_compacted_session()
        self.api("PATCH", f"/api/sessions/{sid}", {"provider": "strict-handoff",
            "config": dict(config, model="strict-handoff", max_output_tokens=1024)})
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["status"]["queue_count"], 0)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        operation = self.wait_finished(sid)["status"]["last_operation"]
        self.assertEqual(operation.get("outcome"), "Completed", operation)
        continuation = next(message["Developer"] for message in self.active_messages(sid)
                            if message.get("Developer", {}).get("metadata", {}).get("source") == "wish_compaction_continuation")
        request = [body for (path, _), body in zip(self.upstream.request_headers, self.upstream.requests)
                   if path == "/replay/anthropic_messages"][-1]
        self.assertEqual(request["messages"][0], {"role": "user", "content": [
            {"type": "text", "text": continuation["content"][0]["Text"]["text"]}]})
        # An arbitrary instruction also works: no source marker, no injected user message.
        sid = self.api("POST", "/api/sessions", {"provider": "strict-handoff", "cwd": str(self.root),
            "config": dict(config, model="strict-handoff", max_output_tokens=1024)}, 201)["session"]["id"]
        text = "Resume with the remaining work verbatim."
        self.api("POST", f"/api/sessions/{sid}/messages", {"Developer": {
            "content": [{"Text": {"text": text}}]}}, 201)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        operation = self.wait_finished(sid, drain_queue=True)["status"]["last_operation"]
        self.assertEqual(operation.get("outcome"), "Completed", operation)
        request = [body for (path, _), body in zip(self.upstream.request_headers, self.upstream.requests)
                   if path == "/replay/anthropic_messages"][-1]
        self.assertEqual(request["messages"][0], {"role": "user", "content": [{"type": "text", "text": text}]})
        self.assertTrue(any(message.get("Developer", {}).get("content") == [{"Text": {"text": text}}]
                            for message in self.active_messages(sid)))

    def test_codex_upstream_handoff_omits_unsupported_output_cap(self):
        snapshot = self.api("GET", "/api/config")
        old = dict(snapshot["config"]["providers"]["responses"])
        old.update(protocol="codex_responses", path="/codex/responses",
                   compaction="openai_responses_streamed")
        old.pop("token_count", None)
        snapshot["config"]["providers"]["codex-old"] = old
        self.api("PUT", "/api/config", snapshot)
        config = {"model": "codex-handoff", "stream": True, "tools": [], "run": {"tools": "Serial"},
                  "reasoning": {"effort": "low"},
                  "compaction": {"trigger_tokens": 1000, "target_tokens": 500, "segment_tokens": 1}}
        sid = self.api("POST", "/api/sessions", {"provider": "codex-old", "cwd": str(self.root),
            "config": config}, 201)["session"]["id"]
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        operation = self.wait_finished(sid)["status"]["last_operation"]
        self.assertEqual(operation.get("outcome"), "Completed", operation)
        self.api("POST", f"/api/sessions/{sid}/compact", expected=202)
        operation = self.wait_finished(sid)["status"]["last_operation"]
        self.assertEqual(operation.get("outcome"), "Completed", operation)
        # The compaction is the session's own model call plus the trigger, so it reads that call's
        # prompt cache.
        def triggered(body):
            return any(item.get("type") == "compaction_trigger" for item in body.get("input", []))
        main = next(body for body in self.upstream.requests
                    if body.get("model") == "codex-handoff" and not triggered(body))
        compaction = next(body for body in self.upstream.requests if triggered(body))
        self.assertTrue(main.get("tools"))
        for key in ("tools", "tool_choice", "reasoning", "prompt_cache_key", "include", "store", "stream"):
            self.assertEqual(compaction.get(key), main.get(key), key)
        self.assertEqual(compaction["input"][:len(main["input"])], main["input"])
        self.assertEqual(compaction["input"][-1], {"type": "compaction_trigger"})
        for _ in range(30):
            try:
                self.api("PATCH", f"/api/sessions/{sid}", {"provider": "mock",
                    "config": dict(config, model="after-codex", stream=False)})
                break
            except AssertionError as error:
                if "only model, reasoning and output limit can change while running" not in str(error):
                    raise
                time.sleep(.02)
        else:
            self.fail("completed session did not release its edit lock")
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        operation = self.wait_finished(sid)["status"]["last_operation"]
        self.assertEqual(operation.get("outcome"), "Completed", operation)
        self.assertEqual(len(self.upstream.handoff_requests), 1)
        self.assertNotIn("max_output_tokens", self.upstream.handoff_requests[0])
        self.assertEqual(self.upstream.handoff_requests[0].get("tool_choice"), "none")
        for key in ("tools", "reasoning", "prompt_cache_key"):
            self.assertEqual(self.upstream.handoff_requests[0].get(key), main.get(key), key)
        self.assertIn("Handoff: Codex preserved", json.dumps(self.active_messages(sid)))

    def test_upstream_compaction_handoff_failure_warns_and_continues(self):
        sid, config = self.upstream_compacted_session()
        self.upstream.fail_handoff = True
        self.api("PATCH", f"/api/sessions/{sid}", {"provider": "mock", "config": dict(config, model="handoff-new")})
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        path, headers = paired_operator(f"/api/sessions/{sid}/events", {"Authorization": "Bearer test-secret"})
        connection.request("GET", path, headers=headers)
        stream = connection.getresponse()
        self.assertEqual(stream.status, 200)
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        # Model calls now allow five retries with 75–90 seconds of total backoff.
        outcome = self.wait_finished(sid, timeout=120)
        self.assertEqual(outcome["status"]["last_operation"]["outcome"], "Completed")
        for _ in range(200):
            line = stream.readline()
            if b"CompactionTranslationFailed" in line:
                self.assertLess(len(line), 1024)
                break
        else:
            self.fail("SSE did not warn about missing translated context")
        self.assertEqual(len(self.upstream.handoff_requests), 6)
        messages = self.active_messages(sid)
        item = next(message["UpstreamCompaction"] for message in messages if "UpstreamCompaction" in message)
        # A placeholder, marked untranslated so a later switch can translate the item again.
        self.assertFalse(item["metadata"]["handoff"]["translated"])
        self.assertIn("part of the earlier context is missing", json.dumps(item["metadata"]["handoff"]))
        new_requests = [request for request in self.upstream.requests if request.get("model") == "handoff-new"]
        self.assertGreaterEqual(len(new_requests), 1)
        self.assertTrue(all("opaque-context" not in json.dumps(request) for request in new_requests))
        self.assertIn("part of the earlier context is missing", json.dumps(new_requests[0]))
        failures = self.api("POST", f"/api/sessions/{sid}/history/query", {
            "filter": {"kind": "event", "event_types": ["CompactionTranslationFailed"]},
            "page": {"limit": 10, "order": "oldest_first"},
        })["items"]
        self.assertEqual(len(failures), 1)
        failure = self.api("GET", f"/api/sessions/{sid}/history/{failures[0]['record']['sequence']}")
        self.assertIn("handoff failure fixture", json.dumps(failure))

    def test_upstream_compaction_handoff_after_restart_without_old_provider(self):
        sid, config = self.upstream_compacted_session()
        self.api("PATCH", f"/api/sessions/{sid}", {"provider": "mock", "config": dict(config, model="handoff-new")})
        self.stop()
        stored = json.loads(self.config.read_text())
        del stored["providers"]["responses"]
        self.config.write_text(json.dumps(stored))
        self.start()
        self.assertTrue(self.api("GET", f"/api/sessions/{sid}")["status"]["selection_pending"])
        self.enqueue(sid)
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        outcome = self.wait_finished(sid)
        self.assertEqual(outcome["status"]["last_operation"]["outcome"], "Completed")
        self.assertEqual(self.upstream.handoff_requests, [])
        item = next(message["UpstreamCompaction"] for message in self.active_messages(sid)
                    if "UpstreamCompaction" in message)
        self.assertFalse(item["metadata"]["handoff"]["translated"])
        failures = self.api("POST", f"/api/sessions/{sid}/history/query", {
            "filter": {"kind": "event", "event_types": ["CompactionTranslationFailed"]},
            "page": {"limit": 10, "order": "oldest_first"},
        })["items"]
        self.assertEqual(len(failures), 1)
        failure = self.api("GET", f"/api/sessions/{sid}/history/{failures[0]['record']['sequence']}")
        self.assertIn("previous provider `responses` is unavailable", json.dumps(failure))

    def test_interrupt_during_handoff_preserves_old_generation(self):
        sid, config = self.upstream_compacted_session()
        self.upstream.handoff_hold = True
        self.api("PATCH", f"/api/sessions/{sid}", {"provider": "mock",
            "config": dict(config, model="handoff-new")})
        self.api("POST", f"/api/sessions/{sid}/run", expected=202)
        self.assertTrue(self.upstream.handoff_started.wait(3))
        self.assertTrue(self.api("POST", f"/api/sessions/{sid}/interrupt")["requested"])
        try:
            outcome = self.wait_finished(sid)
        finally:
            self.upstream.handoff_release.set()
        self.assertEqual(outcome["status"]["last_operation"]["outcome"], "Interrupted")
        self.assertTrue(outcome["status"]["selection_pending"])
        self.assertTrue(any("UpstreamCompaction" in message for message in self.active_messages(sid)))
        events = self.api("POST", f"/api/sessions/{sid}/history/query", {
            "filter": {"kind": "event", "event_types": ["CompactionTranslationCompleted"]},
            "page": {"limit": 10, "order": "oldest_first"},
        })["items"]
        self.assertEqual(events, [])

    def test_compaction_interrupted_during_its_handoff_reaches_live_clients(self):
        sid, config = self.upstream_compacted_session()
        self.upstream.handoff_hold = True
        self.api("PATCH", f"/api/sessions/{sid}", {"provider": "mock",
            "config": dict(config, model="handoff-new")})
        stream = self.sse(f"/api/sessions/{sid}/events")
        self.next_frame(stream, "snapshot")
        # A compaction applies the pending selection first, handoff included.
        self.api("POST", f"/api/sessions/{sid}/compact", expected=202)
        self.assertTrue(self.upstream.handoff_started.wait(3))
        self.assertTrue(self.api("POST", f"/api/sessions/{sid}/interrupt")["requested"])
        try:
            events, outcome = self.events_until_finished(stream)
        finally:
            self.upstream.handoff_release.set()
        self.assertEqual(outcome, "Interrupted")
        self.assertIn({"Finished": "Interrupted"}, events)
        self.assertTrue(self.api("GET", f"/api/sessions/{sid}")["status"]["selection_pending"])
