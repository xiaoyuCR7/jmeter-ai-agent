<div align="center">

# JMeter AI Agent

**Headless Performance Engineering & AI-Native Load-Testing Backend — Built for Brain-Muscle Separation.**

Give Claude Code, Cursor, OpenAI Dots, Grok Bot, or GitHub Actions a policy-gated execution muscle for Apache JMeter 5.6.3, LLM SSE streaming (TTFT / TPOT / Tokens/s), and Streamable-HTTP MCP Servers — backed by deterministic `FactValidator` evidence.

**English** · [简体中文](README.zh-CN.md)

[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![JMeter](https://img.shields.io/badge/Apache%20JMeter-5.6.3-D22128?logo=apachejmeter&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-Streamable%20HTTP-6f42c1)
![Docker](https://img.shields.io/badge/Docker-Compose%20Ready-2496ED?logo=docker&logoColor=white)

<img src=".github/assets/report-evidence.png" alt="Deterministic requirement verdicts and evidence ledger" width="100%">

</div>

## Start here

Two ways to use it:

- **Local desktop UI:** run `./start.sh` to open the full Vue interface. For what to do after it opens, see [Local desktop mode](#local-desktop-mode-full-vue-3-ui).
- **Headless backend:** start Docker Compose, then connect Claude Code, Cursor, or CI over MCP. See [60-second quick start](#60-second-quick-start-headless-docker-compose).

## Why Brain-Muscle Separation?

Most "AI + load testing" tools wrap a chat box around an LLM that guesses *"P95 looks high, try adding a cache."* That fails in real engineering teams because you cannot sign off on unverified numbers, and you cannot let an autonomous agent fire unbounded traffic at production.

JMeter AI Agent separates the **AI Brain** (your coding assistant or CI workflow) from the **Deterministic Execution Muscle** (self-hosted inside your VPC):

| Dimension | Chat-Only AI Load Tools | JMeter AI Agent (Brain-Muscle) |
|---|---|---|
| **Numeric Trust** | LLM summarizes logs and hallucinates percentiles | Deterministic `FactLedger` + `FactValidator` mathematically checks recognized metric claims (percentiles, throughput, error rate, TTFT/TPOT, Tokens/s) in AI reports |
| **AI-Native Targets** | HTTP/REST only | Native zero-Java **LLM SSE** (TTFT, TPOT, Tokens/s, interruption rate) + **MCP Server** (`tools/list`, JSON-RPC `isError`, session modes) + **Apache JMeter 5.6.3** |
| **Safety & Governance** | Unbounded prompts or manual clicks | `policy.yaml` host allowlist/denylist, thread/duration budgets, explicit opt-in `auto_approve_tools`, and SQLite **Approval Tickets** |
| **Zero-Friction Integration** | Locked inside a bespoke Web UI | **Streamable-HTTP MCP** (`/api/v1/mcp`), GitHub PR Gate, one-way Slack/Feishu IM cards, and optional `--profile ui` console (read-only except approval tickets) |

## Architecture

```mermaid
flowchart LR
    B["External AI Brain<br/>(Claude Code / Cursor / Dots / CI)"] -->|Streamable-HTTP MCP<br/>Bearer Token| G["Policy & Approval Gate<br/>(policy.yaml + SQLite Tickets)"]
    G -->|Zero-Java| E1["Async Stream Engine<br/>(LLM SSE & MCP Server)"]
    G -->|Standard JMX| E2["Apache JMeter 5.6.3<br/>(Local or Container)"]
    E1 --> F["Deterministic Evidence<br/>(FactLedger + FactValidator + Hypotheses)"]
    E2 --> F
    F -->|Read-Only Watch| W["GoalRuntime<br/>(7x24 SQLite Watermark Watch)"]
    F -->|One-Way Cards| IM["Slack / Feishu / PR Comment"]
    F -.->|Read-Only + Approve| UI["Optional Console<br/>(--profile ui; approve with a token)"]
```

## 60-Second Quick Start (Headless Docker Compose)

```bash
git clone https://github.com/xiaoyuCR7/jmeter-ai-agent.git
cd jmeter-ai-agent

# 1. Generate strong random Bearer tokens & .env / .env.bench (Linux / macOS / Windows PowerShell)
python scripts/init_env.py
# Or manually: cp .env.example .env && openssl rand -hex 24

# 2. Start the headless execution backend (bound to 127.0.0.1:8000 by default)
docker compose up -d

# 3. Optional: also start the Evidence & Approval Console (http://127.0.0.1:8080)
docker compose --profile ui up -d
```

`docker compose up` mounts `jmeter-agent-backend/policy.example.yaml`. In code, `auto_approve_tools` defaults to an empty list, so every write or execute call needs a ticket. That bundled file is not empty: it auto-approves `execute_test`, `start_capacity_search`, `update_jmx`, `trial_run_plan`, `run_llm_benchmark`, and `run_mcp_benchmark` for `localhost`, `127.0.0.1`, `staging.*`, and `*.staging.internal`, up to 500 threads and 3600 seconds. To require a ticket for every policy-gated tool call, copy it to `policy.yaml`, set `POLICY_HOST_PATH=./policy.yaml`, set `auto_approve_tools: []`, and run `docker compose up -d` to recreate the backend with the new mount (`docker compose restart` keeps the example policy).

The `--profile ui` console is read-only except that an approval token can approve or reject tickets.

Connect Claude Code in one command:

```bash
claude mcp add --transport http jmeter-agent \
  http://127.0.0.1:8000/api/v1/mcp \
  --header "Authorization: Bearer <YOUR_MCP_API_TOKEN>"
```

`MCP_API_TOKENS` runs tools and read-only routes. It cannot decide approvals or call admin routes (`POST /api/v1/ai/model-configs`, stored-report reanalysis, follow-up questions). Decide tickets with `APPROVAL_API_TOKENS`, or with `APPROVAL_API_TOKEN` when that list is empty — including when `ADMIN_API_TOKENS` is set. A non-empty `APPROVAL_API_TOKENS` ignores the single value and says so at startup and in the 401. Admin routes need `ADMIN_API_TOKENS`.

MCP tools such as `extract_performance_requirements` use the server model. Preset one without an admin token (`AI_MODEL_ID`, `AI_MODEL`, `AI_MODEL_API_KEY` in `.env`); it applies only when `ai_models_config.json` is empty and the key is not written to the volume. Report numbers still come from `get_execution_evidence` and `verify_report_claims` (`valid: false` is a finished check, not a failed tool call).

`docker compose up` named volumes are writable by container uid 10001. A bind-mounted host directory must be too (`sudo chown -R 10001:10001 <host-directory>`). The image stays non-root and exits with that hint when the directory is not writable.

### Local Benchmark Demo

Try the LLM SSE and MCP Server load engines against built-in local mock targets (no Java, no Docker, no external API keys). Install the backend Python packages on the host first:

```bash
# Works in Bash and Windows PowerShell
pip install -r jmeter-agent-backend/requirements.txt
cd jmeter-agent-backend
python ../benchmarks/run_ai_benchmark.py --mode demo
```

## Core Capabilities

- **Deterministic Evidence & Anti-Hallucination (`FactLedger` + `FactValidator`)**: Streaming JTL parser with exact percentiles, active baseline snapshots, Prometheus server-side metrics (host, JVM/HikariCP, MySQL), and `verify_report_claims` to catch fabricated metric claims recognized by `MetricClaimExtractor` before a report or PR comment is posted.
- **Native Zero-Java LLM SSE & MCP Server Load Testing**: Measure TTFT (P50/P95/P99), TPOT, Tokens/s, and stream interruption rate on OpenAI-compatible (`/v1/chat/completions`) and Anthropic-compatible (`/v1/messages`) SSE streams; discover `tools/list` schemas via `inspect_mcp_server` and benchmark Streamable-HTTP MCP servers (`reuse_session` or `new_session_per_request`) or export zero-Groovy JMeter 5.6.3 `.jmx` plans.
- **Policy-as-Code & SQLite Approval Tickets**: `policy.yaml` enforces target host allowlists/denylists, max concurrency/duration budgets, and `allowed_api_key_envs` (credentials stay in memory only, never persisted). In code, `auto_approve_tools` defaults to `[]` (opt-in); out-of-policy calls pause cleanly and return an `approval_required` ticket decided via `APPROVAL_API_TOKEN`. The file Compose mounts, `policy.example.yaml`, opts in six tools (see the quick start) until you replace it with `auto_approve_tools: []`.
- **7×24 Read-Only Continuous Watch (`GoalRuntime`)**: SQLite-persisted periodic regression watches (`watch_goals` & `goal_run_logs`) with watermark deduplication, cooldown windows, and crash/restart recovery. Strictly read-only — never auto-triggers load tests.
- **One-Way Team IM Cards & GitHub PR Gate**: Push sanitized verdict & streaming-metric cards to Slack (Block Kit) and Feishu (Interactive Card + official HMAC-SHA256 signing), or attach `.github/workflows/perf-pr-gate.yml` to PRs labeled `perf-test`.

## MCP Tools Quick Reference

This table covers the core headless/MCP workflow tools (call `tools/list` on `/api/v1/mcp` for the complete live catalog and full JSON schemas). All built-in MCP tools carry an explicit risk tier (`read`, `draft`, `write`, `execute`). In headless mode, `write` and `execute` tools require an approval ticket unless explicitly listed in `policy.yaml` `auto_approve_tools` and within budget.

| Tool | Risk | Purpose |
|---|---|---|
| `validate_jmx` | `read` | Static lint & security check on a `.jmx` plan |
| `get_execution_status` | `read` | Poll execution lifecycle and `report_status` |
| `get_execution_evidence` | `read` | Fetch deterministic metrics, requirement verdicts, baseline diff, and Prometheus evidence |
| `verify_report_claims` | `read` | Mathematically check recognized metric claims in a draft report against `FactSheet` |
| `get_capacity_search` | `read` | Inspect step-by-step capacity search progress and knee point |
| `inspect_mcp_server` | `read` | Policy-checked `tools/list` schema discovery on a target MCP server |
| `list_watch_goals` | `read` | List configured read-only `GoalRuntime` watches |
| `get_watch_goal` | `read` | Inspect a watch goal's checkpoint watermark and recent run logs |
| `create_project` | `draft` | Create a project workspace |
| `create_jmx` | `draft` | Generate a new JMeter `.jmx` test plan |
| `import_jmx` | `draft` | Import an existing `.jmx` file into a project |
| `update_jmx` | `write` | Modify an existing `.jmx` plan |
| `set_json_extractor` | `write` | Add or update a JSON extractor in a plan |
| `import_openapi_spec` | `write` | Import the OpenAPI operations that can be built. `endpoints_found` is the spec count; `endpoints_built` is how many were written. Skips and placeholders are in `warnings`. Credentials are not invented |
| `update_project_env` | `write` | Update project environment variables and base URLs |
| `cancel_execution` | `write` | Stop a queued or running execution |
| `save_performance_requirements` | `write` | Persist quantified performance requirements |
| `promote_execution_to_baseline` | `write` | Pin a completed run's snapshot as the active baseline |
| `generate_mcp_test_plan` | `write` | Export a zero-Groovy standard JMeter 5.6.3 `.jmx` plan for an MCP server |
| `create_watch_goal` | `write` | Create a persistent read-only regression watch goal |
| `update_watch_goal_status` | `write` | Pause, resume, or cancel a read-only watch goal |
| `recall_project_memory` | `read` | Recall deterministic facts, hypotheses, and FTS5-matched experiences for an execution or project |
| `list_hypotheses` | `read` | List project hypotheses by status and retrieve `hypothesis_id` for verification runs |
| `list_experiences` | `read` | List or SQLite FTS5-search team-confirmed project experiences (known issues, retrospectives, standards) |
| `get_memory_overview` | `read` | Inspect project memory counts (facts, hypotheses by status, active/stale experiences) |
| `propose_hypothesis` | `write` | Record a falsifiable `untested` hypothesis with optional structured prediction for later runs |
| `decide_hypothesis` | `write` | Settle a hypothesis as `confirmed`, `refuted`, or `deprecated` with an audit note |
| `save_experience` | `write` | Save a human-confirmed team experience into project memory (policy-controlled) |
| `list_approval_tickets` | `read` | List headless/MCP approval tickets with status/project filters and pagination |
| `get_approval_ticket_status` | `read` | Check the current status of a single approval ticket |
| `list_executions` | `read` | List recent load test executions with slim summary metrics and pagination |
| `list_capacity_searches` | `read` | List capacity search experiments with plan/project/status filters |
| `cancel_capacity_search` | `write` | Cancel a running capacity search experiment and its active step run |
| `trial_run_plan` | `execute` | 1-user, 1-iteration preflight check (does not pollute run history) |
| `execute_test` | `execute` | Launch a sustained JMeter load test asynchronously |
| `execute_distributed` | `execute` | Launch a distributed JMeter load test |
| `start_capacity_search` | `execute` | Step up concurrency automatically until first requirement/error/throughput knee |
| `start_verification_run` | `execute` | Re-run at a hypothesis's predicted load to confirm or refute it |
| `run_llm_benchmark` | `execute` | Zero-Java LLM SSE streaming benchmark (TTFT, TPOT, Tokens/s, interruption rate) |
| `run_mcp_benchmark` | `execute` | Benchmark a Streamable-HTTP MCP server (`async_stream` or `jmeter` engine) |

## Local Desktop Mode (Full Vue 3 UI)

Prefer the full local desktop app with interactive JMX tree editing, live WebSocket charts, and 25 built-in AI model presets?

**Requirements:** Python 3.11+, Node.js 20+, Java 11+, and [Apache JMeter 5.6.3](https://jmeter.apache.org/download_jmeter.cgi) (extract `bin/` and `lib/` to repo root, set `JMETER_HOME`, or put `jmeter` on `PATH`).

This is local desktop mode (`DEPLOY_MODE=local`, the default outside Docker). `./start.sh` prints a URL with a local access token; open that link. It is not the headless Compose API, which requires its own Bearer tokens (`MCP_API_TOKENS`, plus approval and admin tokens) and rejects the local token. `docker compose --profile ui` is a read-only evidence console, except that users can approve or reject tickets with an approval token. Pointing this Vue dev server at the headless backend returns 401 and the sidebar shows that the AI service is not connected.

```bash
pip install -r jmeter-agent-backend/requirements.txt
npm install --prefix jmeter-agent-frontend
./start.sh        # Linux / macOS. Prints the URL after the backend and Vite are listening.
start.bat         # Windows (stop.bat stops both processes)
```

### After the UI opens

1. Open the URL printed by the script. It includes a local access token.
2. Click **Start from a document**.
3. Switch to the **OpenAPI URL** tab. The default **Document** tab uses AI to generate a plan, and needs a model added in Settings. A run length written after a response-time goal is kept when a comma, 并且, or and joins them.
4. Paste this small sample:

   `https://raw.githubusercontent.com/xiaoyuCR7/jmeter-ai-agent/main/examples/desktop-demo-openapi.yaml`

   It has three public ReqRes GET endpoints and needs no API key.
5. Click **Import**. This builds the test plan from the spec and does not call AI.
6. Run the generated plan. Import saves a connectivity pass: 1 user, 1 loop, no open-ended duration. Raise the thread count after that pass succeeds. A 10-user, 300-second open loop is enough to trip a public API's rate limit.
7. When the run finishes, open the in-app report. The Apache JMeter HTML dashboard is available from there too. A planned request that succeeded is not described as an illegal or undefined path. When the target is a public demo such as reqres.in or httpbin.org, the written advice stays on this plan's load and the client measurements.

The full `reqres-openapi.yaml` in the repository root is larger. It includes endpoints that require authentication and path templates such as `/{resource}`, so it is a poor first run.

Without an AI model, you can still import, run, and read the deterministic report. Post-run AI analysis is skipped.

<table>
  <tr>
    <td width="50%"><img src=".github/assets/project-overview.png" alt="Project overview with setup steps and recent verdicts"><br><sub><b>Project overview</b> — loop status and recent verdicts</sub></td>
    <td width="50%"><img src=".github/assets/requirements.png" alt="Requirements editor with verified source quotes"><br><sub><b>Requirements</b> — AI draft, verified source quotes, load profile</sub></td>
  </tr>
  <tr>
    <td width="50%"><img src=".github/assets/report-trends.png" alt="Report trends: response time, throughput and error rate over time"><br><sub><b>Trends</b> — response time, throughput, errors, percentiles</sub></td>
    <td width="50%"><img src=".github/assets/runs.png" alt="All runs with verdict, key metrics and AI status"><br><sub><b>Runs</b> — every run, verdict, and key numbers at a glance</sub></td>
  </tr>
</table>

## Documentation Index

- **Assistant & Team Guides**
  - [Claude Code & Cursor MCP Guide](docs/guides/claude-code-mcp.md)
  - [OpenAI Dots, Grok Bot & Remote Tunnel Guide](docs/guides/openai-dots-and-grok-bot.md)
  - [Team IM Cards, GitHub PR Gate & Read-Only Watch Goals](docs/guides/team-im-and-pr-gate.md)
- **Operating Rules & Architecture**
  - [SKILL.md](SKILL.md) — MCP operating discipline for external AI assistants
  - [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — system boundaries and deterministic vs. AI responsibilities (Chinese)
  - [.env.example](.env.example), [docker-compose.yml](docker-compose.yml) & [scripts/init_env.py](scripts/init_env.py) — production headless deployment & cross-platform token initializer
  - [benchmarks/README.md](benchmarks/README.md) & [CHANGELOG.md](CHANGELOG.md) — LLM/MCP benchmark kit and release history

## Development & Tests

```bash
# Backend tests (Bash / PowerShell)
cd jmeter-agent-backend
pip install -r requirements-dev.txt
pytest tests -q

# Frontend tests & typecheck (from repo root)
cd jmeter-agent-frontend
npm install
npm run test:run
npx vue-tsc --noEmit
```

## License

[Apache License 2.0](LICENSE). Apache JMeter is a trademark of the Apache Software Foundation; this project is not affiliated with or endorsed by it.
