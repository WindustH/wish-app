import http.client
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.error
import urllib.request

from wish_test.server import ServerTestCase, paired_operator

class AuditTests(ServerTestCase):
    def test_audit_page_bounds_and_invalid_revision_header(self):
        sid = self.create()
        for path in ("/api/sessions", f"/api/sessions/{sid}/entries"):
            for limit in (0, 1001):
                self.api("GET", f"{path}?limit={limit}", expected=400)
            self.api("GET", f"{path}?limit=1")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            path, headers = paired_operator(f"/api/sessions/{sid}", {
                "Authorization":"Bearer test-secret", "Content-Type":"application/json", "If-Match":"\xff"})
            conn.request("PATCH", path, body='{"name":"unchanged"}', headers=headers)
            response = conn.getresponse()
            self.assertEqual(response.status, 400, response.read())
        finally:
            conn.close()

    def test_audit_concurrent_cold_session_open(self):
        from concurrent.futures import ThreadPoolExecutor
        ids = [self.create(shell=True) for _ in range(3)]
        self.stop()
        self.start()
        targets = ids * 8
        with ThreadPoolExecutor(max_workers=12) as workers:
            results = list(workers.map(lambda sid: self.api("GET", f"/api/sessions/{sid}")["session"]["id"], targets))
        self.assertEqual(results, targets)
        for sid in ids:
            self.api("DELETE", f"/api/sessions/{sid}", expected=204)

    def test_audit_failed_initial_history_does_not_reserve_request_id(self):
        import uuid
        request_id = str(uuid.uuid4())
        body = {"provider":"mock", "cwd":str(self.root),
            "config":{"model":"test", "stream":False, "tools":[], "run":{"tools":"Serial"}},
            "first_input":{"request_id":request_id, "text":"hello"},
            "initial_messages":[{"ToolResult":{"call_id":"missing", "name":"shell", "content":{}}}]}
        self.api("POST", "/api/sessions", body, expected=400)
        body["initial_messages"] = []
        accepted = self.api("POST", "/api/sessions", body, expected=201)
        self.assertEqual(accepted["session"]["id"], request_id)
        self.wait_finished(request_id, drain_queue=True)

    def test_audit_data_directory_exclusive_before_migration(self):
        # A second port must still be refused before it can migrate or open the same databases.
        duplicate = json.loads(self.config.read_text())
        duplicate['listen'] = '127.0.0.1:0'
        path = self.root / 'duplicate.json'
        path.write_text(json.dumps(duplicate))
        result = subprocess.run([str(self.binary), '--config', str(path)], capture_output=True,
            env=dict(os.environ, WISH_TEST_TOKEN='test-secret'), timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'cannot exclusively lock data directory', result.stderr)
        self.api('GET', '/health')
        self.stop()
        self.start()  # Process exit releases the OS lock; no stale-lock cleanup is necessary.

    def test_audit_task_history_survives_missing_cwd_and_corrupt_neighbor(self):
        cwd = self.root / 'checkout'
        cwd.mkdir()
        sid = self.api('POST', '/api/sessions', {'provider':'mock', 'cwd':str(cwd),
            'tools':{'shell':True}, 'config':{'model':'test','stream':False,'tools':[],'run':{'tools':'Serial'}}}, 201)['session']['id']
        path = f'/api/sessions/{sid}/tasks'
        task = self.api('POST', path, {'action':'execute','operation':{'operation':'start','command':'printf preserved','timeout':2}})
        task_id = task['execution_id']
        self.stop()
        cwd.rmdir()
        broken = self.root / 'data' / 'shell' / sid / '1-2-3'
        broken.mkdir()
        (broken / 'task.json').write_text('{broken')
        self.start()
        self.api('GET', f'/api/sessions/{sid}')
        tasks = self.api('GET', path)['tasks']
        self.assertIn(task_id, [item['task_id'] for item in tasks])
        for operation in [
            {'operation':'poll','execution_id':task_id,'max_bytes':1048577},
            {'operation':'poll','execution_id':task_id,'wait_ms':60001},
        ]:
            self.api('POST', path, {'action':'execute','operation':operation}, expected=400)

    def test_audit_task_output_is_bounded_and_stops_writer(self):
        sid = self.create(shell=True)
        path = f'/api/sessions/{sid}/tasks'
        task = self.api('POST', path, {'action':'execute','operation':{
            'operation':'start','command':"python3 -c 'import os; b=b\"x\"*1048576\nwhile True: os.write(1,b)'", 'timeout':0}})
        task_id = task['execution_id']
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            current = self.api('POST', path, {'action':'show','task_id':task_id})
            if current['process']['status'] != 'running':
                break
            time.sleep(.05)
        self.assertNotEqual(current['process']['status'], 'running')
        self.assertIn('256 MiB', current['process']['error'])
        self.assertLessEqual(Path(current['output_path']).stat().st_size, 256 * 1024 * 1024)
        self.api('GET', '/health')

    def test_audit_image_expansion_limit_does_not_limit_file_references(self):
        sid = self.create()
        def upload(data):
            return self.upload_resource(sid, data)
        large = upload(b'x' * (17 * 1024 * 1024))
        token = f"<file-{large['id']}>"
        self.api('POST', f'/api/sessions/{sid}/input', {'text':token + ' repeated ' + token,
            'attachments':[{'id':large['id'],'kind':'file','name':'large.bin','placeholder':token}]}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        image = upload(b'\x89PNG\r\n\x1a\n' + b'x' * (17 * 1024 * 1024))
        token = f"<image-{image['id']}>"
        error = self.api('POST', f'/api/sessions/{sid}/input', {'text':token * 9,
            'attachments':[{'id':image['id'],'kind':'image','name':'large.png','placeholder':token}]}, expected=400)
        self.assertIn('expanded input images exceed', error['error']['message'])
