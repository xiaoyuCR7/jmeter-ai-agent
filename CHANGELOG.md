# Changelog

All notable changes to **jmeter-ai-agent** are documented in this file.

## [Unreleased]

- **First-run load**: OpenAPI import saves 1 user and 1 loop instead of 10 users for 300 seconds with an open loop. The document workflow applies a loop count or concurrency written in the requirement, and uses that same 1-user, 1-loop pass when the requirement states no load. A timed baseline with no requested rate keeps a 1000 ms think time.
- **Post-run analysis**: configured load is read from the JMX that ran, including after a tree edit. A label with fewer than 20 samples no longer reads as a missing overall P95. HTTP 429 is attributed to the plan's send rate, and a path is not called illegal because of a word in its name. A clause is removed only when its illegal/undefined/misconfigured wording is about a request that succeeded (sampler name, or method plus full path). A later clause that names no other request keeps that subject. A failed request in the same item is kept. Public-demo advice applies only when every host an enabled sampler actually calls is a public demo (reqres.in, httpbin.org, jsonplaceholder.typicode.com) and none is unresolved (`${host}`). HTTP Request Defaults in one scope are collected before its samplers, including a defaults element that follows a sampler, and do not leak into a sibling scope. A path is absolute only when it starts with `http://` or `https://`. An owned host in the same run keeps advice about that host. A hypothesis the model restated and grounding then hid is not treated as withdrawn. Reanalysis updates the hypothesis ledger only after the replacement report is saved.
- **Document workflow**: a run length stated after a response-time goal is kept when a Chinese comma, `并且`, `以及`, or `and` joins that run length. Recognized run lengths need a time unit: `持续 N` or `运行 N` seconds or minutes, `for N` seconds or minutes, and `run` / `hold` / `last for N` seconds or minutes. `运行 5 个用户`, `持续 5 个用户`, and `run for 5 users` are not run lengths. A latency range such as "between 1 and 2 seconds" stays masked. The plan no longer falls back to one loop, and a paraphrased source quote still cannot invent a duration the goal does not state.
- **Local desktop start**: `start.sh` is executable, so `./start.sh` from a fresh clone runs on Linux and macOS.
- **Local desktop start**: the Vite dev proxy resolves the backend target from `HOST`/`PORT` (falling back to `jmeter-agent-backend/.env`, defaulting to `127.0.0.1:8000`, and bracketing IPv6 literals such as `::1`) while preserving the browser's `Host` header (`changeOrigin: false`) for `TrustedHostMiddleware`. Proxying to `localhost` fails when that name resolves to `::1` first, because Node does not retry IPv4, so the opened page cannot sign in or import a spec.
- **OpenAPI import**: an integral float such as `1.0` counts as a JSON Schema integer in a merged `allOf` example, default, or enum. Fractional numbers and booleans still do not. Enum candidates are not scanned a second time against the enum they were taken from.
- **Local desktop start**: `./start.sh` treats only a listening TCP socket as “port in use”, and it does not print success if the backend or Vite exits after its probe but before both are still running.
- **OpenAPI import**: YAML timestamps and other scalars with a JSON form (dates, times, binary) no longer reject the spec. A missing example on a required simple scalar becomes a placeholder; an optional query or header parameter without one is omitted with a warning; an endpoint that still cannot be built (including one that would need an invented credential) is skipped with a warning, and the rest of the spec is imported. The result reports `endpoints_found` (parsed) and `endpoints_built` (written). The desktop import screen shows both counts and the warnings. Overlapping `allOf` objects keep example/default/const/enum/additionalProperties, or that endpoint is skipped when the merge cannot keep them. A parent `format: password` still refuses a placeholder inside `oneOf`/`anyOf`. A request that fails validation skips that endpoint only.
- **Local desktop start**: `./start.sh` waits until the backend and Vite are listening before printing success, and reports a failure if a process exits. The READMEs list `pip install` and `npm install` before `./start.sh` / `start.bat`.
- **Docs**: the code default `auto_approve_tools: []` is distinguished from the Compose-mounted `policy.example.yaml`, which auto-approves six tools up to 500 threads and 3600 seconds. Replacing that file, setting `auto_approve_tools: []`, and running `docker compose up -d` requires a ticket for every policy-gated tool call. The `--profile ui` console is read-only except approval decisions made with an approval token.
- **`set_json_extractor`**: an unknown request name lists the plan's sampler names. Partial names are not guessed.
- **Docs**: local Vue (`./start.sh`, `DEPLOY_MODE=local`, local access token) is distinguished from the headless Compose API and the `--profile ui` console (read-only evidence viewer, except approving or rejecting tickets with an approval token).

- **Approval token**: `APPROVAL_API_TOKEN` still decides tickets when `APPROVAL_API_TOKENS` is empty, even if `ADMIN_API_TOKENS` is set. It does not gain admin routes in that case. A non-empty `APPROVAL_API_TOKENS` still ignores a distinct single value not in that list, now with a startup warning and `401 legacy_approval_token_ignored` (matching values written by `scripts/init_env.py` do not warn and stay valid via `APPROVAL_API_TOKENS`).
- **Server model preset**: `AI_MODEL_ID` / `AI_MODEL` / `AI_MODEL_API_KEY` (or `AI_MODEL_API_KEY_ENV`) supplies an in-memory model when `ai_models_config.json` is empty, so MCP tools can call the internal model without an admin token. `MCP_API_TOKENS` still cannot `POST /api/v1/ai/model-configs` or trigger stored-report reanalysis.
- **`verify_report_claims`**: a finished check with `valid: false` is a successful MCP result. Parameter and lookup failures stay `isError: true`.
- **Data volumes**: the non-root image (uid 10001) checks that SQLite and volume directories are writable and exits with a `chown` hint instead of `sqlite3.OperationalError: unable to open database file`.

## [2.2.0] - 2026-12-08

Pre-production hardening for real LLM streaming gateways (OpenAI / Anthropic / reasoning models / Ollama / vLLM) and external AI orchestrators (Grok Bot, OpenAI Dots, Claude Code, Cursor).

### Fixed & Improved

- **MCP Approval Flow & Policy Interop (PR #28)**:
  - Fixed MCP approval retry deadlock by stripping optional `approval_ticket_id` from `tools/call` arguments (while keeping backward compatibility with `params._meta.approval_ticket_id`), injecting `approval_ticket_id` into `tools/list` schemas for `write`/`execute` tools, returning `expires_at` on `approval_required`, and normalizing default parameter values before hashing `request_hash`.
  - Fixed secondary soft-policy rejection after approval: approved native LLM/MCP runs re-check only hard redlines (`denied_hosts`, `deny_windows`, cloud metadata IPs), matching the JMX execution path.
  - Distinguished traffic/target-bearing tools from local control/memory/requirements/watch write tools so local write tools can run without target hosts once opted into `auto_approve_tools`.
  - Fixed `PolicyEvaluator._inspect_plan_context` on native `snapshot.workload.json` (no longer misclassified as XML), decoupled host checks from `api_key_env`, and added `:port` stripping in host pattern matching (e.g. `localhost:11434`).
  - Hardened MCP/HTTP interop: redacted secrets in `get_project_info`, supported MCP protocol `2025-11-25`, added `expose_headers=["Mcp-Session-Id"]` on CORS, fixed sessionless concurrent JSON-RPC `id` collisions, enforced `asyncio.wait_for(tool.timeout_seconds)` on Streamable-HTTP, and added `WWW-Authenticate: Bearer` on headless 401 responses.
  - Added `test_plan_id` to `run_llm_benchmark` / `run_mcp_benchmark` responses, `plan_id` & `skip_resource_check` support on `execute_test`, structured JSON Schema on `propose_hypothesis.prediction`, `run_now` alignment on `update_watch_goal_status`, bounded payloads for large inspection tools, and Zero-LLM-Key guidance in `extract_performance_requirements` & MCP `initialize.instructions`.
- **Real LLM Streaming, Keep-Alive, Proxy & Capacity Search (PR #29)**:
  - Added bounded fast drain before closing SSE/MCP/error streams so HTTP/1.1 Keep-Alive connections return cleanly to the pool.
  - Added opt-in explicit proxy (`BENCH_USE_ENV_PROXY=true`) and custom CA (`SSL_CERT_FILE`) support with strict proxy URL validation, plus faster IPv4-first / bounded-per-IP connect ordering in `_PinnedNetworkBackend` to prevent IPv6 blackholes from exhausting TTFT timeouts.
  - Improved real LLM/MCP diagnostics: strip `max_tokens` when `extra_body` specifies `max_completion_tokens`, expose `include_usage`/`extra_body`/`headers` (case-insensitive dedup + `mcp-session-id` strip), capture mid-stream OpenAI `data: {"error": ...}`, validate HTTP 200 `Content-Type`, surface sanitized error summaries & `Retry-After`, and track `token_count_source` (`usage` vs `chunk_estimate`).
  - Improved native `CapacitySearch` and `benchmarks/run_ai_benchmark.py`: fail fast on missing `api_key_env`, expose `step_duration_seconds`, prioritize `tokens_per_sec` with TTFT P95 stopping, fail non-zero when `llm-sse`/`demo` error rate exceeds 1.0%, and add `--header` / `--no-include-usage` / `--extra-body-json`.
- **White-Box Memory FTS5 CJK, FactValidator, Console, GoalRuntime & IM (PR #30)**:
  - Extended `MetricClaimExtractor` / `FactValidator` for Markdown emphasis (`**P95**: **1.2** s`), TTFT P95 variants (`TTFT_P95`, `TTFT (P95)`, `首字延迟(TTFT) P95`), stream disconnect rate (`断流率`), `ms/tok`, comma-formatted integers (`1,250`), and value-first phrasing (`0.2% error rate`, `84.5 TPS`) while preserving Markdown comparison table column subjects.
  - Migrated `experience.py` `lessons_fts` to SQLite FTS5 `tokenize='trigram'` with automatic legacy `unicode61` rebuild and short-token substring fallback; stabilized `provenance.snapshot_scope()` hashing to exclude volatile `git`/`callback`/`purpose` fields.
  - Hardened read-only console (`console_routes.py`, `deploy/console/public/app.js`), IM finding formatting (`im_channels.py`, `watchdog_agent.py`), `GoalRuntime` lease re-verification after `_drain_pending_alerts`, and `post_run.record_hypotheses` preservation of external hypotheses.
- **Deployment DX, Demo Cleanup & Docs Sync**:
  - Updated `docker-compose.yml` to pass through `BENCH_LLM_API_KEY`, `BENCH_MCP_TOKEN`, `BENCH_USE_ENV_PROXY` and mount optional `.env.bench`.
  - Fixed `docs/launch/demo_90s_runner.py` to pass the real `snapshot.workload.json` path (eliminating the `demo-llm-sse.jmx` warning).
  - Added cross-platform `scripts/init_env.py` and synchronized `SKILL.md`, `README.md`, `README.zh-CN.md`, `benchmarks/README.md`, `docs/guides/*`, and `docs/launch/launch-posts-*.md`.

## [2.1.0] - 2026-12-08

White-box memory refactoring, headless MCP operational visibility, and security hardening (PRs #22–#27).

- Added white-box memory MCP tools (`recall_project_memory`, `list_hypotheses`, `list_experiences`, `get_memory_overview`, `propose_hypothesis`, `decide_hypothesis`, `save_experience`) and headless ops tools (`list_approval_tickets`, `get_approval_ticket_status`, `list_executions`, `list_capacity_searches`, `cancel_capacity_search`).
- Migrated experience storage to SQLite + FTS5 and hardened `GoalRuntime`, `OriginGuardMiddleware`, and read-only console endpoints.

## [2.0.0] - 2026-12-06

Headless-First MCP architecture, native zero-Java LLM SSE & MCP Server load engines, `PolicyEvaluator` + SQLite approval tickets, `FactLedger` + `FactValidator`, 7×24 read-only `GoalRuntime`, Slack/Feishu one-way cards, and GitHub PR Performance Gate.
