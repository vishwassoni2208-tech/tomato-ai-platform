import json
import math
import os
import re
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from . import config
from .cache import lookup as cache_lookup, store as cache_store
from .db import connect, create_team, enqueue, get_team_by_key, init_db, transaction
from .guardrails import parse_schema_output, redact_messages
from .providers import CIRCUITS, ProviderError, call_provider


def estimate_tokens(messages):
    return max(1, math.ceil(len(json.dumps(messages, ensure_ascii=False)) / 4))


def route_order(policy, preferred=None):
    real = list(config.REAL_PROVIDERS)
    active = real if real else ["mock", "mock-fallback"]
    if policy == "fastest":
        active.sort(key=lambda p: config.MODEL_INFO[p]["speed"], reverse=True)
    elif policy == "best-quality":
        active.sort(key=lambda p: config.MODEL_INFO[p]["quality"], reverse=True)
    else:
        active.sort(key=lambda p: config.MODEL_INFO[p]["input_per_million_inr"] + config.MODEL_INFO[p]["output_per_million_inr"])
    if real:
        active.extend([p for p in ("mock", "mock-fallback") if p not in active])
    if preferred in active:
        active.remove(preferred)
        active.insert(0, preferred)
    return active


def resolve_preferred(model):
    value = str(model or "auto").lower()
    if value in config.PROVIDERS:
        return value
    if value == config.OPENAI_MODEL.lower() and "openai" in config.PROVIDERS:
        return "openai"
    if value == config.ANTHROPIC_MODEL.lower() and "anthropic" in config.PROVIDERS:
        return "anthropic"
    return None


def price(provider, input_tokens, output_tokens):
    info = config.MODEL_INFO[provider]
    return input_tokens * info["input_per_million_inr"] / 1_000_000 + output_tokens * info["output_per_million_inr"] / 1_000_000


def check_and_consume_rpm(team):
    now = time.time()
    with transaction() as conn:
        conn.execute("DELETE FROM requests WHERE created_at < ?", (now - 60,))
        row = conn.execute("SELECT COUNT(*) AS n FROM requests WHERE key_hash=?", (team["key_hash"],)).fetchone()
        if row["n"] >= team["rpm"]:
            return False, "rate_limit"
        conn.execute("INSERT INTO requests(key_hash,created_at) VALUES(?,?)", (team["key_hash"], now))
    return True, ""


def reserve_budget(team, reserved_tokens, reserved_cost):
    period = datetime.now(timezone.utc).strftime("%Y-%m")
    with transaction() as conn:
        row = conn.execute("SELECT spend_inr,tokens,reserved_inr,reserved_tokens,usage_period FROM teams WHERE id=?", (team["id"],)).fetchone()
        if row["usage_period"] != period:
            conn.execute("UPDATE teams SET spend_inr=0,tokens=0,reserved_inr=0,reserved_tokens=0,usage_period=? WHERE id=?", (period, team["id"]))
            spend = tokens = reserved_inr = reserved_tokens_current = 0
        else:
            spend, tokens = row["spend_inr"], row["tokens"]
            reserved_inr, reserved_tokens_current = row["reserved_inr"], row["reserved_tokens"]
        if spend + reserved_inr + reserved_cost > team["budget_inr"] or tokens + reserved_tokens_current + reserved_tokens > team["token_budget"]:
            return False
        conn.execute("UPDATE teams SET reserved_inr=reserved_inr+?,reserved_tokens=reserved_tokens+? WHERE id=?",
                     (reserved_cost, reserved_tokens, team["id"]))
    return True


def settle_budget(team_id, reserved_tokens, reserved_cost, actual_tokens=0, actual_cost=0):
    with transaction() as conn:
        conn.execute("UPDATE teams SET reserved_inr=MAX(0,reserved_inr-?),reserved_tokens=MAX(0,reserved_tokens-?),spend_inr=spend_inr+?,tokens=tokens+? WHERE id=?",
                     (reserved_cost, reserved_tokens, actual_cost, actual_tokens, team_id))


def make_trace(team, started, route, provider, model, usage, cost, cache_hit, fallback, status, error=None):
    enqueue("trace", {"id": str(uuid.uuid4()), "team_id": team["id"], "created_at": time.time(), "route": route,
                       "provider": provider, "model": model, "input_tokens": usage.get("input_tokens", 0),
                       "output_tokens": usage.get("output_tokens", 0), "cost_inr": cost,
                       "latency_ms": (time.perf_counter() - started) * 1000, "cache_hit": int(cache_hit),
                       "fallback": int(fallback), "status": status, "error": error})


def policy_blocked(team, messages):
    topics = json.loads(team.get("blocked_topics") or "[]")
    content = " ".join(str(m.get("content", "")) for m in messages).lower()
    return next((topic for topic in topics if str(topic).lower() in content), None)


def schema_from_body(body):
    response_format = body.get("response_format") or {}
    if response_format.get("type") == "json_schema":
        return response_format.get("json_schema", {}).get("schema")
    return None


def call_with_fallback(team, model, messages, tools, temperature, chaos, max_tokens):
    order = route_order(team["policy"], resolve_preferred(model))
    errors = []
    for provider in order:
        if chaos == provider:
            errors.append(f"{provider}: failed by chaos hook")
            continue
        if not CIRCUITS[provider].available():
            errors.append(f"{provider}: circuit open")
            continue
        for attempt in range(config.MAX_RETRIES + 1):
            try:
                result = call_provider(provider, None, messages, tools, temperature, max_tokens)
                return provider, result, len(errors) > 0 or provider != order[0]
            except ProviderError as exc:
                errors.append(f"{provider}: {exc}")
                if not exc.retryable or attempt >= config.MAX_RETRIES:
                    break
                time.sleep(min(0.15 * (2 ** attempt), 0.6))
            except Exception as exc:
                errors.append(f"{provider}: {type(exc).__name__}")
                break
    raise ProviderError("all providers failed; " + "; ".join(errors), 503, False)


def run_completion(team, body, chaos):
    started = time.perf_counter()
    messages = body.get("messages")
    if not isinstance(messages, list):
        make_trace(team, started, team["policy"], "", str(body.get("model", "auto")), {}, 0, False, False, "error", "messages must be an array")
        return 400, {"error": {"message": "messages must be an array", "type": "invalid_request_error"}}, None
    blocked = policy_blocked(team, messages)
    if blocked:
        make_trace(team, started, team["policy"], "", str(body.get("model", "auto")), {}, 0, False, False, "blocked", "topic policy")
        return 400, {"error": {"message": "request blocked by team topic policy", "type": "policy_violation", "topic": blocked}}, None
    redacted, contained_pii = redact_messages(messages)
    tools = body.get("tools") or []
    model = body.get("model", "auto")
    temperature = float(body.get("temperature", 0) or 0)
    schema = schema_from_body(body)
    max_tokens = max(1, min(int(body.get("max_tokens", 1024)), 4096))
    selected = resolve_preferred(model)
    effective_cache_model = selected or (team["policy"] + ":auto")
    routed_messages = redacted
    if schema:
        routed_messages = list(redacted) + [{"role": "system", "content": "Return only valid JSON matching this JSON schema: " + json.dumps(schema)}]
    allowed, reason = check_and_consume_rpm(team)
    if not allowed:
        message = "team request rate limit exceeded" if reason == "rate_limit" else "team monthly budget exceeded"
        make_trace(team, started, team["policy"], "", str(model), {}, 0, False, False, "error", reason)
        return 429, {"error": {"message": message, "type": reason, "code": reason}}, None
    cache_query = json.dumps({"messages": redacted, "model": effective_cache_model, "tools": tools, "schema": schema}, sort_keys=True)
    cache_eligible = not body.get("stream") and not tools and not contained_pii and temperature == 0 and not schema
    if cache_eligible:
        cached = cache_lookup(team["id"], cache_query, effective_cache_model)
        if cached is not None:
            make_trace(team, started, team["policy"], cached.get("provider", "cache"), cached.get("model", "cache"), {}, 0, True, False, "ok")
            return 200, cached["response"], "cache"
    input_estimate = estimate_tokens(routed_messages)
    repair_estimate = estimate_tokens(list(routed_messages) + [{"role": "system", "content": "Repair the previous answer and return valid JSON: " + json.dumps(schema)}]) if schema else 0
    output_reserve = max_tokens * (2 if schema else 1)
    input_reserve = input_estimate + repair_estimate
    providers = route_order(team["policy"], selected)
    estimated_cost = max(price(p, input_reserve, output_reserve) for p in providers)
    reserved_tokens = input_reserve + output_reserve
    if not reserve_budget(team, reserved_tokens, estimated_cost):
        make_trace(team, started, team["policy"], "", str(model), {}, 0, False, False, "error", "budget_exceeded")
        return 429, {"error": {"message": "team monthly budget exceeded", "type": "budget_exceeded", "code": "budget_exceeded"}}, None
    try:
        provider, result, fallback = call_with_fallback(team, model, routed_messages, tools, temperature, chaos, max_tokens)
    except ProviderError as exc:
        settle_budget(team["id"], reserved_tokens, estimated_cost)
        make_trace(team, started, team["policy"], "", str(model), {}, 0, False, True, "error", str(exc)[:300])
        return 503, {"error": {"message": "all configured providers failed", "type": "provider_error"}}, None
    usage = result.get("usage", {})
    if not usage.get("input_tokens"):
        usage["input_tokens"] = estimate_tokens(redacted)
    answer = result["message"]
    actual_cost = price(provider, usage.get("input_tokens", 0), usage.get("output_tokens", 0))
    repair_attempted = False
    if schema:
        _, schema_errors = parse_schema_output(answer.get("content") or "", schema)
        if schema_errors:
            repair_attempted = True
            repair_messages = list(redacted) + [{"role": "system", "content": "Repair the previous answer. Return only valid JSON matching this schema and fix these issues: " + ", ".join(schema_errors) + ". Schema: " + json.dumps(schema)}]
            try:
                provider, repaired, repaired_fallback = call_with_fallback(team, result.get("model"), repair_messages, None, 0, chaos, max_tokens)
                fallback = fallback or repaired_fallback
                result = repaired
                answer = repaired["message"]
                repaired_usage = repaired.get("usage", {})
                repair_input = repaired_usage.get("input_tokens", estimate_tokens(repair_messages))
                repair_output = repaired_usage.get("output_tokens", estimate_tokens([answer]))
                usage["input_tokens"] += repair_input
                usage["output_tokens"] = usage.get("output_tokens", 0) + repair_output
                actual_cost += price(provider, repair_input, repair_output)
                _, schema_errors = parse_schema_output(answer.get("content") or "", schema)
            except Exception:
                schema_errors = ["schema repair failed"]
            if schema_errors:
                settle_budget(team["id"], reserved_tokens, estimated_cost, usage.get("input_tokens", 0) + usage.get("output_tokens", 0), actual_cost)
                make_trace(team, started, team["policy"], provider, result.get("model"), usage, 0, False, fallback, "error", "schema validation failed")
                return 502, {"error": {"message": "provider output did not match JSON schema after one repair", "type": "schema_validation_error"}}, None
    usage.setdefault("output_tokens", estimate_tokens([answer]))
    cost = actual_cost
    settle_budget(team["id"], reserved_tokens, estimated_cost, usage["input_tokens"] + usage["output_tokens"], cost)
    completion = {"id": "chatcmpl-" + uuid.uuid4().hex[:20], "object": "chat.completion", "created": int(time.time()),
                  "model": result.get("model", provider), "choices": [{"index": 0, "message": answer, "finish_reason": result.get("finish_reason", "stop")}],
                  "usage": {"prompt_tokens": usage["input_tokens"], "completion_tokens": usage["output_tokens"], "total_tokens": usage["input_tokens"] + usage["output_tokens"]},
                  "tomato": {"provider": provider, "route": team["policy"], "fallback": fallback, "repair_attempted": repair_attempted}}
    make_trace(team, started, team["policy"], provider, completion["model"], usage, cost, False, fallback, "ok")
    if cache_eligible:
        cache_store(team["id"], cache_query, {"response": completion, "provider": provider, "model": completion["model"]}, effective_cache_model)
    return 200, completion, None


def pctl(values, percentile):
    if not values:
        return 0
    values = sorted(values)
    return round(values[min(len(values) - 1, math.ceil(percentile * len(values)) - 1)], 2)


class Handler(BaseHTTPRequestHandler):
    server_version = "TomatoGateway/1.0"

    def log_message(self, fmt, *args):
        print(f"{self.client_address[0]} {self.command} {self.path.split('?')[0]} {args[1] if len(args) > 1 else ''}")

    def _read_json(self):
        length = min(int(self.headers.get("Content-Length", "0")), 2_000_000)
        return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

    def _send(self, status, value):
        payload = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _admin(self):
        return self.headers.get("X-Admin-Token", "") == config.ADMIN_TOKEN

    def _authorized_team(self):
        auth = self.headers.get("Authorization", "")
        return get_team_by_key(auth[7:].strip()) if auth.startswith("Bearer ") else None

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/health":
            return self._send(200, {"status": "ok", "service": "tomato-gateway"})
        if path == "/api/eval/providers" and config.EVAL_HOOKS_ENABLED:
            return self._send(200, {"providers": config.PROVIDERS})
        prompt_match = re.fullmatch(r"/v1/prompts/([a-zA-Z0-9_.-]+)", path)
        if prompt_match:
            team = self._authorized_team()
            if not team:
                return self._send(401, {"error": "invalid or missing API key"})
            conn = connect()
            row = conn.execute("SELECT name,version,body FROM prompts WHERE name=? AND active=1", (prompt_match.group(1),)).fetchone()
            conn.close()
            return self._send(200, dict(row)) if row else self._send(404, {"error": "active prompt not found"})
        if path in {"/", "/admin"}:
            from pathlib import Path
            page = Path(__file__).with_name("admin.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            return self.wfile.write(page)
        if path.startswith("/api/admin/"):
            if not self._admin():
                return self._send(401, {"error": "admin authentication required"})
            if path == "/api/admin/teams":
                from .db import list_teams
                return self._send(200, {"teams": list_teams()})
            key_match = re.fullmatch(r"/api/admin/teams/([0-9a-f-]+)/keys", path)
            if key_match:
                return self._create_key(key_match.group(1))
            if path == "/api/admin/metrics":
                return self._send(200, self._metrics())
            if path == "/api/admin/traces":
                conn = connect()
                rows = conn.execute("SELECT tr.*,t.name AS team FROM traces tr JOIN teams t ON t.id=tr.team_id ORDER BY tr.created_at DESC LIMIT 200").fetchall()
                conn.close()
                return self._send(200, {"traces": [dict(r) for r in rows]})
            if path == "/api/admin/prompts":
                conn = connect()
                rows = conn.execute("SELECT name,version,body,active,created_at FROM prompts ORDER BY name,version DESC").fetchall()
                conn.close()
                return self._send(200, {"prompts": [dict(r) for r in rows]})
            if path == "/api/admin/evals/datasets":
                conn = connect()
                rows = conn.execute("SELECT * FROM datasets ORDER BY created_at DESC").fetchall()
                conn.close()
                return self._send(200, {"datasets": [{**dict(r), "cases": json.loads(r["cases"])} for r in rows]})
            if path == "/api/admin/evals/runs":
                conn = connect()
                rows = conn.execute("SELECT * FROM eval_runs ORDER BY created_at DESC LIMIT 50").fetchall()
                conn.close()
                return self._send(200, {"runs": [{**dict(r), "result": json.loads(r["result"])} for r in rows]})
        return self._send(404, {"error": "not found"})

    def _metrics(self):
        conn = connect()
        rows = conn.execute("SELECT latency_ms,status,cost_inr,cache_hit FROM traces").fetchall()
        spend = conn.execute("SELECT t.name,COALESCE(SUM(tr.cost_inr),0) AS spend_inr FROM teams t LEFT JOIN traces tr ON tr.team_id=t.id AND tr.created_at>=? GROUP BY t.id ORDER BY spend_inr DESC", (time.time() - 86400,)).fetchall()
        conn.close()
        values = [r["latency_ms"] for r in rows]
        n = len(rows)
        return {"requests": n, "p50_latency_ms": pctl(values, .50), "p95_latency_ms": pctl(values, .95),
                "error_rate": round(sum(1 for r in rows if r["status"] != "ok") / n, 4) if n else 0,
                "spend_by_team": [dict(r) for r in spend],
                "cache_hit_rate": round(sum(r["cache_hit"] for r in rows) / n, 4) if n else 0}

    def _create_key(self, team_id):
        import hashlib
        import secrets
        raw_key = "tomato_" + secrets.token_urlsafe(30)
        with transaction() as conn:
            if not conn.execute("SELECT 1 FROM teams WHERE id=?", (team_id,)).fetchone():
                return self._send(404, {"error": "team not found"})
            conn.execute("INSERT INTO api_keys(key_hash,team_id,label,created_at) VALUES(?,?,?,?)",
                         (hashlib.sha256(raw_key.encode()).hexdigest(), team_id, "key-" + uuid.uuid4().hex[:5], time.time()))
        return self._send(201, {"api_key": raw_key})

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            body = self._read_json()
        except Exception:
            return self._send(400, {"error": {"message": "invalid JSON", "type": "invalid_request_error"}})
        if path == "/v1/chat/completions":
            team = self._authorized_team()
            if not team:
                return self._send(401, {"error": {"message": "invalid or missing API key", "type": "authentication_error"}})
            chaos = self.headers.get("X-Tomato-Chaos", "")
            chaos = chaos.removeprefix("fail-provider=").strip() if chaos.startswith("fail-provider=") else ""
            status, response, _ = run_completion(team, body, chaos)
            if status != 200:
                return self._send(status, response)
            return self._stream(response) if body.get("stream") else self._send(200, response)
        if path == "/api/eval/team" and config.EVAL_HOOKS_ENABLED:
            _, api_key = create_team("eval-team-" + uuid.uuid4().hex[:6], body.get("rpm", 60), body.get("budget_inr", 1000), body.get("blocked_topics", []), body.get("policy", "cheapest"), body.get("token_budget", 1000000))
            return self._send(201, {"api_key": api_key})
        if path.startswith("/api/admin/"):
            if not self._admin():
                return self._send(401, {"error": "admin authentication required"})
            if path == "/api/admin/teams":
                team_id, api_key = create_team(body.get("name", "new-team"), body.get("rpm", 60), body.get("budget_inr", 1000), body.get("blocked_topics", []), body.get("policy", "cheapest"), body.get("token_budget", 1000000))
                return self._send(201, {"id": team_id, "api_key": api_key})
            key_match = re.fullmatch(r"/api/admin/teams/([0-9a-f-]+)/keys", path)
            if key_match:
                return self._create_key(key_match.group(1))
            if path == "/api/admin/prompts":
                name, text = body.get("name"), body.get("body")
                if not name or not text:
                    return self._send(400, {"error": "name and body are required"})
                with transaction() as conn:
                    version = conn.execute("SELECT COALESCE(MAX(version),0)+1 FROM prompts WHERE name=?", (name,)).fetchone()[0]
                    conn.execute("INSERT INTO prompts(name,version,body,active,created_at) VALUES(?,?,?,?,?)", (name, version, text, 0, time.time()))
                return self._send(201, {"name": name, "version": version})
            if path == "/api/admin/prompts/promote":
                name, version = body.get("name"), int(body.get("version", 0))
                with transaction() as conn:
                    if not conn.execute("SELECT 1 FROM prompts WHERE name=? AND version=?", (name, version)).fetchone():
                        return self._send(404, {"error": "prompt version not found"})
                    conn.execute("UPDATE prompts SET active=0 WHERE name=?", (name,))
                    conn.execute("UPDATE prompts SET active=1 WHERE name=? AND version=?", (name, version))
                return self._send(200, {"promoted": {"name": name, "version": version}})
            if path == "/api/admin/evals/datasets":
                dataset_id = str(uuid.uuid4())
                with transaction() as conn:
                    conn.execute("INSERT INTO datasets(id,name,cases,created_at) VALUES(?,?,?,?)", (dataset_id, body.get("name", "dataset"), json.dumps(body.get("cases", [])), time.time()))
                return self._send(201, {"id": dataset_id})
            if path == "/api/admin/evals/runs":
                run_id = str(uuid.uuid4())
                with transaction() as conn:
                    conn.execute("INSERT INTO eval_runs(id,status,result,created_at) VALUES(?,?,?,?)", (run_id, "queued", "{}", time.time()))
                enqueue("eval", {"run_id": run_id, "dataset_id": body.get("dataset_id")})
                return self._send(202, {"id": run_id, "status": "queued"})
        return self._send(404, {"error": "not found"})

    def _stream(self, completion):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        choice = completion["choices"][0]
        message = choice["message"]
        base = {"id": completion["id"], "object": "chat.completion.chunk", "created": completion["created"], "model": completion["model"]}
        self._event({**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})
        content = message.get("content") or ""
        for start in range(0, len(content), 48):
            self._event({**base, "choices": [{"index": 0, "delta": {"content": content[start:start + 48]}, "finish_reason": None}]})
        if message.get("tool_calls"):
            calls = [{**call, "index": index} for index, call in enumerate(message["tool_calls"])]
            self._event({**base, "choices": [{"index": 0, "delta": {"tool_calls": calls}, "finish_reason": None}]})
        self._event({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": choice.get("finish_reason", "stop")}]})
        self.wfile.write(b"data: [DONE]\n\n")

    def _event(self, data):
        self.wfile.write(("data: " + json.dumps(data, ensure_ascii=False) + "\n\n").encode())
        self.wfile.flush()


def serve():
    init_db()
    if os.getenv("INLINE_WORKER", "true").lower() == "true":
        from .worker import start_worker
        start_worker()
    server = ThreadingHTTPServer((config.HOST, config.PORT), Handler)
    print(f"Tomato gateway listening on {config.HOST}:{config.PORT}; providers={','.join(config.PROVIDERS)}")
    server.serve_forever()


if __name__ == "__main__":
    serve()
