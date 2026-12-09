# Remote AI Assistants: OpenAI Dots, Grok Bot & Brain-Muscle Separation

Run `jmeter-ai-agent` inside your private staging/VPC network while letting remote AI assistants (OpenAI Dots, Grok Bot, or custom agent orchestrators) drive load tests securely over HTTPS via **Tailscale** or **Cloudflare Tunnel**.

## 1. Architecture: Brain-Muscle Separation

- **Remote AI Brain**: Plans experiments, reads code diffs, interprets bottlenecks, and communicates with engineers.
- **Self-Hosted Muscle (`jmeter-ai-agent`)**: Runs inside your private network with `DEPLOY_MODE=headless`, enforces `policy.yaml` host/budget guardrails, executes JMeter / LLM SSE / MCP benchmarks, computes deterministic `FactSheet` metrics, and enforces human-in-the-loop approval tickets for out-of-policy operations.

## 2. Explicit Opt-In `policy.yaml` (Mount Before Exposing)

Remember that in code `auto_approve_tools` defaults to `[]` (empty list), whereas the bundled `policy.example.yaml` enables 6 tools and a 500-thread ceiling. Before exposing the backend or sharing an MCP token, save your own `./policy.yaml` with only the low-risk tools your remote assistant may run automatically within staging budgets:

```yaml
allowed_hosts:
  - "staging.api.internal"
  - "api.openai.com"
denied_hosts:
  - "prod.api.example.com"
max_threads: 100
max_duration_seconds: 300
auto_approve_tools:
  - trial_run_plan
  - run_llm_benchmark
  - run_mcp_benchmark
allowed_api_key_envs:
  - BENCH_LLM_API_KEY
```

Set `POLICY_HOST_PATH=./policy.yaml` in `.env` and start (or recreate) the backend with `docker compose up -d --force-recreate jmeter-agent` so Compose mounts `./policy.yaml` instead of the bundled `policy.example.yaml`.

## 3. Hardened Environment Configuration

Initialize `.env` and `.env.bench` with `python scripts/init_env.py --with-admin-token`, then update `.env` with explicit host allowlists and HTTPS callback allowlists (put `BENCH_LLM_API_KEY` / `BENCH_USE_ENV_PROXY` in `.env.bench`, which `docker-compose.yml` mounts automatically with `required: false`):

```yaml
# Reference headless security settings (translate to KEY=VALUE in .env)
DEPLOY_MODE: headless
ALLOWED_HOSTS:
  - localhost
  - 127.0.0.1
  - jmeter-agent
  - jmeter-mcp.staging.example.com
CORS_ORIGINS:
  - http://localhost:8080
  - http://127.0.0.1:8080
WEBHOOK_ALLOWED_HOSTS:
  - callbacks.assistant.example.com
WEBHOOK_ALLOW_PRIVATE_IPS: false
BENCH_USE_ENV_PROXY: false
```

Key security invariants:

- **Three-Tier Token Separation**: `MCP_API_TOKENS` grants MCP tool execution and read-only console access. It cannot decide approvals, add models, or trigger stored-report reanalysis. `APPROVAL_API_TOKENS` (or legacy `APPROVAL_API_TOKEN` when that list is empty) is reserved for `POST /api/v1/approvals/{ticket_id}/decide`. `ADMIN_API_TOKENS` is reserved for administrative endpoints, including `POST /api/v1/goals/{id}/run-now`, `POST /api/v1/ai/model-configs`, and `POST /api/v1/executions/{id}/analysis`. Setting `ADMIN_API_TOKENS` does not disable a lone `APPROVAL_API_TOKEN`; setting `APPROVAL_API_TOKENS` does. Never hand approval or admin tokens to the remote AI assistant. Preset the server model with `AI_MODEL_ID`, `AI_MODEL`, and `AI_MODEL_API_KEY` when MCP tools such as `extract_performance_requirements` need an internal model.
- **Host Allowlist**: `ALLOWED_HOSTS` rejects wildcard `*` in headless mode; every tunnel hostname must be explicitly listed.
- **Callback SSRF Guard**: Per-call `callback_url` targets must use `https://`, match `WEBHOOK_ALLOWED_HOSTS`, pass DNS pinning checks (no private/link-local/metadata IPs), and never follow 3xx redirects.
- **Proxy & Custom CA Opt-In**: When benchmarking public or corporate-proxied LLM APIs, set `BENCH_USE_ENV_PROXY=true` (with strict proxy URL validation) and `SSL_CERT_FILE` if your environment uses a private CA.

## 4. Expose Privately via Tailscale or Cloudflare Tunnel

Keep `docker-compose.yml` bound to `127.0.0.1:8000` on the host and terminate TLS at your tunnel edge.

### Option A: Tailscale Funnel / Serve (Private Tailnet Recommended)

```bash
tailscale serve --bg --https=443 http://127.0.0.1:8000
```

### Option B: Cloudflare Tunnel (`cloudflared`)

```yaml
tunnel: jmeter-ai-agent-staging
credentials-file: /etc/cloudflared/credentials.json
ingress:
  - hostname: jmeter-mcp.staging.example.com
    service: http://127.0.0.1:8000
  - service: http_status:404
```

## 5. Grok Bot + Real LLM Reasoning Model Practical Example

Remote MCP clients (such as Grok Bot or OpenAI Dots using MCP protocol `2025-11-25`) can benchmark a real OpenAI-compatible or reasoning model endpoint using `BENCH_LLM_API_KEY` from `.env.bench` and `extra_body`:

```json
{
  "name": "run_llm_benchmark",
  "arguments": {
    "project_id": "llm-staging",
    "target_url": "https://staging.api.internal/v1/chat/completions",
    "protocol": "openai_sse",
    "model": "o3-mini",
    "prompts": [
      "Give 3 concise causes of TTFT spikes in vLLM."
    ],
    "api_key_env": "BENCH_LLM_API_KEY",
    "concurrency": 8,
    "duration_seconds": 30,
    "include_usage": true,
    "extra_body": {
      "max_completion_tokens": 256
    },
    "callback_url": "https://callbacks.assistant.example.com/jmeter-events"
  }
}
```

When `extra_body` contains `max_completion_tokens`, `AsyncStreamEngine` automatically strips `max_tokens` to avoid HTTP 400 errors on OpenAI reasoning models. The response includes both `execution_id` and `test_plan_id` so the assistant can immediately launch a follow-up `start_capacity_search` (with `step_duration_seconds`) or register a read-only watch goal.

### Async Callbacks & HMAC-SHA256 Verification

When `WEBHOOK_SECRET` is configured, every callback includes:

- `X-JMeter-Agent-Timestamp`: Unix timestamp in seconds (reject if older than 300s).
- `X-JMeter-Agent-Signature`: `sha256=<hex>` HMAC-SHA256 over `<timestamp>.<raw_body>`.
- `X-JMeter-Agent-Delivery`: Idempotency UUID preserved across retries.

If callback delivery fails after retries, the backend does not resend it; call `get_execution_status` with the `execution_id` returned by the benchmark call to retrieve the final state.

## 6. Human Approval Ticket Flow (`curl` or Optional Console)

When a remote assistant requests an out-of-budget run or a write tool outside `auto_approve_tools`, the backend pauses and returns `data.ticket_id` and `data.expires_at`.

### Approve via `curl`

```bash
curl -sS -X POST "http://127.0.0.1:8000/api/v1/approvals/<TICKET_ID>/decide" \
  -H "Authorization: Bearer <YOUR_APPROVAL_API_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"approved": true}'
```

### Or Inspect & Submit via the Optional Console

Start the optional console (`docker compose --profile ui up -d`), open `http://127.0.0.1:8080`, enter your read-only `MCP_API_TOKEN` to inspect pending tickets, click **Approve** or **Reject**, and paste `APPROVAL_API_TOKEN` in the single-use modal (which submits `POST /api/v1/approvals/{ticket_id}/decide` and discards the token immediately).

After approval, the remote assistant retries the same MCP tool call passing `approval_ticket_id` directly in tool `arguments` (advertised in `tools/list` for all `write`/`execute` tools so assistants like Grok Bot that cannot set `_meta` never hit a retry loop; `_meta.approval_ticket_id` also remains supported):

```json
{
  "jsonrpc": "2.0",
  "id": "retry-1",
  "method": "tools/call",
  "params": {
    "name": "run_llm_benchmark",
    "arguments": {
      "project_id": "llm-staging",
      "target_url": "https://staging.api.internal/v1/chat/completions",
      "protocol": "openai_sse",
      "model": "gpt-4o-mini",
      "concurrency": 250,
      "duration_seconds": 60
    },
    "_meta": {
      "approval_ticket_id": "<TICKET_ID>"
    }
  }
}
```

Once approved, the retried native LLM/MCP run re-checks only hard redlines (`denied_hosts`, `deny_windows`, and cloud metadata IPs) without being rejected again for soft allowlists (`allowed_hosts` / `allowed_api_key_envs`).
