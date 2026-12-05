---
name: jmeter-ai-agent
description: Operate a self-hosted Headless JMeter AI Agent over MCP to design, validate, execute, and verify performance load tests with deterministic JTL/Prometheus evidence. Use when running load tests, capacity searches, regression checks, or analyzing JMeter performance reports.
---

# JMeter AI Agent (Headless MCP Execution Backend)

Use this skill when driving a self-hosted `jmeter-ai-agent` instance from an external assistant (OpenAI Dots, Grok Bot, Claude Code, Cursor, or CI).

## Core Operating Rules

1. **Always validate, run, and verify a separate bounded smoke plan before sustained load**:
   - `execute_test` only accepts `jmx_path` and has **no concurrency or duration override parameters**.
   - Before launching a high-concurrency or long-duration load test (or capacity search), prepare a **separate, bounded low-concurrency, short-duration smoke-test `.jmx`** that preserves the sustained plan's endpoints, assertions, and scenario while changing only load settings (keep the full sustained-load `.jmx` unchanged).
   - Run `validate_jmx` on the bounded smoke plan, execute it via `execute_test`, **poll `get_execution_status` until it completes, and verify its outcome (`get_execution_evidence`) before starting sustained load**. Do not start sustained load if the smoke run fails or does not complete successfully.
   - Note the verification boundary: `validate_jmx` only checks XML structure and JMeter loadability, and a smoke `execute_test` run only checks endpoint reachability and whether assertions pass. **Neither echoes extracted variable values**—do not treat them as proof that extractors succeeded unless downstream requests or assertions explicitly depend on those extracted variables.
2. **Never tight-loop poll**: `execute_test` and `start_capacity_search` return immediately after queueing/starting. Wait at intervals proportional to the planned test duration (for example, 30-120 seconds for multi-minute runs) rather than polling every few seconds.
3. **Always ground reports in deterministic evidence (and handle report status accurately)**:
   - After a run completes, call `get_execution_evidence` before reporting any latency percentile (P50/P95/P99), TPS, error rate, or saturation status. Never invent or extrapolate metrics.
   - Check `report_status` in `get_execution_status` when handling `"Execution has no usable parsed report yet"`:
     - **`pending` or `running`**: JTL parsing is still in progress; retry `get_execution_evidence` with modest backoff.
     - **`completed`**: Parsing has already finished with no usable samples; **stop retrying** and report the completed empty result separately.
     - **`failed`**: Do not assume all metrics are lost—still attempt `get_execution_evidence` once to preserve and summarize any usable parsed metrics, and separately report `report_error` (which may reflect a post-run analysis failure rather than a parsing failure) without retrying.
4. **Respect `approval_required` tickets (and reconcile lost responses)**:
   - When a tool call returns `isError: true` and the JSON payload contains `data.status == "approval_required"`, read `data.ticket_id` and `data.reason`. Do not bypass or silently alter the plan.
   - Surface the exact `data.ticket_id`, target host, concurrency/duration, and `data.reason` to the user.
   - Once the user approves the ticket via `POST /api/v1/approvals/{ticket_id}/decide` (using the privileged `APPROVAL_API_TOKEN`), retry the exact same MCP tool call with `_meta.approval_ticket_id` set to `data.ticket_id`.
   - Because the backend atomically consumes the ticket before launching the background run, if the retried call times out or its response is lost, **check existing executions (e.g., `resource://executions` or recent execution status) before requesting a new approval ticket** so an unacknowledged run is not duplicated.

## Recommended Workflow

1. Inspect existing projects/plans (`resource://projects`, `resource://test-plans`) or import an OpenAPI spec / JMX plan.
2. Prepare a separate bounded smoke `.jmx` matching the sustained scenario's endpoints and assertions (changing only concurrency/duration, leaving the sustained-load `.jmx` unchanged), run `validate_jmx`, execute it via `execute_test`, and poll `get_execution_status` / verify `get_execution_evidence` until the smoke run completes successfully.
3. Only after the smoke run passes, launch sustained load with `execute_test`, or launch capacity exploration with `start_capacity_search`.
4. Poll status at measured intervals:
   - For `execute_test`: poll `get_execution_status` with `execution_id` until `completed`, `failed`, or `cancelled`.
   - For `start_capacity_search`: track the returned `search_id` and poll `get_capacity_search` until `finished`, `failed`, or `cancelled`, then pick the relevant step's `execution_id`.
5. Call `get_execution_evidence` with the `execution_id` (retrying only while `report_status` is `pending` or `running`, stopping on `completed` empty results, and attempting evidence retrieval plus surfacing `report_error` on `failed`) and summarize verified metrics, baseline regressions, and any load-generator saturation flags.
