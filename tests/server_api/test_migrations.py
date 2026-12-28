import contextlib
import json
import os
import random
import shutil
import string
import sqlite3
import subprocess
import time
import unittest
from pathlib import Path

from wish_test.server import ServerTestCase, build_server

class MigrationsTests(ServerTestCase):
    def test_a_new_data_directory_is_marked_current(self):
        latest = self.format_version()
        self.assertEqual(latest, 26)
        with contextlib.closing(sqlite3.connect(self.root / "data" / "management.sqlite")) as db:
            self.assertTrue(db.execute("SELECT 1 FROM sqlite_master WHERE name='resources'").fetchone())
        self.stop(); self.start()
        self.assertEqual(self.format_version(), latest)
        self.assertFalse((self.root / "data" / "backups").exists())

    def test_old_storage_requires_offline_conversion_before_writing(self):
        self.create()
        self.stop()
        data = self.root / 'data'
        marker = data / 'format.json'
        for version in (25, 24, 0):
            marker.write_text(json.dumps({'version': version}))
            original = self.config.read_bytes()
            result = self.run_binary()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('resource cutover required', result.stderr)
            self.assertEqual(self.format_version(), version)
            self.assertEqual(self.config.read_bytes(), original)


# These historical fixtures use the old wire protocol. Do not send v5 requests
# to a v6 server. Run them in the format-25 checkout before the offline step.
@unittest.skipUnless(os.environ.get('WISH_FORMAT25_BIN'), 'requires WISH_FORMAT25_BIN for pre-cutover formats')
class Format25Fixtures(ServerTestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = Path(os.environ['WISH_FORMAT25_BIN']).resolve(strict=True)

    def operator_request(self, method, path, data=None, headers=None):
        return super().operator_request(method, path, data, {**(headers or {}), 'X-Wish-Api-Contract': '5'})

    def test_offline_resource_cutover(self):
        sid = self.create(shell=True)
        base = f'/api/sessions/{sid}'
        document = self.api('POST', base + '/elicit', {'action':'create', 'title':'Trial', 'nodes':[
            {'id':'a','question':'Where?', 'options':['city','farm']}]})
        old = self.api('GET', base + '/blobs')['items'][0]['id']
        self.stop()
        src = self.root / 'data'
        dst = self.root / 'stage'
        script = Path(__file__).resolve().parents[2] / 'tools/migrate_resources.py'
        subprocess.run(['python3','-B',str(script),str(src),str(self.config),str(dst),str(dst)],check=True)
        self.assertEqual(self.format_version(), 25)
        self.assertEqual(json.loads((dst/'format.json').read_text())['version'], 26)
        with contextlib.closing(sqlite3.connect(dst/'management.sqlite')) as db:
            rid, path = db.execute('SELECT resource_id,source_path FROM resources WHERE owner_id=?',(sid,)).fetchone()
            self.assertNotEqual(rid, old)
            self.assertTrue(Path(path).is_file())
            self.assertTrue(Path(path).is_relative_to(dst/'resources'))
            self.assertNotIn(old, (dst/'resources'/sid/'.env-aliases.json').read_text())

        # Open the converted copy with the new server, not just sqlite3.
        self.config = dst / 'config.json'
        self.binary = build_server()
        self.operator_request = ServerTestCase.operator_request.__get__(self)
        self.start()
        self.assertEqual(self.api('GET', '/api/version')['api_contract'], 6)
        self.assertEqual(self.api('GET', base + '/resources')['items'][0]['id'], rid)
        self.assertEqual(self.api('GET', base + '/resources/' + rid + '/meta')['elicit_id'], document['id'])
        self.assertEqual(self.api('POST', base + '/elicit', {'action': 'open', 'id': document['id']})['title'], 'Trial')
        self.assertEqual(self.format_version(), 25)  # Original directory untouched.

    def test_retired_memory_migration_keeps_only_unrelated_grants(self):
        granted, denied, old = [self.create() for _ in range(3)]
        self.stop()
        data = self.root / 'data'
        memory = {'path': str(data / 'memory'), 'permissions': 7}
        unrelated = {'path': str(self.root / 'memory'), 'permissions': 4}
        (self.root / 'memory').mkdir()
        legacy = dict(blobs=7, shell=7, workspace=0, directories=[unrelated])
        config = json.loads(self.config.read_text())
        config.setdefault('defaults', {}).setdefault('tools', {})['script_permissions'] = legacy
        self.config.write_text(json.dumps(config))
        with contextlib.closing(sqlite3.connect(data / 'management.sqlite')) as db, db:
            for sid, dirs in [(granted, [memory, unrelated]), (denied, [unrelated]), (old, None)]:
                record = json.loads(db.execute('SELECT record FROM sessions WHERE id=?', (sid,)).fetchone()[0])
                tools = record['session']['tools']
                if dirs is None:
                    tools.pop('script_permissions')
                else:
                    tools['script_permissions'] = dict(legacy, directories=dirs)
                db.execute('UPDATE sessions SET record=? WHERE id=?', (json.dumps(record), sid))
        (data / 'format.json').write_text('{"version":24}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        defaults = self.api('GET', '/api/defaults')['defaults']['tools']['script_permissions']
        self.assertNotIn('memory', defaults)
        self.assertEqual((defaults['workspace'], defaults['directories']), (0, [unrelated]))
        for sid, dirs in [(granted, [unrelated]), (denied, [unrelated]), (old, [])]:
            p = self.api('GET','/api/sessions/'+sid)['session']['tools']['script_permissions']
            self.assertNotIn('memory', p)
            self.assertEqual(p['directories'], dirs)
        [backup] = (data / 'backups').glob('before-migration-24-to-25-*')
        self.assertEqual(json.loads((backup / 'config.json').read_text()), config)
        self.stop()
        legacy['directories'] = [memory, unrelated]
        self.config.write_text(json.dumps(config))
        (data / 'format.json').write_text('{"version":24}')
        self.start()
        defaults = self.api('GET', '/api/defaults')['defaults']['tools']['script_permissions']
        self.assertNotIn('memory', defaults)
        self.assertEqual(defaults['directories'], [unrelated])

    def test_run_budget_fence_backs_up_prior_format_without_rewriting_history(self):
        sid = self.create()
        self.enqueue(sid)
        before = self.api('GET', f'/api/sessions/{sid}/entries')
        self.stop()
        data = self.root / 'data'
        (data / 'format.json').write_text('{"version":20}')
        original = self.config.read_bytes()
        self.start()
        self.assertEqual(self.format_version(), 25)
        [backup] = (data / 'backups').glob('before-migration-20-to-25-*')
        self.assertEqual(json.loads((backup / 'format.json').read_text()), {'version':20})
        self.assertEqual((backup / 'config.json').read_bytes(), original)
        for name in ('management.sqlite','wish.sqlite'):
            with contextlib.closing(sqlite3.connect(f'file:{backup/name}?mode=ro', uri=True)) as db:
                self.assertEqual(db.execute('PRAGMA quick_check').fetchall(), [('ok',)])
        self.assertEqual(self.api('GET', f'/api/sessions/{sid}/entries'), before)
        self.stop(); self.start()
        self.assertEqual(list((data / 'backups').iterdir()), [backup])

    def test_migration_gives_the_list_folders(self):
        sid = self.create()
        self.stop()
        # As format 11 kept the list: no folders, nothing placed or pinned.
        with contextlib.closing(sqlite3.connect(self.root / "data" / "management.sqlite")) as db:
            db.executescript("""
                CREATE TABLE groups(id TEXT PRIMARY KEY, name TEXT, created_by TEXT, created_at INTEGER, updated_at INTEGER, folder TEXT, pinned INTEGER);
                DROP INDEX sessions_folder; DROP TABLE folders;
                ALTER TABLE sessions DROP COLUMN folder; ALTER TABLE sessions DROP COLUMN pinned;
                ALTER TABLE groups DROP COLUMN folder; ALTER TABLE groups DROP COLUMN pinned;""")
        (self.root / "data" / "format.json").write_text('{"version": 11}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        self.assertEqual(self.listing(), [("session", sid, False)])
        self.api("POST", "/api/folders", {"name": "Later"}, 201)

    def test_migration_drops_claude_codes_user_agent(self):
        self.stop()
        config = json.loads(self.config.read_text())
        upstream = f"http://127.0.0.1:{self.upstream.server_port}"
        # As format 12 kept a provider made from the Anthropic preset, beside one that is not.
        config["providers"].update({
            "claude": {"preset": "anthropic", "protocol": "anthropic_messages", "base_url": upstream,
                       "path": "/replay/anthropic_messages", "auth": "none",
                       "headers": {"anthropic-version": "2023-06-01", "user-agent": "claude-cli/2.1.278 (external, cli)",
                                   "anthropic-workspace-id": "wrkspc_test"}},
            "relay": {"protocol": "anthropic_messages", "base_url": upstream, "path": "/replay/anthropic_messages",
                      "auth": "none", "headers": {"user-agent": "claude-cli/2.1.278 (external, cli)"}},
        })
        self.config.write_text(json.dumps(config))
        (self.root / "data" / "format.json").write_text('{"version": 12}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        providers = json.loads(self.config.read_text())["providers"]
        self.assertEqual(providers["claude"]["headers"], {"anthropic-version": "2023-06-01", "anthropic-workspace-id": "wrkspc_test"})
        self.assertEqual(providers["relay"]["headers"], {"user-agent": "claude-cli/2.1.278 (external, cli)"})

    def test_migration_from_v10_removes_groups_and_retains_session_history(self):
        sid = self.create()
        self.enqueue(sid)
        before = self.api("GET", f"/api/sessions/{sid}/entries")["items"]
        self.stop()
        with sqlite3.connect(self.root / "data" / "management.sqlite") as db:
            db.executescript("""
                CREATE TABLE groups(id TEXT PRIMARY KEY, name TEXT, created_by TEXT, created_at INTEGER, updated_at INTEGER, relays INTEGER);
                CREATE TABLE group_members(group_id TEXT, session_id TEXT, position INTEGER);
                CREATE TABLE group_messages(group_id TEXT, seq INTEGER, at INTEGER, author_kind TEXT, author_id TEXT, author_name TEXT, text TEXT, attachments TEXT, note TEXT);
                INSERT INTO group_messages VALUES('old', 99, 0, 'wish', NULL, NULL, 'Paused', NULL, 'relay_limit');
            """)
        config = json.loads(self.config.read_text())
        config["groups"] = {"relay_limit": 20}
        self.config.write_text(json.dumps(config))
        (self.root / "data" / "format.json").write_text('{"version": 10}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        self.assertNotIn("groups", json.loads(self.config.read_text()))
        with contextlib.closing(sqlite3.connect(self.root / "data" / "management.sqlite")) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"groups", "group_members", "group_messages"}.isdisjoint(tables), tables)
            self.assertIsNotNone(db.execute("SELECT id FROM sessions WHERE id=?", (sid,)).fetchone())
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}/entries")["items"], before)

    def test_migration_adds_the_sessions_switch(self):
        sid = self.create()
        self.stop()
        with sqlite3.connect(self.root / "data" / "management.sqlite") as db:
            [record] = db.execute("SELECT record FROM sessions WHERE id=?", (sid,)).fetchone()
            value = json.loads(record)
            del value["session"]["tools"]["sessions"]
            db.execute("UPDATE sessions SET record=? WHERE id=?", (json.dumps(value), sid))
        config = json.loads(self.config.read_text())
        config.setdefault("defaults", {})["tools"] = {"shell": True, "ask_user": True, "mcp": True, "web_search": True, "web_fetch": True, "skills": True}
        self.config.write_text(json.dumps(config))
        (self.root / "data" / "format.json").write_text('{"version": 8}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        self.assertTrue(self.api("GET", f"/api/sessions/{sid}")["session"]["tools"]["sessions"])
        self.assertTrue(json.loads(self.config.read_text())["defaults"]["tools"]["sessions"])

    def test_migration_moves_groups_out_of_sessions(self):
        group, member = self.create(), self.create()
        for text, author in (("hello group", {"kind": "user"}), ("hi", {"kind": "session", "id": member, "name": "M"})):
            self.api("POST", f"/api/sessions/{group}/messages", {"User": {"content": [{"Text": {"text": text}}], "metadata": {"author": author}}}, 201)
        self.stop()
        # As format 9 kept a group: a session that never ran, its record of kind group, and members
        # whose records name their kind too.
        with contextlib.closing(sqlite3.connect(self.root / "data" / "management.sqlite")) as db:
            for sid in (group, member):
                [record] = db.execute("SELECT record FROM sessions WHERE id=?", (sid,)).fetchone()
                value = json.loads(record)
                value["session"]["kind"] = "group" if sid == group else "session"
                if sid == group:
                    value["session"]["members"] = [member]
                    value["session"]["name"] = "Old group"
                db.execute("UPDATE sessions SET record=? WHERE id=?", (json.dumps(value), sid))
            db.commit()
        (self.root / "data" / "format.json").write_text('{"version": 9}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        self.api("GET", f"/api/sessions/{group}", expected=404)
        self.assertNotIn("kind", self.api("GET", f"/api/sessions/{member}")["session"])
        # Nothing of the old session is left in the engine's store.
        with contextlib.closing(sqlite3.connect(self.root / "data" / "wish.sqlite")) as db:
            key = "session/" + group.encode().hex()
            self.assertEqual(db.execute("SELECT count(*) FROM wish_list_keys WHERE name LIKE ?", (key + "/%",)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM wish_objects WHERE name=?", (key,)).fetchone()[0], 0)

    def test_migration_adds_the_skills_switch(self):
        on, off = self.create(), self.create()
        self.stop()
        with sqlite3.connect(self.root / "data" / "management.sqlite") as db:
            for sid in (on, off):
                [record] = db.execute("SELECT record FROM sessions WHERE id=?", (sid,)).fetchone()
                value = json.loads(record)
                del value["session"]["tools"]["skills"]
                if sid == off:
                    value["session"]["tools"]["skills"] = False
                db.execute("UPDATE sessions SET record=? WHERE id=?", (json.dumps(value), sid))
        config = json.loads(self.config.read_text())
        config.setdefault("defaults", {})["tools"] = {"shell": True, "ask_user": True, "mcp": True, "web_search": True}
        self.config.write_text(json.dumps(config))
        (self.root / "data" / "format.json").write_text('{"version": 6}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        self.assertTrue(self.api("GET", f"/api/sessions/{on}")["session"]["tools"]["skills"])
        # A switch already there stays as it was.
        self.assertFalse(self.api("GET", f"/api/sessions/{off}")["session"]["tools"]["skills"])
        self.assertTrue(json.loads(self.config.read_text())["defaults"]["tools"]["skills"])

    def test_migration_switches_mcp_on_and_keeps_a_copy(self):
        sid = self.mcp_session(mcp=False)
        self.as_before_migrations(mcp=False)
        self.start()
        self.assertIn("migrating", (self.root / "server.log").read_text())
        self.assertEqual(self.format_version(), 25)
        self.assertTrue(self.api("GET", f"/api/sessions/{sid}")["session"]["tools"]["mcp"])
        self.assertEqual(json.loads(self.config.read_text())["defaults"]["tools"]["mcp"], True)
        self.assertEqual(self.api("GET", "/api/defaults")["defaults"]["tools"]["mcp"], True)
        [backup] = (self.root / "data" / "backups").iterdir()
        self.assertTrue(backup.name.startswith("before-migration-0-to-25-"), backup.name)
        self.assertEqual(sorted(p.name for p in backup.iterdir()), ["config.json", "management.sqlite", "wish.sqlite"])
        self.assertFalse(json.loads((backup / "config.json").read_text())["defaults"]["tools"]["mcp"])
        with sqlite3.connect(backup / "management.sqlite") as db:
            [record] = db.execute("SELECT record FROM sessions WHERE id=?", (sid,)).fetchone()
        self.assertFalse(json.loads(record)["session"]["tools"]["mcp"])
        # Migrated once: the next start leaves everything as it is.
        self.stop(); self.start()
        self.assertEqual(len(list((self.root / "data" / "backups").iterdir())), 1)

    def test_migration_refuses_newer_data_and_changes_nothing_when_a_step_fails(self):
        first, second = self.mcp_session(mcp=False), self.mcp_session(mcp=False)
        self.as_before_migrations(mcp=False)
        (self.root / "data" / "format.json").write_text('{"version": 999}')
        result = self.run_binary()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("written by a newer build (format 999; this build reads format 25)", result.stderr)
        (self.root / "data" / "format.json").unlink()
        with sqlite3.connect(self.root / "data" / "management.sqlite") as db:
            db.execute("UPDATE sessions SET record='not json' WHERE id=?", (second,))
        config = self.config.read_text()
        result = self.run_binary()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"step 1: session {second}", result.stderr)
        self.assertIn("nothing was changed; a copy taken before migrating is in", result.stderr)
        self.assertEqual(self.config.read_text(), config)
        self.assertFalse((self.root / "data" / "format.json").exists())
        with sqlite3.connect(self.root / "data" / "management.sqlite") as db:
            [record] = db.execute("SELECT record FROM sessions WHERE id=?", (first,)).fetchone()
        self.assertFalse(json.loads(record)["session"]["tools"]["mcp"])

    def test_migration_deletes_tool_batches_finished_runs_left_behind(self):
        sid = self.create(model="tool", shell=True)
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "go"}, expected=202)
        for _ in range(400):
            if "hello from upstream" in json.dumps(self.api("GET", f"/api/sessions/{sid}/history")) and not self.api("GET", f"/api/sessions/{sid}")["status"]["running"]:
                break
            time.sleep(.025)
        else:
            self.fail("the tool turn did not finish")
        kind, database = "wish_core::session::machine::state::ToolExecution", self.root / "data" / "wish.sqlite"
        def batches():
            with sqlite3.connect(database) as db:
                return sorted(name for (name,) in db.execute("SELECT name FROM wish_lists WHERE kind=?", (kind,)))
        # A finished turn deletes its batch; the tool result is an entry.
        self.assertEqual(batches(), [])
        self.assertIn("shell-ok", json.dumps(self.api("GET", f"/api/sessions/{sid}/entries?limit=100")))
        self.stop()
        key = "session/" + sid.encode().hex()
        left, named = f"{key}/lists/900", f"{key}/lists/901"
        with sqlite3.connect(database) as db:
            for name in (left, named):
                db.execute("INSERT INTO wish_list_keys(name) VALUES(?)", (name,))
                db.execute("INSERT INTO wish_lists(name,kind,length) VALUES(?,?,0)", (name, kind))
            [list_id] = db.execute("SELECT id FROM wish_list_keys WHERE name=?", (left,)).fetchone()
            db.execute("INSERT INTO wish_items(list,position,value) VALUES(?,0,?)", (list_id, b'{"left":"behind"}'))
            db.execute("UPDATE wish_lists SET length=1 WHERE name=?", (left,))
            [value] = db.execute("SELECT value FROM wish_objects WHERE name=?", (key,)).fetchone()
            record = json.loads(value)
            record["state"] = {"ExecutingTools": {"turn": 1, "batch": named}}
            db.execute("UPDATE wish_objects SET value=? WHERE name=?", (json.dumps(record).encode(), key))
        (self.root / "data" / "format.json").write_text('{"version": 2}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        # A session still executing tools keeps the batch its state names...
        self.assertEqual(batches(), [named])
        # ...until it is settled, which finishes the batch like any other.
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}")["status"]["phase"], "Suspended")
        self.assertEqual(batches(), [])

    def test_migration_deletes_the_lists_replaced_standbys_left_behind(self):
        sid = self.create()
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "a note about pelicans"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        # Clearing the context prepares the standby anew, which deletes the list it had.
        self.api("POST", f"/api/sessions/{sid}/context/clear")
        kind, database = "wish_core::session::history::entry::EntryId", self.root / "data" / "wish.sqlite"
        def lists():
            with contextlib.closing(sqlite3.connect(database)) as db:
                return sorted(name for (name,) in db.execute("SELECT name FROM wish_lists WHERE kind=?", (kind,)))
        def contexts():
            generations = self.api("GET", f"/api/sessions/{sid}/generations")["items"]
            return generations, [self.api("GET", f"/api/sessions/{sid}/generations/{generation['id']}/entries")
                                 for generation in generations]
        key = "session/" + sid.encode().hex()
        generations, entries = contexts()
        named = sorted([f"{key}/queue"] + [generation["entries"] for generation in generations])
        self.assertEqual(lists(), named)
        self.stop()
        # As an older build left it: a replaced standby's list beside the ones the session names, and
        # an entry list no session owns.
        left, foreign = f"{key}/lists/900", "elsewhere/lists/0"
        with contextlib.closing(sqlite3.connect(database)) as db:
            for name in (left, foreign):
                db.execute("INSERT INTO wish_list_keys(name) VALUES(?)", (name,))
                db.execute("INSERT INTO wish_lists(name,kind,length) VALUES(?,?,1)", (name, kind))
                [list_id] = db.execute("SELECT id FROM wish_list_keys WHERE name=?", (name,)).fetchone()
                db.execute("INSERT INTO wish_items(list,position,value) VALUES(?,0,?)", (list_id, b"0"))
            db.commit()
        (self.root / "data" / "format.json").write_text('{"version": 5}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        self.assertEqual(lists(), sorted(named + [foreign]))
        with contextlib.closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM wish_list_keys WHERE name=?", (left,)).fetchone()[0], 0)
        # Every list the session names reads as it did.
        self.assertEqual(contexts(), (generations, entries))
        self.assertIn("pelicans", json.dumps(self.api("GET", f"/api/sessions/{sid}/history")))
        # Repeated, the step deletes nothing more.
        self.stop()
        shutil.rmtree(self.root / "data" / "backups")
        (self.root / "data" / "format.json").write_text('{"version": 5}')
        self.start()
        self.assertEqual(lists(), sorted(named + [foreign]))
        self.assertEqual(contexts(), (generations, entries))

    def test_migration_keeps_only_the_short_outcome(self):
        failed, stopped, completed = self.create(), self.create(), self.create()
        for sid in (failed, stopped, completed):
            self.enqueue(sid)
            self.api("POST", f"/api/sessions/{sid}/run", expected=202)
            self.wait_finished(sid)
        self.stop()
        # As an older build saved them: the outcome with the partial or whole response behind it.
        outcomes = {
            failed: {"StreamFailed": {"reason": "Timeout", "partial": {"text": "retained partial"}}},
            stopped: {"ModelStopped": {"stop_reason": "Length", "messages": [{"Assistant": {"content": []}}]}},
        }
        database = self.root / "data" / "management.sqlite"
        def records():
            with contextlib.closing(sqlite3.connect(database)) as db:
                return {sid: json.loads(record) for sid, record in db.execute("SELECT id, record FROM sessions")}
        with contextlib.closing(sqlite3.connect(database)) as db:
            for sid, outcome in outcomes.items():
                [record] = db.execute("SELECT record FROM sessions WHERE id=?", (sid,)).fetchone()
                value = json.loads(record)
                value["status"]["last_operation"]["outcome"] = outcome
                db.execute("UPDATE sessions SET record=? WHERE id=?", (json.dumps(value), sid))
            db.commit()
        untouched = records()[completed]
        (self.root / "data" / "format.json").write_text('{"version": 4}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        listed = {item["session"]["id"]: item for item in self.api("GET", "/api/sessions")["items"]}
        self.assertEqual(listed[failed]["status"]["last_operation"]["outcome"], {"StreamFailed": {"reason": "Timeout"}})
        self.assertEqual(listed[stopped]["status"]["last_operation"]["outcome"], {"ModelStopped": {"stop_reason": "Length"}})
        self.assertEqual(listed[completed]["status"]["last_operation"]["outcome"], "Completed")
        self.assertEqual(records()[completed], untouched)
        # Repeated, the step changes nothing more. The first run's copy goes, as a second copy taken
        # within the same second would have its name.
        self.stop()
        migrated = records()
        shutil.rmtree(self.root / "data" / "backups")
        (self.root / "data" / "format.json").write_text('{"version": 4}')
        self.start()
        self.assertEqual(records(), migrated)

    def test_migration_compacts_storage(self):
        sid = self.create()
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "a note about pelicans"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.stop()
        data = self.root / "data"
        database = data / "wish.sqlite"
        stored = lambda: sum(path.stat().st_size for path in data.glob("wish.sqlite*"))
        rng = random.Random(7)
        # Closed before the server starts: only the last connection to close moves the WAL into the file.
        with contextlib.closing(sqlite3.connect(database)) as db:
            # As an older build left it: no auto-vacuum, and the search index still holding the text
            # of history deleted since.
            db.execute("PRAGMA auto_vacuum=NONE")
            db.execute("VACUUM")
            [list_id] = db.execute("SELECT list FROM wish_history_index LIMIT 1").fetchone()
            for sequence in range(100000, 100200):
                text = "".join(rng.choice(string.ascii_lowercase + " ") for _ in range(4000))
                db.execute("INSERT INTO wish_history_index(list,sequence,recorded_at,generation,item_kind,metadata) VALUES(?,?,0,0,'message',?)",
                    (list_id, sequence, json.dumps({"pad": text})))
            db.commit()
            db.execute("DELETE FROM wish_history_index WHERE sequence >= 100000")
            db.commit()
        before = stored()
        (data / "format.json").write_text('{"version": 3}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        self.assertLess(stored(), before / 3, before)
        with contextlib.closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
        # The copy the migration took is not Wish's data, and storage figures leave it out.
        [copy] = (data / "backups").iterdir()
        copied = sum(path.stat().st_size for path in copy.iterdir())
        storage = self.api("GET", "/api/storage")["bytes"]
        on_disk = sum(path.stat().st_size for path in data.rglob("*") if path.is_file() and not path.is_symlink())
        self.assertEqual(storage["total"], storage["blobs"] + storage["executions"] + storage["session_data"] + storage["service_data"])
        self.assertLessEqual(storage["total"], on_disk - copied)
        # The migrated history index still queries what was said.
        found = self.api("POST", f"/api/sessions/{sid}/history/query", {"filter": {"message_types": ["user"]}, "page": {"limit": 10}})
        self.assertEqual(len(found["items"]), 1)
        seq = found["items"][0]["record"]["sequence"]
        self.assertIn("pelicans", json.dumps(self.api("GET", f"/api/sessions/{sid}/history/{seq}")))

    def test_migration_adds_web_search_off_for_existing_sessions_and_borrows_codex(self):
        sid = self.create()
        self.stop()
        (self.root / "data" / "format.json").write_text('{"version": 1}')
        config = json.loads(self.config.read_text())
        config["providers"]["codex"] = self.codex_provider()
        config.setdefault("defaults", {})["tools"] = {"shell": True, "ask_user": True, "mcp": True}
        config.pop("search", None)
        self.config.write_text(json.dumps(config))
        with sqlite3.connect(self.root / "data" / "management.sqlite") as db:
            [record] = db.execute("SELECT record FROM sessions WHERE id=?", (sid,)).fetchone()
            value = json.loads(record)
            value["session"]["tools"].pop("web_search")
            db.execute("UPDATE sessions SET record=? WHERE id=?", (json.dumps(value), sid))
        self.start()
        self.assertEqual(self.format_version(), 25)
        self.assertFalse(self.api("GET", f"/api/sessions/{sid}")["session"]["tools"]["web_search"])
        migrated = json.loads(self.config.read_text())
        self.assertTrue(migrated["defaults"]["tools"]["web_search"])
        self.assertEqual(migrated["search"]["order"], ["chatgpt"])
        self.assertEqual(migrated["search"]["providers"]["chatgpt"]["credential_id"], migrated["providers"]["codex"]["credential_id"])
        self.assertTrue(self.api("GET", "/api/search/providers")["available"])

    def test_older_database_schema_is_refused_without_migration(self):
        self.stop()
        with sqlite3.connect(self.root / "data" / "wish.sqlite") as database:
            database.execute("PRAGMA user_version=3")
        env = dict(os.environ, WISH_TEST_TOKEN="test-secret")
        result = subprocess.run([str(self.binary), "--config", str(self.config)], env=env,
                                capture_output=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"unsupported database schema version: 3", result.stderr)

    def test_migration_lets_the_management_index_shrink(self):
        self.stop()
        path = self.root / "data" / "management.sqlite"
        with contextlib.closing(sqlite3.connect(path)) as db:
            # As an older build made it.
            db.execute("PRAGMA auto_vacuum=NONE")
            db.execute("VACUUM")
            self.assertEqual(db.execute("PRAGMA auto_vacuum").fetchone()[0], 0)
        (self.root / "data" / "format.json").write_text('{"version": 7}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        with contextlib.closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA auto_vacuum").fetchone()[0], 2)

    def test_history_delivery_migration_preserves_sessions(self):
        sid = self.create(shell=True)
        self.api("PUT", f"/api/sessions/{sid}/tools", {"history_search_delivery":"tool"})
        before = self.api("GET", f"/api/sessions/{sid}/context/inspect")["request"]["conversation"]
        config = self.api("GET", "/api/config")["config"]
        self.stop()
        with contextlib.closing(sqlite3.connect(self.root / "data" / "management.sqlite")) as db:
            record = json.loads(db.execute("SELECT record FROM sessions WHERE id=?", (sid,)).fetchone()[0])
            record["session"]["tools"].pop("history_search", None)
            record["session"]["tools"].pop("history_search_delivery", None)
            db.execute("UPDATE sessions SET record=? WHERE id=?", (json.dumps(record),sid))
            db.commit()
        config["defaults"]["tools"].pop("history_search", None)
        config["defaults"]["tools"].pop("history_search_delivery", None)
        self.config.write_text(json.dumps(config))
        (self.root / "data" / "format.json").write_text(json.dumps({"version":13}))
        self.start()
        self.assertEqual(self.api("GET", "/api/defaults")["defaults"]["tools"]["history_search_delivery"], "command")
        view = self.api("GET", f"/api/sessions/{sid}")
        self.assertEqual(view["session"]["tools"]["history_search_delivery"], "tool")
        self.assertEqual(self.api("GET", f"/api/sessions/{sid}/context/inspect")["request"]["conversation"], before)

    def test_migration_removes_groups_and_retains_sessions(self):
        sid = self.create()
        self.enqueue(sid)
        before = self.history_texts(sid)
        self.stop()
        gid = "d3856335-21cd-4572-96d2-d91a12cc5bb9"
        files = self.root / "data" / "blobs" / gid
        files.mkdir(parents=True)
        (files / "old-file").write_text("group attachment")
        with sqlite3.connect(self.root / "data" / "management.sqlite") as db:
            db.executescript("CREATE TABLE groups(id TEXT PRIMARY KEY); CREATE TABLE group_members(group_id TEXT); CREATE TABLE group_messages(group_id TEXT, text TEXT);")
            db.execute("INSERT INTO groups VALUES(?)", (gid,))
            db.execute("INSERT INTO group_members VALUES(?)", (gid,))
            db.execute("INSERT INTO group_messages VALUES(?, 'old transcript')", (gid,))
        (self.root / "data" / "format.json").write_text('{"version":14}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        self.assertEqual(self.history_texts(sid), before)
        self.assertFalse(files.exists())
        with sqlite3.connect(self.root / "data" / "management.sqlite") as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE name IN ('groups','group_members','group_messages','retired_group_blobs')").fetchall(), [])
        self.stop(); self.start()
        self.assertEqual(self.history_texts(sid), before)

    def test_migration_m0016_drops_history_search_tables_and_text_column(self):
        sid = self.create()
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "legacy searchable content"}, expected=202)
        self.wait_finished(sid)
        self.stop()

        data = self.root / "data"
        database = data / "wish.sqlite"
        with contextlib.closing(sqlite3.connect(database)) as db:
            db.executescript("""
                ALTER TABLE wish_history_index ADD COLUMN text TEXT NOT NULL DEFAULT '';
                UPDATE wish_history_index SET text = 'legacy searchable content';
                CREATE VIRTUAL TABLE wish_history_words USING fts5(text, content='wish_history_index', content_rowid='id');
                CREATE VIRTUAL TABLE wish_history_substrings USING fts5(text, content='wish_history_index', content_rowid='id', tokenize='trigram');
                CREATE TRIGGER wish_history_insert AFTER INSERT ON wish_history_index WHEN new.text != '' BEGIN
                    INSERT INTO wish_history_words(rowid, text) VALUES(new.id, new.text);
                    INSERT INTO wish_history_substrings(rowid, text) VALUES(new.id, new.text);
                END;
                CREATE TRIGGER wish_history_delete AFTER DELETE ON wish_history_index WHEN old.text != '' BEGIN
                    INSERT INTO wish_history_words(wish_history_words, rowid, text) VALUES('delete', old.id, old.text);
                    INSERT INTO wish_history_substrings(wish_history_substrings, rowid, text) VALUES('delete', old.id, old.text);
                END;
                INSERT INTO wish_history_words(wish_history_words) VALUES('rebuild');
                INSERT INTO wish_history_substrings(wish_history_substrings) VALUES('rebuild');
            """)
            db.commit()
        (data / "format.json").write_text('{"version": 15}')

        self.start()
        with contextlib.closing(sqlite3.connect(database)) as db:
            objects = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'wish_history_%'")}
            self.assertNotIn("wish_history_words", objects)
            self.assertNotIn("wish_history_substrings", objects)
            self.assertNotIn("wish_history_insert", objects)
            self.assertNotIn("wish_history_delete", objects)
            columns = {row[1] for row in db.execute("PRAGMA table_info(wish_history_index)")}
            self.assertNotIn("text", columns)

        # History query, read, and storage preview still work cleanly after migration.
        queried = self.api("POST", f"/api/sessions/{sid}/history/query", {"filter": {"message_types": ["user"]}, "page": {"limit": 10}})
        self.assertEqual(len(queried["items"]), 1)
        preview = self.api("GET", f"/api/storage/sessions/{sid}/preview")
        self.assertTrue(any("legacy searchable content" in item["text"] for item in preview["messages"]))

    def assert_session_parent_index(self, db):
        self.assertIn("parent_id", {row[1] for row in db.execute("PRAGMA table_info(sessions)")})
        self.assertEqual(db.execute("""
            SELECT name, "desc" FROM pragma_index_xinfo('sessions_parent') WHERE key=1 ORDER BY seqno
            """).fetchall(), [("parent_id", 0), ("updated_at", 1), ("id", 0)])

    def test_migration_m0017_adds_parent_id_column_and_index(self):
        parent, creator, child, legacy = (self.create() for _ in range(4))
        self.stop()
        data = self.root / "data"
        database = data / "management.sqlite"
        with contextlib.closing(sqlite3.connect(database)) as db, db:
            db.executescript("""
                DROP INDEX sessions_parent;
                ALTER TABLE sessions DROP COLUMN parent_id;
                UPDATE sessions SET record=json_remove(record, '$.session.parent_id');
            """)
            db.execute("UPDATE sessions SET record=json_set(record, '$.session.created_by', ?) WHERE id IN (?, ?)",
                       (creator, child, legacy))
            db.execute("UPDATE sessions SET record=json_set(record, '$.session.parent_id', ?) WHERE id=?",
                       (parent, child))
            before = db.execute("SELECT id, updated_at, record FROM sessions ORDER BY id").fetchall()
        (data / "format.json").write_text('{"version": 16}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        with contextlib.closing(sqlite3.connect(database)) as db:
            self.assert_session_parent_index(db)
            self.assertEqual(dict(db.execute("SELECT id, parent_id FROM sessions")),
                             {parent: None, creator: None, child: parent, legacy: None})
            self.assertEqual(db.execute("SELECT id, updated_at, record FROM sessions ORDER BY id").fetchall(), before)
        [backup] = (data / "backups").iterdir()
        self.assertTrue(backup.name.startswith("before-migration-16-to-25-"), backup.name)
        with contextlib.closing(sqlite3.connect(backup / "management.sqlite")) as db:
            self.assertNotIn("parent_id", {row[1] for row in db.execute("PRAGMA table_info(sessions)")})

    def test_m0017_is_idempotent_after_a_partially_upgraded_catalog(self):
        parent, other, stored, unfilled = (self.create() for _ in range(4))
        self.stop()
        data = self.root / "data"
        database = data / "management.sqlite"
        with contextlib.closing(sqlite3.connect(database)) as db, db:
            # The populated SQL parent wins over a stale descriptor; an empty column is backfilled.
            db.execute("""
                UPDATE sessions SET parent_id=?, record=json_set(record, '$.session.parent_id', ?) WHERE id=?
                """, (parent, other, stored))
            db.execute("UPDATE sessions SET record=json_set(record, '$.session.parent_id', ?) WHERE id=?",
                       (other, unfilled))
        def records():
            with contextlib.closing(sqlite3.connect(database)) as db:
                self.assert_session_parent_index(db)
                return db.execute("SELECT id, parent_id, record FROM sessions ORDER BY id").fetchall()
        (data / "format.json").write_text('{"version": 16}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        migrated = records()
        self.assertEqual({sid: (column, json.loads(record)["session"].get("parent_id"))
                          for sid, column, record in migrated},
                         {parent: (None, None), other: (None, None), stored: (parent, parent), unfilled: (other, other)})
        self.stop()
        shutil.rmtree(data / "backups")
        (data / "format.json").write_text('{"version": 16}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        self.assertEqual(records(), migrated)

    def test_m0017_accepts_an_empty_management_database_file(self):
        self.stop()
        data = self.root / "data"
        path = data / "management.sqlite"
        path.unlink()
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute("VACUUM")
        (data / "format.json").write_text('{"version": 16}')
        self.start()
        self.assertEqual(self.format_version(), 25)
        with contextlib.closing(sqlite3.connect(path)) as db:
            self.assert_session_parent_index(db)
            self.assertEqual(db.execute("SELECT count(*) FROM sessions").fetchone()[0], 0)

    def test_migration_m0022_moves_blob_metadata_links_websites_and_library_into_sqlite(self):
        import hashlib, uuid
        self.stop()
        data = self.root / "data"
        owner = str(uuid.uuid4())
        blob_dir = data / "blobs" / owner
        blob_dir.mkdir(parents=True, exist_ok=True)

        file_bytes = b"hello migrated sqlite blobs\n"
        file_id = hashlib.sha256(file_bytes).hexdigest()
        (blob_dir / file_id).write_bytes(file_bytes)
        (blob_dir / f"{file_id}.json").write_text(json.dumps({
            "id": file_id, "mime_type": "text/plain", "byte_count": len(file_bytes),
            "path": str(blob_dir / file_id), "linked": False,
        }))

        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        png_id = hashlib.sha256(png_bytes).hexdigest()
        (blob_dir / png_id).write_bytes(png_bytes)

        linked_source = self.root / "local-source.rs"
        linked_source.write_text("fn main() {}\n")
        link_id = hashlib.sha256(f"wish-local-file\0{linked_source}".encode()).hexdigest()
        (blob_dir / f"{link_id}.json").write_text(json.dumps({
            "id": link_id, "mime_type": "text/plain", "byte_count": 13,
            "path": str(linked_source), "linked": True,
        }))

        site_body = f"Wish-Website/1\n{uuid.uuid4()}\nhttp://127.0.0.1:5173/app"
        site_id = hashlib.sha256(site_body.encode()).hexdigest()
        (blob_dir / site_id).write_text(site_body)
        (blob_dir / f"{site_id}.json").write_text(json.dumps({
            "id": site_id, "mime_type": "application/vnd.wish.website",
            "byte_count": len(site_body), "path": str(blob_dir / site_id), "linked": False,
        }))

        folder_id = f"folder_{uuid.uuid4()}"
        bm_id = f"bookmark_{uuid.uuid4()}"
        (blob_dir / ".library.json").write_text(json.dumps({
            "version": 1,
            "entries": {
                file_id: {"visible": True, "pinned": True, "name": "notes.txt", "display_name": "My Notes"},
                link_id: {"visible": True, "pinned": False, "name": "local-source.rs"},
                site_id: {"visible": True, "pinned": False, "name": "Dev App"},
            },
            "folders": {folder_id: {"id": folder_id, "name": "Docs", "parent": None}},
            "locations": {file_id: folder_id},
            "bookmarks": {bm_id: {
                "id": bm_id, "seq": 4, "block": 0, "start": 0, "end": 5,
                "text": "hello", "name": "Greeting", "created_at": 1700000000000,
            }},
        }))
        (data / "format.json").write_text('{"version": 21}')

        self.start()
        self.assertEqual(self.format_version(), 25)
        self.assertFalse((blob_dir / ".library.json").exists())
        self.assertFalse((blob_dir / f"{file_id}.json").exists())
        self.assertFalse((blob_dir / f"{link_id}.json").exists())
        self.assertFalse((blob_dir / f"{site_id}.json").exists())
        self.assertFalse((blob_dir / site_id).exists())
        self.assertTrue((blob_dir / file_id).is_file())
        self.assertTrue((blob_dir / png_id).is_file())

        with contextlib.closing(sqlite3.connect(data / "management.sqlite")) as db:
            rows = {
                row[0]: row[1:]
                for row in db.execute(
                    "SELECT blob_id,kind,mime_type,source_path,url,visible,pinned,name,display_name,folder_id FROM blobs WHERE owner_id=?",
                    (owner,),
                )
            }
            self.assertEqual(rows[file_id], ("file", "text/plain", None, None, 1, 1, "notes.txt", "My Notes", folder_id))
            self.assertEqual(rows[png_id][:5], ("file", "image/png", None, None, 0))
            self.assertEqual(rows[link_id][:5], ("link", "text/plain", str(linked_source), None, 1))
            self.assertEqual(rows[site_id][:5], ("website", "application/vnd.wish.website", None, "http://127.0.0.1:5173/app", 1))
            self.assertEqual(db.execute("SELECT name FROM library_folders WHERE owner_id=?", (owner,)).fetchall(), [("Docs",)])
            self.assertEqual(db.execute("SELECT name FROM library_bookmarks WHERE owner_id=?", (owner,)).fetchall(), [("Greeting",)])

    def test_migration_23_deduplicates_events_reasoning_and_command_traces(self):
        sid = self.create(shell=True)
        self.enqueue(sid)
        self.stop()
        data = self.root / "data"
        with contextlib.closing(sqlite3.connect(data / "wish.sqlite")) as db, db:
            [(ev_list, ev_name)] = db.execute(
                "SELECT k.id, k.name FROM wish_list_keys k JOIN wish_lists l ON l.name=k.name "
                "WHERE l.kind='wish_core::session::history::event::SessionEvent'"
            ).fetchall()
            [(en_list, en_name)] = db.execute(
                "SELECT k.id, k.name FROM wish_list_keys k JOIN wish_lists l ON l.name=k.name "
                "WHERE l.kind='wish_core::session::history::entry::Entry'"
            ).fetchall()
            [(hist_list, hist_name)] = db.execute(
                "SELECT k.id, k.name FROM wish_list_keys k JOIN wish_lists l ON l.name=k.name "
                "WHERE l.kind='wish_core::session::history::HistoryRecord'"
            ).fetchall()
            ev_next = db.execute("SELECT length FROM wish_lists WHERE name=?", (ev_name,)).fetchone()[0]
            en_next = db.execute("SELECT length FROM wish_lists WHERE name=?", (en_name,)).fetchone()[0]
            hist_next = db.execute("SELECT length FROM wish_lists WHERE name=?", (hist_name,)).fetchone()[0]

            # Append a summary entry + two reasoning entries (one duplicate display, one distinct summary).
            entries_to_add = [
                {"id": en_next, "origin": "Summary", "recorded_at": 1700000000000, "model_call_id": None, "message": {"User": {"content": [{"Text": {"text": "kept summary"}}]}}},
                {"id": en_next + 1, "origin": "Model", "recorded_at": 1700000000000, "model_call_id": None, "message": {"Reasoning": {"plaintext": "same thought", "display": "same thought", "signature": "", "ciphertext": ""}}},
                {"id": en_next + 2, "origin": "Model", "recorded_at": 1700000000000, "model_call_id": None, "message": {"Reasoning": {"plaintext": "full thought", "display": "short summary", "signature": "", "ciphertext": ""}}},
            ]
            for offset, payload in enumerate(entries_to_add):
                db.execute("INSERT INTO wish_items(list, position, value) VALUES(?, ?, ?)", (en_list, en_next + offset, json.dumps(payload).encode()))
            db.execute("UPDATE wish_lists SET length=? WHERE name=?", (en_next + len(entries_to_add), en_name))

            events_to_add = [
                ("ToolStarted", {"ToolStarted": {"call_id": "c1", "name": "shell", "arguments": {"command": "big" * 500, "path": "/tmp/a"}}}),
                ("ToolFinished", {"ToolFinished": {"call": {"call_id": "c1", "name": "shell", "arguments": {"command": "big" * 500}}, "outcome": {"Success": {"stdout": "huge" * 500}}}}),
                ("UpstreamCompactionCompleted", {"UpstreamCompactionCompleted": {"conversation": [], "usage": {"input_tokens": 1, "output_tokens": 1}}}),
                ("CompactionSummary", {"CompactionSummary": {"generation": 0, "source_start": 0, "source_end": 1, "entry": en_next, "response": {"messages": [{"Assistant": {"content": [{"Text": {"text": "kept summary"}}]}}], "stop_reason": "EndTurn", "usage": {"input_tokens": 1, "output_tokens": 1}}}}),
                ("Application", {"Application": {"type": "command_tool_use", "call_id": "u1", "name": "task", "arguments": {"action": "list"}}}),
                ("Application", {"Application": {"type": "command_tool_result", "call_id": "u1", "name": "task", "content": {"status": "success", "output": {"tasks": ["x" * 1000]}}}}),
                ("Application", {"Application": {"type": "command_tool_use", "call_id": "u2", "name": "task", "arguments": {"action": "execute", "operation": {"operation": "poll", "execution_id": "e1"}}}}),
            ]
            for offset, (ev_type, payload) in enumerate(events_to_add):
                ev_pos = ev_next + offset
                seq = hist_next + offset
                db.execute("INSERT INTO wish_items(list, position, value) VALUES(?, ?, ?)", (ev_list, ev_pos, json.dumps(payload).encode()))
                record = {"sequence": seq, "generation": 0, "item": {"Event": ev_pos}, "recorded_at": 1700000000000, "model_call_id": None}
                db.execute("INSERT INTO wish_items(list, position, value) VALUES(?, ?, ?)", (hist_list, seq, json.dumps(record).encode()))
                db.execute(
                    "INSERT INTO wish_history_index(list, sequence, recorded_at, generation, item_kind, event_type, metadata) VALUES(?, ?, ?, 0, 'event', ?, 'null')",
                    (hist_list, seq, 1700000000000, ev_type),
                )
            db.execute("UPDATE wish_lists SET length=? WHERE name=?", (ev_next + len(events_to_add), ev_name))
            db.execute("UPDATE wish_lists SET length=? WHERE name=?", (hist_next + len(events_to_add), hist_name))
        (data / "format.json").write_text('{"version": 22}')

        self.start()
        self.assertEqual(self.format_version(), 25)
        with contextlib.closing(sqlite3.connect(data / "wish.sqlite")) as db:
            ev_rows = {
                pos - ev_next: raw
                for pos, raw in db.execute(
                    "SELECT position, value FROM wish_items WHERE list=? AND position>=?", (ev_list, ev_next)
                )
            }
            self.assertEqual(json.loads(ev_rows[0])["ToolStarted"]["arguments"], {"path": "/tmp/a"})
            tf = json.loads(ev_rows[1])["ToolFinished"]
            self.assertNotIn("arguments", tf["call"])
            self.assertNotIn("outcome", tf)
            self.assertEqual(tf["status"], "success")
            self.assertEqual(json.loads(ev_rows[2])["UpstreamCompactionCompleted"], {})
            cs = json.loads(ev_rows[3])["CompactionSummary"]
            self.assertNotIn("response", cs)
            cmd_use = json.loads(ev_rows[4])["Application"]
            self.assertEqual(cmd_use, {"type": "command_tool_use", "name": "task", "arguments": {"action": "list"}})
            self.assertEqual(ev_rows[5], b"")  # command_tool_result retired
            self.assertEqual(ev_rows[6], b"")  # task poll retired
            remaining_seqs = {
                row[0]
                for row in db.execute(
                    "SELECT sequence FROM wish_history_index WHERE list=? AND sequence>=?", (hist_list, hist_next)
                )
            }
            self.assertNotIn(hist_next + 5, remaining_seqs)
            self.assertNotIn(hist_next + 6, remaining_seqs)

            en_rows = {
                pos - en_next: json.loads(raw)["message"]
                for pos, raw in db.execute(
                    "SELECT position, value FROM wish_items WHERE list=? AND position>=?", (en_list, en_next)
                )
            }
            self.assertNotIn("display", en_rows[1]["Reasoning"])
            self.assertEqual(en_rows[2]["Reasoning"]["display"], "short summary")

        # History endpoint still projects CompactionSummary text from its canonical summary entry.
        history = self.api("GET", f"/api/sessions/{sid}/history?limit=100")["items"]
        compaction = [item for item in history if item["content"]["kind"] == "event" and "CompactionSummary" in item["content"]["value"]]
        self.assertEqual(compaction[0]["content"]["value"]["CompactionSummary"]["content"], [{"Text": {"text": "kept summary"}}])

    def test_migration_24_promotes_legacy_reply_references(self):
        sid = self.create()
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "hi"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.stop()
        data = self.root / "data"
        ref_id = "d" * 64
        crop_id = "e" * 64
        file_id = "f" * 64
        ref = {
            "id": ref_id, "session": sid, "source": "message_1", "seq": 1, "block": 0,
            "start": 0, "end": 4, "text": "body", "label": "body", "imageId": crop_id,
            "region": {"x": 1, "y": 2, "width": 3, "height": 4, "sourceWidth": 10, "sourceHeight": 10, "unit": "px"},
        }
        legacy_meta = {
            "custom": {
                "reply_references": [ref],
                "reply_sources": {"message_1": True},
                "reply_draft": f"Explain <reply-{ref_id}> and <file-{file_id}>",
            },
            "attachments": [
                {"id": crop_id, "kind": "image", "name": "crop.png", "placeholder": f"<image-{crop_id}>"},
                {"id": file_id, "kind": "file", "name": "doc.txt", "placeholder": f"<file-{file_id}>"},
            ],
            "input_text": "[Reference: body] ...\n",
            "input_parts": [{"type": "text", "text": "[Reference: body] ...\n"}],
        }
        with contextlib.closing(sqlite3.connect(data / "wish.sqlite")) as db, db:
            [(en_list,)] = db.execute(
                "SELECT k.id FROM wish_list_keys k JOIN wish_lists l ON l.name=k.name "
                "WHERE l.kind='wish_core::session::history::entry::Entry'"
            ).fetchall()
            user_rows = [
                (pos, json.loads(raw))
                for pos, raw in db.execute("SELECT position, value FROM wish_items WHERE list=? AND length(value)>0", (en_list,))
                if b'"User"' in raw
            ]
            pos, entry = user_rows[-1]
            entry["message"]["User"]["metadata"] = legacy_meta
            db.execute("UPDATE wish_items SET value=? WHERE list=? AND position=?", (json.dumps(entry).encode(), en_list, pos))
            db.execute("UPDATE wish_history_index SET metadata=? WHERE message_type='user'", (json.dumps(legacy_meta),))
        (data / "format.json").write_text('{"version": 23}')

        self.start()
        self.assertEqual(self.format_version(), 25)
        links = self.api("POST", f"/api/sessions/{sid}/history/replies", {"source": "message_1"})["items"]
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["references"], [ref])
        with contextlib.closing(sqlite3.connect(data / "wish.sqlite")) as db:
            [(raw,)] = db.execute("SELECT value FROM wish_items WHERE list=? AND position=?", (en_list, pos)).fetchall()
            meta = json.loads(raw)["message"]["User"]["metadata"]
            self.assertIsNone(meta["custom"])
            self.assertEqual(meta["references"], [ref])
            self.assertEqual(meta["reference_sources"], {"message_1": True})
            self.assertEqual(meta["input_text"], f"Explain <reply-{ref_id}> and <file-{file_id}>")
            self.assertEqual([a["id"] for a in meta["attachments"]], [file_id])
            self.assertEqual(
                meta["input_parts"],
                [
                    {"type": "text", "text": "Explain "},
                    {"type": "reference", "index": 0},
                    {"type": "text", "text": " and "},
                    {"type": "attachment", "index": 0},
                ],
            )
