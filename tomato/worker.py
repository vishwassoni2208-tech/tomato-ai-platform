import json
import os
import re
import threading
import time
from string import Template

from . import config
from .db import connect, init_db, transaction
from .providers import call_provider


def process_trace(payload):
    with transaction() as conn:
        conn.execute("INSERT OR REPLACE INTO traces(id,team_id,created_at,route,provider,model,input_tokens,output_tokens,cost_inr,latency_ms,cache_hit,fallback,status,error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (payload["id"], payload["team_id"], payload["created_at"], payload.get("route"), payload.get("provider"), payload.get("model"),
                      payload.get("input_tokens", 0), payload.get("output_tokens", 0), payload.get("cost_inr", 0), payload.get("latency_ms", 0),
                      payload.get("cache_hit", 0), payload.get("fallback", 0), payload.get("status", "ok"), payload.get("error")))


def eval_run(payload):
    run_id = payload["run_id"]
    conn = connect()
    if payload.get("dataset_id"):
        dataset = conn.execute("SELECT cases FROM datasets WHERE id=?", (payload["dataset_id"],)).fetchone()
    else:
        dataset = None
    cases = json.loads(dataset["cases"]) if dataset else [
        {"input": "Where is refund order TOM-1001?", "expected": "refund"},
        {"input": "I need to return my order TOM-1002", "expected": "order"},
    ]
    prompt_rows = conn.execute("SELECT version,body FROM prompts WHERE name='refund-resolution' AND version IN (1,2) ORDER BY version").fetchall()
    conn.close()
    versions = {row["version"]: row["body"] for row in prompt_rows}
    model_slots = ["openai", "anthropic"]
    # With no credentials, the two independent local routes keep the full eval workflow runnable.
    providers = [name for name in model_slots if name in config.REAL_PROVIDERS]
    providers.extend(name for name in ("mock", "mock-fallback") if len(providers) < 2)
    results = []
    for version in (1, 2):
        prompt = versions.get(version, "You are Tomato support. Resolve the user's request accurately.")
        for provider in providers[:2]:
            durations, costs, passed, outputs = [], [], 0, []
            for case in cases:
                variables = {"input": case.get("input", ""), "expected": case.get("expected", ""), **case.get("variables", {})}
                rendered = re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda match: str(variables.get(match.group(1), match.group(0))), prompt)
                messages = [{"role": "system", "content": rendered}, {"role": "user", "content": case.get("input", "")}]
                start = time.perf_counter()
                try:
                    result = call_provider(provider, None, messages, None, 0)
                    output = result["message"].get("content", "") or ""
                    usage = result.get("usage", {})
                    durations.append((time.perf_counter() - start) * 1000)
                    info = config.MODEL_INFO[provider]
                    costs.append(usage.get("input_tokens", 0) * info["input_per_million_inr"] / 1_000_000 + usage.get("output_tokens", 0) * info["output_per_million_inr"] / 1_000_000)
                    passed += int(str(case.get("expected", "")).lower() in output.lower())
                    outputs.append({"input": case.get("input"), "output": output, "passed": str(case.get("expected", "")).lower() in output.lower()})
                except Exception as exc:
                    outputs.append({"input": case.get("input"), "error": type(exc).__name__, "passed": False})
            results.append({"prompt_version": version, "provider": provider, "accuracy": passed / max(1, len(cases)),
                            "latency_ms_avg": round(sum(durations) / len(durations), 2) if durations else None,
                            "cost_inr": round(sum(costs), 8), "cases": outputs})
    with transaction() as conn:
        conn.execute("UPDATE eval_runs SET status='completed',result=?,completed_at=? WHERE id=?", (json.dumps({"comparisons": results}), time.time(), run_id))


def claim_one():
    with transaction() as conn:
        conn.execute("UPDATE queue SET claimed_at=NULL WHERE claimed_at<?", (time.time() - 120,))
        row = conn.execute("SELECT id,kind,payload FROM queue WHERE claimed_at IS NULL ORDER BY created_at LIMIT 1").fetchone()
        if not row:
            return None
        conn.execute("UPDATE queue SET claimed_at=?,attempts=attempts+1 WHERE id=?", (time.time(), row["id"]))
        return dict(row)


def run_worker(stop_event=None):
    init_db()
    while stop_event is None or not stop_event.is_set():
        job = claim_one()
        if job is None:
            time.sleep(.15)
            continue
        try:
            payload = json.loads(job["payload"])
            if job["kind"] == "trace":
                process_trace(payload)
            elif job["kind"] == "eval":
                eval_run(payload)
            with transaction() as conn:
                conn.execute("DELETE FROM queue WHERE id=?", (job["id"],))
        except Exception as exc:
            print(f"worker job failed ({job['kind']}): {type(exc).__name__}")
            with transaction() as conn:
                conn.execute("DELETE FROM queue WHERE id=?", (job["id"],))


def start_worker():
    thread = threading.Thread(target=run_worker, name="tomato-async-worker", daemon=True)
    thread.start()
    return thread


if __name__ == "__main__":
    run_worker()
