import http.client
import json
import time

from wish_test.server import ServerTestCase, paired_operator

class UsageTests(ServerTestCase):
    def test_statistics_rankings_and_sparse_heat(self):
        a,b = self.create(), self.create()
        with self.management() as db:
            for i,(sid,model,at,n) in enumerate([(a,'x',0,8),(a,'y',5,4),(b,'x',6,7),('gone','x',7,2),(a,'x',10,100)]):
                record = json.dumps(dict(status='Completed',usage=dict(input_tokens=n,output_tokens=1,cached_input_tokens=1)))
                db.execute('INSERT INTO calls VALUES(?,?,?,?,?,?)',(sid,i+1,'mock',model,at,record))
            db.commit()
        data = self.api('GET','/api/usage/sessions?from_ms=0&to_ms=10')['sessions']
        self.assertEqual({r['id']:r['totals']['tokens']['total_tokens'] for r in data},{a:14,b:8,'gone':3})
        self.assertEqual([r['id'] for r in data if r['deleted']],['gone'])
        self.assertEqual(sum(r['totals']['cache']['read_input_tokens'] for r in data),4)
        totals=self.api('GET','/api/usage?totals_only=true&from_ms=0&to_ms=10')
        self.assertNotIn('account_quota',totals)
        self.assertEqual(totals['statistics']['totals']['tokens']['total_tokens'],25)
        daily=self.api('GET','/api/usage/daily?days=1&end_date=1970-01-01&tz_offset_minutes=0&bucket_ms=43200000')
        self.assertEqual({m['model']:m['points'] for m in daily['models']},{'x':[[0,121]],'y':[[0,5]]})
        self.assertEqual([b['total_tokens'] for b in daily['buckets']],[126,0])
        self.api('GET','/api/usage/sessions?from_ms=10&to_ms=10',expected=400)

    def test_quota_history_preserves_resets_and_extrema(self):
        label = json.dumps(dict(protocol='demo', unit='unknown'))
        with self.management() as db:
            db.executemany("INSERT INTO quota_samples(provider,account,kind,meter,unit,at_ms,value,label,source) VALUES('p','a','percent','primary','%',?,?,?,'reply')",
                           [(i, {1: 70, 500: 0, 501: 100, 3000: 71}.get(i, 50), label) for i in range(1, 3001)])
            db.commit()
        [latest] = self.api('GET','/api/usage/accounts')['latest']
        self.assertEqual(latest['points'],[[3000,71]])
        [week] = self.api('GET', '/api/usage')['account_quota']
        points = week['points']
        self.assertLessEqual(len(points), 1000)
        self.assertEqual((week['count'], points[0], points[-1]), (3000, [1, 70], [3000, 71]))
        self.assertEqual([p for p in points if p[1] in (0, 100)], [[500, 0], [501, 100]])
        [detail] = self.api('GET', '/api/usage?from_ms=490&to_ms=510')['account_quota']
        self.assertEqual(len(detail['points']), 20)

    def test_per_second_stream_samples(self):
        request = {"model": "sampled", "stream": True, "tools": [], "conversation": [{"User": {"content": [{"Text": {"text": "hello"}}]}}]}
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        path, headers = paired_operator("/api/providers/mock/call", {
            "Content-Type": "application/json", "Authorization": "Bearer test-secret"})
        connection.request("POST", path, json.dumps(request), headers)
        self.assertIn("event: done", connection.getresponse().read().decode())
        connection.close()
        def samples():
            data = self.api("GET", "/api/usage/series?window=1d")
            self.assertEqual(data["sampling"]["bytes_per_token"], 4)
            return [s for g in data["groups"] for s in g["samples"]]
        for _ in range(40):
            points = samples()
            if len(points) == 3:
                break
            time.sleep(.05)
        self.assertEqual(len(points), 3)
        self.assertEqual(len({s["attempt_id"] for s in points}), 1)
        self.assertEqual(sum(s["output_bytes"] for s in points), len("retained partial"))
        self.assertEqual(sum(s["output_tokens"] for s in points), len("retained partial") / 4)
        self.assertEqual(points[1]["tps"], 0)
        self.assertTrue(0 < points[-1]["duration_ms"] < 1000)
        for point in points:
            self.assertAlmostEqual(point["tps"], point["output_tokens"] * 1000 / point["duration_ms"])
        request["stream"] = False
        self.api("POST", "/api/providers/mock/call", request)
        self.stop()
        self.start()
        self.assertEqual(samples(), points)

    def test_stream_samples_merge_past_their_limit(self):
        self.stop()
        # Two sessions' samples of one model: a second-by-second stretch, then samples a minute apart.
        rows = []
        for session in ("a", "b"):
            rows += [(f"{session}-dense", session, "mock", "m", 1_000_000 + i * 1000, 1000, 40 + i) for i in range(100)]
            rows += [(f"{session}-sparse-{i}", session, "mock", "m", 2_000_000 + i * 60_000, 1000, 400) for i in range(20)]
        with self.management() as db:
            db.executemany("INSERT INTO stream_samples(attempt_id,session,provider,model,at_ms,duration_ms,output_bytes) VALUES(?,?,?,?,?,?,?)", rows)
            db.commit()
        totals = "SELECT session,SUM(output_bytes),SUM(duration_ms) FROM stream_samples GROUP BY session ORDER BY session"
        with self.management() as db:
            before = db.execute(totals).fetchall()
        config = json.loads(self.config.read_text())
        config["usage"] = {"stream_sample_limit": 200}
        self.config.write_text(json.dumps(config))
        self.start()
        # Past the limit at startup, merged down to nine-tenths of it: the closest samples first,
        # each session's output and streaming time as they were.
        self.assertEqual(self.api("GET", "/api/storage")["stream_samples"], {"count": 180, "limit": 200})
        with self.management() as db:
            self.assertEqual(db.execute(totals).fetchall(), before)
            self.assertEqual(db.execute("SELECT count(*) FROM stream_samples WHERE attempt_id LIKE '%sparse%' AND duration_ms=1000").fetchone()[0], 40)
            self.assertEqual(db.execute("SELECT max(duration_ms) FROM stream_samples").fetchone()[0], 2000)
        # A lower limit applies on saving.
        snapshot = self.api("GET", "/api/config")
        self.assertEqual(snapshot["config"]["usage"], {"stream_sample_limit": 200})
        snapshot["config"]["usage"]["stream_sample_limit"] = 100
        snapshot = self.api("PUT", "/api/config", snapshot)
        for _ in range(100):
            count = self.api("GET", "/api/storage")["stream_samples"]["count"]
            if count == 90:
                break
            time.sleep(.05)
        self.assertEqual(count, 90)
        with self.management() as db:
            self.assertEqual(db.execute(totals).fetchall(), before)
        snapshot["config"]["usage"]["stream_sample_limit"] = 50
        self.assertIn("at least 100", self.api("PUT", "/api/config", snapshot, expected=400)["error"]["message"])
        snapshot["config"]["usage"]["stream_sample_limit"] = None
        self.api("PUT", "/api/config", snapshot)
        self.assertEqual(self.api("GET", "/api/storage")["stream_samples"], {"count": 90, "limit": None})

    def test_storage_tells_what_each_database_holds(self):
        sid = self.create()
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "a note about storage"}, expected=202)
        self.wait_finished(sid)
        storage = self.api("GET", "/api/storage")
        detail = self.api("GET", "/api/storage/detail")
        self.assertEqual([row["kind"] for row in detail["session_data"]],
            ["sessions", "history_index", "messages", "events", "history", "context", "model_calls", "queue", "other", "free", "journal"])
        self.assertEqual([row["kind"] for row in detail["service_data"]], ["sessions", "calls", "stream_samples", "other", "free", "journal"])
        for name in ("session_data", "service_data"):
            rows = {row["kind"]: row["bytes"] for row in detail[name]}
            # The kinds add up to the files: the database's pages, free ones included, and its journal.
            self.assertEqual(sum(rows.values()), storage["bytes"][name], (name, rows))
            self.assertTrue(all(bytes >= 0 for bytes in rows.values()))
        rows = {row["kind"]: row["bytes"] for row in detail["session_data"]}
        for kind in ("sessions", "history_index", "messages", "events", "history"):
            self.assertGreater(rows[kind], 0, kind)
        rows = {row["kind"]: row["bytes"] for row in detail["service_data"]}
        self.assertGreater(rows["sessions"], 0)
        self.assertGreater(rows["calls"], 0)

    def test_deleted_sessions_usage_stays_until_pruned(self):
        # The usage sampler requires measurable time between streamed events.
        kept, gone = self.create(stream=True), self.create(model="sampled", stream=True)
        for sid in (kept, gone):
            self.api("POST", f"/api/sessions/{sid}/input", {"text": "hello"}, expected=202)
            self.wait_finished(sid)
        attempts = lambda: self.api("GET", "/api/usage")["statistics"]["model_attempts"]
        # A run's calls are recorded after it finishes: wait for both sessions' to land.
        for _ in range(100):
            if attempts() >= 2:
                break
            time.sleep(.05)
        total = attempts()
        self.api("DELETE", f"/api/sessions/{gone}", expected=204)
        # The statistics still count what the deleted session spent, and storage says what it left.
        self.assertEqual(attempts(), total)
        for _ in range(100):
            leftover = self.api("GET", "/api/storage")["leftover_usage"]
            if leftover["calls"] and leftover["stream_samples"]:
                break
            time.sleep(.05)
        self.assertGreater(leftover["calls"], 0)
        self.assertGreater(leftover["stream_samples"], 0)
        pruned = self.api("POST", "/api/storage/prune-usage")
        self.assertEqual((pruned["calls"], pruned["stream_samples"]), (leftover["calls"], leftover["stream_samples"]))
        self.assertLessEqual(pruned["database"]["after"], pruned["database"]["before"])
        self.assertEqual(self.api("GET", "/api/storage")["leftover_usage"], {"calls": 0, "stream_samples": 0})
        # The session still there keeps its usage.
        self.assertEqual(attempts(), total - leftover["calls"])
        self.assertGreater(attempts(), 0)
        self.assertGreater(self.api("GET", f"/api/sessions/{kept}/usage")["statistics"]["model_attempts"], 0)

    def test_provider_samples_survive_pruning_an_empty_session_catalog(self):
        for archive in (False, True):
            with self.subTest(archive=archive):
                with self.management() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM sessions").fetchone()[0], 0)
                    db.executemany("INSERT OR REPLACE INTO stream_samples VALUES(?,?,?,?,?,?,?)", [
                        ("provider-call", None, "mock", "model", 1000, 1000, 8),
                        ("session-call", "removed", "mock", "model", 1000, 1000, 16),
                    ])
                    db.commit()
                self.assertEqual(self.api("GET", "/api/storage")["leftover_usage"]["stream_samples"], 1)
                result = self.api("POST", "/api/storage/prune-usage", {"archive": archive})
                self.assertEqual(result["stream_samples"], 1)
                with self.management() as db:
                    self.assertEqual(db.execute("SELECT attempt_id FROM stream_samples").fetchall(), [("provider-call",)])
