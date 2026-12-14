"""Concurrent relation edits against a disposable Wish server (no model calls)."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import threading

from wish_test.server import ServerTestCase, paired_operator


class SubagentConcurrencyTests(ServerTestCase):
    def test_opposite_mounts_cannot_commit_a_cycle(self):
        left, right = self.create(), self.create()
        gate = threading.Barrier(2)

        def mount(target, parent):
            client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                gate.wait(timeout=3)
                path, headers = paired_operator(f"/api/sessions/{target}/parent", {
                    "Authorization": "Bearer test-secret", "Content-Type": "application/json"})
                client.request("POST", path, json.dumps({"parent": parent}), headers)
                result = client.getresponse()
                return target, result.status, json.loads(result.read())
            finally:
                client.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(mount, left, right), pool.submit(mount, right, left)]
            outcomes = sorted((f.result(timeout=8) for f in futures), key=lambda r: r[1])
        (child, ok, _), (parent, bad, error) = outcomes
        self.assertEqual((ok, bad), (200, 400), outcomes)
        self.assertEqual(error["error"]["message"], "session parent would create a cycle")
        self.assertEqual(self.api("GET", f"/api/sessions/{child}")["parent_id"], parent)
        self.assertIsNone(self.api("GET", f"/api/sessions/{parent}")["parent_id"])
        self.assertEqual(self.api("GET", "/api/sessions")["total"], 1)
        self.assertEqual(self.upstream.requests, [])

    def test_catalog_column_and_live_descriptor_agree_after_overlapping_edits_and_restart(self):
        child, parent = self.create(), self.create()
        path = f"/api/sessions/{child}"
        gate = threading.Barrier(2)

        def placements():
            gate.wait(timeout=3)
            for i in range(13):
                self.api("POST", path + "/parent", {"parent": parent if i % 2 == 0 else None})

        def renames():
            gate.wait(timeout=3)
            for i in range(13):
                self.api("PATCH", path, {"name": f"name-{i}"})

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.submit(placements), pool.submit(renames)
            a.result(timeout=20)
            b.result(timeout=20)
        live = self.api("GET", path)
        self.assertEqual(live["session"]["name"], "name-12")
        self.assertEqual(live["parent_id"], parent)
        self.assertEqual(self.api("GET", f"/api/sessions/{parent}")["children"]["total"], 1)
        self.stop()
        with self.management() as db:
            stored_parent, record = db.execute("SELECT parent_id,record FROM sessions WHERE id=?", (child,)).fetchone()
        self.assertEqual(stored_parent, parent)
        self.assertEqual(json.loads(record)["session"], live["session"])
        self.start()
        restored = self.api("GET", path)
        self.assertEqual(restored["session"], live["session"])
        self.assertEqual(restored["parent_id"], parent)
        self.assertEqual(self.upstream.requests, [])
