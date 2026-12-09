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

- Add the `perf-test` label to an in-repository Pull Request to trigger the gate automatically and post a `FactValidator`-verified Markdown performance evidence comment. Pull requests from forks do not receive `JMETER_AGENT_URL` or `JMETER_AGENT_MCP_TOKEN`, so the remote run is skipped with a notice and no evidence comment is posted (keep the `pull_request` trigger; do not switch to `pull_request_target`).
- If the plan requires human approval under `policy.yaml`, the workflow fails with an error annotation containing the `ticket_id` and resume inputs. Once an operator approves the ticket via `POST /api/v1/approvals/{ticket_id}/decide`, re-run the workflow via `workflow_dispatch` with `test_plan_id`, `approval_ticket_id`, and the original PR metadata (`pr_number`, `head_ref`, `head_sha`, `base_sha`) from that annotation.

## 2. One-Way Read-Only Team IM Cards (Slack & Feishu)

> **Security Redline**: Slack and Feishu adapters are strictly **one-way, read-only** evidence and alert push channels. They never accept inbound chat commands and never trigger load tests. All outbound webhook requests enforce `notifications.py` SSRF protection, DNS pinning, no-3xx redirects, and zero URL path/secret logging.

### Configure in `.env`

All **9 default lifecycle events** are enabled out of the box (executions, capacity searches, watch goals, and approval lifecycle):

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
  - goal.recovered
  - approval.required
  - approval.decided
```

### What Each Card Contains

- **Slack Block Kit**: Verdict header, execution/project/plan metadata, key metrics (P95, error rate, TPS, plus LLM/MCP streaming TTFT P95, Tokens/s, and stream interruption rate when present), formatted findings (never raw dict dumps), requirements summary, and sanitized first-line error summary (zero local host paths). Slack webhook cards are not signed by this adapter.
- **Feishu Interactive Card**: Color-coded header (`green` pass / `red` fail / `orange` alert), structured markdown metrics, and official Feishu Bot `timestamp` + `sign` (Base64 HMAC-SHA256 over `f"{timestamp}\n{secret}"`) whenever `FEISHU_WEBHOOK_SECRET` is configured.

## 3. 7×24 Read-Only Watch Goals (`GoalRuntime`)

`GoalRuntime` runs inside the backend lifespan (`GOAL_RUNTIME_ENABLED=true`) to sample the latest completed execution on each tick, persist watch state and pending alerts in SQLite (`watch_goals` & `goal_run_logs`), deduplicate repeated alerts via `last_seen_execution_id` and `cooldown_seconds`, and recover persisted watch state and pending alerts after process restarts (with lease-owner re-verification before committing alert drains).

### Cooldown & Recovery Rules

- Repeated ticks observing the **same** execution ID are deduplicated via `last_seen_execution_id` and never re-alert.
- Within `cooldown_seconds`, duplicate alerts for the same regression state are suppressed; however, a brand-new failing execution ID can still emit a `goal.alert` if its regression evidence warrants notification.
- When a subsequent completed execution passes all checks after an active alert, `GoalRuntime` emits `goal.recovered`.
- Because each tick inspects only the newest completed execution, teams should still run a dedicated CI/PR gate for any specific execution that must be verified individually.

> **Read-Only & Signing Contract**: `GoalRuntime` invokes only the read-only `WatchdogAgent` against completed execution evidence and **never** calls `ExecutionLifecycle.run` or starts load tests automatically. Generic webhook `goal.alert` deliveries include HMAC-SHA256 signatures only when `WEBHOOK_SECRET` is configured (receivers requiring signatures must configure `WEBHOOK_SECRET`); Feishu cards include HMAC signing only when `FEISHU_WEBHOOK_SECRET` is configured; Slack cards are unsigned.

### Create a Watch Goal via MCP

Note that `create_watch_goal` and `update_watch_goal_status` are local `write` tools; unless explicitly added to `auto_approve_tools` in `policy.yaml`, they require an approval ticket (once opted in, they do not require a target host allowlist entry). If you provide `callback_url`, its host must be listed in `WEBHOOK_ALLOWED_HOSTS` and resolve to a public IP (operators who only need Slack/Feishu IM alerts can omit `callback_url`):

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

### Inspect or Control Watch Goals & Token Tiers

- **Read-only (`MCP_API_TOKENS`)**: Inspect status via MCP (`list_watch_goals`, `get_watch_goal`) or headless read-only REST (`GET /api/v1/goals`, `GET /api/v1/goals/{id}`, `GET /api/v1/goals/{id}/runs`) — responses never echo `callback_url_internal`, returning only `callback_host` and `has_callback`.
- **Lifecycle control (`update_watch_goal_status`)**: Pause, resume, cancel, or trigger an immediate read-only check (`action`: `pause` | `resume` | `cancel` | `run_now`).
- **Three token tiers**: `MCP_API_TOKENS` calls MCP tools and read-only console routes. It cannot decide approvals and cannot call admin routes (`POST /api/v1/ai/model-configs`, `POST /api/v1/executions/{id}/analysis`, follow-up questions, `POST /api/v1/goals/{id}/run-now`). `APPROVAL_API_TOKENS` decides `POST /api/v1/approvals/{id}/decide` and is not an admin token. `ADMIN_API_TOKENS` is the admin tier and can also decide approvals. Keep the three values distinct.
- **Legacy `APPROVAL_API_TOKEN`**: When `APPROVAL_API_TOKENS` is empty, this single value can still decide approvals, including when `ADMIN_API_TOKENS` is set. It becomes an admin token only when both lists are empty. Once `APPROVAL_API_TOKENS` is non-empty, a distinct legacy value not present in that list is ignored: startup logs a warning, and presenting it returns `401` `legacy_approval_token_ignored` telling you to use `APPROVAL_API_TOKENS`. (If `scripts/init_env.py` wrote the same token to both variables, startup does not warn and the token remains valid through `APPROVAL_API_TOKENS`.)
