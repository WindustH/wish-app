"""Exercise the CLI and scoped peer endpoints on a disposable, offline server."""
import json
import os
import shlex
import subprocess
import time
from urllib.parse import quote, urlencode

from wish_test.server import ServerTestCase


class SessionPeerTests(ServerTestCase):
    def named(self, name, shell=False):
        return self.api("POST", "/api/sessions", {
            "name": name, "provider": "mock", "cwd": str(self.root),
            "tools": {"shell": shell, "sessions": True},
            "config": {"model": "test", "stream": False, "tools": [], "run": {"tools": "Serial"}},
        }, 201)["session"]["id"]

    def token(self, sid):
        # Read only this test process's ephemeral bearer through the trusted local task API.
        # The value never goes into a log or an upstream model request.
        credential = self.root / (sid + ".bearer")
        self.api("POST", f"/api/sessions/{sid}/tasks", {"action": "execute", "operation": {
            "operation": "start", "timeout": 2,
            "command": 'umask 077; printf %s "$WISH_SESSION_TOKEN" > ' + shlex.quote(str(credential)),
        }})
        for _ in range(100):
            if credential.is_file() and (token := credential.read_text()):
                credential.unlink()
                return token
            time.sleep(.025)
        self.fail("test shell did not receive a bridge bearer")

    def peer(self, method, sid, token=None, suffix="", body=None, expected=200):
        status, _, text = self.exchange(method, f"/api/sessions/{sid}/peers{suffix}",
            {"Authorization": f"Bearer {token}"} if token else {}, body)
        self.assertEqual(status, expected, text)
        return json.loads(text) if text and status < 300 else None

    def cli(self, sid, token, *args, expected=0):
        result = subprocess.run([str(self.binary), "session", *args], capture_output=True, text=True,
            env=dict(os.environ, WISH_URL=f"http://127.0.0.1:{self.port}/api",
                     WISH_SESSION=sid, WISH_SESSION_TOKEN=token), timeout=10)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout

    def descriptor(self, sid):
        return self.api("GET", f"/api/sessions/{sid}")["session"]

    def create_peer(self, actor, token, name, *, shell=False, top_level=False):
        summary = self.peer("POST", actor, token, body={"name": name, "shell": shell,
            "top_level": top_level}, expected=201)
        sid = self.expand_model_text(actor, summary["id"])
        self.assertEqual(self.expand_model_text(actor, summary["created_by"]), actor)
        self.assertEqual(summary["parent_id"], None if top_level else "$WISH_SESSION_ID_0")
        self.assertEqual(self.descriptor(sid).get("parent_id"), None if top_level else actor)
        return sid

    def test_cli_child_creation_spawn_and_list_filters(self):
        actor = self.named("Coordinator", shell=True)
        other = self.named("Other root")
        token = self.token(actor)

        for command, name, options, parent in [
            ("create", "Child / report", ["--instructions", "Test locally", "--no-shell"], "$WISH_SESSION_ID_0"),
            ("spawn", "Spawned child", [], "$WISH_SESSION_ID_0"),
            ("spawn", "Independent", ["--top-level"], "top-level"),
        ]:
            output = self.cli(actor, token, command, name, *options)
            created, placement = output.splitlines()
            self.assertRegex(created, r"^Created session " + name + r" \[\$WISH_SESSION_ID_[0-9A-Z]+\] on mock/test\. ")
            self.assertEqual(placement, "Parent: " + parent)

        def rows(query=""):
            return {row["name"]: row for row in self.peer_rows(self.peer("GET", actor, token, query))}

        peers = rows()
        self.assertEqual(set(peers), {"Coordinator", "Other root", "Child / report", "Spawned child", "Independent"})
        self.assertEqual(set(rows("?scope=root")), {"Coordinator", "Other root", "Independent"})
        self.assertEqual(set(rows("?" + urlencode({"scope": "root", "parent": "$WISH_SESSION_ID_0"}))),
                         {"Child / report", "Spawned child"})
        listed = self.cli(actor, token, "list")
        listing = json.loads(listed)
        self.assertEqual(listing["me"], "$WISH_SESSION_ID_0")
        self.assertEqual({row["name"]: row for row in self.peer_rows(listing)}, peers)
        self.assertEqual(peers["Coordinator"]["flags"], "you")
        self.assertEqual(peers["Child / report"]["parent"], listing["me"])
        self.assertIsNone(peers["Independent"]["parent"])
        self.assertNotIn(other, listed, "bridge output must not leak aliases' raw IDs")
        roots = self.cli(actor, token, "list", "--root")
        self.assertIn("Independent", roots)
        self.assertNotIn("Spawned child", roots)
        children = self.cli(actor, token, "list", "--parent", "$WISH_SESSION_ID_0")
        self.assertIn("Child / report", children)
        self.assertIn("Spawned child", children)
        self.assertNotIn("Independent", children)
        self.cli(actor, token, "list", "--root", "--parent", actor, expected=2)
        self.cli(actor, token, "list", "--parent", expected=2)

        child = peers["Child / report"]
        for target in ["Child / report", child["id"], self.expand_model_text(actor, child["id"])]:
            shown = json.loads(self.cli(actor, token, "show", target))
            self.assertEqual((shown["name"], shown["id"]), ("Child / report", child["id"]))
            self.assertEqual(shown["parent_id"], listing["me"])
            self.assertEqual(shown["instructions"], "Test locally")
        self.assertFalse(self.descriptor(self.expand_model_text(actor, child["id"]))["tools"]["shell"])
        standalone = self.descriptor(self.expand_model_text(actor, peers["Independent"]["id"]))
        self.assertEqual((standalone.get("parent_id"), standalone["created_by"]), (None, actor))
        self.assertEqual(self.upstream.requests, [])

    def test_parent_and_subtree_archive_use_authenticated_creator_authority(self):
        actor = self.named("Actor", shell=True)
        outsider = self.named("Unrelated")
        token = self.token(actor)
        child = self.create_peer(actor, token, "Owned", shell=True)
        child_token = self.token(child)
        grandchild = self.create_peer(child, child_token, "Grandchild")

        # Seeing or being parent of a session does not allow even its grandparent to manage it.
        group = f"/{child}/archive"
        grandchild_path = f"/{quote('Grandchild')}/parent"
        self.peer("POST", actor, token, grandchild_path, {"parent": None}, expected=403)
        self.peer("POST", actor, token, f"/{grandchild}/archive", expected=403)
        self.peer("POST", actor, token, f"/{actor}/archive", expected=403)

        # Neither the user token nor another session's bearer authenticates this bridge path.
        for invalid in [None, "test-secret", child_token, "wrong-token"]:
            self.peer("POST", actor, invalid, body={"name": "Forged"}, expected=401)
            self.peer("POST", actor, invalid, group, expected=401)
            self.peer("POST", actor, invalid, f"/{child}/parent", {"parent": None}, expected=401)
        for injected in [{"parent_id": outsider}, {"created_by": outsider}, {"actor": outsider}]:
            self.peer("POST", actor, token, body={"name": "Forged", **injected}, expected=422)
        self.peer("POST", actor, token, f"/{child}/parent", {}, expected=422)
        self.peer("POST", actor, token, f"/{child}/parent", {"parent": None, "actor": child}, expected=422)
        self.assertEqual(self.descriptor(grandchild)["parent_id"], child)
        self.assertEqual(self.api("GET", "/api/archives")["items"], [])

        # The creator can promote their own child even though it has a different parent now.
        self.cli(actor, token, "parent", "Owned", "Unrelated")
        self.assertEqual(self.descriptor(child)["parent_id"], outsider)
        self.assertEqual(self.descriptor(child)["created_by"], actor)
        self.cli(actor, token, "parent", "Owned", "$WISH_SESSION_ID_0")
        self.assertEqual(self.descriptor(child)["parent_id"], actor)
        self.cli(child, child_token, "parent", "Grandchild", "--top-level")
        self.assertIsNone(self.descriptor(grandchild).get("parent_id"))
        self.cli(child, child_token, "parent", "Grandchild", "$WISH_SESSION_ID_0")
        self.assertEqual(self.descriptor(grandchild)["parent_id"], child)

        # Archive can follow creator edges within the authorized subtree, not arbitrary mounts.
        sibling = self.create_peer(actor, token, "Also owned")
        self.cli(actor, token, "parent", "Also owned", "Owned")
        self.api("POST", f"/api/sessions/{outsider}/parent", {"parent": child})
        self.peer("POST", actor, token, group, expected=403)
        for live in (actor, child, grandchild, sibling, outsider):
            self.api("GET", f"/api/sessions/{live}")
        self.api("POST", f"/api/sessions/{outsider}/parent", {"parent": None})

        self.api("PUT", f"/api/sessions/{actor}/tools", {"sessions": False})
        self.peer("POST", actor, token, group, expected=409)
        self.peer("POST", actor, token, f"/{child}/parent", {"parent": None}, expected=409)
        self.api("PUT", f"/api/sessions/{actor}/tools", {"sessions": True})
        self.cli(actor, token, "archive", "Owned")
        for released in (child, grandchild, sibling):
            self.api("GET", f"/api/sessions/{released}", expected=404)
        for live in (actor, outsider):
            self.api("GET", f"/api/sessions/{live}")
        [archive] = self.api("GET", "/api/archives")["items"]
        self.assertEqual((archive["kind"], archive["counts"]["sessions"]), ("session_group", 3))
        uses = [event for event in self.application_events(actor) if event["type"] == "command_tool_use"]
        self.assertTrue({"parent", "archive"}.issubset({event["arguments"]["action"] for event in uses}))
        self.assertEqual(self.upstream.requests, [])

    def test_direct_tool_spawn_and_explicit_null_parent(self):
        actor = self.create(model="session-request", shell=False)
        created = self.session_tool(actor, {"action": "spawn", "input": {"name": "Direct", "model": "test"}})
        self.assertEqual(created["status"], "success", created)
        child = created["output"]["id"]
        self.assertEqual(created["output"]["parent_id"], actor)
        result = self.session_tool(actor, {"action": "list", "input": {"parent": "$WISH_SESSION_ID_0"}})
        self.assertEqual([row["id"] for row in self.peer_rows(result["output"])], [child])
        result = self.session_tool(actor, {"action": "parent", "target": child, "input": {}})
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(self.descriptor(child)["parent_id"], actor)
        result = self.session_tool(actor, {"action": "parent", "target": child, "input": {"parent": None}})
        self.assertEqual(result["status"], "success", result)
        self.assertIsNone(self.descriptor(child).get("parent_id"))
