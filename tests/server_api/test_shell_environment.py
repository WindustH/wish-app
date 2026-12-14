import json
import shlex
import sys
from urllib.parse import unquote, urlsplit

from wish_test.server import ServerTestCase


PROXY_NAMES = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")


class ShellEnvironmentTests(ServerTestCase):
    def task(self, sid, operation):
        return self.api("POST", f"/api/sessions/{sid}/tasks", {"action": "execute", "operation": operation})

    def environment(self, sid, names):
        script = "import os,json; print(json.dumps({k:os.environ.get(k) for k in " + repr(names) + "}))"
        result = self.task(sid, {"operation": "start", "command": shlex.join([sys.executable, "-c", script]), "timeout": 5})
        self.assertEqual(result["process"]["exit_code"], 0, result)
        return json.loads(result["text"])

    def save_shell(self, shell):
        config = self.api("GET", "/api/config")
        config["config"]["shell"] = {"program": "", "args": None, **shell}
        return self.api("PUT", "/api/config", config)

    def test_presets_are_literal_redacted_and_applied_to_new_commands_only(self):
        self.stop()
        self.start(extra_env={"SHELL_TEST_INHERITED": "server", "SHELL_TEST_VALUE": "inherited"})
        sid = self.create(shell=True)
        literal = "spaces 'quotes' $HOME $(touch should-not-exist)\n第二行"
        saved = self.save_shell({"env": {"SHELL_TEST_VALUE": literal, "EMPTY": ""}})
        self.assertEqual(saved["config"]["shell"]["env"], {"SHELL_TEST_VALUE": "<redacted>", "EMPTY": ""})
        names = ["SHELL_TEST_VALUE", "SHELL_TEST_INHERITED", "EMPTY", "WISH_SESSION", "WISH_TASK_ID"]
        env = self.environment(sid, names)
        self.assertEqual(env["SHELL_TEST_VALUE"], literal)
        self.assertEqual(env["SHELL_TEST_INHERITED"], "server")
        self.assertEqual(env["EMPTY"], "")
        self.assertEqual(env["WISH_SESSION"], sid)
        self.assertTrue(env["WISH_TASK_ID"])
        self.assertFalse((self.root / "should-not-exist").exists())

        # An already-started process retains its snapshot across a settings save.
        release = self.root / "release-env"
        started = self.task(sid, {"operation": "start", "timeout": 0,
            "command": f"while [ ! -f {shlex.quote(str(release))} ]; do sleep .02; done; printf '%s' \"$SHELL_TEST_VALUE\""})
        self.save_shell({"env": {"SHELL_TEST_VALUE": "next"}})
        self.assertEqual(self.environment(sid, ["SHELL_TEST_VALUE"]), {"SHELL_TEST_VALUE": "next"})
        release.touch()
        finished = self.task(sid, {"operation": "poll", "execution_id": started["execution_id"], "wait_ms": 2000})
        self.assertEqual(finished["text"], literal)
        self.assertEqual(finished["process"]["exit_code"], 0)

        self.save_shell({})
        self.assertEqual(self.environment(sid, ["SHELL_TEST_VALUE"]), {"SHELL_TEST_VALUE": "inherited"})
        instructions = [item["message"] for item in self.all_items(f"/api/sessions/{sid}/entries")
                        if item["message"].get("System", {}).get("metadata", {}).get("source") == "wish_environment"]
        self.assertNotIn(literal, json.dumps(instructions))

    def test_session_presets_copy_masked_defaults_and_survive_save_and_restart(self):
        self.save_shell({"env": {"TOKEN": "global-secret", "EMPTY": ""}})
        sid, other = self.create(shell=True), self.create(shell=True)
        shell = self.api("GET", "/api/config")["config"]["shell"]
        shell["env"]["SESSION_ONLY"] = "own-secret"
        result = self.api("PUT", f"/api/sessions/{sid}/shell", shell)
        own = result["session"]["shell_command"]
        self.assertEqual(own["env"], {"TOKEN": "<redacted>", "EMPTY": "", "SESSION_ONLY": "<redacted>"})
        self.api("PUT", f"/api/sessions/{sid}/shell", own)
        self.save_shell({"env": {"TOKEN": "changed-global"}})
        self.assertEqual(self.environment(sid, ["TOKEN", "SESSION_ONLY"]), {"TOKEN": "global-secret", "SESSION_ONLY": "own-secret"})
        self.assertEqual(self.environment(other, ["TOKEN", "SESSION_ONLY"]), {"TOKEN": "changed-global", "SESSION_ONLY": None})
        for path in (f"/api/sessions/{sid}", "/api/sessions", "/api/conversations"):
            self.assertNotIn("own-secret", json.dumps(self.api("GET", path)))
        self.stop(); self.start()
        self.assertEqual(self.environment(sid, ["TOKEN", "SESSION_ONLY"]), {"TOKEN": "global-secret", "SESSION_ONLY": "own-secret"})
        own["env"].pop("SESSION_ONLY")
        self.api("PUT", f"/api/sessions/{sid}/shell", own)
        self.assertEqual(self.environment(sid, ["SESSION_ONLY"]), {"SESSION_ONLY": None})

    def test_proxy_following_tracks_auth_changes_modes_and_session_overrides(self):
        self.stop()
        inherited = {name: "http://127.0.0.1:1111" for name in PROXY_NAMES}
        self.start(extra_env=inherited)
        sid, own = self.create(shell=True), self.create(shell=True)
        config = self.api("GET", "/api/config")
        config["config"]["proxy"] = {"mode": "manual", "url": "http://127.0.0.1:7890", "username": "a user@", "password": "p@ss:/ ?#"}
        config = self.api("PUT", "/api/config", config)
        self.assertEqual(self.environment(sid, list(PROXY_NAMES)), inherited, "manual network proxy alone must not alter shell")
        config["config"]["shell"]["use_network_proxy"] = True
        config = self.api("PUT", "/api/config", config)
        self.assertEqual(config["config"]["proxy"]["password"], "<redacted>")
        env = self.environment(sid, [*PROXY_NAMES, "NO_PROXY"])
        self.assertEqual(len({env[name] for name in PROXY_NAMES}), 1)
        parsed = urlsplit(env["HTTP_PROXY"])
        self.assertEqual((parsed.hostname, parsed.port, unquote(parsed.username), unquote(parsed.password)),
                         ("127.0.0.1", 7890, "a user@", "p@ss:/ ?#"))
        self.assertEqual(env["NO_PROXY"], "127.0.0.1,localhost")
        self.api("PUT", f"/api/sessions/{own}/shell", {
            "program": "/bin/sh", "args": ["-c"], "use_network_proxy": True,
            "env": {"https_proxy": "http://own.invalid:7891", "NO_PROXY": "custom.local"}})
        config["config"]["proxy"]["url"] = "http://127.0.0.1:7892"
        config = self.api("PUT", "/api/config", config)
        self.assertEqual(urlsplit(self.environment(sid, ["HTTP_PROXY"])["HTTP_PROXY"]).port, 7892)
        env = self.environment(own, ["HTTP_PROXY", "https_proxy", "NO_PROXY"])
        self.assertEqual(urlsplit(env["HTTP_PROXY"]).port, 7892)
        self.assertEqual(env["https_proxy"], "http://own.invalid:7891")
        self.assertEqual(env["NO_PROXY"], "custom.local")

        config["config"]["proxy"]["mode"] = "direct"
        config = self.api("PUT", "/api/config", config)
        self.assertEqual(self.environment(sid, list(PROXY_NAMES)), dict.fromkeys(PROXY_NAMES))
        self.assertEqual(self.environment(own, ["HTTP_PROXY", "https_proxy"]), {"HTTP_PROXY": None, "https_proxy": "http://own.invalid:7891"})
        config["config"]["proxy"]["mode"] = "environment"
        self.api("PUT", "/api/config", config)
        self.assertEqual(self.environment(sid, list(PROXY_NAMES)), inherited)

    def test_invalid_presets_do_not_change_configuration_or_override_wish_variables(self):
        sid = self.create(shell=True)
        saved = self.save_shell({"env": {"KEPT": "original"}})
        invalid = ({"": "x"}, {"A=B": "x"}, {"WITH SPACE": "x"}, {"1START": "x"},
                   {"WISH_SESSION_TOKEN": "x"}, {"wish_task_id": "x"}, {"VALUE": "a\0b"},
                   {"UNKNOWN": "<redacted>"})
        for env in invalid:
            with self.subTest(env=env):
                settings = {"program": "", "args": None, "env": env}
                self.api("PUT", f"/api/sessions/{sid}/shell", settings, expected=400)
                request = {"revision": saved["revision"], "config": {**saved["config"], "shell": settings}}
                self.api("PUT", "/api/config", request, expected=400)
                self.assertEqual(self.api("GET", "/api/config")["revision"], saved["revision"])
        self.assertEqual(self.environment(sid, ["KEPT", "WISH_SESSION"]), {"KEPT": "original", "WISH_SESSION": sid})
