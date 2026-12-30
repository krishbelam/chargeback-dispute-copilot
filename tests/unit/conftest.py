"""A local stand-in for the Claude API that records requests."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest


class FakeClaude:
    def __init__(self):
        self.requests = []
        self.replies = []  # texts to return, in order; empty means a tool call

    def content(self):
        if self.replies:
            return "end_turn", [{"type": "text", "text": self.replies.pop(0)}]
        call = {"type": "tool_use", "id": "tu_1", "name": "get_delivery", "input": {}}
        return "tool_use", [{"type": "thinking", "thinking": "", "signature": "sig"}, call]


@pytest.fixture
def claude(monkeypatch):
    fake = FakeClaude()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            fake.requests.append((self.path, dict(self.headers), body))
            stop_reason, content = fake.content()
            reply = {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "stop_reason": stop_reason,
                "stop_sequence": None,
                "content": content,
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }
            data = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("ANTHROPIC_API_URL", url)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("RAGAS_DO_NOT_TRACK", "true")
    yield fake
    server.shutdown()
