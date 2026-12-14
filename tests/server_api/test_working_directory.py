import json
import shlex
from concurrent.futures import ThreadPoolExecutor

from wish_test.server import ServerTestCase


class WorkingDirectoryTests(ServerTestCase):
    def project(self, model="test"):
        fallback = self.root / "default-project"
        fallback.mkdir()
        config = self.api("GET", "/api/config")
        config["config"]["defaults"]["cwd"] = str(fallback)
        self.api("PUT", "/api/config", config)
        cwd = self.root / "checkout"
        cwd.mkdir()
        sid = self.api("POST", "/api/sessions", {
            "provider": "mock", "cwd": str(cwd), "tools": {"shell": True},
            "config": {"model": model, "stream": False, "tools": [], "run": {"tools": "Serial"}},
        }, expected=201)["session"]["id"]
        return sid, cwd, fallback

    def notices(self, sid):
        return [item["message"]["System"] for item in self.all_items(f"/api/sessions/{sid}/entries")
                if "current working directory has been migrated" in json.dumps(item["message"])]

    def test_missing_directory_migrates_before_model_call_and_persists(self):
        sid, cwd, fallback = self.project(model="tool")
        cwd.rmdir()
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "continue"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        prompt = json.dumps(self.upstream.requests[0])
        self.assertIn("no longer exists as a directory", prompt)
        self.assertIn("current working directory has been migrated", prompt)
        self.assertIn(str(cwd), prompt)
        self.assertIn(str(fallback), prompt)
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["session"]["cwd"], str(fallback))
        self.assertFalse(cwd.exists())
        entries = self.all_items(f"/api/sessions/{sid}/entries")
        self.assertIn("shell-ok", json.dumps(entries))
        self.assertEqual(len(self.notices(sid)), 1)
        self.stop(); self.start()
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["session"]["cwd"], str(fallback))
        self.assertEqual(len(self.notices(sid)), 1)
        self.api("POST", f"/api/sessions/{sid}/context/clear")
        environment = next(message["System"] for message in self.active_messages(sid)
                           if message.get("System", {}).get("metadata", {}).get("source") == "wish_environment")
        self.assertIn(str(fallback), json.dumps(environment))
        self.assertNotIn(str(cwd), json.dumps(environment))

    def test_cold_open_and_parallel_task_starts_publish_one_notice(self):
        sid, cwd, fallback = self.project()
        self.stop(); cwd.rmdir(); self.start()
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["session"]["cwd"], str(fallback))
        replacement = self.root / "second-checkout"
        replacement.mkdir()
        self.api("PUT", f"/api/sessions/{sid}/cwd", {"cwd": str(replacement)})
        replacement.rmdir()
        def launch(_):
            result = self.api("POST", f"/api/sessions/{sid}/tasks", {
                "action": "execute", "operation": {"operation": "start", "command": "pwd", "timeout": 2},
            })
            self.assertEqual(result["process"]["exit_code"], 0)
            self.assertEqual(result["text"].strip(), str(fallback))
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(launch, range(4)))
        self.assertEqual(len(self.notices(sid)), 2, "one notice for each removed directory")

    def test_directory_removed_by_running_tool_is_recovered_before_next_turn(self):
        sid, cwd, fallback = self.project(model="run-command")
        self.assertEqual(self.run_command(sid, f"rmdir {shlex.quote(str(cwd))}")[0], 0)
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["session"]["cwd"], str(fallback))
        self.assertEqual(len(self.notices(sid)), 1)
        self.assertEqual(self.run_command(sid, "pwd"), (0, str(fallback) + "\n"))

    def test_missing_default_keeps_history_readable_and_requires_valid_repair(self):
        sid, cwd, fallback = self.project()
        cwd.rmdir(); fallback.rmdir()
        self.stop(); self.start()
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["session"]["cwd"], str(cwd))
        self.api("GET", f"/api/sessions/{sid}/entries")
        error = self.api("POST", f"/api/sessions/{sid}/tasks", {
            "action": "execute", "operation": {"operation": "start", "command": "pwd", "timeout": 2},
        }, expected=400)
        self.assertIn("default working directory", error["error"]["message"])
        self.assertIn("also unavailable", error["error"]["message"])
        self.assertFalse(cwd.exists()); self.assertFalse(fallback.exists())
        self.assertEqual(self.notices(sid), [])
        self.api("PUT", f"/api/sessions/{sid}/cwd", {"cwd": str(self.root)})
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["session"]["cwd"], str(self.root))
