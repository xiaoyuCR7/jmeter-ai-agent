# Security Policy

## Supported Versions

Security fixes are applied to the active `main` branch and current `v1.x` releases. Older unmaintained commits are not supported.

| Version / Branch | Supported |
| --- | --- |
| `main` / `v1.x` | Yes |
| Older commits (`< v1.0.0`) | No |

## Reporting a Vulnerability

**Please do NOT open a public GitHub Issue for security vulnerabilities, secret leaks, or sandbox/SSRF bypasses.**

Instead, please report vulnerabilities privately through **GitHub Security Advisories**:

- Report privately at: https://github.com/xiaoyuCR7/jmeter-ai-agent/security/advisories/new

Please include as much detail as possible so we can reproduce and fix the issue quickly:
- Affected component or endpoint (e.g., `local_guard.py`, `policy.py`, `notifications.py`, `mcp_server.py`, `deploy/console/`).
- Deployment mode (`local` vs. `headless`, Docker Compose vs. bare Python) and version / commit SHA.
- Step-by-step reproduction or minimal proof-of-concept.
- Potential impact and any suggested remediation.

### Response Timeline

- **Acknowledgment**: Within **72 hours** of report receipt.
- **Triage & Fix Plan**: Best-effort status update once reproduced, with coordinated disclosure after a fix is merged to `main`.

## Security Model Overview

`jmeter-ai-agent` enforces a defense-in-depth model for headless and AI-assisted load execution:

1. **Fail-Closed Headless Authentication**: `DEPLOY_MODE=headless` requires explicit `MCP_API_TOKENS` (and rejects wildcard `ALLOWED_HOSTS=*`). MCP tokens cannot decide approvals or call admin routes. `APPROVAL_API_TOKENS` decides `POST /api/v1/approvals/{ticket_id}/decide`. Legacy `APPROVAL_API_TOKEN` still decides when that list is empty, including when `ADMIN_API_TOKENS` is set, and is ignored once the list is non-empty. Admin routes require `ADMIN_API_TOKENS` (the legacy value is an admin token only when both lists are empty).
2. **Policy-as-Code & Opt-In Auto-Approval**: `PolicyConfig.auto_approve_tools` defaults to `[]` (empty list) in code. Note that `docker-compose.yml` mounts `jmeter-agent-backend/policy.example.yaml` when `POLICY_HOST_PATH` is unset, which enables approval-free execution of six listed tools after host, budget, and script checks pass; set `POLICY_HOST_PATH` to a custom policy with `auto_approve_tools: []` if every write/execute call must pause for an approval ticket. Out-of-policy requests create request-hashed SQLite approval tickets instead of executing blindly.
3. **SSRF & Secret Hygiene**: Dynamic `callback_url` webhooks and Slack/Feishu IM adapters reject private and cloud-metadata IP ranges (unless `WEBHOOK_ALLOW_PRIVATE_IPS` is enabled) and use DNS pinning; operator-configured global `WEBHOOK_URL` skips destination IP validation and DNS pinning; native streaming targets reject cloud-metadata IPs while permitting private staging IPs. All outbound requests disable 3xx redirects (`follow_redirects=False`). Benchmark credentials use `BENCH_*` environment variable names (`allowed_api_key_envs`) and remain in memory only.
4. **Hardened Read-Only Console (`--profile ui`)**: Pure static frontend with strict CSP (`script-src 'self'`), zero `innerHTML` sinks, zero browser token persistence (`localStorage`/`sessionStorage`/cookies), and an allowlist-only non-root Nginx reverse proxy.
