import json
import re
import time
import urllib.error
import urllib.request

from . import config


class ProviderError(Exception):
    def __init__(self, message, status=502, retryable=True):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class Circuit:
    def __init__(self):
        self.failures = 0
        self.open_until = 0.0
        self.half_open = False

    def available(self):
        if self.open_until == 0:
            return True
        if time.monotonic() >= self.open_until:
            self.half_open = True
            return True
        return False

    def success(self):
        self.failures, self.open_until, self.half_open = 0, 0.0, False

    def failure(self):
        self.failures += 1
        if self.failures >= 3 or self.half_open:
            self.open_until = time.monotonic() + 20
            self.half_open = False


CIRCUITS = {name: Circuit() for name in config.PROVIDERS}


def _http(url, body, headers):
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=config.PROVIDER_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode()), response.status
    except urllib.error.HTTPError as exc:
        message = exc.read(1500).decode("utf-8", "replace")
        status = int(exc.code)
        raise ProviderError(f"provider HTTP {status}: {message[:350]}", status, status == 429 or status >= 500)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProviderError(f"provider unavailable: {type(exc).__name__}", 504, True)


def _openai(model, messages, tools, temperature, max_tokens):
    body = {"model": model or config.OPENAI_MODEL, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    data, _ = _http(config.OPENAI_URL + "/chat/completions", body,
                    {"Authorization": "Bearer " + config.OPENAI_KEY, "Content-Type": "application/json"})
    choice = data["choices"][0]
    usage = data.get("usage", {})
    return {"message": choice["message"], "finish_reason": choice.get("finish_reason"),
            "usage": {"input_tokens": usage.get("prompt_tokens", 0), "output_tokens": usage.get("completion_tokens", 0)},
            "model": data.get("model", model or config.OPENAI_MODEL)}


def _anthropic(model, messages, tools, temperature, max_tokens):
    system_parts = [m.get("content", "") for m in messages if m.get("role") == "system"]
    convo = []
    for message in messages:
        role = message.get("role")
        if role == "system":
            continue
        if role == "tool":
            convo.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": message.get("tool_call_id", "call_tomato"), "content": str(message.get("content", ""))}]})
            continue
        content = message.get("content")
        blocks = []
        if content:
            blocks.append({"type": "text", "text": content if isinstance(content, str) else json.dumps(content)})
        for call in message.get("tool_calls", []):
            function = call.get("function", {})
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except ValueError:
                arguments = {}
            blocks.append({"type": "tool_use", "id": call.get("id", "call_tomato"), "name": function.get("name", "tool"), "input": arguments})
        convo.append({"role": "assistant" if role == "assistant" else "user", "content": blocks or ""})
    merged = []
    for message in convo:
        if merged and merged[-1]["role"] == message["role"]:
            previous = merged[-1]["content"]
            current = message["content"]
            previous = previous if isinstance(previous, list) else ([{"type": "text", "text": previous}] if previous else [])
            current = current if isinstance(current, list) else ([{"type": "text", "text": current}] if current else [])
            merged[-1]["content"] = previous + current
        else:
            merged.append(message)
    convo = merged
    body = {"model": model or config.ANTHROPIC_MODEL, "max_tokens": max_tokens, "messages": convo,
            "temperature": temperature, "system": "\n".join(system_parts)}
    if tools:
        body["tools"] = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                          "input_schema": t["function"].get("parameters", {"type": "object"})} for t in tools]
    data, _ = _http(config.ANTHROPIC_URL + "/messages", body,
                    {"x-api-key": config.ANTHROPIC_KEY, "anthropic-version": "2023-06-01", "Content-Type": "application/json"})
    text = "".join(part.get("text", "") for part in data.get("content", []) if part.get("type") == "text")
    calls = [{"id": part.get("id", "call_tomato"), "type": "function", "function": {"name": part["name"], "arguments": json.dumps(part.get("input", {}))}}
             for part in data.get("content", []) if part.get("type") == "tool_use"]
    message = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = calls
    usage = data.get("usage", {})
    return {"message": message, "finish_reason": "tool_calls" if calls else "stop",
            "usage": {"input_tokens": usage.get("input_tokens", 0), "output_tokens": usage.get("output_tokens", 0)},
            "model": data.get("model", model or config.ANTHROPIC_MODEL)}


def _mock(model, messages, tools, provider):
    user_text = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
    tool_result = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "tool")
    system_text = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "system")
    refund_already_called = any(
        call.get("function", {}).get("name") == "issue_refund"
        for message in messages
        for call in message.get("tool_calls", [])
    )
    if "Repair the previous answer" in system_text and "Schema: " in system_text:
        try:
            schema = json.loads(system_text.rsplit("Schema: ", 1)[1])
            content = json.dumps(_sample_schema_value(schema))
        except Exception:
            content = "{}"
        message = {"role": "assistant", "content": content}
    elif tools and not tool_result:
        tool = tools[0].get("function", {})
        match = re.search(r"(?:order\s*(?:id)?\s*[:#]?\s*)([A-Za-z0-9-]+)", user_text, re.I)
        args = {"order_id": match.group(1) if match else "TOM-1001"}
        message = {"role": "assistant", "content": None, "tool_calls": [{"id": "call_" + provider,
                   "type": "function", "function": {"name": tool.get("name", "lookup_order"), "arguments": json.dumps(args)}}]}
    elif (tools and '"refund_status": "not_requested"' in tool_result and not refund_already_called
          and re.search(r"\b(?:please refund|refund (?:this|my|the)|i (?:want|need) (?:a )?refund|money back)\b", user_text, re.I)):
        tool = next((t.get("function", {}) for t in tools if t.get("function", {}).get("name") == "issue_refund"), {})
        match = re.search(r"(?:order\s*(?:id)?\s*[:#]?\s*)([A-Za-z0-9-]+)", user_text, re.I)
        args = {"order_id": match.group(1) if match else "TOM-1001"}
        message = {"role": "assistant", "content": None, "tool_calls": [{"id": "call_refund_" + provider,
                   "type": "function", "function": {"name": "issue_refund", "arguments": json.dumps(args)}}]}
    elif tool_result:
        if '"refund_status": "initiated"' in tool_result:
            message = {"role": "assistant", "content": f"I checked the order and initiated the refund. The refund details are: {tool_result}"}
        else:
            message = {"role": "assistant", "content": f"I checked the order details: {tool_result}. I can help with the refund based on this record."}
    else:
        message = {"role": "assistant", "content": f"I can help with that. Based on the details provided, {user_text[:220]}"}
    return {"message": message, "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
            "usage": {"input_tokens": max(1, len(user_text.split())), "output_tokens": max(1, len(str(message).split()))},
            "model": "tomato-mock-v1"}


def _sample_schema_value(schema):
    kind = schema.get("type")
    if "enum" in schema:
        return schema["enum"][0]
    if kind == "object":
        return {key: _sample_schema_value(value) for key, value in schema.get("properties", {}).items() if key in schema.get("required", [])}
    if kind == "array":
        return [_sample_schema_value(schema.get("items", {}))]
    if kind == "string":
        minimum = schema.get("minLength", 0)
        return "x" * min(max(minimum, 1), 32)
    if kind == "integer":
        return schema.get("minimum", 1)
    if kind == "number":
        return schema.get("minimum", 1)
    if kind == "boolean":
        return True
    if kind == "null":
        return None
    return "ok"


def call_provider(provider, model, messages, tools=None, temperature=0, max_tokens=1024):
    circuit = CIRCUITS[provider]
    if not circuit.available():
        raise ProviderError("circuit open", 503, True)
    try:
        if provider == "openai":
            result = _openai(model, messages, tools, temperature, max_tokens)
        elif provider == "anthropic":
            result = _anthropic(model, messages, tools, temperature, max_tokens)
        else:
            result = _mock(model, messages, tools, provider)
        circuit.success()
        return result
    except Exception:
        circuit.failure()
        raise
