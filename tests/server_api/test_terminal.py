"""Real PTYs against disposable servers; no live provider requests."""
import base64
import json
import shutil
import shlex
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
import urllib.request
from pathlib import Path
from wish_test.server import ServerTestCase

@unittest.skipUnless(sys.platform == 'linux', 'real Linux PTY lifecycle coverage')
class TerminalTests(ServerTestCase):
    def start(self, extra_env=None):
        # Exercise startup without sourcing the developer's personal profiles.
        super().start(extra_env={'HOME':str(self.root), 'ZDOTDIR':str(self.root), 'XDG_CONFIG_HOME':str(self.root/'config'), 'SHELL':'/bin/sh', 'TMUX_TMPDIR':str(self.scratch_root), **(extra_env or {})})

    def terminal(self, sid, action, **arguments):
        body = {"action": action, **arguments}
        if action not in ('poll', 'write'):
            return self.api('POST', f'/api/sessions/{sid}/terminal', body)
        req = self.operator_request('POST', f'/api/sessions/{sid}/terminal',
            data=json.dumps(body).encode(), headers={'Content-Type':'application/json', 'Authorization':'Bearer test-secret'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=20) as response:
            return json.load(response)

    def start_terminal(self, sid):
        state = self.terminal(sid, 'start', cols=80, rows=24)['terminal']
        self.assertTrue(state['running'])
        return state['id']

    def write(self, sid, tid, text):
        return self.terminal(sid, 'write', id=tid, data=base64.b64encode(text.encode()).decode())

    def read_until(self, sid, tid, marker, offset=0):
        text = b''
        for _ in range(100):
            result = self.terminal(sid, 'poll', id=tid, offset=offset)
            offset = result['next_offset']
            text += base64.b64decode(result['data'])
            if marker.encode() in text:
                return text.decode(errors='replace'), offset
            if result['eof'] and not result['terminal']['running']:
                break
        self.fail(f'missing {marker!r} in {text[-2000:]!r}')

    def test_real_tty_environment_resize_reconnect_and_control_keys(self):
        sid = self.create(shell=True)
        self.assertIsNone(self.terminal(sid, 'state')['terminal'])
        self.api('PUT', f'/api/sessions/{sid}/shell', {'program':'/bin/bash','args':['-lc'], 'env':{'TERMINAL_TEST':'literal $VALUE'}})
        tid = self.start_terminal(sid)
        self.assertEqual(self.start_terminal(sid), tid, 'start is idempotent while running')
        self.write(sid, tid, "stty -echo; printf '\\033[32mTTY='; test -t 0 && test -t 1 && printf 'yes'; printf '|%s|%s\\033[0m\\n' \"$TERMINAL_TEST\" \"$PWD\"\n")
        text, offset = self.read_until(sid, tid, f'|literal $VALUE|{self.root}')
        self.assertIn('\x1b[32mTTY=yes', text)
        self.terminal(sid, 'resize', id=tid, cols=111, rows=37)
        self.write(sid, tid, "stty size; printf 'RESIZED\\n'\n")
        text, offset = self.read_until(sid, tid, 'RESIZED', offset)
        self.assertIn('37 111', text)
        self.write(sid, tid, "sleep 30\n")
        time.sleep(.15)
        self.write(sid, tid, '\x03')
        self.write(sid, tid, "printf 'INTERRUPTED\\n'\n")
        _, offset = self.read_until(sid, tid, 'INTERRUPTED', offset)
        self.assertEqual(self.terminal(sid, 'state')['terminal']['id'], tid)
        self.assertEqual(self.api('GET', f'/api/sessions/{sid}/tasks')['tasks'], [], 'user terminal is not a model background task')
        self.write(sid, tid, 'exit 7\n')
        for _ in range(100):
            state = self.terminal(sid, 'state')['terminal']
            if not state['running']: break
            time.sleep(.02)
        self.assertEqual(state['exit_code'], 7)
        self.assertNotEqual(self.start_terminal(sid), tid)

    def test_export_keeps_live_terminal(self):
        sid = self.create(shell=True)
        terminal = self.start_terminal(sid)
        folder = self.api("POST", "/api/folders", {"name": "Terminals"}, 201)["id"]
        self.api("POST", "/api/conversations/move", {"ids": [sid], "folder": folder}, 204)
        self.api("POST", f"/api/folders/{folder}/archive", expected=409)
        self.api("DELETE", f"/api/folders/{folder}", expected=409)
        self.api("POST", f"/api/sessions/{sid}/archive", expected=409)
        self.api("POST", f"/api/sessions/{sid}/export", {"include_shell": False})
        self.write(sid, terminal, "printf '%s%s\\n' export- survived\n")
        self.read_until(sid, terminal, "export-survived")
        self.terminal(sid, "close", id=terminal)
        archives = self.root / "data" / "archives"
        if archives.is_dir():
            archives.rmdir()
        archives.write_text("unavailable")
        self.api("POST", f"/api/sessions/{sid}/archive", expected=500)
        recovered = self.start_terminal(sid)
        self.terminal(sid, "close", id=recovered)
        archives.unlink()
        self.api("POST", f"/api/sessions/{sid}/archive")

    def test_delete_refuses_terminal_jobs_and_force_closes_them(self):
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        # The marker is written by the foreground child, not by the prompt or PTY echo.
        marker = self.root / 'tty-child'
        self.write(sid, tid, 'sh -c ' + shlex.quote(f'echo $$ > {shlex.quote(str(marker))}; exec sleep 30') + '\n')
        for _ in range(150):
            if marker.exists() and marker.read_text().strip(): break
            time.sleep(.02)
        pid = int(marker.read_text())
        err = self.api('DELETE', f'/api/sessions/{sid}', expected=409)['error']
        self.assertEqual(err, {'code':'session.running_work',
                               'message':'session has running work; stop it before deleting',
                               'details':{'busy_omitted':0,'busy':[{'kind':'terminal','id':tid,'label':'terminal'}]}})
        self.assertTrue(self.terminal(sid, 'state')['terminal']['running'])
        self.api('DELETE', f'/api/sessions/{sid}?force=true', expected=204)
        for _ in range(100):
            proc = Path(f'/proc/{pid}/stat')
            if not proc.exists() or proc.read_text().split(') ')[1].startswith('Z'): break
            time.sleep(.02)
        else: self.fail('forced deletion left its foreground job running')

    def test_existing_websocket_cannot_write_while_delete_waits_to_commit(self):
        import subprocess
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        path = f'/api/sessions/{sid}'
        ticket = self.api('POST', path + '/terminal/connect', {'id':tid})['ticket']
        script = r'''
const ws=new WebSocket(process.argv[1]);
const timer=setTimeout(()=>process.exit(3),8000);
ws.onopen=()=>{console.log('ready');process.stdin.once('data',()=>{
  ws.send(Buffer.from('echo stale > stale-ws-input\n'));
  ws.send(JSON.stringify({type:'ping', time:1}));
});};
ws.onmessage=e=>{if(JSON.parse(e.data).type==='pong'){console.log('drained');ws.close();clearTimeout(timer);process.stdin.pause();}};
'''
        with subprocess.Popen(['node','-e',script,f'ws://127.0.0.1:{self.port}{path}/terminal/socket?ticket={ticket}'],
                              stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True) as client:
            self.assertEqual(client.stdout.readline().strip(), 'ready')
            with ThreadPoolExecutor(max_workers=1) as pool, self.management() as db:
                # Block the catalog writer deterministically; the trigger makes its eventual
                # failure harmless, so we can test the same terminal after the writer exits.
                db.execute('BEGIN IMMEDIATE')
                db.execute("CREATE TRIGGER reject_delete BEFORE DELETE ON sessions BEGIN SELECT RAISE(ABORT,'fixture refusal'); END")
                deletion = pool.submit(self.api, 'DELETE', path, expected=500)
                for _ in range(100):
                    status, _, data = self.exchange('POST', path+'/terminal', {'Authorization':'Bearer test-secret'},
                                                    {'action':'write','id':'not-an-id','data':''})
                    if status == 409:
                        self.assertEqual(json.loads(data)['error']['code'], 'session.archiving')
                        break
                    self.assertEqual(status, 404, data)
                    time.sleep(.01)
                else: self.fail('deletion did not take admission')
                client.stdin.write('send\n'); client.stdin.flush()
                self.assertEqual(client.stdout.readline().strip(), 'drained')
                db.commit()
                self.assertEqual(deletion.result()['error']['code'], 'server.internal')
        self.write(sid,tid,"printf 'QUEUE_%s\\n' DRAINED\n")
        self.read_until(sid,tid,'QUEUE_DRAINED')
        self.assertFalse((self.root/'stale-ws-input').exists())

    def test_auth_permissions_session_isolation_and_bounds(self):
        sid = self.create(shell=True)
        self.api('POST', f'/api/sessions/{sid}/terminal', {'action':'state'}, expected=401, auth=False)
        disabled = self.create(shell=False)
        failure = self.api('POST', f'/api/sessions/{disabled}/terminal',
                           {'action':'start','cols':80,'rows':24}, expected=409)['error']
        self.assertEqual(failure['code'], 'shell.disabled')
        for cols, rows in [(0,24),(80,0),(501,24),(80,301)]:
            self.api('POST', f'/api/sessions/{sid}/terminal', {'action':'start','cols':cols,'rows':rows}, expected=400)
        tid = self.start_terminal(sid)
        self.api('POST', f'/api/sessions/{disabled}/terminal', {'action':'close','id':tid}, expected=404)
        self.api('POST', f'/api/sessions/{sid}/terminal', {'action':'write','id':tid,'data':'!bad'}, expected=400)
        self.api('POST', f'/api/sessions/{sid}/terminal', {'action':'write','id':tid,'data':base64.b64encode(b'x'*32769).decode()}, expected=400)
        self.assertEqual(self.terminal(sid, 'close', id=tid)['terminal']['running'], False)

    def test_output_retention_and_raw_utf8_bytes(self):
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        self.write(sid, tid, "stty -echo; " + shlex.join([sys.executable,'-c',"import os; os.write(1, b'x'*1200000 + '终端结束'.encode())"]) + "\n")
        time.sleep(.6)
        result = self.terminal(sid, 'poll', id=tid, offset=0)
        self.assertTrue(result['reset'])
        self.assertLessEqual(len(base64.b64decode(result['data'])), 65536)
        _, offset = self.read_until(sid, tid, '终端结束', result['next_offset'])
        self.assertGreater(offset, 1200000)
        reset = self.terminal(sid, 'poll', id=tid, offset=offset+100000)
        self.assertTrue(reset['reset'])

    def test_truncated_graphics_replay_starts_after_terminator(self):
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        marker = self.root / 'ready'
        resume = self.root / 'resume'
        # Stop halfway through a single oversized control string with the opener
        # already evicted, then finish it in a subsequent PTY read.
        script = self.root / 'graphics.py'
        script.write_text("import os,time\nfrom pathlib import Path\n"
                          "os.write(1,b'\\x1b_Ga=t;'+b'QUJD'*400000)\n"
                          f"Path({str(marker)!r}).touch()\n"
                          f"while not Path({str(resume)!r}).exists(): time.sleep(.01)\n"
                          "os.write(1,b'UkFXX1BBWUxPQUQ=\\x1b\\\\'+'正常文本'.encode())\n")
        self.write(sid, tid, f"stty -echo; {shlex.join([sys.executable, str(script)])}\n")
        for _ in range(200):
            if marker.exists(): break
            time.sleep(.02)
        self.assertTrue(marker.exists())
        with ThreadPoolExecutor(max_workers=1) as pool:
            poll = pool.submit(self.terminal, sid, 'poll', id=tid, offset=0)
            time.sleep(.1)
            resume.touch()
            result = poll.result(timeout=5)
        self.assertTrue(result['reset'])
        self.assertTrue(base64.b64decode(result['data']).startswith('正常文本'.encode()), result['next_offset'])

    def test_close_and_shutdown_kill_foreground_and_background_jobs(self):
        sid = self.create(shell=True)
        self.api('PUT', f'/api/sessions/{sid}/shell', {'program':'/bin/bash','args':['-lc']})
        for shutdown in (False, True):
            tid = self.start_terminal(sid)
            marker = self.root / ('pids-stop' if shutdown else 'pids-close')
            self.write(sid, tid, f"stty -echo; trap '' HUP; sleep 60 & bg=$!; printf '%s %s' $$ $bg > {shlex.quote(str(marker))}; printf 'READY\\n'; sleep 60\n")
            self.read_until(sid, tid, 'READY')
            time.sleep(.1)
            pids = [int(pid) for pid in marker.read_text().split()]
            if shutdown: self.stop()
            else: self.terminal(sid, 'close', id=tid)
            for _ in range(100):
                alive = [pid for pid in pids if Path(f'/proc/{pid}/stat').exists() and Path(f'/proc/{pid}/stat').read_text().split(') ')[1].split()[0] != 'Z']
                if not alive: break
                time.sleep(.02)
            self.assertFalse(alive, f'leftover PTY jobs: {alive}')

    def test_parallel_start_single_owner_delete_and_directory_recovery(self):
        fallback = self.root / 'fallback'
        fallback.mkdir()
        config = self.api('GET', '/api/config')
        config['config']['defaults']['cwd'] = str(fallback)
        self.api('PUT', '/api/config', config)
        sid = self.create(shell=True)
        missing = self.root / 'removed-checkout'
        missing.mkdir()
        self.api('PUT', f'/api/sessions/{sid}/cwd', {'cwd':str(missing)})
        missing.rmdir()
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(lambda _: self.start_terminal(sid), range(4)))
        self.assertEqual(len(set(ids)), 1)
        state = self.terminal(sid, 'state')['terminal']
        self.assertEqual(state['cwd'], str(fallback))
        self.assertFalse(missing.exists())
        marker = self.root / 'deleted-terminal-pid'
        self.write(sid, ids[0], f'echo $$ > {shlex.quote(str(marker))}; printf "PID-READY\\n"\n')
        self.read_until(sid, ids[0], 'PID-READY')
        for _ in range(100):
            if marker.exists(): break
            time.sleep(.02)
        pid = int(marker.read_text().strip())
        self.api('DELETE', f'/api/sessions/{sid}', expected=204)
        for _ in range(100):
            if not Path(f'/proc/{pid}').exists(): break
            time.sleep(.02)
        self.assertFalse(Path(f'/proc/{pid}').exists(), 'deleting the session reaps its terminal')

    def test_default_shell_loads_login_profile_and_interactive_rc(self):
        bash = shutil.which('bash')
        if not bash: self.skipTest('bash is required')
        (self.root / '.bash_profile').write_text('export WISH_TEST_PROFILE=login\n. "$HOME/.bashrc"\n')
        (self.root / '.bashrc').write_text('export WISH_TEST_RC=interactive\n')
        self.stop(); self.start(extra_env={'SHELL':bash})
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        self.write(sid, tid, "stty -echo; shopt -q login_shell && [[ $- == *i* ]] && printf 'PROFILE:%s:%s\\n' \"$WISH_TEST_PROFILE\" \"$WISH_TEST_RC\"\n")
        text, _ = self.read_until(sid, tid, 'PROFILE:login:interactive')
        self.assertIn('PROFILE:login:interactive', text)

    def test_native_zsh_loads_profile_and_rc_independently_of_model_shell(self):
        zsh = shutil.which('zsh')
        if not zsh: self.skipTest('zsh is required')
        (self.root / '.zprofile').write_text('export WISH_TEST_PROFILE=zprofile\n')
        (self.root / '.zshrc').write_text('export WISH_TEST_RC=zshrc\n')
        self.stop(); self.start(extra_env={'SHELL':zsh})
        sid = self.create(shell=True)
        self.api('PUT', f'/api/sessions/{sid}/shell', {'program':'/bin/bash','args':['-c']})
        tid = self.start_terminal(sid)
        self.write(sid, tid, "stty -echo; [[ -o login && -o interactive ]] && printf 'PROFILE:%s:%s\\n' \"$WISH_TEST_PROFILE\" \"$WISH_TEST_RC\"\n")
        text, _ = self.read_until(sid, tid, 'PROFILE:zprofile:zshrc')
        self.assertIn('PROFILE:zprofile:zshrc', text)

    def configure_terminal(self, **settings):
        config = self.api('GET', '/api/config')
        config['config']['terminal'].update(settings)
        return self.api('PUT', '/api/config', config)

    def test_terminal_settings_and_leave_confirmation(self):
        self.configure_terminal(shell='/bin/bash', font_size=17, colors={'red':'#cc8877'})
        sid = self.create(shell=True)
        (self.root / '.bash_profile').write_text('export TERMINAL_PROFILE=loaded\n')
        tid = self.start_terminal(sid)
        self.write(sid, tid, "stty -echo; printf '%s:%s' \"$BASH_VERSION\" \"$TERMINAL_PROFILE\" > terminal-profile; sleep 60\n")
        for _ in range(100):
            if (self.root / 'terminal-profile').exists(): break
            time.sleep(.02)
        self.assertIn(':loaded', (self.root / 'terminal-profile').read_text())
        result = self.terminal(sid, 'leave', id=tid)
        self.assertTrue(result['confirmation_required'])
        self.assertTrue(result['terminal']['running'])
        self.assertEqual(result['settings']['font_size'], 17)
        self.assertFalse(self.terminal(sid, 'leave', id=tid, force=True)['terminal']['running'])
        tid = self.start_terminal(sid)
        time.sleep(.1)
        self.assertFalse(self.terminal(sid, 'leave', id=tid)['confirmation_required'])
        bad = self.api('GET', '/api/config')
        bad['config']['terminal']['font_size'] = 0
        self.api('PUT', '/api/config', bad, expected=400)
        for key,value in [('shell','/missing/wish-shell'),('shell','relative-shell'),('session_name','-bad'),('session_name','options')]:
            bad=self.api('GET','/api/config')
            bad['config']['terminal'][key]=value
            self.api('PUT','/api/config',bad,expected=400)

    def test_connection_ticket_marks_historical_output_boundary(self):
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        self.write(sid, tid, "stty -echo; printf 'FIRST_BOUNDARY\\n'\n")
        _, first_end = self.read_until(sid, tid, 'FIRST_BOUNDARY')
        first = self.api('POST', f'/api/sessions/{sid}/terminal/connect', {'id':tid})
        self.assertGreaterEqual(first['replay_until'], first_end)
        self.write(sid, tid, "printf 'SECOND_BOUNDARY\\n'\n")
        _, second_end = self.read_until(sid, tid, 'SECOND_BOUNDARY', first['replay_until'])
        second = self.api('POST', f'/api/sessions/{sid}/terminal/connect', {'id':tid})
        self.assertGreaterEqual(second['replay_until'], second_end)
        self.assertGreater(second['replay_until'], first['replay_until'])
        self.assertNotEqual(second['ticket'], first['ticket'])

    def test_websocket_invalid_resize_sends_typed_error_and_closes_without_resizing(self):
        import subprocess
        from wish_test.contract import WIRE
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        path = f'/api/sessions/{sid}/terminal'
        rejected = self.api('POST', path, {'action':'resize','id':tid,'cols':1,'rows':24}, expected=400)
        self.assertEqual(rejected['error']['code'], 'terminal.invalid_size')
        ticket = self.api('POST', path + '/connect', {'id':tid})['ticket']
        script = r'''
const ws = new WebSocket(process.argv[1]);
const timer = setTimeout(() => process.exit(4), 7000);
let failure;
ws.onopen = () => ws.send(JSON.stringify({type:'resize',cols:1,rows:24}));
ws.onmessage = event => { const frame = JSON.parse(event.data); if (frame.type==='error') failure=frame; };
ws.onclose = () => { clearTimeout(timer); if(!failure) process.exit(2); console.log(JSON.stringify(failure)); };
ws.onerror = () => process.exit(3);
'''
        result = subprocess.run(['node','-e',script,f'ws://127.0.0.1:{self.port}{path}/socket?ticket={ticket}'],
                                capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        frame = json.loads(result.stdout)
        wanted = WIRE['ws']['terminal_invalid_size']
        self.assertEqual(set(frame), set(wanted))
        self.assertEqual((frame['type'],frame['error_code'],frame['error_details']),
                         (wanted['type'],wanted['error_code'],wanted['error_details']))
        self.assertTrue(frame['message'])
        state = self.terminal(sid, 'poll', id=tid, offset=0)['terminal']
        self.assertEqual((state['cols'],state['rows']), (80,24))
        self.assertTrue(state['running'])

    def test_websocket_ticket_input_resize_ping_and_replay(self):
        import subprocess
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        ticket = self.api('POST', f'/api/sessions/{sid}/terminal/connect', {'id':tid})['ticket']
        self.api('POST', f'/api/sessions/{sid}/terminal/connect', {'id':tid}, expected=401, auth=False)
        script = r'''
const [base, sid, ticket] = process.argv.slice(1);
const ws = new WebSocket(base.replace('http','ws')+'/api/sessions/'+sid+'/terminal/socket?ticket='+ticket);
let text='',pong=false, sent=false;
const timeout=setTimeout(()=>{console.error(text);process.exit(2)},10000);
ws.onopen=()=>{ws.send(JSON.stringify({type:'resize',cols:103,rows:31}));ws.send(JSON.stringify({type:'ping',time:performance.now()}));ws.send(new TextEncoder().encode("stty -echo\n"));setTimeout(()=>ws.send(new TextEncoder().encode("printf 'WS_%s_✓\\n' OK; stty size\n")),100);};
ws.onmessage=e=>{const m=JSON.parse(e.data);if(m.type==='pong'){pong=true;}if(m.type==='output'){text+=Buffer.from(m.output.data,'base64').toString();ws.send(JSON.stringify({type:'ack',offset:m.output.next_offset}));}
if(text.includes('WS_OK_✓')&&text.includes('31 103')&&pong&&!sent){sent=true;fetch(base+'/api/sessions/'+sid+'/terminal/socket?ticket='+ticket,{headers:{Upgrade:'websocket',Connection:'Upgrade','Sec-WebSocket-Version':'13','Sec-WebSocket-Key':'dGhlIHNhbXBsZSBub25jZQ=='}}).catch(()=>null).finally(()=>{clearTimeout(timeout);ws.close();console.log('ok');});}};
ws.onerror=()=>process.exit(3);
'''
        result = subprocess.run(['node','-e',script,f'http://127.0.0.1:{self.port}',sid,ticket],capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('ok',result.stdout)
        # A consumed ticket cannot be used again even when all upgrade headers are valid.
        import http.client
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        conn.request('GET',f'/api/sessions/{sid}/terminal/socket?ticket={ticket}',headers={'Connection':'Upgrade','Upgrade':'websocket','Sec-WebSocket-Version':'13','Sec-WebSocket-Key':'dGhlIHNhbXBsZSBub25jZQ=='})
        response = conn.getresponse()
        self.assertEqual(response.status,401)
        response.read(); conn.close()


    def test_websocket_pause_and_blocked_stdin_keep_control_responsive(self):
        import subprocess
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        ticket = self.api('POST', f'/api/sessions/{sid}/terminal/connect', {'id':tid})
        self.assertTrue(ticket['pause_output'])
        script = r'''
const [base,sid,ticket]=process.argv.slice(1);
const ws=new WebSocket(base.replace('http','ws')+'/api/sessions/'+sid+'/terminal/socket?ticket='+ticket);
const wait=ms=>new Promise(r=>setTimeout(r,ms));
let output='',frames=0,pongs=new Set();
const timeout=setTimeout(()=>{console.error('timeout',output);process.exit(2)},8000);
ws.onmessage=e=>{const m=JSON.parse(e.data);if(m.type==='pong')pongs.add(m.time);if(m.type==='output'){frames++;output+=Buffer.from(m.output.data,'base64');ws.send(JSON.stringify({type:'ack',offset:m.output.next_offset}));}};
ws.onopen=async()=>{
 const control=m=>ws.send(JSON.stringify(m)),input=s=>ws.send(new TextEncoder().encode(s));
 control({type:'pause',paused:true});control({type:'ping',time:1});
 while(!pongs.has(1))await wait(10);
 const before=frames;input("printf 'PAUSE_%s\\n' VERIFIED\n");await wait(250);
 if(frames!==before){console.error('received paused output');process.exit(3)}
 control({type:'pause',paused:false});
 while(!output.includes('PAUSE_VERIFIED'))await wait(10);
 input("stty raw -echo; printf 'BLOCK_%s' READY; sleep 30\n");
 while(!output.includes('BLOCK_READY'))await wait(10);
 ws.send(new Uint8Array(32768).fill(120));
 control({type:'resize',cols:90,rows:30});control({type:'ping',time:2});
 while(!pongs.has(2))await wait(10);
 clearTimeout(timeout);ws.close();console.log('control-responsive');
};
ws.onerror=()=>process.exit(4);
'''
        result=subprocess.run(['node','-e',script,f'http://127.0.0.1:{self.port}',sid,ticket['ticket']],capture_output=True,text=True,timeout=12)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('control-responsive',result.stdout)
        self.assertTrue(self.terminal(sid,'state')['terminal']['running'])

    def test_fragmented_input_acknowledged_and_parked_shell_exit_notifies(self):
        import subprocess
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        ticket = self.api('POST', f'/api/sessions/{sid}/terminal/connect', {'id': tid})['ticket']
        script = r'''
const ws = new WebSocket(process.argv[1]);
const timeout = setTimeout(() => process.exit(2), 5000);
let acknowledged = 0, sentExit = false, eof = false;
ws.onopen = () => {
  ws.send(JSON.stringify({type:'pause', paused:true}));
  for (const byte of Buffer.from('printf ok > burst-result\n')) ws.send(Uint8Array.of(byte));
};
ws.onmessage = event => {
  const m = JSON.parse(event.data);
  if (m.type === 'input_ack') acknowledged += m.bytes;
  if (!sentExit && acknowledged === Buffer.byteLength('printf ok > burst-result\n')) {
    sentExit = true;
    ws.send(Buffer.from('exit 7\n'));
  }
  if (m.type === 'output' && m.output.eof && !m.output.data && m.output.terminal.exit_code === 7) eof = true;
};
ws.onclose = () => {clearTimeout(timeout);process.exitCode = eof ? 0 : 3;};
'''
        url = f'ws://127.0.0.1:{self.port}/api/sessions/{sid}/terminal/socket?ticket={ticket}'
        result = subprocess.run(['node', '-e', script, url], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'burst-result').read_text(), 'ok')

    def test_open_websocket_stops_accepting_input_when_shell_is_disabled(self):
        import subprocess
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        ticket = self.api('POST', f'/api/sessions/{sid}/terminal/connect', {'id':tid})['ticket']
        marker = self.root / 'forbidden-input'
        script = r'''
const [base,sid,ticket,marker]=process.argv.slice(1);
const ws=new WebSocket(base.replace('http','ws')+'/api/sessions/'+sid+'/terminal/socket?ticket='+ticket);
const timer=setTimeout(()=>process.exit(2),5000);
ws.onmessage=e=>{const m=JSON.parse(e.data);if(m.type==='output')ws.send(JSON.stringify({type:'ack',offset:m.output.next_offset}));};
ws.onopen=async()=>{
 const response=await fetch(base+'/api/sessions/'+sid+'/tools',{method:'PUT',headers:{Authorization:'Bearer test-secret','Content-Type':'application/json','X-Wish-Api-Contract':'5'},body:JSON.stringify({shell:false})});
 if(!response.ok)process.exit(3);
 ws.send(new TextEncoder().encode('touch '+marker+'\n'));
};
ws.onclose=()=>{clearTimeout(timer);console.log('revoked');};
'''
        result = subprocess.run(['node','-e',script,f'http://127.0.0.1:{self.port}',sid,ticket,str(marker)],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('revoked',result.stdout)
        self.assertFalse(marker.exists())


    def test_abandoned_start_expires_without_websocket(self):
        sid = self.create(shell=True)
        self.start_terminal(sid)
        time.sleep(31)
        self.assertFalse(self.terminal(sid,'state')['terminal']['running'])

    def test_output_stall_deadline_is_not_extended_by_pings(self):
        import subprocess
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        ticket = self.api('POST', f'/api/sessions/{sid}/terminal/connect', {'id':tid})['ticket']
        script = r'''
const [base,sid,ticket]=process.argv.slice(1);
const ws=new WebSocket(base.replace('http','ws')+'/api/sessions/'+sid+'/terminal/socket?ticket='+ticket);
const start=Date.now();let ping;
const timer=setTimeout(()=>process.exit(2),38000);
ws.onopen=()=>{ws.send(new TextEncoder().encode('yes STALLED\n'));ping=setInterval(()=>ws.send(JSON.stringify({type:'ping',time:Date.now()})),500);};
ws.onmessage=()=>{};
ws.onclose=()=>{clearInterval(ping);clearTimeout(timer);if(Date.now()-start<29000)process.exit(3);console.log('expired');};
'''
        result=subprocess.run(['node','-e',script,f'http://127.0.0.1:{self.port}',sid,ticket],capture_output=True,text=True,timeout=40)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('expired',result.stdout)

    def test_slow_input_consumer_is_not_killed(self):
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        self.write(sid,tid,"stty raw -echo; printf RAW_READY; sleep 7; head -c 32768 > input-captured; stty sane; printf INPUT_DONE\n")
        _,offset=self.read_until(sid,tid,'RAW_READY')
        time.sleep(.1)
        self.write(sid,tid,'x'*32768)
        self.read_until(sid,tid,'INPUT_DONE',offset)
        self.assertEqual((self.root/'input-captured').stat().st_size,32768)
        self.assertTrue(self.terminal(sid,'state')['terminal']['running'])

    def test_tmux_persistence_and_session_isolation(self):
        import os, secrets, subprocess
        if not shutil.which('tmux'):
            self.skipTest('tmux is not installed')
        # tmux 3.8 canonicalizes TMUX_TMPDIR. A symlink cannot shorten its Unix socket
        # name, so only this test's private socket uses a short physical directory.
        parent = Path('/tmp/wish-core')
        parent.mkdir(mode=0o700, exist_ok=True)
        while True:
            sockets = parent / secrets.token_hex(2)
            try:
                sockets.mkdir(mode=0o700)
                break
            except FileExistsError:
                continue
        self.addCleanup(shutil.rmtree, sockets)
        sockets.chmod(0o700)
        def close_test_servers():
            for socket in sockets.glob(f'tmux-{os.getuid()}/wish-*'):
                if socket.is_socket():
                    subprocess.run(['tmux', '-S', str(socket), 'kill-server'], capture_output=True)
        self.addCleanup(close_test_servers)
        self.stop()
        self.start(extra_env={'TMUX_TMPDIR': str(sockets)})
        self.persistence_case('tmux')

    def test_zellij_persistence_and_session_isolation(self):
        self.persistence_case('zellij')

    def persistence_case(self, mode):
        import os, subprocess
        if not shutil.which(mode): self.skipTest(f'{mode} is not installed')
        if mode == 'zellij':
            config = self.root/'config/zellij/config.kdl'
            config.parent.mkdir(parents=True,exist_ok=True)
            config.write_text('show_startup_tips false\nshow_release_notes false\n')
        self.configure_terminal(shell='/bin/bash', persistence=mode, per_session=True)
        (self.root / '.bash_profile').write_text('export TERMINAL_PROFILE=persistent-login\n')
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        marker = self.root / f'{mode}-pid'
        # Zellij requests terminal capability reports before drawing its first frame.
        self.write(sid, tid, '\x1b[?1;2c\x1b[>0;276;0c\x1b]10;rgb:eeee/eeee/eeee\x1b\\\x1b]11;rgb:2020/2020/2020\x1b\\')
        time.sleep(.8)
        self.write(sid, tid, f"printf '%s' \"$$\" > {shlex.quote(str(marker))}; printf '%s' \"$TMUX$ZELLIJ_SESSION_NAME\" > {shlex.quote(str(marker))}.name\n")
        for _ in range(200):
            if marker.exists(): break
            time.sleep(.025)
        self.assertTrue(marker.exists(), 'multiplexer did not execute the shell command')
        pid = int(marker.read_text())
        name = Path(str(marker)+'.name').read_text()
        env = {**os.environ,'HOME':str(self.root),'XDG_CONFIG_HOME':str(self.root/'config'),'TMPDIR':str(self.scratch_root), 'TMUX_TMPDIR':str(self.scratch_root)}
        if mode == 'tmux': cleanup = [mode,'-S',name.split(',')[0],'kill-server']
        else: cleanup = [mode,'kill-session',name]
        self.addCleanup(lambda: subprocess.run(cleanup,env=env,capture_output=True))
        self.write(sid, tid, f"printf '%s' \"$TERMINAL_PROFILE\" > {shlex.quote(str(marker))}.profile\n")
        for _ in range(100):
            if Path(str(marker)+'.profile').exists(): break
            time.sleep(.02)
        self.assertEqual(Path(str(marker)+'.profile').read_text(), 'persistent-login')
        self.assertFalse(self.terminal(sid,'leave',id=tid)['confirmation_required'])
        self.assertTrue(Path(f'/proc/{pid}').exists(), 'persistent shell survives leaving')
        if mode == 'zellij':
            self.configure_terminal(per_session=False, session_name=name)
        next_id = self.start_terminal(sid)
        self.assertNotEqual(tid,next_id)
        self.write(sid, next_id, '\x1b[?1;2c\x1b[>0;276;0c')
        time.sleep(.5)
        self.write(sid,next_id,f"printf '%s' \"$$\" > {shlex.quote(str(marker))}.again\n")
        for _ in range(100):
            if Path(str(marker)+'.again').exists(): break
            time.sleep(.025)
        self.assertEqual(Path(str(marker)+'.again').read_text(),str(pid),'reattach keeps the same shell')
        # Another Wish session must get a distinct multiplexer namespace.
        other = self.create(shell=True)
        self.assertIsNone(self.terminal(other,'state')['terminal'])
        self.terminal(sid,'leave',id=next_id)
        self.api('DELETE', f'/api/sessions/{sid}', expected=204)  # idle detached PTY is not a job

    def test_tmux_reuses_existing_by_default_without_creating_session(self):
        import os, subprocess
        if not shutil.which('tmux'): self.skipTest('tmux is not installed')
        env = {**os.environ, 'HOME':str(self.root), 'XDG_CONFIG_HOME':str(self.root/'config'), 'TMPDIR':str(self.scratch_root), 'TMUX_TMPDIR':str(self.scratch_root)}
        # Isolated test socket directory; never touch the developer's own tmux server.
        subprocess.run(['tmux','new-session','-d','-s','existing','/bin/bash','-l'],env=env,check=True)
        self.addCleanup(lambda: subprocess.run(['tmux','kill-server'],env=env,capture_output=True))
        self.configure_terminal(persistence='tmux', session_name='existing')
        sid = self.create(shell=True)
        tid = self.start_terminal(sid)
        time.sleep(.15)
        self.assertTrue(self.terminal(sid,'state')['terminal']['running'])
        self.assertFalse(self.terminal(sid,'leave',id=tid)['confirmation_required'])
        listed = subprocess.run(['tmux','list-sessions','-F','#{session_name}'],env=env,capture_output=True,text=True,check=True)
        self.assertEqual(listed.stdout.strip(),'existing')
        self.configure_terminal(session_name='missing')
        tid = self.start_terminal(sid)
        for _ in range(100):
            state = self.terminal(sid,'state')['terminal']
            if not state['running']: break
            time.sleep(.02)
        self.assertFalse(state['running'])
        self.assertNotEqual(state['exit_code'],0)
        listed = subprocess.run(['tmux','list-sessions','-F','#{session_name}'],env=env,capture_output=True,text=True,check=True)
        self.assertEqual(listed.stdout.strip(),'existing','missing named sessions are not created implicitly')
