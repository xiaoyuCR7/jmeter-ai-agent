"""Read-only team IM notification adapters (Slack Block Kit + Feishu/Lark Interactive Card).

One-way evidence & alert delivery only: these adapters NEVER receive chat commands
and NEVER trigger load tests. All outbound deliveries reuse the SSRF / DNS-pinning /
no-redirect / retry pipeline in ``app.services.notifications``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
import time
from typing import Any, Optional, Protocol
from urllib.parse import urlsplit

from app.core.config import settings

KNOWN_IM_EVENTS = frozenset(
    {
        "test.started",
        "test.completed",
        "test.failed",
        "test.cancelled",
        "analysis.completed",
        "capacity.completed",
        "capacity.failed",
        "capacity.cancelled",
        "goal.alert",
        "goal.recovered",
        "goal.heartbeat",
        "goal.completed",
        "goal.failed",
        "approval.required",
        "approval.decided",
    }
)

# Feishu rate-limit error codes that are safe to retry with backoff.
FEISHU_RETRYABLE_CODES = frozenset({9499, 11232, 99991400})

_CTRL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LOCAL_PATH = re.compile(
    r'(?<!\w)[A-Za-z]:[\\/][^\s\'"<>|]*|(?<![\w.:/])/(?:[^\s/\'"<>|]+/)+[^\s/\'"<>|]*'
)
_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)


def _strip_url_secrets(text: str) -> str:
    """Replace full URLs in free text with ``scheme://host[:port]`` (no path/query/userinfo)."""

    def _repl(match: re.Match[str]) -> str:
        raw = match.group(0)
        try:
            parts = urlsplit(raw)
        except ValueError:
            return "[redacted-url]"
        if not parts.scheme or not parts.hostname:
            return "[redacted-url]"
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        try:
            port = parts.port
        except ValueError:
            port = None
        netloc = f"{host}:{port}" if port is not None else host
        return f"{parts.scheme.lower()}://{netloc}"

    return _URL_RE.sub(_repl, text)


def sanitize_im_text(text: Any, *, limit: int = 300) -> str:
    """Strip control characters, local host paths, and URL path/query tokens."""
    if text is None:
        return ""
    cleaned = _CTRL_CHARS.sub(" ", str(text))
    cleaned = _strip_url_secrets(cleaned)
    cleaned = _LOCAL_PATH.sub(
        lambda m: re.split(r"[\\/]", m.group(0).rstrip("\\/"))[-1],
        cleaned,
    )
    cleaned = " ".join(cleaned.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)] + "…"


def _fmt_num(val: Any, unit: str = "") -> str:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return "N/A"
    if isinstance(val, float):
        if not math.isfinite(val):
            return "N/A"
        rendered = f"{val:.2f}".rstrip("0").rstrip(".")
    else:
        rendered = str(val)
    return f"{rendered}{unit}"


def _format_finding(finding: Any, *, limit: int = 160) -> str:
    """Format a structured Watchdog regression finding dict without raw Python repr."""
    if not isinstance(finding, dict):
        return sanitize_im_text(finding, limit=limit)
    kind = str(finding.get("kind") or "").strip().lower()
    metric = sanitize_im_text(finding.get("metric") or "", limit=40)
    if kind == "requirement_failure":
        req_id = sanitize_im_text(finding.get("requirement_id") or "", limit=32)
        txn = sanitize_im_text(finding.get("transaction") or "", limit=40)
        op = sanitize_im_text(finding.get("operator") or "", limit=8)
        actual = _fmt_num(finding.get("actual")) if isinstance(finding.get("actual"), (int, float)) else sanitize_im_text(finding.get("actual"), limit=24)
        expected = _fmt_num(finding.get("expected")) if isinstance(finding.get("expected"), (int, float)) else sanitize_im_text(finding.get("expected"), limit=24)
        scope = f"[{txn}] " if txn else ""
        prefix = f"Req {req_id} " if req_id else "Req "
        return sanitize_im_text(f"{prefix}{scope}{metric} actual={actual} vs {op} {expected}", limit=limit)
    if kind in ("baseline_overall_regression", "baseline_transaction_regression"):
        label = sanitize_im_text(finding.get("label") or "", limit=40)
        base_val = _fmt_num(finding.get("baseline")) if isinstance(finding.get("baseline"), (int, float)) else sanitize_im_text(finding.get("baseline"), limit=24)
        tgt_val = _fmt_num(finding.get("target")) if isinstance(finding.get("target"), (int, float)) else sanitize_im_text(finding.get("target"), limit=24)
        delta_pct = finding.get("delta_pct")
        if isinstance(delta_pct, bool) or not isinstance(delta_pct, (int, float)):
            delta_str = ""
        elif isinstance(delta_pct, float):
            delta_str = f" ({delta_pct:+.1f}%)" if math.isfinite(delta_pct) else ""
        else:
            try:
                delta_str = f" ({delta_pct:+.1f}%)"
            except OverflowError:
                delta_str = f" ({delta_pct:+d}%)"
        scope = f"[{label}] " if label else ""
        return sanitize_im_text(f"Baseline {scope}{metric}: {base_val} -> {tgt_val}{delta_str}", limit=limit)
    # Generic structured dict fallback: compact key=value pairs instead of raw dict repr.
    parts: list[str] = []
    for key in ("kind", "metric", "label", "transaction", "actual", "expected", "baseline", "target", "delta_pct", "message", "detail"):
        val = finding.get(key)
        if val is None or val == "" or val == []:
            continue
        rendered = _fmt_num(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else sanitize_im_text(val, limit=48)
        parts.append(f"{key}={rendered}")
    if parts:
        return sanitize_im_text(", ".join(parts), limit=limit)
    return sanitize_im_text(
        ", ".join(f"{k}={sanitize_im_text(v, limit=32)}" for k, v in list(finding.items())[:5] if v is not None),
        limit=limit,
    )


def compute_feishu_signature(timestamp: str, secret: str) -> str:
    """Official Feishu/Lark custom bot HMAC-SHA256 signature.

    ``string_to_sign = f"{timestamp}\\n{secret}"`` is used as the HMAC key with an
    empty message body, then Base64-encoded.
    """
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def _status_meta(event: str, payload: dict[str, Any]) -> tuple[str, str, str]:
    """Return ``(badge, label, feishu_template_color)`` for an event payload."""
    if event == "approval.required":
        return "🔐 APPROVAL REQUIRED", "Manual Approval Needed", "orange"
    if event == "approval.decided":
        if str(payload.get("status") or "").lower() == "approved":
            return "✅ APPROVED", "Approval Granted", "green"
        return "⛔ REJECTED", "Approval Rejected", "red"
    if event == "goal.recovered":
        return "✅ RECOVERED", "Performance Recovered", "green"
    if event == "goal.alert":
        return "⚠️ ALERT", "Read-Only Watchdog Alert", "orange"
    if event in ("test.cancelled", "capacity.cancelled"):
        return "⚠️ CANCELLED", "Run Cancelled", "orange"
    req = payload.get("requirements") if isinstance(payload.get("requirements"), dict) else {}
    verdict = str(req.get("verdict") or "").lower()
    gate = str(payload.get("gate_status") or "").lower()
    if event in ("test.failed", "capacity.failed", "goal.failed") or verdict == "fail" or gate in ("fail", "error"):
        return "❌ FAIL", "Performance Check Failed", "red"
    if verdict == "pass" or gate == "pass":
        return "✅ PASS", "Performance Check Passed", "green"
    return "ℹ️ COMPLETED", "Execution Completed", "blue"


def _extract_metrics_pairs(event: str, payload: dict[str, Any]) -> list[tuple[str, str]]:
    """Build compact key-value metric pairs shared by Slack and Feishu cards."""
    pairs: list[tuple[str, str]] = []
    if event.startswith("approval."):
        if payload.get("ticket_id"):
            pairs.append(("Ticket ID", sanitize_im_text(payload["ticket_id"], limit=64)))
        if payload.get("tool_name"):
            pairs.append(("Tool", sanitize_im_text(payload["tool_name"], limit=80)))
        if payload.get("status"):
            pairs.append(("Status", sanitize_im_text(payload["status"], limit=40).upper()))
        if payload.get("project"):
            pairs.append(("Project", sanitize_im_text(payload["project"], limit=80)))
        if payload.get("source"):
            pairs.append(("Source", sanitize_im_text(payload["source"], limit=40)))
        if payload.get("reason"):
            pairs.append(("Reason", sanitize_im_text(payload["reason"], limit=160)))
        if payload.get("expires_at"):
            pairs.append(("Expires At", sanitize_im_text(payload["expires_at"], limit=40)))
        return pairs

    if event.startswith("capacity."):
        pairs.append(("Status", sanitize_im_text(payload.get("status") or event, limit=40)))
        if payload.get("capacity_threads") is not None:
            pairs.append(("Capacity Threads", str(payload["capacity_threads"])))
        if payload.get("capacity_throughput") is not None:
            pairs.append(("Capacity TPS", _fmt_num(payload["capacity_throughput"])))
        if payload.get("steps_count") is not None:
            pairs.append(("Steps", str(payload["steps_count"])))
        return pairs

    if event.startswith("goal."):
        goal_name = sanitize_im_text(payload.get("goal_name") or payload.get("goal_id") or "watch-goal", limit=80)
        pairs.append(("Watch Goal", goal_name))
        if payload.get("gate_status"):
            pairs.append(("Gate Status", sanitize_im_text(payload["gate_status"], limit=30).upper()))
        sm = payload.get("summary_metrics") if isinstance(payload.get("summary_metrics"), dict) else {}
        if sm.get("p95_response_time") is not None:
            pairs.append(("P95", _fmt_num(sm.get("p95_response_time"), "ms")))
        if sm.get("error_rate") is not None:
            pairs.append(("Error Rate", _fmt_num(sm.get("error_rate"), "%")))
        if sm.get("throughput") is not None:
            pairs.append(("TPS", _fmt_num(sm.get("throughput"))))
        if sm.get("ttft_p95_ms") is not None:
            pairs.append(("TTFT P95", _fmt_num(sm.get("ttft_p95_ms"), "ms")))
        if sm.get("tokens_per_sec") is not None:
            pairs.append(("Tokens/s", _fmt_num(sm.get("tokens_per_sec"), " tok/s")))
        return pairs

    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    req = payload.get("requirements") if isinstance(payload.get("requirements"), dict) else {}
    if summary:
        pairs.append(("P95", _fmt_num(summary.get("p95_response_time"), "ms")))
        pairs.append(("Error Rate", _fmt_num(summary.get("error_rate"), "%")))
        pairs.append(("TPS", _fmt_num(summary.get("throughput"))))
    if req and req.get("verdict"):
        verdict_txt = f"{str(req['verdict']).upper()} ({req.get('passed', 0)}/{req.get('failed', 0)} fail)"
        pairs.append(("Requirements", sanitize_im_text(verdict_txt, limit=60)))

    sm = summary.get("streaming_metrics") if isinstance(summary.get("streaming_metrics"), dict) else None
    if sm:
        if sm.get("ttft_p95_ms") is not None:
            pairs.append(("TTFT P95", _fmt_num(sm.get("ttft_p95_ms"), "ms")))
        if sm.get("tpot_avg_ms") is not None:
            pairs.append(("TPOT Avg", _fmt_num(sm.get("tpot_avg_ms"), "ms")))
        if sm.get("tokens_per_sec") is not None:
            pairs.append(("Tokens/s", _fmt_num(sm.get("tokens_per_sec"), " tok/s")))
        if sm.get("stream_interruption_rate") is not None:
            pairs.append(("Stream Interruption", _fmt_num(sm.get("stream_interruption_rate"), "%")))
    return pairs


def _extract_suspect_commits(payload: dict[str, Any]) -> list[str]:
    """Return compact commit lines (short SHA + title only, never diff/code)."""
    commits_raw: list[Any] = []
    if isinstance(payload.get("suspect_commits"), list):
        commits_raw.extend(payload["suspect_commits"])
    git_ctx = payload.get("git_context")
    if isinstance(git_ctx, dict) and isinstance(git_ctx.get("commits"), list):
        commits_raw.extend(git_ctx["commits"])

    lines: list[str] = []
    seen: set[str] = set()
    for item in commits_raw:
        if len(lines) >= 3:
            break
        if isinstance(item, dict):
            sha = sanitize_im_text(
                item.get("git_sha") or item.get("sha") or item.get("commit") or "",
                limit=12,
            )[:8]
            title = sanitize_im_text(
                item.get("commit_message") or item.get("title") or item.get("subject") or item.get("message") or "",
                limit=100,
            )
            entry = f"`{sha}` {title}".strip() if sha else title
        else:
            entry = sanitize_im_text(item, limit=110)
        if entry and entry not in seen:
            seen.add(entry)
            lines.append(entry)
    return lines


def _card_title(event: str, payload: dict[str, Any], badge: str) -> str:
    plan_name = sanitize_im_text(
        payload.get("test_plan_name")
        or payload.get("goal_name")
        or payload.get("tool_name")
        or payload.get("project_id")
        or payload.get("project")
        or "jmeter-ai-agent",
        limit=70,
    )
    return sanitize_im_text(f"{badge} | {event} — {plan_name}", limit=140)


def _footer_text(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    if payload.get("project_id"):
        parts.append(f"project={sanitize_im_text(payload['project_id'], limit=40)}")
    if payload.get("execution_id"):
        parts.append(f"exec={sanitize_im_text(payload['execution_id'], limit=40)}")
    if payload.get("goal_id"):
        parts.append(f"goal={sanitize_im_text(payload['goal_id'], limit=40)}")
    if payload.get("search_id"):
        parts.append(f"search={sanitize_im_text(payload['search_id'], limit=40)}")
    if payload.get("ticket_id"):
        parts.append(f"ticket={sanitize_im_text(payload['ticket_id'], limit=40)}")
    if payload.get("delivery_id"):
        parts.append(f"delivery={sanitize_im_text(payload['delivery_id'], limit=32)}")
    return " | ".join(parts) or "jmeter-ai-agent"


class IMChannelAdapter(Protocol):
    name: str
    destination_key: str

    def is_configured(self) -> bool: ...

    def target_url(self) -> Optional[str]: ...

    def build_body(self, event: str, payload: dict[str, Any]) -> dict[str, Any]: ...

    def check_response(self, status_code: int, body_text: str) -> tuple[bool, str]: ...

    def is_retryable_response(self, status_code: int, body_text: str) -> bool: ...


class SlackWebhookAdapter:
    """Slack Incoming Webhook adapter rendering Block Kit read-only evidence cards."""

    name: str = "slack"
    destination_key: str = "im:slack"

    def is_configured(self) -> bool:
        return bool(self.target_url())

    def target_url(self) -> Optional[str]:
        raw = (settings.SLACK_WEBHOOK_URL or "").strip()
        return raw or None

    def build_body(self, event: str, payload: dict[str, Any]) -> dict[str, Any]:
        badge, _label, _color = _status_meta(event, payload)
        title = _card_title(event, payload, badge)
        pairs = _extract_metrics_pairs(event, payload)
        commits = _extract_suspect_commits(payload)

        blocks: list[dict[str, Any]] = [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": title, "emoji": True},
            }
        ]

        if pairs:
            # Slack section fields support up to 10 items (2-column layout).
            fields = [
                {"type": "mrkdwn", "text": f"*{k}*\n{v}"}
                for k, v in pairs[:10]
            ]
            blocks.append({"type": "section", "fields": fields})

        if event == "approval.required":
            tid = sanitize_im_text(payload.get("ticket_id") or "", limit=64)
            blocks.append(
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": (
                            "_One-way read-only notification: decide this ticket via "
                            f"`POST /api/v1/approvals/{tid}/decide` or the Read-Only Console._"
                        ),
                    },
                }
            )
        elif event == "goal.recovered":
            narrative = sanitize_im_text(payload.get("narrative") or "", limit=280)
            rec_text = f"*Recovery Summary:* {narrative}" if narrative else "*Performance gate recovered to PASS.*"
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": rec_text}})

        if event == "goal.alert":
            narrative = sanitize_im_text(payload.get("narrative") or "", limit=280)
            findings = payload.get("regression_findings") if isinstance(payload.get("regression_findings"), list) else []
            finding_lines = [f"• {_format_finding(f, limit=160)}" for f in findings[:3] if f]
            alert_parts: list[str] = []
            if narrative:
                alert_parts.append(f"*Watchdog Summary:* {narrative}")
            if finding_lines:
                alert_parts.append("*Findings:*\n" + "\n".join(finding_lines))
            alert_parts.append(
                "_Read-only alert: GoalRuntime never auto-triggers load tests. "
                "Review evidence and submit an approved verification run manually if needed._"
            )
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(alert_parts)}})

        if commits:
            blocks.append(
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": "*Suspect Commits:*\n" + "\n".join(f"• {c}" for c in commits),
                    },
                }
            )

        err_msg = sanitize_im_text(payload.get("error") or payload.get("stop_reason") or "", limit=240)
        if err_msg:
            blocks.append(
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": f"*Detail:* `{err_msg}`"},
                }
            )

        blocks.append(
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": _footer_text(payload)}],
            }
        )

        fallback_metrics = ", ".join(f"{k}={v}" for k, v in pairs[:4])
        fallback = sanitize_im_text(f"{title} ({fallback_metrics})" if fallback_metrics else title, limit=240)
        return {"text": fallback, "blocks": blocks}

    def check_response(self, status_code: int, body_text: str) -> tuple[bool, str]:
        if not (200 <= status_code < 300):
            return False, f"HTTP {status_code}: {sanitize_im_text(body_text, limit=160)}"
        stripped = (body_text or "").strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and parsed.get("ok") is False:
                err = sanitize_im_text(parsed.get("error") or "unknown", limit=120)
                return False, f"slack error: {err}"
        return True, ""

    def is_retryable_response(self, status_code: int, body_text: str) -> bool:
        return status_code in (408, 429) or status_code >= 500


class FeishuWebhookAdapter:
    """Feishu/Lark custom bot adapter rendering Interactive Cards with official HMAC-SHA256 signing."""

    name: str = "feishu"
    destination_key: str = "im:feishu"

    def is_configured(self) -> bool:
        return bool(self.target_url())

    def target_url(self) -> Optional[str]:
        raw = (settings.FEISHU_WEBHOOK_URL or "").strip()
        return raw or None

    def build_body(self, event: str, payload: dict[str, Any]) -> dict[str, Any]:
        badge, _label, color = _status_meta(event, payload)
        title = _card_title(event, payload, badge)
        pairs = _extract_metrics_pairs(event, payload)
        commits = _extract_suspect_commits(payload)

        elements: list[dict[str, Any]] = []
        if pairs:
            md_lines = [f"**{k}**: {v}" for k, v in pairs[:10]]
            elements.append({"tag": "markdown", "content": "\n".join(md_lines)})

        if event == "approval.required":
            tid = sanitize_im_text(payload.get("ticket_id") or "", limit=64)
            elements.append(
                {
                    "tag": "markdown",
                    "content": (
                        "单向只读审批通知：请通过审批接口 "
                        f"`POST /api/v1/approvals/{tid}/decide` 或只读控制台完成人工审批，"
                        "IM 端不支持聊天直接触发压测。"
                    ),
                }
            )
        elif event == "goal.recovered":
            narrative = sanitize_im_text(payload.get("narrative") or "", limit=280)
            rec_text = f"**恢复摘要**: {narrative}" if narrative else "**性能门禁已恢复为 PASS。**"
            elements.append({"tag": "markdown", "content": rec_text})

        if event == "goal.alert":
            narrative = sanitize_im_text(payload.get("narrative") or "", limit=280)
            findings = payload.get("regression_findings") if isinstance(payload.get("regression_findings"), list) else []
            finding_lines = [f"- {_format_finding(f, limit=160)}" for f in findings[:3] if f]
            parts: list[str] = []
            if narrative:
                parts.append(f"**Watchdog 摘要**: {narrative}")
            if finding_lines:
                parts.append("**回归线索**:\n" + "\n".join(finding_lines))
            parts.append(
                "只读告警提示：GoalRuntime 绝不自动发起压测；如需复测验证，请核对证据并人工审批触发。"
            )
            elements.append({"tag": "markdown", "content": "\n".join(parts)})

        if commits:
            elements.append(
                {
                    "tag": "markdown",
                    "content": "**Suspect Commits**:\n" + "\n".join(f"- {c}" for c in commits),
                }
            )

        err_msg = sanitize_im_text(payload.get("error") or payload.get("stop_reason") or "", limit=240)
        if err_msg:
            elements.append({"tag": "markdown", "content": f"**详情**: `{err_msg}`"})

        elements.append({"tag": "markdown", "content": f"`{_footer_text(payload)}`"})

        body: dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {
                    "title": {"tag": "plain_text", "content": title},
                    "template": color,
                },
                "elements": elements,
            },
        }
        secret = (settings.FEISHU_WEBHOOK_SECRET or "").strip()
        if secret:
            ts = str(int(time.time()))
            body["timestamp"] = ts
            body["sign"] = compute_feishu_signature(ts, secret)
        return body

    def check_response(self, status_code: int, body_text: str) -> tuple[bool, str]:
        if not (200 <= status_code < 300):
            return False, f"HTTP {status_code}: {sanitize_im_text(body_text, limit=160)}"
        stripped = (body_text or "").strip()
        if not stripped:
            return True, ""
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return False, "feishu malformed or truncated JSON response"
        if not isinstance(parsed, dict):
            return False, "feishu unexpected non-object JSON response"
        code = parsed.get("code")
        if code is not None and (isinstance(code, bool) or code != 0):
            msg = sanitize_im_text(parsed.get("msg") or parsed.get("message") or "", limit=120)
            return False, f"feishu code={code}: {msg}"
        sc = parsed.get("StatusCode")
        if sc is not None and (isinstance(sc, bool) or sc != 0):
            msg = sanitize_im_text(parsed.get("StatusMessage") or "", limit=120)
            return False, f"feishu StatusCode={sc}: {msg}"
        return True, ""

    def is_retryable_response(self, status_code: int, body_text: str) -> bool:
        if status_code in (408, 429) or status_code >= 500:
            return True
        if 200 <= status_code < 300:
            stripped = (body_text or "").strip()
            if not stripped:
                return False
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return False
            if isinstance(parsed, dict):
                for key in ("code", "StatusCode"):
                    val = parsed.get(key)
                    if isinstance(val, int) and not isinstance(val, bool) and val in FEISHU_RETRYABLE_CODES:
                        return True
        return False


_ALL_ADAPTERS: tuple[IMChannelAdapter, ...] = (
    SlackWebhookAdapter(),
    FeishuWebhookAdapter(),
)


def is_im_event_enabled(event: str) -> bool:
    """Return True if ``event`` is a known event explicitly enabled in ``IM_NOTIFY_EVENTS``."""
    if event not in KNOWN_IM_EVENTS:
        return False
    configured = {
        str(ev).strip()
        for ev in (settings.IM_NOTIFY_EVENTS or [])
        if isinstance(ev, str) and str(ev).strip() in KNOWN_IM_EVENTS
    }
    return event in configured


def get_configured_adapters() -> list[IMChannelAdapter]:
    """Return all configured one-way read-only IM channel adapters."""
    return [adapter for adapter in _ALL_ADAPTERS if adapter.is_configured()]


def configured_channel_names() -> list[str]:
    """Return only configured channel names (never URLs or secrets)."""
    return [adapter.name for adapter in get_configured_adapters()]
