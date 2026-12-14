#!/usr/bin/env python3
"""Compare server RSS after identical isolated history bursts (Linux; no user data/providers)."""
import argparse
import base64
import random
import struct
import zlib
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import sys
import threading
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wish_test.server import ServerTestCase

parser = argparse.ArgumentParser()
parser.add_argument('binary', type=Path)
parser.add_argument('--images', action='store_true')
args = parser.parse_args()
test = ServerTestCase()
test.binary = args.binary.resolve()
scratch = []
stop = threading.Event()
samples = []
def rss():
    status = Path(f'/proc/{test.process.pid}/status').read_text()
    return int(next(line for line in status.splitlines() if line.startswith('VmRSS:')).split()[1])
def sample():
    while not stop.wait(.1):
        samples.append(rss())
try:
    test.setUp()
    baseline = rss()
    watcher = threading.Thread(target=sample, daemon=True)
    watcher.start()
    sessions = []
    text = ('Repeated history payload with quoted "fields" and Unicode 中文.\n' * 6000)[:256 * 1024]
    for _ in range(12):
        sid = test.create(shell=False)
        sessions.append(sid)
        scratch.append(Path(test.api('GET', f'/api/sessions/{sid}')['session']['temp_dir']))
        for _ in range(8):
            test.api('POST', f'/api/sessions/{sid}/messages', {'User': {'content': [{'Text': {'text': text}}]}}, 201)
    def read(sid):
        return len(test.api('GET', f'/api/sessions/{sid}/entries?limit=200')['items'])
    if args.images:
        def chunk(kind, data):
            return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
        def image(index):
            width = height = 2048
            rng = random.Random(index)
            pixels = b''.join(b'\0' + rng.randbytes(width * 3) for _ in range(height))
            png = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(pixels, 1)) + chunk(b'IEND', b'')
            test.api('POST', f'/api/sessions/{sessions[index]}/messages', {'User': {'content': [{'Image': {'mime_type':'image/png', 'data_base64':base64.b64encode(png).decode()}}]}}, 201)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(image, range(8)))
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=16) as pool:
        assert all(count >= 8 for count in pool.map(read, sessions * 8))
    elapsed = time.monotonic() - started
    print(json.dumps({'binary': str(args.binary), 'baseline_kib': baseline, 'peak_kib': max(samples), 'after_burst_kib':rss(), 'read_seconds':round(elapsed,2)}), flush=True)
    # The periodic reclaimer runs once a minute; both binaries receive the same idle interval.
    time.sleep(70)
    print(json.dumps({'binary': str(args.binary), 'idle_70s_kib':rss()}), flush=True)
finally:
    stop.set()
    test.doCleanups()
    for path in scratch:
        shutil.rmtree(path, ignore_errors=True)
