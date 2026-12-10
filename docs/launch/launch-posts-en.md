# English Launch Posts & Release Notes Drafts

> Pre-publish checklist: replace every `[TODO: ...]` placeholder with verified links or measured numbers before posting. Never publish unverified figures.

## 1. Show HN Draft

**Title**: Show HN: jmeter-ai-agent – Policy-guarded MCP backend for JMeter, LLM SSE, and MCP load tests

**Body**:

Hi HN,

We built **jmeter-ai-agent**, an open-source (Apache 2.0) headless load-testing execution and evidence backend designed for AI coding assistants (Claude Code, Cursor, OpenAI Dots) and CI pipelines.

When we started letting coding agents run performance checks, three things kept breaking:
1. **Safety**: Prompt instructions are not a guardrail—one typo can send load to production.
2. **Numeric trust**: LLMs summarizing JTL logs frequently hallucinate P95/TPS numbers.
3. **AI-native workloads**: Standard HTTP load tools don't track LLM streaming TTFT/TPOT/Tokens/s/interruption rate or Streamable-HTTP MCP session lifecycles.

What it does:
- **Dual engines**: Apache JMeter 5.6.3 for classic API/JMX plans, plus an async streaming engine for OpenAI/Anthropic-compatible LLM SSE gateways and Streamable-HTTP MCP servers.
- **Policy-as-Code + SQLite approval tickets**: `policy.yaml` enforces host allow/deny rules, concurrency/duration caps, and opt-in `auto_approve_tools` (empty in code). Over-budget or unapproved calls pause with a request-hashed approval ticket instead of firing load blindly. Target API keys are referenced only via `BENCH_*` env var names. `docker compose up` mounts `jmeter-agent-backend/policy.example.yaml`, which is not empty: it auto-approves `execute_test`, `start_capacity_search`, `update_jmx`, `trial_run_plan`, `run_llm_benchmark`, and `run_mcp_benchmark` for `localhost`, `127.0.0.1`, `staging.*`, and `*.staging.internal`, up to 500 threads and 3600 seconds. Copy it to `policy.yaml`, set `POLICY_HOST_PATH=./policy.yaml`, set `auto_approve_tools: []`, and run `docker compose up -d` to recreate the backend with the new bind mount (`docker compose restart` keeps the example policy) when every policy-gated tool call must wait for a ticket (admin REST calls to `POST /api/v1/test-plans/{id}/execute` for script-free JMX bypass `auto_approve_tools`).
- **Deterministic evidence**: `FactLedger` persists parsed metrics and `FactValidator` checks extracted metric claims in reports against the ledger.
- **White-box memory & real-LLM hardening (v2.1/v2.2)**: SQLite FTS5 trigram memory search (with CJK/short-term fallback), falsifiable hypothesis tracking, reasoning-model `max_completion_tokens` & Keep-Alive connection reuse, explicit proxy/CA opt-in, and seamless MCP `approval_ticket_id` interop for Grok Bot / OpenAI Dots.
- **Team loop**: Idempotent GitHub PR performance comments, one-way read-only Slack/Feishu cards (9 default lifecycle events, SSRF + DNS pinning + no-redirect), cross-platform `scripts/init_env.py`, read-only `GoalRuntime` regression watch, and an optional evidence console (`docker compose --profile ui up -d`). The console is read-only except that an approval token can approve or reject tickets.

Try the 90-second local demo (loopback mock targets, no Java/Docker/API keys needed):

```bash
git clone https://github.com/xiaoyuCR7/jmeter-ai-agent.git
cd jmeter-ai-agent
pip install -r jmeter-agent-backend/requirements.txt
python3 docs/launch/demo_90s_runner.py
```

Repo: https://github.com/xiaoyuCR7/jmeter-ai-agent
Demo video: [TODO: Add recording URL]

Happy to hear feedback on the policy model, MCP tool design, or streaming metrics!

## 2. Reddit `r/sre` Draft

**Title**: Built an open-source, policy-guarded load testing backend for AI agents & CI (JMeter + LLM SSE TTFT/TPOT + MCP Server)

**Body**:

If your team is experimenting with Claude Code / Cursor or automated PR gates for performance testing, you've probably hit the same guardrail problem we did: letting an agent run raw load scripts is risky, and letting an LLM summarize raw latency logs leads to hallucinated percentiles.

We open-sourced **jmeter-ai-agent** (`https://github.com/xiaoyuCR7/jmeter-ai-agent`) to solve this as a headless MCP + REST backend:
- **Fail-closed headless deployment**: Requires `MCP_API_TOKENS` + separate `APPROVAL_API_TOKEN`, binds `127.0.0.1` by default, and enforces `policy.yaml` (in code `auto_approve_tools` is `[]`; the Compose-mounted `policy.example.yaml` auto-approves six tools for `localhost`, `127.0.0.1`, `staging.*`, and `*.staging.internal` up to 500 threads and 3600 seconds unless you replace it and run `docker compose up -d` — see the Show HN draft). Host allow/deny lists, thread/duration caps, and TOCTOU-checked SQLite approval tickets still apply.
- **LLM SSE & MCP load engines alongside JMeter 5.6.3**: Measures TTFT P50/P95/P99, TPOT, Tokens/s, and stream interruption rate alongside standard JMeter JTL metrics.
- **Deterministic verification & read-only alerting**: `FactValidator` checks extracted metric claims against `FactLedger`; `GoalRuntime` runs strictly read-only regression checks and pushes one-way Slack/Feishu cards (never triggering load from chat).

You can run a 90-second local demo against loopback mocks without Java or external keys:

```bash
pip install -r jmeter-agent-backend/requirements.txt
python3 docs/launch/demo_90s_runner.py
```

[TODO: Add real staging benchmark observations or link to your benchmark write-up]

Would love SRE feedback on the approval ticket flow and what guardrails you'd expect before wiring this into staging CI.

## 3. GitHub Release Notes Draft (`v1.0.0`)

**Title**: `v1.0.0` — Headless MCP Load-Testing Backend, LLM/MCP Engines & Ecosystem Launch

### Highlights

- **Headless-First MCP & Policy Engine**: Streamable-HTTP MCP endpoint (`/api/v1/mcp`), strict `MCP_API_TOKENS` vs `APPROVAL_API_TOKEN` separation, fail-closed `policy.yaml` with an in-code `auto_approve_tools: []` default (the bundled Compose policy opts in six tools until you set that list to `[]`), and SQLite approval tickets with request/JMX SHA-256 binding.
- **AI-Native Load Engines**: Native `AsyncStreamEngine` for OpenAI/Anthropic-compatible LLM SSE (`TTFT`, `TPOT`, `Tokens/s`, `stream_interruption_rate`) and Streamable-HTTP MCP Server load testing alongside Apache JMeter 5.6.3.
- **Deterministic Evidence & Read-Only Watch**: `FactLedger` + `FactValidator` metric-claim verification, idempotent GitHub PR Performance Gate comments, and crash-recoverable read-only `GoalRuntime` regression watches.
- **Ecosystem Distribution**:
  - One-way read-only Slack Block Kit & Feishu Interactive Card adapters (with HMAC-SHA256 signing and SSRF/DNS-pinning protection).
  - Production-ready `docker-compose.yml` + optional Evidence & Approval Console (`--profile ui`). The console is read-only except approval decisions made with an approval token.
  - Bilingual `README.md` / `README.zh-CN.md`, assistant & team integration guides (`docs/guides/`), and 90-second local demo kit (`docs/launch/demo_90s_runner.py`).

### Quick Start

```bash
cp .env.example .env
# Edit MCP_API_TOKENS and APPROVAL_API_TOKEN in .env
docker compose up -d
# Optional evidence console on http://127.0.0.1:8080 (read-only, except approving or rejecting tickets with an approval token)
docker compose --profile ui up -d
```

[TODO: Add link to recorded 90-second demo video and v1.0.0 changelog compare URL]
