"""Hard deletion refuses work, including starts independent of the model runner."""
import subprocess
from concurrent.futures import ThreadPoolExecutor

from wish_test.server import ServerTestCase

BUSY = "session has running work; stop it before deleting"


class BusyDeletionTests(ServerTestCase):
    def start_task(self, sid, command, timeout):
        return self.api("POST", f"/api/sessions/{sid}/tasks", {"action": "execute", "operation": {
            "operation": "start", "command": command, "timeout": timeout,
        }})

    def test_live_turn_and_attached_device_are_both_reported_without_server_chromium(self):
        sid = self.create(model="slow", stream=True)
        path = f"/api/sessions/{sid}"
        self.api("PUT", path + "/tools", {"browser": True})
        ticket = self.api("POST", path + "/browser/connect?target=client", {})["ticket"]
        script = """const ws = new WebSocket(process.argv[1]);
          const timer = setTimeout(()=>process.exit(3),10000); ws.onclose=()=>clearTimeout(timer);
          ws.onmessage = e => { if(JSON.parse(e.data).type === 'ready') console.log('ready'); };"""
        with subprocess.Popen(["node", "-e", script,
                 f"ws://127.0.0.1:{self.port}{path}/browser/socket?ticket={ticket}"],
                 stdout=subprocess.PIPE, text=True) as device:
            try:
                self.assertEqual(device.stdout.readline().strip(), "ready")
                self.api("POST", path + "/input", {"text": "hold this mock turn"}, expected=202)
                self.assertTrue(self.upstream.partial_sent.wait(3))
                self.assertEqual(self.api("DELETE", path, expected=409)["error"], {"code": "session.running_work", "message": BUSY, "details": {"busy_omitted": 0, "busy": [
                    {"kind": "run", "id": sid, "label": "CallingModel"},
                    {"kind": "browser", "id": sid, "label": "browser"},
                ]}})
                self.assertTrue(self.api("GET", path)["status"]["running"])
                self.api("DELETE", path + "?force=true", expected=204)
                self.assertEqual(device.wait(timeout=4), 0)
            finally:
                if device.poll() is None:
                    device.kill()
        self.api("GET", path, expected=404)

    def test_batch_refuses_running_command_and_removes_queued_leaf(self):
        sid, queued = self.create(shell=True), self.create()
        self.enqueue(queued)
        cmd = "sleep 30 # " + "α" * 140
        # Keep Start in its foreground soft-wait: it owns a long admission read lease.
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.start_task, sid, cmd, 30)
            [row] = self.wait_shell_tasks(sid)
            expected = {"kind": "task", "id": row["task_id"], "label": cmd[:120]}
            batch = self.api("POST", "/api/sessions/batch-delete", {"ids": [sid, queued]})
            self.assertEqual(batch, {"succeeded": [queued], "failed": [
                {"id": sid, "status": 409, "code": "session.running_work", "error": BUSY, "details": {"busy_omitted": 0, "busy": [expected]}}]})
            self.api("GET", f"/api/sessions/{queued}", expected=404)
            self.assertEqual(self.api("POST", "/api/sessions/batch-delete", {"ids": [sid], "force": True}),
                             {"succeeded": [sid], "failed": []})
            self.assertEqual(result.result(timeout=3)["process"]["status"], "killed")
        self.assertEqual(self.upstream.requests, [])

    def test_failed_force_commit_stops_work_without_poisoning_managers(self):
        sid = self.create(shell=True)
        path = f"/api/sessions/{sid}"
        command = "sleep 30"
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(self.start_task, sid, command, 30)
            self.wait_shell_tasks(sid)
            with self.management() as db, db:
                db.execute("CREATE TRIGGER stop_delete BEFORE DELETE ON sessions BEGIN SELECT RAISE(ABORT,'fixture commit failure'); END")
            self.assertEqual(self.api("DELETE", path + "?force=true", expected=500)["error"],
                             {"code": "server.internal", "message": "Internal server error", "details": None})
            self.assertEqual(task.result(timeout=3)["process"]["status"], "killed")
        self.assertEqual(self.start_task(sid, "echo still-usable", 3)["process"]["exit_code"], 0)
        with self.management() as db, db:
            db.execute("DROP TRIGGER stop_delete")
        self.api("DELETE", path, expected=204)

    def test_detached_tool_is_still_activity_after_the_turn_finishes(self):
        sid = self.preempt_session()
        path = f"/api/sessions/{sid}"
        self.preempt_calls(sid, [{"name": "ask_user", "arguments": {
            "questions": [{"type": "text", "question": "Pending?"}]}}])
        [form] = self.wait_question(sid)
        self.api("POST", path + "/input", {"text": "continue while the tool waits"}, expected=202)
        view = self.wait_finished(sid, drain_queue=True)
        self.assertFalse(view["status"]["running"])
        self.assertEqual(self.api("DELETE", path, expected=409)["error"], {"code": "session.running_work", "message": BUSY, "details": {"busy_omitted": 0, "busy": [
            {"kind": "task", "id": form["call_id"], "label": "ask_user"}]}})
        self.api("DELETE", path + "?force=true", expected=204)

    def test_force_never_cascades_and_normal_delete_accepts_settled_suspension(self):
        parent = self.create(model="slow", stream=True)
        leaf = self.create()
        path = f"/api/sessions/{parent}"
        self.api("POST", f"/api/sessions/{leaf}/parent", {"parent": parent})
        self.api("POST", path + "/input", {"text": "hold"}, expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        self.assertEqual(self.api("DELETE", path + "?force=true", expected=409)["error"]["message"],
                         "session has subagents; archive the group instead")
        self.assertTrue(self.api("GET", path)["status"]["running"])
        self.api("DELETE", f"/api/sessions/{leaf}", expected=204)
        self.api("POST", path + "/interrupt")
        self.assertEqual(self.wait_finished(parent)["status"]["phase"], "Suspended")
        self.api("DELETE", path, expected=204)
