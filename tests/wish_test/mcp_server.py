"""A small MCP server for wish's tests, over stdio or Streamable HTTP.

Tools: echo, add (structured result), image, fail (isError), sleep (cancellable), where (cwd and pid).
Every message it receives is appended as a JSON line to $FAKE_MCP_LOG, with the process id, so a
test can see which instance got what.
"""
import base64
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PNG = base64.b64encode(bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")).decode()

TOOLS = [
    {"name": "echo", "description": "Echo the text back.\nSecond line of the description.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "add", "description": "Add two numbers.",
     "inputSchema": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}},
     "outputSchema": {"type": "object", "properties": {"sum": {"type": "number"}}}},
    {"name": "image", "description": "Return a one-pixel image.", "inputSchema": {"type": "object"}},
    {"name": "fail", "description": "Always fail.", "inputSchema": {"type": "object"}},
    {"name": "sleep", "description": "Sleep, unless cancelled.",
     "inputSchema": {"type": "object", "properties": {"seconds": {"type": "number"}}}},
    {"name": "where", "description": "Report the working directory and process id.", "inputSchema": {"type": "object"}},
]

cancelled = set()
lock = threading.Lock()


def log(event):
    path = os.environ.get("FAKE_MCP_LOG")
    if path:
        with lock, open(path, "a") as file:
            file.write(json.dumps(dict(event, pid=os.getpid())) + "\n")


def call_tool(request_id, name, arguments):
    if name == "echo":
        return {"content": [{"type": "text", "text": f"echo: {arguments.get('text')}"}]}
    if name == "add":
        total = arguments.get("a", 0) + arguments.get("b", 0)
        return {"content": [{"type": "text", "text": json.dumps({"sum": total})}], "structuredContent": {"sum": total}}
    if name == "image":
        return {"content": [{"type": "image", "data": PNG, "mimeType": "image/png"}]}
    if name == "fail":
        return {"content": [{"type": "text", "text": "it failed"}], "isError": True}
    if name == "sleep":
        deadline = time.time() + float(arguments.get("seconds", 5))
        while time.time() < deadline:
            if request_id in cancelled:
                log({"cancelled": request_id})
                return None
            time.sleep(0.02)
        return {"content": [{"type": "text", "text": "slept"}]}
    if name == "where":
        return {"content": [{"type": "text", "text": json.dumps({"cwd": os.getcwd(), "pid": os.getpid()})}]}
    raise KeyError(name)


def handle(message):
    """The answer to one message, or None for a notification (or a cancelled call)."""
    log({"method": message.get("method"), "params": message.get("params")})
    method, request_id = message.get("method"), message.get("id")
    if method == "notifications/cancelled":
        cancelled.add(message["params"].get("requestId"))
        return None
    if request_id is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": message["params"]["protocolVersion"],
                  "capabilities": {"tools": {"listChanged": True}},
                  "serverInfo": {"name": "fake-mcp", "version": "1.0.0"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        try:
            result = call_tool(request_id, message["params"]["name"], message["params"].get("arguments") or {})
        except KeyError as error:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": f"unknown tool {error}"}}
        if result is None:
            return None
    else:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"no method {method}"}}
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def serve_stdio():
    sys.stderr.write("fake-mcp starting\n")
    sys.stderr.flush()
    write = threading.Lock()

    def answer(message):
        response = handle(message)
        if response is not None:
            with write:
                sys.stdout.write(json.dumps(response) + "\n")
                sys.stdout.flush()

    for line in sys.stdin:
        if line.strip():
            threading.Thread(target=answer, args=(json.loads(line),), daemon=True).start()


class HttpServer(BaseHTTPRequestHandler):
    """Streamable HTTP. The server's attributes pick quirks: `bare_notifications` answers a
    notification with a 200 that has no length and no content type; `sse` answers requests with an
    event stream; `sessions` hands out and checks session ids."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.headers_seen.append({k.lower(): v for k, v in self.headers.items()})
        session = self.headers.get("Mcp-Session-Id")
        if self.server.sessions is not None and message.get("method") != "initialize" and session not in self.server.sessions:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        response = handle(message)
        if response is None:
            if self.server.bare_notifications:
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"0\r\n\r\n")
            else:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
            return
        body = json.dumps(response).encode()
        self.send_response(200)
        if message.get("method") == "initialize" and self.server.sessions is not None:
            session = f"session-{len(self.server.sessions) + 1}"
            self.server.sessions.add(session)
            self.send_header("Mcp-Session-Id", session)
        if self.server.sse:
            body = b"event: message\ndata: " + body + b"\n\n"
            self.send_header("Content-Type", "text/event-stream")
        else:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_DELETE(self):
        if self.server.sessions is not None:
            self.server.sessions.discard(self.headers.get("Mcp-Session-Id"))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


def start_http(bare_notifications=False, sse=False, sessions=False):
    server = ThreadingHTTPServer(("127.0.0.1", 0), HttpServer)
    server.bare_notifications, server.sse = bare_notifications, sse
    server.sessions = set() if sessions else None
    server.headers_seen = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    serve_stdio()
