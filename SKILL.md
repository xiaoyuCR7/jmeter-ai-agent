---
name: jmeter-ai-agent
description: Operate a self-hosted Headless JMeter AI Agent over MCP to design, validate, execute, and verify performance load tests with deterministic JTL/Prometheus evidence. Use when running load tests, capacity searches, regression checks, or analyzing JMeter performance reports.
---

# JMeter AI Agent (Headless MCP Execution Backend)

Use this skill when driving a self-hosted `jmeter-ai-agent` instance from an external assistant (OpenAI Dots, Grok Bot, Claude Code, Cursor, or CI).

## Core Operating Rules

1. **Always validate and run a separate bounded smoke plan before sustained load**:
   - `execute_test` only accepts `jmx_path` and has **no concurrency or duration override parameters**.
   - Before launching a high-concurrency or long-duration load test (or capacity search), create or select a **separate, bounded low-concurrency, short-duration smoke-test `.jmx`** (keep the full load `.jmx` unchanged).
   - Run `validate_jmx` on the plan, then execute the bounded smoke `.jmx` via `execute_test` to verify connectivity and assertions.
   - Note the verification boundary: `validate_jmx` only checks XML structure and JMeter loadability, and a smoke `execute_test` run only checks endpoint reachability and whether assertions pass. **Neither echoes extracted variable values**—do not treat them as proof that extractors succeeded unless downstream requests or assertions explicitly depend on those extracted variables.
2. **Never tight-loop poll**: `execute_test` and `start_capacity_search` return immediately after queueing/starting. Wait at intervals proportional to the planned test duration (for example, 30-120 seconds for multi-minute runs) rather than polling every few seconds.
3. **Always ground reports in deterministic evidence (and handle JTL parse lag)**:
   - After a run completes, call `get_execution_evidence` before reporting any latency percentile (P50/P95/P99), TPS, error rate, or saturation status. Never invent or extrapolate metrics.
   - The backend may mark an execution `completed` slightly before finishing JTL report parsing. If `get_execution_evidence` returns `"Execution has no usable parsed report yet"`, inspect `report_status` in `get_execution_status` and retry with modest backoff.
   - If `report_status == "failed"` (inspect `report_error` in `get_execution_status`), treat it as a **non-retryable** report parsing failure and report the error directly to the user instead of retrying indefinitely.
4. **Respect `approval_required` tickets**:
   - When a tool call returns `isError: true` and the JSON payload contains `data.status == "approval_required"`, read `data.ticket_id` and `data.reason`. Do not bypass or silently alter the plan.
   - Surface the exact `data.ticket_id`, target host, concurrency/duration, and `data.reason` to the user.
   - Once the user approves the ticket via `POST /api/v1/approvals/{ticket_id}/decide` (using the privileged `APPROVAL_API_TOKEN`), retry the exact same MCP tool call with `_meta.approval_ticket_id` set to `data.ticket_id`.

## Recommended Workflow

1. Inspect existing projects/plans (`resource://projects`, `resource://test-plans`) or import an OpenAPI spec / JMX plan.
2. Run `validate_jmx` and execute a separate bounded low-concurrency, short-duration smoke `.jmx` via `execute_test` to verify reachability and assertions (keeping the sustained load `.jmx` untouched).
3. Launch sustained load with `execute_test`, or launch capacity exploration with `start_capacity_search`.
4. Poll status at measured intervals:
   - For `execute_test`: poll `get_execution_status` with `execution_id` until `completed`, `failed`, or `cancelled`.
   - For `start_capacity_search`: track the returned `search_id` and poll `get_capacity_search` until `finished`, `failed`, or `cancelled`, then pick the relevant step's `execution_id`.
5. Call `get_execution_evidence` with the `execution_id` (retrying briefly if `report_status` is still parsing, or failing fast if `report_status == "failed"`) and summarize verified metrics, baseline regressions, and any load-generator saturation flags.
