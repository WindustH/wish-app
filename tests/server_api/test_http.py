import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shutil
import socket
import socketserver
import subprocess
import threading
import time
import urllib.error
import urllib.request

from wish_test.server import ServerTestCase

class HttpTests(ServerTestCase):
    def test_pages_on_other_origins_may_call_a_server_that_requires_a_token(self):
        origin = {"Origin": "https://app.example"}
        status, headers = self.raw("OPTIONS", "/api/sessions", {**origin, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization, content-type",
            "Access-Control-Request-Private-Network": "true"})
        self.assertEqual(status, 204)
        self.assertEqual(headers["access-control-allow-origin"], "*")
        self.assertIn("PATCH", headers["access-control-allow-methods"])
        for name in ("authorization", "content-type", "if-match", "last-event-id"):
            self.assertIn(name, headers["access-control-allow-headers"])
        self.assertEqual(headers["access-control-allow-private-network"], "true")
        status, headers = self.raw("GET", "/api/version", {**origin, "Authorization": "Bearer test-secret"})
        self.assertEqual((status, headers["access-control-allow-origin"]), (200, "*"))
        # A refused token stays readable, so the page can say why.
        status, headers = self.raw("GET", "/api/version", origin)
        self.assertEqual((status, headers["access-control-allow-origin"]), (401, "*"))
        status, headers = self.raw("GET", "/api/version", {"Authorization": "Bearer test-secret"})
        self.assertNotIn("access-control-allow-origin", headers)

    def test_a_server_without_a_token_answers_its_own_origin_only(self):
        self.stop()
        config = json.loads(self.config.read_text())
        del config["bearer_token_env"]
        self.config.write_text(json.dumps(config))
        self.start()
        origin = {"Origin": "https://app.example"}
        status, headers = self.raw("OPTIONS", "/api/sessions", {**origin, "Access-Control-Request-Method": "POST"})
        self.assertNotEqual(status, 204)
        self.assertNotIn("access-control-allow-origin", headers)
        status, headers = self.raw("GET", "/api/version", origin)
        self.assertEqual(status, 200)
        self.assertNotIn("access-control-allow-origin", headers)

    def test_malformed_config_while_running_is_a_bad_request(self):
        sid = self.create(model="slow", stream=True)
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "first"}, expected=202)
        self.assertTrue(self.upstream.partial_sent.wait(3))
        self.api("PATCH", f"/api/sessions/{sid}", {"config": {"model": 5}}, expected=400)
        self.upstream.release.set()
        self.assertEqual(self.wait_finished(sid)["status"]["config"]["model"], "slow")

    def test_socks5_proxy_authenticates_and_routes_model_requests(self):
        destinations = []

        class SocksProxy(socketserver.StreamRequestHandler):
            def handle(self):
                read = self.rfile.read
                if read(1) != b"\x05":
                    return
                methods = read(read(1)[0])
                if 2 not in methods:
                    return
                self.wfile.write(bytes([5, 2]))
                version, length = read(2)
                credentials = (read(length), read(read(1)[0]))
                if version != 1 or credentials != (b"user", b"p@ss"):
                    return
                self.wfile.write(bytes([1, 0]))
                version, command, _, kind = read(4)
                if version != 5 or command != 1:
                    return
                host = read(read(1)[0]).decode() if kind == 3 else socket.inet_ntoa(read(4))
                port = int.from_bytes(read(2), "big")
                self.wfile.write(bytes([5, 0, 0, 1, 127, 0, 0, 1, 0, 0]))
                request = self.rfile.readline()
                destinations.append((host, port, request))
                headers = {}
                while line := self.rfile.readline().strip():
                    key, value = line.split(b":", 1)
                    headers[key.lower()] = value.strip()
                read(int(headers.get(b"content-length", 0)))
                body = b'{"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}'
                self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                                 + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)

        proxy = socketserver.ThreadingTCPServer(("127.0.0.1", 0), SocksProxy)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        for scheme, host in [("socks5", "127.0.0.1"), ("socks5h", "wish-model.invalid")]:
            config = self.api("GET", "/api/config")
            config["config"]["proxy"] = {"mode": "manual", "url": f"{scheme}://127.0.0.1:{proxy.server_address[1]}",
                                         "username": "user", "password": "p@ss"}
            config["config"]["providers"]["mock"]["base_url"] = f"http://{host}:4567"
            self.api("PUT", "/api/config", config)
            sid = self.create()
            self.api("POST", f"/api/sessions/{sid}/input", {"text": "via SOCKS5"}, expected=202)
            self.wait_finished(sid, drain_queue=True)
            self.assertIn((host, 4567, b"POST /v1/chat/completions HTTP/1.1\r\n"), destinations)

    def test_server_proxy_configuration_routes_requests_and_redacts_password(self):
        hits = []

        class ProxyUpstream(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                hits.append((self.path, self.headers.get("Proxy-Authorization")))
                self.rfile.read(int(self.headers["Content-Length"]))
                data = json.dumps({"choices": [{"index": 0, "message": {
                    "role": "assistant", "content": "via proxy"}, "finish_reason": "stop"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        proxy = ThreadingHTTPServer(("127.0.0.1", 0), ProxyUpstream)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)

        snapshot = self.api("GET", "/api/config")
        self.assertEqual(snapshot["config"]["proxy"]["mode"], "environment")
        snapshot["config"]["proxy"] = {"mode": "manual",
            "url": f"http://127.0.0.1:{proxy.server_port}",
            "username": "proxy-user", "password": "proxy-secret"}
        saved = self.api("PUT", "/api/config", snapshot)
        self.assertEqual(saved["config"]["proxy"]["password"], "<redacted>")
        self.assertNotIn("proxy-secret", json.dumps(saved))
        self.assertEqual(json.loads(self.config.read_text())["proxy"]["password"], "proxy-secret")

        sid = self.create()
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "through proxy"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.assertEqual(len(hits), 1)
        self.assertIn("/v1/chat/completions", hits[0][0])
        self.assertEqual(hits[0][1], "Basic " + base64.b64encode(b"proxy-user:proxy-secret").decode())
        self.assertEqual(len(self.upstream.requests), 0)

        saved["config"]["providers"]["mock"]["proxy_enabled"] = False
        saved = self.api("PUT", "/api/config", saved)
        self.assertEqual(json.loads(self.config.read_text())["proxy"]["password"], "proxy-secret")
        sid = self.create()
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "direct"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.assertEqual(len(hits), 1)
        self.assertEqual(len(self.upstream.requests), 1)

        saved["config"]["providers"]["mock"]["proxy_enabled"] = True
        saved["config"]["proxy"]["mode"] = "direct"
        saved = self.api("PUT", "/api/config", saved)
        sid = self.create()
        self.api("POST", f"/api/sessions/{sid}/input", {"text": "global direct"}, expected=202)
        self.wait_finished(sid, drain_queue=True)
        self.assertEqual(len(hits), 1)
        self.assertEqual(len(self.upstream.requests), 2)

        saved["config"]["proxy"]["mode"] = "manual"
        saved["config"]["proxy"]["url"] = ""
        self.api("PUT", "/api/config", saved, expected=400)
        saved["config"]["proxy"]["url"] = "http://name:secret@127.0.0.1:7890"
        self.api("PUT", "/api/config", saved, expected=400)

    def test_serves_the_web_app_beside_the_api(self):
        web = self.root / "web"
        (web / "assets").mkdir(parents=True)
        page = b"<!doctype html><title>Wish</title>"
        (web / "index.html").write_bytes(page)
        (web / "assets" / "app-1a2b.js").write_text("console.log(1)")
        (self.root / "secret.txt").write_text("outside")
        self.without_token(web_dir=str(web))
        status, headers, body = self.exchange("GET", "/")
        self.assertEqual((status, body), (200, page))
        self.assertEqual((headers["content-type"], headers["cache-control"]), ("text/html; charset=utf-8", "no-cache"))
        status, headers, body = self.exchange("GET", "/assets/app-1a2b.js")
        self.assertEqual((status, body), (200, b"console.log(1)"))
        self.assertEqual(headers["content-type"], "text/javascript; charset=utf-8")
        self.assertEqual(headers["cache-control"], "public, max-age=31536000, immutable")
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        # A path that names no file is the app's page; a file that is not there is not.
        self.assertEqual(self.exchange("GET", "/sessions/all")[2], page)
        self.assertEqual(self.exchange("GET", "/assets/missing.js")[0], 404)
        self.assertEqual(self.exchange("HEAD", "/")[:1], (200,))
        # Nothing outside the directory, and the API keeps its own 404.
        for path in ("/../secret.txt", "/assets/..%2f..%2fsecret.txt", "/.%2e/secret.txt", "/assets/../../secret.txt"):
            self.assertNotIn(b"outside", self.exchange("GET", path)[2], path)
        status, _, body = self.exchange("GET", "/api/nothing")
        self.assertEqual((status, json.loads(body)["error"]["message"]), (404, "not found"))
        self.assertEqual(self.exchange("POST", "/")[0], 405)
        self.assertEqual(self.exchange("GET", "/api/status")[0], 200)

    def test_finds_the_web_app_installed_beside_the_program(self):
        self.stop()
        program = self.root / "lib" / "wish-agent" / "wish"
        program.parent.mkdir(parents=True)
        try:
            os.link(self.binary, program)
        except OSError:
            shutil.copy2(self.binary, program)
        (program.parent / "web").mkdir()
        (program.parent / "web" / "index.html").write_text("beside")
        # Started through a link on the PATH, as packages install it, it follows the link.
        link = self.root / "bin" / "wish-agent"
        link.parent.mkdir()
        link.symlink_to(program)
        binary, self.binary = self.binary, link
        try:
            self.start()
            self.assertEqual(self.exchange("GET", "/", {"Authorization": "Bearer test-secret"})[2], b"beside")
        finally:
            self.stop()
            self.binary = binary
        # Without one beside it, it answers the API alone.
        self.start()
        self.assertEqual(self.exchange("GET", "/")[0], 404)
        self.stop()
        # A configured directory without the app stops the start.
        config = json.loads(self.config.read_text())
        config["web_dir"] = str(self.root / "bin")
        self.config.write_text(json.dumps(config))
        result = self.run_binary()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("holds no index.html", result.stderr)
        self.process = None

    def test_a_server_without_a_token_answers_only_its_own_names_and_origin(self):
        self.without_token(allowed_hosts=["Wish.lan:8443"])
        for host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"[::1]:{self.port}", "wish.lan:8443"):
            self.assertEqual(self.exchange("GET", "/api/status", {"Host": host})[0], 200, host)
        # A page whose domain was pointed at this machine is refused before anything runs.
        self.assertEqual(self.exchange("GET", "/api/status", {"Host": f"evil.example:{self.port}"})[0], 421)
        self.assertEqual(self.exchange("GET", "/health", {"Host": "evil.example"})[0], 421)
        # Changes must come from the server's own origin.
        prune = lambda headers: self.exchange("POST", "/api/storage/prune", headers, {"dry_run": True})[0]
        self.assertEqual(prune({"Origin": f"http://127.0.0.1:{self.port}", "Sec-Fetch-Site": "same-origin"}), 200)
        self.assertEqual(prune({}), 200)
        self.assertEqual(prune({"Origin": "http://evil.example"}), 403)
        self.assertEqual(prune({"Sec-Fetch-Site": "cross-site"}), 403)
        self.assertEqual(self.exchange("GET", "/api/status", {"Sec-Fetch-Site": "cross-site"})[0], 200)
        # With a token, nothing happens without it, so any name may carry it.
        self.stop()
        config = json.loads(self.config.read_text())
        config["bearer_token_env"] = "WISH_TEST_TOKEN"
        self.config.write_text(json.dumps(config))
        self.start()
        self.assertEqual(self.exchange("GET", "/api/status", {"Host": "evil.example", "Authorization": "Bearer test-secret"})[0], 200)
        self.assertEqual(self.exchange("GET", "/api/status", {"Host": "evil.example"})[0], 401)

    def test_a_start_without_config_writes_one_for_the_user(self):
        home = self.root / "home"
        env = {name: value for name, value in os.environ.items() if not name.startswith("XDG_")}
        env.update(HOME=str(home), NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
        config = home / ".config" / "wish-agent" / "config.json"
        first = subprocess.Popen([str(self.binary)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            for _ in range(200):
                if config.exists():
                    break
                time.sleep(.025)
        finally:
            first.terminate()
            first.wait(timeout=8)
        self.assertEqual(json.loads(config.read_text()),
            {"listen": "127.0.0.1:8790", "data_dir": str(home / ".local" / "share" / "wish-agent")})
        # An existing configuration is read as it is.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        config.write_text(json.dumps({"listen": f"127.0.0.1:{port}", "data_dir": str(home / "data")}))
        second = subprocess.Popen([str(self.binary)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(200):
                try:
                    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:{port}/health", timeout=1) as response:
                        self.assertEqual(response.status, 200)
                        break
                except OSError:
                    time.sleep(.025)
            else:
                self.fail("the start without --config did not listen where its configuration says")
        finally:
            second.terminate()
            second.wait(timeout=8)
        self.assertTrue((home / "data" / "wish.sqlite").exists())
        # Started under its packaged name, it calls itself that.
        link = self.root / "wish-agent"
        link.symlink_to(self.binary)
        version = subprocess.run([str(link), "--version"], capture_output=True, text=True, timeout=10)
        self.assertRegex(version.stdout, r"^wish-agent \d+\.\d+\.\d+\n$")
        usage = subprocess.run([str(link), "--help"], capture_output=True, text=True, timeout=10)
        self.assertTrue("Server: wish [--config PATH]" in usage.stdout, usage.stdout)
