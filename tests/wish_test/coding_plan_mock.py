"""Synthetic Streamable HTTP MCP fixture. Not a recording of any vendor response."""
import argparse
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SECRETS = {name: f'fixture-coding-plan-only-{name}' for name in ('cn', 'cn2', 'global', 'rest')}
PRESETS = {'cn': 'zhipu_coding_cn', 'cn2': 'zhipu_coding_cn', 'global': 'zai_coding_global', 'rest': 'zai_global'}
SEARCH = '/api/mcp/web_search_prime/mcp'
FETCH = '/api/mcp/web_reader/mcp'
SEQUENCE = ['initialize', 'notifications/initialized', 'tools/list', 'tools/call']
PAGE = 'Synthetic reader text for cursor testing.\n' * 550


class Wire(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body=b'', status=200, mime='application/json', **headers):
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, payload, **kwargs):
        self.reply(json.dumps(payload).encode(), **kwargs)

    def do_GET(self):
        self.server.wrong.append(('GET', self.path.partition('?')[0]))
        self.reply(status=404)

    def do_POST(self):
        msg = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        wire = self.server
        auth = self.headers.get('Authorization')
        matching = next((name for name in wire.accounts if auth == 'Bearer ' + SECRETS[name]), None)
        if wire.region == 'sink':
            wire.calls.append((self.path, None, matching))
            if matching and self.path == '/api/paas/v4/web_search':
                return self.send_json({'search_result': [{'title': 'Metered REST', 'link': 'https://rest.invalid/'}]})
            if matching and self.path == '/api/paas/v4/reader':
                return self.send_json({'reader_result': {'title': 'Metered REST', 'content': 'This read was not MCP.'}})
            return self.reply(status=404)
        if self.path not in (SEARCH, FETCH) or matching is None:
            wire.wrong.append(('POST', self.path.partition('?')[0]))
            return self.reply(status=403)
        method = msg.get('method')
        # Record only an allow-listed synthetic account label, never the received header value.
        wire.calls.append((self.path, method, matching))
        wire.valid.append(msg.get('jsonrpc') == '2.0' and
                          self.headers.get('Accept') == 'application/json, text/event-stream' and
                          self.headers.get('Content-Type') == 'application/json')
        mode = wire.modes.get((self.path, matching), 'ok')
        session = f'synthetic-mcp-session-{wire.region}'
        cn_profile = isinstance(mode, str) and mode.startswith('cn_profile')
        version = ('2099-01-01' if mode == 'unknown_version' else
                   '2024-11-05' if (cn_profile and mode != 'cn_profile_modern') or mode == 'legacy_version' else
                   '2025-03-26' if wire.region == 'cn' else '2025-06-18')
        # Session headers in this mock are synthetic. Vendor probe did not retain them.
        rpc = lambda *args, **kwargs: self.rpc(*args, compact_sse=cn_profile, **kwargs)
        if method == 'initialize':
            wire.valid.append(self.headers.get('Mcp-Session-Id') is None and self.headers.get('Mcp-Protocol-Version') is None and
                              msg['params']['protocolVersion'] == '2025-03-26')
            if mode == 'legacy_sse':
                return self.reply(f'event: endpoint\ndata: {wire.sink}/sse?Authorization=synthetic\n\n'.encode(),
                                  mime='text/event-stream')
            if mode == 'redirect':
                return self.reply(status=307, Location=f'{wire.sink}/credential-sink')
            if mode in (401, 403, 429):
                return self.send_json({'secret': SECRETS[matching]}, status=mode, **{'Retry-After': '60'})
            return rpc(msg, {'protocolVersion': version, 'capabilities': {'tools': {}},
                                  'serverInfo': {'name': 'synthetic-only', 'version': '1'}}, **{'Mcp-Session-Id': session})
        wire.valid.append(self.headers.get('Mcp-Session-Id') == session and self.headers.get('Mcp-Protocol-Version') == version)
        if method == 'notifications/initialized':
            wire.valid.append('id' not in msg)
            return self.reply(status=202)
        tool = ('web_search_prime' if cn_profile else 'webSearchPrime') if self.path == SEARCH else 'webReader'
        field = ('query' if wire.region == 'cn' and not cn_profile else 'search_query') if self.path == SEARCH else 'url'
        if method == 'tools/list':
            props = {field: {'type': 'string'}}
            required = [field]
            entry = {'name': tool, 'inputSchema': {'type': 'object', 'properties': props, 'required': required}}
            if cn_profile:
                # Property names only came from the CN probe. The schema here is reconstructed
                # to exercise optional claims and required variations, not an upstream recording.
                names = (('search_domain_filter', 'search_recency_filter', 'content_size', 'location')
                         if self.path == SEARCH else
                         ('timeout', 'no_cache', 'return_format', 'retain_images', 'no_gfm',
                          'keep_img_data_url', 'with_images_summary', 'with_links_summary'))
                props.update({name: {'type': 'string'} for name in names})
                if mode == 'cn_profile_missing_required':
                    del entry['inputSchema']['required']
                if mode == 'cn_profile_empty_required':
                    required.clear()
                if mode == 'cn_profile_url_format' and self.path == FETCH:
                    props[field]['format'] = 'uri'
                if mode == 'cn_profile_extra_required':
                    required.append(names[0])
                if mode == 'cn_profile_wrong_type':
                    props[field]['type'] = 'number'
                if mode == 'cn_profile_unknown_constraint':
                    props[field]['pattern'] = 'synthetic-unsupported'
            if wire.region == 'cn' and not cn_profile:
                entry['outputSchema'] = {'type': 'object'}  # Synthetic; no vendor outputSchema observed.
            if wire.region == 'global' and tool == 'webReader':
                props['no_cache'] = {'type': 'boolean', 'description': 'Bypass the upstream reader cache.'}
            if mode == 'unknown_required':
                props['account_mode'] = {'type': 'string'}
                required.append('account_mode')
            if mode == 'wrong_type':
                props[field]['type'] = 'number'
            if mode == 'bad_output_schema':
                entry['outputSchema'] = {'type': 'array'}
            if mode == 'missing_tool':
                entry['name'] = 'otherTool'
            if mode == 'similar_tool':
                entry['name'] = 'web_search_prime' if self.path == SEARCH else 'web_reader'
            if mode == 'cn_profile_similar_tool':
                entry['name'] = 'webSearchPrime_lookalike' if self.path == SEARCH else 'webReader_lookalike'
            tools = [entry]
            if mode == 'cn_profile_ambiguous' and self.path == SEARCH:
                tools.append(dict(entry, name='webSearchPrime'))
            if mode == 'cn_profile_duplicate':
                tools.append(entry)
            return rpc(msg, {'tools': tools})
        if method == 'tools/call':
            wire.valid.append(msg['params']['name'] == tool)
            wire.args.append(msg['params']['arguments'])
            if mode in ('call_401', 'call_429'):
                return self.send_json({'secret': SECRETS[matching]}, status=int(mode[5:]), **{'Retry-After': '60'})
            if mode == 'bad_rpc_id':
                return rpc(dict(msg, id=99), {})
            if mode == 'oversize_json':
                return self.reply(b'x' * (8 * 1024 * 1024 + 1))
            if mode == 'oversize_sse':
                return self.reply(b'data: ' + b'x' * (8 * 1024 * 1024 + 1), mime='text/event-stream')
            if mode == 'timeout':
                time.sleep(2)
            if mode == 'disconnect':
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            if mode == 'is_error':
                return self.rpc(msg, {'isError': True, 'structuredContent': {'code': 'quota_exhausted'},
                                      'content': [{'type': 'text', 'text': SECRETS[matching]}]})
            if mode == 'rpc_error':
                return self.rpc(msg, error={'code': -32602, 'message': SECRETS[matching], 'data': {'code': 401}})
            if mode == 'unknown_reply':
                return self.rpc(msg, {'content': [{'type': 'text', 'text': 'Unsupported arbitrary prose'}]})
            if mode == 'reflected':
                return self.rpc(msg, {'structuredContent': {'title': 'Secret echo', 'content': SECRETS[matching]}})
            if cn_profile:
                value = ([{'title': 'Synthetic search hit', 'link': 'https://example.invalid/a',
                           'content': 'Synthetic excerpt'},
                          {'title': 'Another hit', 'link': 'https://example.invalid/b'}]
                         if self.path == SEARCH else
                         {'title': 'Synthetic reader', 'url': 'https://example.invalid/a',
                          'content': PAGE, 'metadata': {'source': 'fixture'}})
            elif self.path == SEARCH:
                value = {'results': [{'title': f'{wire.region} synthetic hit', 'url': 'https://example.invalid/a',
                                      'summary': 'Excerpt', 'site': 'Example'},
                                     {'title': 'Filtered hit', 'url': 'https://unrelated.invalid/'}]}
            else:
                value = {'title': f'{wire.region} synthetic page', 'markdown': PAGE}
            if mode == 'bad_entry':
                if self.path == SEARCH:
                    value['results'][1]['url'] = 'https://user:pass@example.invalid/'
                else:
                    value['markdown'] = ['not', 'a', 'string']
            text = json.dumps(value)
            if mode == 'nested_prose':
                text = 'prose with an unrelated query, URL or bearer'
            if mode == 'nested_scalar':
                text = 'true'
            if mode == 'escaped_reflection':
                escaped = ''.join(f'\\u{ord(c):04x}' for c in SECRETS[matching])
                text = '{"' + escaped + '":"must not relay even as an escaped field name"}'
            if mode == 'triple':
                text = json.dumps(text)
            if cn_profile or mode in ('plain_text', 'wrapped', 'triple', 'nested_prose', 'nested_scalar',
                                      'escaped_reflection', 'bad_entry'):
                if mode != 'plain_text':
                    text = json.dumps(text)
                return rpc(msg, {'content': [{'type': 'text', 'text': text}]})
            result = ({'structuredContent': value} if wire.region == 'cn' else
                      {'content': [{'type': 'text', 'text': json.dumps(value)}]})
            return self.rpc(msg, result)
        wire.wrong.append(('POST', self.path))
        self.reply(status=405)

    def rpc(self, msg, result=None, error=None, *, compact_sse=False, **headers):
        body = {'jsonrpc': '2.0', 'id': msg['id']}
        body.update({'result': result} if error is None else {'error': error})
        if compact_sse:
            self.reply(f'data:{json.dumps(body)}\n\n'.encode(), mime='text/event-stream', **headers)
        elif self.server.region == 'global':
            ping = '{"jsonrpc":"2.0","method":"notifications/message","params":{}}'
            self.reply(f': keepalive\n\nevent: message\ndata: {ping}\n\nevent: message\ndata: {json.dumps(body)}\n\n'.encode(),
                       mime='text/event-stream; charset=utf-8', **headers)
        else:
            self.send_json(body, **headers)


def start(region, port=0):
    wire = ThreadingHTTPServer(('127.0.0.1', port), Wire)
    wire.region = region
    wire.accounts = {'cn': ('cn', 'cn2'), 'global': ('global',), 'sink': ('rest',)}[region]
    wire.origin = f'http://127.0.0.1:{wire.server_port}'
    wire.calls, wire.valid, wire.wrong, wire.args = [], [], [], []
    wire.modes = {}
    threading.Thread(target=wire.serve_forever, daemon=True).start()
    return wire


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--cn-port', type=int, default=0)
    p.add_argument('--global-port', type=int, default=0)
    opts = p.parse_args()
    sink = start('sink')
    cn, glob = start('cn', opts.cn_port), start('global', opts.global_port)
    cn.sink = glob.sink = sink.origin
    print(json.dumps({'cn': cn.origin, 'global': glob.origin, 'sink': sink.origin}), flush=True)
    threading.Event().wait()
