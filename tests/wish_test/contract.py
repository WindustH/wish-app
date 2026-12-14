"""Shared HTTP, WebSocket and SSE contract; no dependency on a test class."""
import json
from .paths import ROOT

WIRE = json.loads((ROOT / 'fixtures/error_contract/v1.json').read_text())
