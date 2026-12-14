"""Read-only-to-the-checkout audit; runs disposable real servers with a mock provider.

Reports current gaps, rather than treating them as the desired contract.
Run from wish-app/tests: python3 tools/probe_input_preemption.py
"""
import io
import json
from pathlib import Path
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wish_test.server import ServerTestCase
from wish_test.upstream import Upstream

entered, release = threading.Event(), threading.Event()

def gated_post(handler):
    raw = handler.rfile.read(int(handler.headers.get('Content-Length', 0)))
    body = json.loads(raw)
    messages = body.get('messages', [])
    if messages and messages[-1].get('content') == 'sleep 10; printf race-original':
        entered.set()
        release.wait(8)
    old = handler.rfile
    handler.rfile = io.BytesIO(raw)
    try:
        return Upstream.do_POST(handler)
    finally:
        handler.rfile = old

class GatedUpstream(Upstream):
    do_POST = gated_post

class ProbeServer(ServerTestCase):
    upstream_handler = GatedUpstream

def task_for(case, sid):
    for _ in range(150):
        tasks = case.api('GET', f'/api/sessions/{sid}/tasks')['tasks']
        if tasks:
            return tasks[0]
        time.sleep(.02)
    raise AssertionError('No shell task started')

def observe(case, sid, task):
    time.sleep(.2)
    status = case.api('GET', f'/api/sessions/{sid}')['status']
    task = case.api('POST', f'/api/sessions/{sid}/tasks', {'action':'show','task_id':task['task_id']})
    return {'phase':status['phase'], 'queue_count':status['queue_count'],
            'task_background':task['background'], 'task_status':task['process']['status']}

ProbeServer.setUpClass()
report = {}
try:
    for mode in ['existing_task_web_input', 'queued_message_endpoint', 'input_before_task_exists']:
        case = ProbeServer()
        try:
            case.setUp()
            sid = case.create(model='simple-command', shell=True)
            path = f'/api/sessions/{sid}'
            race = mode == 'input_before_task_exists'
            case.api('POST', path+'/input', {'text':'sleep 10; printf '+('race-original' if race else 'original')}, expected=202)
            if race:
                assert entered.wait(3), 'model call barrier not reached'
                assert not case.api('GET', path+'/tasks')['tasks']
            else:
                task = task_for(case, sid)
            if mode == 'queued_message_endpoint':
                case.api('POST', path+'/messages', {'User':{'metadata':None,'content':[{'Text':{'text':'printf next'}}]}}, expected=201)
            else:
                case.api('POST', path+'/input', {'text':'printf next','background_shell':True}, expected=202)
            if race:
                release.set()
                task = task_for(case, sid)
            report[mode] = observe(case, sid, task)
        finally:
            release.set()
            case.doCleanups()
    print(json.dumps(report, indent=2))
finally:
    ProbeServer.doClassCleanups()
