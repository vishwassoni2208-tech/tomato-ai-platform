# Tomato AI Platform

An OpenAI-compatible gateway and control plane for the Tomato product teams. The repository includes the gateway, an asynchronous trace/eval worker, an admin dashboard, and a refund-resolution reference app.

## Start locally

Requirements: Docker with Compose, or Python 3.10+.

```sh
cp .env.example .env
# Add OPENAI_API_KEY and ANTHROPIC_API_KEY to .env to enable both hosted providers.
docker compose up --build
```

Open the admin dashboard at `http://localhost:8080/` and the refund app at `http://localhost:8081/`. The default local admin token is `dev-admin-change-me`; set `ADMIN_TOKEN` before exposing the dashboard. Without provider credentials, both mock routes keep the gateway and reference flow usable. The mock routes are for local development, not model quality evaluation.

To run without Docker:

```sh
$env:TOMATO_DB_PATH = ".tomato.db"  # PowerShell; use export TOMATO_DB_PATH=.tomato.db in a POSIX shell
python -m tomato.gateway
```

The gateway listens on port 8080. Start a worker separately with `python -m tomato.worker` if you set `INLINE_WORKER=false`. To start the agent directly, set `GATEWAY_URL=http://127.0.0.1:8080`; it creates a demo team key through the evaluation hook if `GATEWAY_API_KEY` is not set.

## Demo access and test logins

- Refund agent: open the public live URL; it has no sign-in screen or account requirement.
- Gateway API: create a disposable team key with `POST /api/eval/team`; use the returned `api_key` as `Authorization: Bearer <api_key>`. The key is returned once.
- Admin dashboard: open `/admin`. Admin API actions require `X-Admin-Token`. Local development uses `dev-admin-change-me`; Render generates a separate hosted token, so it is intentionally not published in this public repo.

## Architecture

```text
Reference refund app ── OpenAI-compatible HTTP ──┐
                                                 v
Teams / API clients ───────────────────────> Gateway + control plane
                                               │  auth, limits, routing
                                               │  PII/policy guards
                                               │  semantic cache
                                               │  provider fallback
                                               └── async task queue (SQLite WAL)
                                                        │
                                                        v
                                                Async worker
                                             traces + eval jobs
                                                        │
                                                        v
                                         SQLite trace/control store
```

Compose runs the gateway, worker, and refund app as separate services. The gateway enqueues traces on a daemon writer thread; provider requests do not wait for trace persistence. SQLite WAL keeps the local setup dependency-free and works for a single host/demo. For multi-replica or high-volume use, move team/key state to Postgres, the queue to Redis Streams or Kafka, and traces to ClickHouse/OpenSearch. Circuit state is process-local, so a replicated production gateway should use shared circuit state.

## Gateway contract

`POST /v1/chat/completions` accepts an OpenAI-style `messages` array, `tools`, `response_format`, `model`, `temperature`, `max_tokens` and `stream`. Authenticate with `Authorization: Bearer <team-key>`. `model: "auto"` and unknown model names follow the team policy. Set `X-Tomato-Chaos: fail-provider=<name>` to skip that provider on the request and force the fallback path.

```sh
curl http://localhost:8080/api/eval/team \
  -H 'Content-Type: application/json' \
  -d '{"rpm":60,"budget_inr":250,"blocked_topics":["investment advice"]}'

curl http://localhost:8080/v1/chat/completions \
  -H 'Authorization: Bearer tomato_REPLACE_WITH_RETURNED_KEY' \
  -H 'Content-Type: application/json' \
  -H 'X-Tomato-Chaos: fail-provider=mock' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Where is order TOM-1001?"}],"stream":true}'
```

The evaluation hook is enabled by default for a local demo. Set `EVAL_HOOKS_ENABLED=false` outside challenge/evaluation deployments to disable team provisioning and provider-name hooks. The hook contract is:

- `POST /api/eval/team` with optional `rpm`, `budget_inr`, `blocked_topics`, `policy`, and `token_budget`; returns `{"api_key":"..."}`.
- `GET /api/eval/providers`; returns the provider names accepted by the chaos header.

Admin requests use `X-Admin-Token: <ADMIN_TOKEN>`. Team keys are only returned when created and stored hashed. `POST /api/admin/teams` creates a team/key, and `POST /api/admin/teams/{id}/keys` issues another key. Team policy is `cheapest`, `fastest`, or `best-quality`. Budgets reset on the UTC month boundary. Token usage uses provider-reported counts where available; the mock estimates counts. INR prices in `tomato/config.py` are platform estimates and should be set to the provider contracts used by the deployment.

## Included controls

- OpenAI and Anthropic API adapters with configurable model/base URL; automatic retry with bounded exponential backoff; per-process 3-failure circuit breaker with a 20-second open interval and a half-open probe.
- Per-team hashed API keys, requests-per-minute limits, monthly spend/token budgets, and explicit 429 errors.
- Team-isolated semantic cache with configurable threshold and TTL. It uses a deterministic token/character-trigram feature embedding, defaults to a strict 0.94 cosine threshold, and skips tools, nonzero temperature, schema output, and PII-bearing requests. A safety signature requires numbers, negation, and refund-intent markers to match before a semantic hit can be served.
- Phone, email, Aadhaar-like 12-digit, and PAN pattern redaction before provider calls. Request content is excluded from access logs and trace records. Team blocked topics are checked before routing.
- A JSON-schema subset validator with one repair attempt; repaired output must validate or the request fails closed.
- Versioned prompt registry with `{{variable}}` replacement in the agent/eval runner, datasets, queued v1/v2 comparison runs across two configured providers/models, and promotion without a gateway deploy.
- Asynchronous request traces with route, provider, token counts, estimated INR cost, end-to-end gateway latency, cache, fallback, and status. Admin dashboard shows p50/p95, error rate, 24-hour spend by team, cache hit rate, teams, prompts, and recent traces.
- Refund app reads its active system prompt from the registry, calls only the gateway for model responses, and exposes `lookup_order` and `issue_refund` tools over a mock orders database.

## Feature status

| Area | Status |
| --- | --- |
| M1 gateway | OpenAI-style chat, tool calls, and SSE chunks implemented. The provider response is buffered before SSE is emitted, so native provider-token streaming is partial. |
| M2 routing and resilience | Policies, retries, backoff, circuit breaker, fallback, and chaos header implemented. The public demo currently routes across mock providers. |
| M3 budgets and limits | Team/key RPM, token and INR budgets, and 429 errors implemented. Mock token usage is estimated. |
| M4 semantic cache | Team-isolated threshold/TTL cache implemented with deterministic local feature vectors, not a learned embedding model. |
| M5 guardrails | PII-pattern redaction, blocked-topic checks, JSON-schema subset validation, and one repair attempt implemented. |
| M6 prompts and evals | Prompt versions, datasets, queued v1/v2 comparisons, and promotion implemented. Starter accuracy uses expected-text matching; live evals use mock routes until provider keys are configured. |
| M7 observability | Async traces and dashboard metrics implemented. The free Render filesystem is ephemeral, so saved state can reset on restart or idle spin-down. |
| M8 refund agent | Refund-resolution UI and `lookup_order` / `issue_refund` tools implemented over a mock orders store. |
| G1 admin UI | Implemented; admin API calls require `ADMIN_TOKEN`. |
| G2 load test | Not run; no 50-stream latency result is claimed. |
| G3 shadow traffic | Not implemented. |
| Bonus features | MCP server, A/B routing, and Hindi PII detection are not implemented. |

## Notes for deployment and evaluation

- Configure both `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` to run two real hosted providers. Credentials are never committed. The mock routes are always listed for local fallback and development.
- `stream: true` responds using OpenAI-compatible SSE chunks and supports tool-call deltas. This starter currently obtains the complete provider response before emitting SSE, so it does not provide provider-token time-to-first-token streaming. A production streaming adapter should relay each provider's native stream and collect final usage separately.
- The admin dashboard is intentionally small and protected by a shared admin token. Put it behind TLS and stronger identity/access controls before public exposure.
- No load-test result is claimed here. G2 requires measuring 50 concurrent streams in the target deployment; provider time must be excluded to report gateway-only p95 overhead. The synchronous provider adapter and SQLite state store are the first likely bottlenecks at 10x traffic.
- Cache embeddings are deterministic local feature vectors rather than a learned sentence-embedding model. They preserve local operability and conservative cache behavior; replace `tomato/cache.py:embed` with a vetted multilingual embedding model when semantic recall requirements justify its latency/cost.

## GitHub

Public repository: [vishwassoni2208-tech/tomato-ai-platform](https://github.com/vishwassoni2208-tech/tomato-ai-platform).

Do not add `.env`, provider keys, or the local SQLite database to the public repository.

## Public single-service deployment

`render.yaml` deploys `python -m tomato.platform` as one public web service. The front door serves the refund app at `/`, the admin dashboard at `/admin`, and forwards gateway API routes. The gateway and async worker run inside the same service. The free blueprint stores SQLite under `/tmp`; Render may clear this ephemeral filesystem on restart or idle spin-down, so team state and traces can reset.

Render's free web service sleeps after 15 minutes without inbound traffic and can take about a minute to wake on the next request. This is suitable for a no-cost demo link, though the first request after idle may be delayed.

The deployment generates an `ADMIN_TOKEN`. Add `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` in the service environment to enable the two hosted providers; without them, the local mock providers keep the reference flow and evaluation hooks available.

## AI usage log

- OpenAI Codex was used to draft and revise the gateway, provider adapters, control plane, guardrails, semantic cache, refund agent, deployment entrypoint, and documentation.
- Verification completed: Python syntax compilation; anonymous live homepage (`200`), `/health`, `/api/eval/providers`, evaluation-team provisioning, and an SSE chat request with the chaos fallback were checked. The refund agent was also run end to end. The hosted provider list is currently `mock` and `mock-fallback` because real provider keys are not configured. No automated test suite or load test was run.
- The deployed demo has no provider credentials configured and therefore uses the mock routes. Provider API calls and costs are not part of the current deployment.
