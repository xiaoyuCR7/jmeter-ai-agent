# Team IM Notifications, GitHub PR Gate & 7×24 Read-Only Watch Goals

Wire `jmeter-ai-agent` into your team's delivery loop with three zero-friction integrations:

1. **GitHub PR Performance Gate** (`.github/workflows/perf-pr-gate.yml`)
2. **One-Way Read-Only Team IM Cards** (Slack Block Kit & Feishu Interactive Card)
3. **7×24 Read-Only Continuous Watch Goals** (`GoalRuntime`)

## 1. GitHub PR Performance Gate

The repository ships with a ready-to-use workflow at `.github/workflows/perf-pr-gate.yml`.

### Repository Secrets & Variables

Configure these in **GitHub Settings → Secrets and variables → Actions**:

- `secrets.JMETER_AGENT_URL`: Explicit `https://` origin of your headless `jmeter-ai-agent` (non-HTTPS URLs are rejected before sending credentials).
- `secrets.JMETER_AGENT_MCP_TOKEN`: A Bearer token from `MCP_API_TOKENS`.
- `vars.JMETER_PERF_PLAN_ID`: Default registered test plan ID to run on PRs labeled `perf-test`.

### Triggering & Resuming Approved Runs

- Add the `perf-test` label to any Pull Request to trigger the gate automatically and post a `FactValidator`-verified Markdown performance evidence comment.
- If the plan requires human approval under `policy.yaml`, the workflow posts the `ticket_id`. Once an operator approves the ticket via `POST /api/v1/approvals/{ticket_id}/decide` (or the `--profile ui` console), re-run the workflow via `workflow_dispatch` with `approval_ticket_id` and the original PR metadata (`pr_number`, `head_ref`, `head_sha`, `base_sha`).

## 2. One-Way Read-Only Team IM Cards (Slack & Feishu)

> **Security Redline**: Slack and Feishu adapters are strictly **one-way, read-only** evidence and alert push channels. They never accept inbound chat commands and never trigger load tests. All outbound webhook requests enforce `notifications.py` SSRF protection, DNS pinning, no-3xx redirects, and zero URL path/secret logging.

### Configure in `.env`

```yaml
# Reference IM settings (translate to KEY=VALUE in .env)
SLACK_WEBHOOK_URL: "https://hooks.slack.com/services/T00000000/B00000000/REPLACE_ME"
FEISHU_WEBHOOK_URL: "https://open.feishu.cn/open-apis/bot/v2/hook/REPLACE_ME"
FEISHU_WEBHOOK_SECRET: "<OPTIONAL_FEISHU_HMAC_SIGNING_SECRET>"
IM_NOTIFY_EVENTS:
  - test.completed
  - test.failed
  - test.cancelled
  - capacity.completed
  - capacity.failed
  - goal.alert
```

### What Each Card Contains

- **Slack Block Kit**: Verdict header, execution/project/plan metadata, key metrics (P95, error rate, TPS, plus LLM/MCP streaming TTFT P95, Tokens/s, and stream interruption rate when present), requirements summary, and sanitized first-line error summary (zero local host paths).
- **Feishu Interactive Card**: Color-coded header (`green` pass / `red` fail / `orange` alert), structured markdown metrics, and official Feishu Bot `timestamp` + `sign` (Base64 HMAC-SHA256 over `f"{timestamp}\n{secret}"`) whenever `FEISHU_WEBHOOK_SECRET` is configured.

## 3. 7×24 Read-Only Watch Goals (`GoalRuntime`)

`GoalRuntime` runs inside the backend lifespan (`GOAL_RUNTIME_ENABLED=true`) to watch newly completed executions for regressions, persist checkpoints and run logs in SQLite (`watch_goals` & `goal_run_logs`), deduplicate by `last_seen_execution_id` watermark, suppress alert storms with cooldown windows, and recover cleanly after process restarts.

> **Read-Only Guarantee**: `GoalRuntime` invokes only the read-only `WatchdogAgent` against completed execution evidence and emits signed `goal.alert` webhooks / IM cards. It **never** calls `ExecutionLifecycle.run` and never starts load tests automatically.

### Create a Watch Goal via MCP

Note that `create_watch_goal` and `update_watch_goal_status` are `write` tools; unless explicitly added to `auto_approve_tools` in `policy.yaml`, they require an approval ticket:

```json
{
  "name": "create_watch_goal",
  "arguments": {
    "name": "Checkout P95 Regression Watch",
    "project_id": "checkout-service",
    "test_plan_id": "checkout-load-500",
    "interval_seconds": 300,
    "cooldown_seconds": 1800,
    "callback_url": "https://callbacks.assistant.example.com/goal-alerts"
  }
}
```

### Inspect or Control Watch Goals

- Read status via MCP (`list_watch_goals`, `get_watch_goal`) or headless read-only REST (`GET /api/v1/goals`, `GET /api/v1/goals/{id}`, `GET /api/v1/goals/{id}/runs`) — responses never echo `callback_url_internal`, returning only `callback_host` and `has_callback`.
- Pause, resume, cancel, or trigger an immediate read-only check with `update_watch_goal_status` (`action`: `pause` | `resume` | `cancel` | `run_now`).
