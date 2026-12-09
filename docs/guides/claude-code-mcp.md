# Connecting Claude Code & Cursor via Streamable-HTTP MCP

Connect Claude Code, Cursor, or any MCP-compatible coding assistant to a self-hosted `jmeter-ai-agent` backend in under 60 seconds. Your AI assistant acts as the **Brain** (planning, reading code, writing reports), while `jmeter-ai-agent` acts as the **Execution & Evidence Muscle** (policy-gated load execution, deterministic JTL/SSE metrics, and `FactValidator` claim checking).

## 1. Configure `policy.yaml` (Explicit Opt-In) Before Startup

In code, `auto_approve_tools` defaults to an empty list (`[]`) so every write/execute tool requires an approval ticket unless explicitly opted in. Before starting Docker Compose, copy `jmeter-agent-backend/policy.example.yaml` to `./policy.yaml`, set `POLICY_HOST_PATH=./policy.yaml` in `.env`, and explicitly declare allowed hosts (optional `:port` suffixes such as `localhost:11434` are supported), load budgets, opt-in tools, and credential environment variables (benchmark credential env var names must begin with `BENCH_`):

```yaml
allowed_hosts:
  - "staging.api.internal"
  - "*.staging.example.com"
  - "localhost:11434"
denied_hosts:
  - "prod.api.example.com"
  - "*.prod.example.com"
max_threads: 200
max_duration_seconds: 600
auto_approve_tools:
  - trial_run_plan
  - run_llm_benchmark
  - run_mcp_benchmark
allowed_api_key_envs:
  - BENCH_LLM_API_KEY
```

Set `auto_approve_tools: []` if you want every load execution to require an explicit operator approval ticket.

## 2. Start the Headless Backend

Use the cross-platform initializer `scripts/init_env.py` (works on Linux, macOS, and Windows PowerShell) to generate two independent random Bearer tokens (never reuse the same token for MCP and approvals) and create `.env` + `.env.bench`:

```bash
python scripts/init_env.py
# Populate BENCH_LLM_API_KEY / BENCH_MCP_TOKEN in .env.bench (optional, gitignored)
# Ensure POLICY_HOST_PATH=./policy.yaml is set in .env before starting
docker compose up -d
```

If you prefer manual setup on Linux/macOS:

```bash
cp .env.example .env
openssl rand -hex 24   # paste into MCP_API_TOKENS=["<token>"]
openssl rand -hex 24   # paste into APPROVAL_API_TOKENS=["<token>"]
# APPROVAL_API_TOKEN=<token> also decides approvals when APPROVAL_API_TOKENS is empty,
# including after you set ADMIN_API_TOKENS. It is ignored once APPROVAL_API_TOKENS is non-empty.
docker compose up -d
```

If you edit `POLICY_HOST_PATH` in `.env` after startup, recreate the service (`docker compose up -d --force-recreate jmeter-agent`) so the container mounts `./policy.yaml` instead of the bundled example policy.

Verify health:

```bash
curl -s http://127.0.0.1:8000/health
```

## 3. Connect Claude Code or Cursor

### Claude Code CLI

```bash
claude mcp add --transport http jmeter-agent \
  http://127.0.0.1:8000/api/v1/mcp \
  --header "Authorization: Bearer <YOUR_MCP_API_TOKEN>"
```

### Cursor (`.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "jmeter-agent": {
      "url": "http://127.0.0.1:8000/api/v1/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_MCP_API_TOKEN>"
      }
    }
  }
}
```

### Load `SKILL.md`

Give your assistant the repository's [SKILL.md](../../SKILL.md) operating rules so it always follows the preflight (`trial_run_plan`) → execute → `get_execution_evidence` → `verify_report_claims` discipline and never tight-loop polls.

## 4. First-Run Workflows

### A. Discover and Load-Test an MCP Server (Zero-Java)

Ask Claude Code or Cursor:

> "Use `inspect_mcp_server` against `https://staging.api.internal/mcp`, pick the read-only health/search tools, and run a 10-concurrency benchmark with `run_mcp_benchmark`."

Example tool payloads:

```json
{
  "name": "inspect_mcp_server",
  "arguments": {
    "target_url": "https://staging.api.internal/mcp"
  }
}
```

```json
{
  "name": "run_mcp_benchmark",
  "arguments": {
    "project_id": "mcp-staging",
    "target_url": "https://staging.api.internal/mcp",
    "tool_calls": [
      {
        "name": "search_docs",
        "arguments": {
          "query": "latency"
        }
      }
    ],
    "concurrency": 10,
    "duration_seconds": 30,
    "engine": "async_stream",
    "session_mode": "reuse_session"
  }
}
```

### B. Benchmark an LLM SSE Endpoint (TTFT / TPOT / Tokens/s)

Pass `api_key_env` (a `BENCH_*` environment variable name configured in `.env.bench` or `.env` and allowlisted in `allowed_api_key_envs`) rather than a raw API key so credentials never touch disk or approval tickets. For OpenAI reasoning models, pass `extra_body: {"max_completion_tokens": 256}` (the engine automatically strips `max_tokens`):

```json
{
  "name": "run_llm_benchmark",
  "arguments": {
    "project_id": "llm-gateway",
    "target_url": "https://staging.api.internal/v1/chat/completions",
    "protocol": "openai_sse",
    "model": "gpt-4o-mini",
    "prompts": [
      "Summarize key performance engineering metrics in 3 bullets."
    ],
    "api_key_env": "BENCH_LLM_API_KEY",
    "concurrency": 8,
    "duration_seconds": 30,
    "max_tokens": 128,
    "include_usage": true
  }
}
```

### C. Preflight and Run a JMeter Plan with Verified Evidence

1. Run `trial_run_plan` (1 user, 1 iteration, does not pollute run history):

```json
{
  "name": "trial_run_plan",
  "arguments": {
    "plan_id": "checkout-smoke"
  }
}
```

2. Once the trial passes, start the sustained load run with `execute_test` (using either `plan_id` or `jmx_path`):

```json
{
  "name": "execute_test",
  "arguments": {
    "plan_id": "checkout-smoke"
  }
}
```

3. Poll `get_execution_status` until the run completes, fetch deterministic evidence with `get_execution_evidence`, and verify metric claims in your draft summary before replying:

```json
{
  "name": "verify_report_claims",
  "arguments": {
    "execution_id": "exec-20261206-001",
    "report_text": "P95 latency was 142 ms with 0.2% error rate and 84.5 TPS."
  }
}
```

## 5. Handling `approval_required` Tickets

When a tool call exceeds `policy.yaml` budgets or is not listed in `auto_approve_tools`, the backend returns `isError: true` with `data.status == "approval_required"`, `data.ticket_id`, and `data.expires_at`. Approve the ticket with `POST /api/v1/approvals/{ticket_id}/decide` and body `{"approved": true}` using a token from `APPROVAL_API_TOKENS` (or legacy `APPROVAL_API_TOKEN` only when `APPROVAL_API_TOKENS` is empty) as the Bearer token, then retry the same MCP tool call passing `approval_ticket_id` directly in tool `arguments` (or via `_meta.approval_ticket_id`).
