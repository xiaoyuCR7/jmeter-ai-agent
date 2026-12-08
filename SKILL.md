---
name: jmeter-ai-agent
description: Operate a self-hosted Headless JMeter AI Agent over MCP to design, validate, execute, monitor, and verify JMeter, LLM SSE streaming, and MCP Server load tests with deterministic JTL/Prometheus evidence.
---

# JMeter AI Agent (Headless MCP Execution Backend)

Use this skill when driving a self-hosted `jmeter-ai-agent` instance from an external assistant (OpenAI Dots, Grok Bot, Claude Code, Cursor, or CI).

## Core Operating Rules

1. **Always validate and trial-run (1 user, 1 iteration) before sustained load**:
   - Prefer `trial_run_plan(plan_id)` as the default preflight check before launching sustained load (`execute_test`) or capacity exploration (`start_capacity_search`). `trial_run_plan` executes a 1-user, 1-iteration copy under the project's active environment (with timers/schedules disabled), returns masked request/response samples and assertion outcomes, and leaves the saved `.jmx` and run history untouched.
   - If you are working with a raw `.jmx` path without a saved `plan_id` (or need a multi-iteration smoke check), prepare a **separate, bounded low-concurrency, short-duration smoke-test `.jmx`** (leaving the sustained-load `.jmx` unchanged), run `validate_jmx`, execute it via `execute_test`, and verify `get_execution_evidence` before starting sustained load.
   - Do not start sustained load if `trial_run_plan` or the bounded smoke run fails.
2. **Never tight-loop poll**: `execute_test`, `start_capacity_search`, `run_llm_benchmark`, and `run_mcp_benchmark` return immediately after queueing/starting. Wait at intervals proportional to the planned test duration (for example, 30-120 seconds for multi-minute runs) rather than polling every few seconds.
3. **Always ground reports in deterministic evidence and verify numeric claims**:
   - After a run completes, call `get_execution_evidence` before reporting any latency percentile (P50/P95/P99), TTFT/TPOT, Tokens/s, stream interruption rate, TPS, error rate, or saturation status. Never invent or extrapolate metrics.
   - Before delivering a performance report or PR summary, call `verify_report_claims(execution_id, report_text)` to mathematically verify every numeric claim against the execution's `FactSheet`. If `valid` is `false`, correct every item in `mismatches` before replying.
   - Check `report_status` in `get_execution_status` when handling `"Execution has no usable parsed report yet"`:
     - **`pending` or `running`**: JTL parsing is still in progress; retry `get_execution_evidence` with modest backoff.
     - **`completed`**: Parsing has already finished with no usable samples; **stop retrying** and report the completed empty result separately.
     - **`failed`**: Do not assume all metrics are lost—still attempt `get_execution_evidence` once to preserve and summarize any usable parsed metrics, and separately report `report_error` (which may reflect a post-run analysis failure rather than a parsing failure) without retrying.
4. **Respect `approval_required` tickets (and reconcile lost responses)**:
   - When a tool call returns `isError: true` and the JSON payload contains `data.status == "approval_required"`, read `data.ticket_id` and `data.reason`. Do not bypass or silently alter the plan.
   - Surface the exact `data.ticket_id`, target host, concurrency/duration, and `data.reason` to the user.
   - Once the user approves the ticket via `POST /api/v1/approvals/{ticket_id}/decide` (using the privileged `APPROVAL_API_TOKENS` / `APPROVAL_API_TOKEN`), retry the exact same MCP tool call passing `approval_ticket_id` in tool `arguments` (or `_meta.approval_ticket_id`) set to `data.ticket_id`.
   - Because the backend atomically consumes the ticket before launching the background run, if the retried call times out or its response is lost, **check existing executions (e.g., `resource://executions` or recent execution status) before requesting a new approval ticket** so an unacknowledged run is not duplicated.

## Recommended Workflow

1. Inspect existing projects/plans (`resource://projects`, `resource://test-plans`) or import an OpenAPI spec / JMX plan.
2. Run `validate_jmx` and `trial_run_plan(plan_id)` to verify endpoint reachability, authentication, extractors, and assertions with 1 user / 1 iteration without polluting run history.
3. Only after `trial_run_plan` passes, launch sustained load with `execute_test`, or launch capacity exploration with `start_capacity_search`.
4. Poll status at measured intervals:
   - For `execute_test`, `run_llm_benchmark`, or `run_mcp_benchmark`: poll `get_execution_status` with `execution_id` until `completed`, `failed`, or `cancelled`.
   - For `start_capacity_search`: track the returned `search_id` and poll `get_capacity_search` until `finished`, `failed`, or `cancelled`, then pick the relevant step's `execution_id`.
5. Call `get_execution_evidence` with the `execution_id` (retrying only while `report_status` is `pending` or `running`, stopping on `completed` empty results, and attempting evidence retrieval plus surfacing `report_error` on `failed`), draft your findings, and run `verify_report_claims(execution_id, report_text)` before presenting final numbers.

## Native LLM Streaming & MCP Server Benchmarks (Zero-Java)

- **LLM Streaming (`run_llm_benchmark`)**: Load-test OpenAI-compatible (`/v1/chat/completions`) or Anthropic-compatible (`/v1/messages`) SSE endpoints without Java/JMeter, measuring deterministic TTFT, TPOT, Tokens/s, and stream interruption rate.
  - Prefer passing `api_key_env` (an environment variable name) instead of raw `api_key`; runtime credentials stay in memory only and are never written to disk or approval tickets.
- **MCP Server Discovery & Load Testing (`inspect_mcp_server`, `generate_mcp_test_plan`, `run_mcp_benchmark`)**:
  - Call `inspect_mcp_server(target_url)` first to safely discover `tools/list` schemas under `policy.yaml` host-whitelist and SSRF enforcement. Select only safe read-only tools for load testing.
  - Use `generate_mcp_test_plan` when you only want to produce a zero-Groovy standard JMeter 5.6.3 `.jmx` plan for GUI inspection or later review without starting load.
  - Use `run_mcp_benchmark(target_url, tool_calls, ...)` to start load execution: `engine="async_stream"` (default zero-Java) tests `reuse_session` or `new_session_per_request` concurrency and catches HTTP 200 JSON-RPC / `isError` failures; `engine="jmeter"` generates the `.jmx` plan and immediately submits it for JMeter load execution.

## Read-Only Continuous Watch Goals (GoalRuntime)

- Use `list_watch_goals`, `get_watch_goal`, `create_watch_goal`, and `update_watch_goal_status` (`pause` / `resume` / `cancel` / `run_now`) to configure periodic, SQLite-persisted read-only regression watches on a project or test plan.
- **White-Box Memory Loop (Headless Zero-LLM-Key)**:
  - Before analyzing any execution, call `recall_project_memory(execution_id=...)` (or `project_id=...`, with optional error/symptom `query`) to retrieve deterministic historical facts, open/decided hypotheses, and FTS5-matched team experiences.
  - When forming a new bottleneck or root-cause insight, call `propose_hypothesis(execution_id=..., category=..., statement=..., prediction=...)` — hypotheses are strictly stored as `untested` and automatically evaluated against comparable future runs.
  - Before running a verification test, call `list_hypotheses(project_id=..., status="untested")` to obtain the exact `hypothesis_id`, then pass it to `start_verification_run(hypothesis_id=...)`.
  - Use `list_experiences`, `get_memory_overview`, `decide_hypothesis`, and `save_experience` (under policy/approval guardrails) to keep team knowledge auditable and current.
  - Use `list_approval_tickets`, `get_approval_ticket_status`, `list_executions`, `list_capacity_searches`, and `cancel_capacity_search` for headless operational visibility and capacity-search control.
- `GoalRuntime` is strictly **read-only**: it runs `WatchdogAgent` against newly completed executions, deduplicates by execution watermark, resumes cleanly after process restarts, and emits signed `goal.alert` webhooks—it **never** auto-triggers load tests.
