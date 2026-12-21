import json
import os
import re
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

GATEWAY_URL = os.getenv("GATEWAY_URL", "http://127.0.0.1:8080").rstrip("/")
GATEWAY_API_KEY = os.getenv("GATEWAY_API_KEY", "")
PORT = int(os.getenv("AGENT_PORT", "8081"))
ORDERS = {
    "TOM-1001": {"order_id": "TOM-1001", "customer": "Riya S.", "item": "Headphones", "amount_inr": 2499, "status": "delivered", "delivered_days_ago": 4, "refund_status": "not_requested"},
    "TOM-1002": {"order_id": "TOM-1002", "customer": "Arjun K.", "item": "Desk lamp", "amount_inr": 1299, "status": "shipped", "delivered_days_ago": None, "refund_status": "not_requested"},
}
ORDER_LOCK = threading.Lock()


def gateway_request(messages, tools):
    body = json.dumps({"model": "auto", "messages": messages, "tools": tools, "tool_choice": "auto"}).encode()
    request = urllib.request.Request(GATEWAY_URL + "/v1/chat/completions", data=body, method="POST", headers={
        "Authorization": "Bearer " + GATEWAY_API_KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        raise RuntimeError("gateway returned HTTP " + str(exc.code))


def active_prompt(order_id, request_text):
    request = urllib.request.Request(GATEWAY_URL + "/v1/prompts/refund-resolution", headers={"Authorization": "Bearer " + GATEWAY_API_KEY})
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            body = json.loads(response.read().decode())["body"]
    except Exception:
        body = "You are Tomato support. Resolve refund questions using order details. Be concise and never invent order facts."
    variables = {"order_id": order_id, "request": request_text}
    return re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda match: variables.get(match.group(1), match.group(0)), body)


def run_agent(order_id, request_text):
    messages = [
        {"role": "system", "content": active_prompt(order_id, request_text) + " Use lookup_order before answering. Refund only when the customer explicitly asks and the order is delivered within 30 days. Never invent order details."},
        {"role": "user", "content": request_text + " Order ID: " + order_id},
    ]
    tools = [
        {"type": "function", "function": {"name": "lookup_order", "description": "Fetch an order from the Tomato demo order database.", "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}}},
        {"type": "function", "function": {"name": "issue_refund", "description": "Issue a refund for an eligible delivered order.", "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}}},
    ]
    observations = []
    for _ in range(4):
        completion = gateway_request(messages, tools)
        message = completion["choices"][0]["message"]
        messages.append(message)
        calls = message.get("tool_calls", [])
        if not calls:
            return {"answer": message.get("content", ""), "provider": completion.get("tomato", {}).get("provider"), "usage": completion.get("usage"), "observations": observations}
        for call in calls:
            name = call["function"]["name"]
            args = json.loads(call["function"].get("arguments") or "{}")
            requested_id = str(args.get("order_id", order_id)).upper()
            with ORDER_LOCK:
                order = ORDERS.get(requested_id)
                if name == "lookup_order":
                    result = {"found": bool(order), "order": order}
                elif name == "issue_refund" and order:
                    explicitly_requested = any(word in request_text.lower() for word in ("refund", "money back", "return"))
                    eligible = order["status"] == "delivered" and (order["delivered_days_ago"] or 0) <= 30
                    if explicitly_requested and eligible:
                        order["refund_status"] = "initiated"
                    result = {"order_id": requested_id, "refund_status": order["refund_status"], "eligible": eligible}
                else:
                    result = {"error": "unknown tool or order"}
            observations.append({"tool": name, "result": result})
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)})
    return {"answer": "I could not complete the order check. Please try again.", "observations": observations}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"{self.client_address[0]} {self.command} {self.path.split('?')[0]}")

    def send_json(self, status, value):
        payload = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(payload)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        if self.path == "/health":
            return self.send_json(200, {"status": "ok", "service": "tomato-refund-agent"})
        if self.path == "/":
            page = Path(__file__).with_name("index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            return self.wfile.write(page)
        return self.send_json(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/api/refund":
            return self.send_json(404, {"error": "not found"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode())
            order_id = str(body.get("order_id", "TOM-1001")).upper()
            request_text = str(body.get("request", "Please check my refund."))
            return self.send_json(200, run_agent(order_id, request_text))
        except Exception as exc:
            return self.send_json(502, {"error": "agent request failed", "detail": str(exc)})


def main():
    global GATEWAY_API_KEY
    if not GATEWAY_API_KEY:
        body = json.dumps({"rpm": 120, "budget_inr": 500, "blocked_topics": []}).encode()
        request = urllib.request.Request(GATEWAY_URL + "/api/eval/team", data=body, method="POST", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as response:
            GATEWAY_API_KEY = json.loads(response.read().decode())["api_key"]
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
