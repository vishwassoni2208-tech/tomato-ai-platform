# Architecture

## Runtime diagram

```mermaid
flowchart LR
  Client[Team API client] --> Front[Public front door]
  Agent[Refund app] --> Front
  Front --> Gateway[OpenAI-compatible gateway]
  Gateway --> Auth[Team key, RPM, and budget checks]
  Auth --> Guard[Topic policy and PII redaction]
  Guard --> Cache[Team-scoped semantic cache]
  Cache --> Route[Policy router, retries, and circuit breaker]
  Route --> OpenAI[OpenAI adapter]
  Route --> Anthropic[Anthropic adapter]
  Route --> Mock[Mock routes]
  Gateway -. enqueue .-> Writer[Async queue writer]
  Writer --> Queue[(SQLite queue)]
  Queue --> Worker[Async worker]
  Worker --> Traces[(Trace and eval tables)]
  Admin[Admin dashboard] --> Front
  Gateway --> Store[(SQLite control store)]
  Agent --> Orders[Mock orders in process memory]
```

The local Compose setup runs the gateway, worker, and refund app as separate services sharing a SQLite volume. The hosted Render entrypoint puts the front door, gateway, and worker in one web service: the front door serves the refund app at `/`, serves the admin UI at `/admin`, and proxies `/v1/*` and `/api/*` to a gateway bound to localhost. This single-service form fits the free web-service tier. Its `/tmp` database is ephemeral, so team state, traces, cache entries, and queued jobs can reset after a restart or idle spin-down.

## Request path

1. A client sends `POST /v1/chat/completions` with a team key. The gateway validates the key, per-key request rate, and reserved team token/INR budget.
2. The gateway checks blocked topics, redacts phone/email/Aadhaar-like/PAN patterns, and builds a cache key scoped to the team and selected route. Cache lookup is skipped for tool calls, PII-bearing input, schema output, and nonzero temperature.
3. A cache miss is routed by the team policy. Retryable provider errors use bounded backoff; provider circuit state is process-local. `X-Tomato-Chaos: fail-provider=<name>` skips that provider and exercises fallback.
4. The response is converted to the OpenAI-style completion shape. `stream: true` emits SSE chunks and tool-call deltas after the provider call completes; native upstream token streaming is not implemented.
5. Trace data is placed on an in-process queue. A daemon writer persists a queue row asynchronously, and the worker writes traces or evaluates prompt versions. Request handling does not wait for trace persistence.

The refund app reads the active prompt through the gateway, requests an LLM response through the gateway, and handles the exact tools `lookup_order` and `issue_refund`. Order data is a small in-memory mock, not a production orders database.

## Data model

All persisted entities live in SQLite. The local Compose volume preserves them across container restarts. On the Render free tier, the filesystem is temporary.

| Table | Purpose | Key relationships |
| --- | --- | --- |
| `teams` | Team policy, RPM, token and INR budgets, spend, and reservations | Parent of `api_keys`, `traces`, and `cache` |
| `api_keys` | SHA-256 hashes of API keys and labels; raw keys are returned only at creation | `team_id` references `teams.id` |
| `requests` | Recent request timestamps for rate limiting | `key_hash` corresponds to `api_keys.key_hash`; entries older than a minute are removed on checks |
| `traces` | Route, provider, model, token counts, cost estimate, latency, cache/fallback flags, status | `team_id` references `teams.id` |
| `cache` | Query fingerprint, feature vector, response, model, and TTL | Entries include `team_id`; lookup does not cross teams |
| `queue` | Async trace and eval jobs with claim time and attempt count | Worker consumes rows and removes completed jobs |
| `prompts` | Versioned prompt body and active-version flag | Composite primary key `(name, version)` |
| `datasets` | Eval case sets stored as JSON | Referenced by eval runs when provided |
| `eval_runs` | Queued/completed eval state and comparison output | Worker updates results after processing |

The mock orders are held in the refund-agent process and are not represented in SQLite.

## Trade-offs and limits

- **SQLite and one process:** SQLite WAL keeps the demo dependency-free and fits a single instance. SQLite, the in-process queue, and per-process circuit state are not shared across replicas. A larger deployment should move control state to Postgres, the async queue to Redis Streams/Kafka, traces to a trace-optimized store, and circuit state to shared storage.
- **Async trace durability:** The request path only puts a trace payload in an in-memory queue before returning. A process crash before the writer persists it can lose that trace. The worker and queue share SQLite for the demo.
- **Free hosting:** Render Free sleeps after 15 minutes without inbound traffic and may clear its ephemeral filesystem. The first request after idle can take around a minute, and demo state can reset.
- **Semantic cache:** The local embedding is a deterministic token/character-trigram feature vector. A strict similarity threshold and safety signature reduce incorrect reuse, but this is not equivalent to a trained multilingual embedding model.
- **Provider operation:** OpenAI and Anthropic adapters need their API keys configured in the host environment. The public demo currently has no provider keys and uses mock routes, so it demonstrates routing and chaos fallback without real model calls.
- **Streaming and schema validation:** SSE is formatted correctly with tool deltas, but the answer is buffered before chunks are sent. JSON Schema support is a deliberate subset, not a full standards validator.
- **Cost and evaluation:** INR prices are configurable estimates. Mock token counts are estimates, and starter eval accuracy checks for expected text rather than a semantic judge.

## Useful paths

- Chat API: `POST /v1/chat/completions`
- Team provisioning hook: `POST /api/eval/team`
- Provider names: `GET /api/eval/providers`
- Refund demo: `/`
- Admin dashboard: `/admin`
- Health check: `/health`
