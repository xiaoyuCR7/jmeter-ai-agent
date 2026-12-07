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
denied_hosts:
  - "prod.api.example.com"
max_threads: 100
max_duration_seconds: 300
auto_approve_tools:
  - trial_run_plan
  - run_llm_benchmark
  - run_mcp_benchmark
```

Set `POLICY_HOST_PATH=./policy.yaml` in `.env` and start (or recreate) the backend with `docker compose up -d --force-recreate jmeter-agent` so Compose mounts `./policy.yaml` instead of the bundled `policy.example.yaml`.

## 3. Hardened Environment Configuration

Update `.env` with explicit host allowlists, separate tokens, and HTTPS callback allowlists:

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
```

Key security invariants:

- **Token Separation**: `MCP_API_TOKENS` grants MCP tool execution and read-only console access. `APPROVAL_API_TOKEN` is strictly reserved for `POST /api/v1/approvals/{ticket_id}/decide` and must never be handed to the remote AI assistant.
- **Host Allowlist**: `ALLOWED_HOSTS` rejects wildcard `*` in headless mode; every tunnel hostname must be explicitly listed.
- **Callback SSRF Guard**: Per-call `callback_url` targets must use `https://`, match `WEBHOOK_ALLOWED_HOSTS`, pass DNS pinning checks (no private/link-local/metadata IPs), and never follow 3xx redirects.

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

## 5. Async Callbacks & HMAC-SHA256 Verification

When a remote assistant triggers a long-running benchmark (`execute_test`, `run_llm_benchmark`, `run_mcp_benchmark`, or `start_capacity_search`), it can pass an allowlisted `callback_url` instead of polling:

```json
{
  "name": "run_llm_benchmark",
  "arguments": {
    "project_id": "llm-staging",
    "target_url": "https://staging.api.internal/v1/chat/completions",
    "protocol": "openai_sse",
    "model": "gpt-4o-mini",
    "concurrency": 16,
    "duration_seconds": 60,
    "callback_url": "https://callbacks.assistant.example.com/jmeter-events"
  }
}
```

When `WEBHOOK_SECRET` is configured, every callback includes:

- `X-JMeter-Agent-Timestamp`: Unix timestamp in seconds (reject if older than 300s).
- `X-JMeter-Agent-Signature`: `sha256=<hex>` HMAC-SHA256 over `<timestamp>.<raw_body>`.
- `X-JMeter-Agent-Delivery`: Idempotency UUID preserved across retries.

If callback delivery fails after retries, the backend does not resend it; call `get_execution_status` with the `execution_id` returned by the benchmark call to retrieve the final state.

## 6. Human Approval Ticket Flow (`curl` or Optional Console)

When a remote assistant requests an out-of-budget run or a write tool outside `auto_approve_tools`, the backend pauses and returns a `ticket_id`.

### Approve via `curl`

```bash
curl -sS -X POST "http://127.0.0.1:8000/api/v1/approvals/<TICKET_ID>/decide" \
  -H "Authorization: Bearer <YOUR_APPROVAL_API_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"approved": true}'
```

### Or Inspect & Submit via the Optional Console

Start the optional console (`docker compose --profile ui up -d`), open `http://127.0.0.1:8080`, enter your read-only `MCP_API_TOKEN` to inspect pending tickets, click **Approve** or **Reject**, and paste `APPROVAL_API_TOKEN` in the single-use modal (which submits `POST /api/v1/approvals/{ticket_id}/decide` and discards the token immediately).

After approval, the remote assistant retries the same MCP tool call with `_meta.approval_ticket_id`:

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
