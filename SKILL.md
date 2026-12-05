---
name: jmeter-ai-agent
description: Operate a self-hosted Headless JMeter AI Agent over MCP to design, validate, execute, and verify performance load tests with deterministic JTL/Prometheus evidence. Use when running load tests, capacity searches, regression checks, or analyzing JMeter performance reports.
---

# JMeter AI Agent (Headless MCP Execution Backend)

Use this skill when driving a self-hosted `jmeter-ai-agent` instance from an external assistant (OpenAI Dots, Grok Bot, Claude Code, Cursor, or CI).

## Core Operating Rules

1. **Always trial before load**: Run a low-impact smoke/trial check (`trial_run`) before launching sustained load (`execute_test` or `start_capacity_search`) on a newly generated or edited plan.
2. **Never tight-loop poll**: `execute_test` and `start_capacity_search` return immediately after queueing/starting. Wait at intervals proportional to the planned test duration (for example, 30-120 seconds for multi-minute runs) rather than polling every few seconds.
3. **Always ground reports in deterministic evidence**: After a run completes, call `get_execution_evidence` before reporting any latency percentile (P50/P95/P99), TPS, error rate, or saturation status. Never invent or extrapolate metrics.
4. **Respect `approval_required` tickets**:
   - If a tool call returns `status: "approval_required"` with a `ticket_id` and `reason`, do not bypass or alter the plan silently.
   - Surface the exact `ticket_id`, target host, concurrency/duration, and reason to the user.
   - Once the user approves the ticket via `POST /api/v1/approvals/{ticket_id}/decide` (using the privileged `APPROVAL_API_TOKEN`), retry the exact same MCP tool call with `_meta.approval_ticket_id` set to that `ticket_id`.

## Recommended Workflow

1. Inspect existing projects/plans (`resource://projects`, `resource://test-plans`) or import an OpenAPI spec / JMX plan.
2. Run `trial_run` to confirm request/response extraction and assertions succeed.
3. Start `execute_test` or `start_capacity_search`.
4. Check execution status periodically until terminal state (`completed` / `failed` / `cancelled`).
5. Call `get_execution_evidence` and summarize verified metrics, baseline regressions, and any load-generator saturation flags.
