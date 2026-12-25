"""Single-service entry point for a hosted demo deployment.

The gateway and async worker run on localhost while this front door serves the
refund app at / and proxies the OpenAI-compatible/control-plane API paths.
"""

import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


PUBLIC_PORT = int(os.getenv("PORT", "8080"))
GATEWAY_PORT = int(os.getenv("TOMATO_GATEWAY_PORT", "8080"))
os.environ["PORT"] = str(GATEWAY_PORT)
os.environ["HOST"] = "127.0.0.1"
os.environ["INLINE_WORKER"] = "true"

from . import gateway  # noqa: E402
from .db import create_team  # noqa: E402
from agent import server as refund_agent  # noqa: E402


GATEWAY_URL = f"http://127.0.0.1:{GATEWAY_PORT}"


def wait_for_gateway():
    thread = threading.Thread(target=gateway.serve, name="tomato-gateway", daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(GATEWAY_URL + "/health", timeout=0.5) as response:
                if response.status == 200:
                    return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("gateway did not become healthy")


def prepare_agent_key():
    refund_agent.GATEWAY_URL = GATEWAY_URL
    if not refund_agent.GATEWAY_API_KEY:
        _, refund_agent.GATEWAY_API_KEY = create_team(
            "refund-agent", rpm=120, budget_inr=500, blocked_topics=[]
        )


class PublicHandler(BaseHTTPRequestHandler):
    server_version = "TomatoPlatform/1.0"

    def log_message(self, fmt, *args):
        print(f"{self.client_address[0]} {self.command} {self.path.split('?')[0]}")

    def reply(self, status, payload, content_type="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            page = Path(refund_agent.__file__).with_name("index.html").read_bytes()
            return self.reply(200, page, "text/html; charset=utf-8")
        if path == "/health":
            return self.reply(200, b'{"status":"ok","service":"tomato-platform"}')
        self.proxy()

    def do_POST(self):
        path = urlsplit(self.path).path
        if path != "/api/refund":
            return self.proxy()
        try:
            length = min(int(self.headers.get("Content-Length", "0")), 1_000_000)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            result = refund_agent.run_agent(
                str(body.get("order_id", "TOM-1001")).upper(),
                str(body.get("request", "Please check my refund.")),
            )
            return self.reply(200, json.dumps(result, ensure_ascii=False).encode())
        except Exception as exc:
            payload = json.dumps({"error": "agent request failed", "detail": str(exc)}).encode()
            return self.reply(502, payload)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Admin-Token, X-Tomato-Chaos")
        self.end_headers()

    def proxy(self):
        length = min(int(self.headers.get("Content-Length", "0")), 2_000_000)
        payload = self.rfile.read(length) if length else None
        headers = {}
        for name in ("Authorization", "Content-Type", "X-Admin-Token", "X-Tomato-Chaos"):
            if self.headers.get(name):
                headers[name] = self.headers[name]
        request = urllib.request.Request(
            GATEWAY_URL + self.path,
            data=payload,
            method=self.command,
            headers=headers,
        )
        try:
            response = urllib.request.urlopen(request, timeout=120)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            self.send_response(response.status)
            content_type = response.headers.get("Content-Type")
            if content_type:
                self.send_header("Content-Type", content_type)
            cache_control = response.headers.get("Cache-Control")
            if cache_control:
                self.send_header("Cache-Control", cache_control)
            self.send_header("Connection", "close")
            self.end_headers()
            # `read()` can wait for a full buffer on an unbounded SSE response.
            # `read1()` forwards whichever bytes are available so stream clients
            # receive each event as the gateway flushes it.
            read_available = getattr(response, "read1", response.read)
            while True:
                chunk = read_available(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()


def main():
    wait_for_gateway()
    prepare_agent_key()
    server = ThreadingHTTPServer(("0.0.0.0", PUBLIC_PORT), PublicHandler)
    print(f"Tomato public app listening on 0.0.0.0:{PUBLIC_PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
