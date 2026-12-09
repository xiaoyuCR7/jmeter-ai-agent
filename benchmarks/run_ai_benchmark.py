#!/usr/bin/env python3
"""One-command reproducible AI & MCP benchmark runner powered by jmeter-ai-agent.

Supports three modes:
  - ``demo``: starts a local zero-dependency Mock LLM SSE Gateway with a simulated
    concurrency TTFT knee and runs a stepped concurrency benchmark end-to-end.
  - ``llm-sse``: benchmarks an OpenAI-compatible (`/v1/chat/completions`) or
    Anthropic-compatible (`/v1/messages`) streaming endpoint (Ollama, vLLM, LiteLLM, etc.).
  - ``mcp``: benchmarks a Streamable-HTTP MCP Server (`/mcp`) tool call under stepped concurrency.

Outputs in ``--output-dir``:
  - ``runs/<step_execution_id>/result.jtl`` and ``stream_metrics.jsonl``
  - ``benchmark_summary.json``
  - ``benchmark_report.md`` (FactValidator-checked with 0 mismatches, zero secrets, zero host paths)
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import math
import os
import re
import shlex
import shutil
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "jmeter-agent-backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.models.schemas import DetailedTestSummary, FactSheet
from app.services import server_metrics
from app.services.ai.memory.fact_ledger import FactLedger
from app.services.ai.memory.validators import FactValidator
from app.services.engines.async_stream_engine import (
    MAX_WORKLOAD_CONCURRENCY,
    AsyncStreamEngine,
    sanitize_target_url,
)
from app.services.engines.base import STREAM_METRICS_FILE
from app.services.jmeter.report_parser import ReportParser
from app.services.pr_reporter import _sanitize_markdown_text
from benchmarks.mock_targets import (
    LocalUvicornServer,
    MockLLMConfig,
    create_mock_llm_app,
)

_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SAFE_PROM_HOST_RE = re.compile(r"^https?://", re.IGNORECASE)
_INLINE_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_DEFAULT_PROMPT = "Summarize HTTP keep-alive in two sentences."


def safe_endpoint_label(url: str) -> str:
    """Return ``scheme://host[:port]`` with path, query, fragment, and userinfo stripped.

    Prevents opaque credential-bearing URL path segments (CWE-200) from leaking into
    workload snapshots, JSON summaries, or Markdown reports.
    """
    parts = urlsplit((url or "").strip())
    if not parts.scheme or not parts.hostname:
        return ""
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return f"{parts.scheme.lower()}://{netloc}"


def _sanitize_urls_in_text(text: str) -> str:
    """Strip URL path/query/userinfo from any inline URLs inside diagnostics."""
    def _repl(match: re.Match[str]) -> str:
        try:
            return safe_endpoint_label(match.group(0)) or "[redacted-url]"
        except ValueError:
            return "[redacted-url]"
    return _sanitize_markdown_text(_INLINE_URL_RE.sub(_repl, str(text or "")))


def _sanitize_jtl_urls(jtl_path: Path) -> None:
    """Stream-redact URL path/query/userinfo in the copied JTL ``URL`` column in place."""
    if not jtl_path.is_file():
        return
    tmp_path = jtl_path.with_suffix(".jtl.tmp")
    changed = False
    try:
        with jtl_path.open("r", encoding="utf-8", newline="") as src:
            reader = csv.reader(src)
            header = next(reader, None)
            if not header:
                return
            url_cols = [i for i, col in enumerate(header) if col.strip().lower() == "url"]
            if not url_cols:
                return
            with tmp_path.open("w", encoding="utf-8", newline="") as dst:
                writer = csv.writer(dst)
                writer.writerow(header)
                for row in reader:
                    for idx in url_cols:
                        if idx < len(row) and row[idx].strip():
                            try:
                                redacted = safe_endpoint_label(row[idx])
                            except ValueError:
                                redacted = ""
                            if redacted and redacted != row[idx]:
                                row[idx] = redacted
                                changed = True
                    writer.writerow(row)
        if changed:
            os.replace(tmp_path, jtl_path)
        else:
            tmp_path.unlink(missing_ok=True)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def parse_concurrency_steps(raw: str) -> list[int]:
    """Parse and validate comma-separated positive concurrency steps."""
    steps: list[int] = []
    for part in (raw or "").split(","):
        token = part.strip()
        if not token:
            continue
        try:
            val = int(token)
        except ValueError as exc:
            raise ValueError(f"Invalid concurrency step: {token!r}") from exc
        if val < 1 or val > MAX_WORKLOAD_CONCURRENCY:
            raise ValueError(f"Concurrency step {val} must be between 1 and {MAX_WORKLOAD_CONCURRENCY}")
        if val not in steps:
            steps.append(val)
    if not steps:
        raise ValueError("At least one concurrency step is required")
    return sorted(steps)


def _fmt_num(val: Any, unit: str = "") -> str:
    if not isinstance(val, (int, float)):
        return "N/A"
    formatted = f"{val:.2f}".rstrip("0").rstrip(".") if isinstance(val, float) else str(val)
    return f"{formatted}{unit}"


def _parse_cli_headers(raw_headers: Optional[list[str]]) -> dict[str, str]:
    """Parse repeated ``--header 'Key: Value'`` flags with case-insensitive deduplication."""
    parsed: dict[str, str] = {}
    seen_lower: dict[str, str] = {}
    for idx, entry in enumerate(raw_headers or [], start=1):
        raw = str(entry or "")
        if ":" not in raw:
            raise ValueError(f"Invalid --header at position {idx}: expected 'Key: Value' syntax")
        key, val = raw.split(":", 1)
        ks = key.strip()
        vs = val.strip()
        if not ks or "\n" in ks or "\r" in ks or "\n" in vs or "\r" in vs:
            raise ValueError(f"Invalid --header at position {idx}: empty or malformed key/value")
        lk = ks.lower()
        if lk == "host":
            raise ValueError("Custom Host header is not allowed")
        prev = seen_lower.get(lk)
        if prev is not None and prev != ks:
            parsed.pop(prev, None)
        parsed[ks] = vs
        seen_lower[lk] = ks
    return parsed


def _build_runtime_headers(
    protocol: str,
    api_key_env: Optional[str],
    extra_headers: Optional[list[str]] = None,
) -> dict[str, str]:
    """Resolve optional API key strictly from environment and merge memory-only CLI headers."""
    headers = _parse_cli_headers(extra_headers)
    if not api_key_env:
        return headers
    env_name = api_key_env.strip()
    if not _ENV_VAR_RE.match(env_name):
        raise ValueError(f"Invalid --api-key-env variable name: {env_name!r}")
    secret = os.environ.get(env_name, "").strip()
    if not secret:
        raise ValueError(f"Environment variable {env_name!r} is not set or empty")
    lower_keys = {k.lower() for k in headers}
    if protocol == "anthropic_sse":
        if "x-api-key" not in lower_keys:
            headers["x-api-key"] = secret
        if "anthropic-version" not in lower_keys:
            headers["anthropic-version"] = "2023-06-01"
    else:
        if "authorization" not in lower_keys:
            headers["Authorization"] = f"Bearer {secret}"
    return headers


def _build_repro_command(args: argparse.Namespace, output_label: str) -> str:
    """Build a shell-safe reproduction command preserving effective workload without secrets or host paths."""
    include_literals = bool(getattr(args, "include_literal_inputs", False))
    parts = ["python3", "benchmarks/run_ai_benchmark.py", "--mode", args.mode]
    if args.mode != "demo":
        parts.extend(["--target-url", "<TARGET_URL>"])
    if args.mode in ("demo", "llm-sse"):
        prompt_val = args.prompt if (include_literals or args.prompt == _DEFAULT_PROMPT) else "<PROMPT>"
        parts.extend(
            [
                "--model",
                args.model,
                "--protocol",
                args.protocol,
                "--prompt",
                prompt_val,
                "--max-tokens",
                str(args.max_tokens),
            ]
        )
    elif args.mode == "mcp":
        raw_tool_args = (args.tool_args_json or "{}").strip() or "{}"
        tool_args_val = raw_tool_args if (include_literals or raw_tool_args == "{}") else "<TOOL_ARGS_JSON>"
        parts.extend(
            [
                "--tool-name",
                args.tool_name,
                "--tool-args-json",
                tool_args_val,
                "--session-mode",
                args.session_mode,
            ]
        )
    if getattr(args, "no_include_usage", False) and args.mode in ("demo", "llm-sse"):
        parts.append("--no-include-usage")
    raw_extra_body = (getattr(args, "extra_body_json", "") or "").strip()
    if raw_extra_body and args.mode in ("demo", "llm-sse"):
        parts.extend(["--extra-body-json", raw_extra_body if include_literals else "<EXTRA_BODY_JSON>"])
    for raw_hdr in getattr(args, "header", None) or []:
        hdr_name = str(raw_hdr).split(":", 1)[0].strip() or "Header"
        parts.extend(["--header", f"{hdr_name}: <REDACTED>"])
    if args.api_key_env:
        parts.extend(["--api-key-env", args.api_key_env])
    parts.extend(
        [
            "--concurrency-steps",
            args.concurrency_steps,
            "--duration",
            str(args.duration),
        ]
    )
    if float(args.ramp_up or 0.0) > 0.0:
        parts.extend(["--ramp-up", str(args.ramp_up)])
    parts.extend(["--output-dir", output_label])
    if args.prometheus_url:
        parts.extend(["--prometheus-url", "<PROMETHEUS_URL>"])
    return " ".join(shlex.quote(str(p)) for p in parts)


def detect_ttft_knee(step_records: list[dict[str, Any]], *, mode: str) -> dict[str, Any]:
    """Identify the first concurrency step exhibiting a >2x TTFT/P95 knee or >1% interruption/error rate."""
    if not step_records:
        return {"detected": False, "knee_concurrency": None, "reason": "No benchmark steps completed."}

    baseline = step_records[0]
    base_conc = baseline["concurrency"]
    is_llm = mode in ("demo", "llm-sse")
    metric_name = "ttft_p95" if is_llm else "p95"
    base_val = baseline["metrics"].get(metric_name)
    base_err = float(baseline["metrics"].get("error_rate") or 0.0)
    base_interrupt = float(baseline["metrics"].get("stream_interruption_rate") or 0.0)
    raw_base_total = baseline["metrics"].get("total_requests")
    if raw_base_total is None:
        raw_base_total = baseline.get("total_requests")
    base_total = int(raw_base_total or 0)
    if base_total == 0 or base_err > 1.0 or base_interrupt > 1.0:
        base_reasons: list[str] = []
        if base_total == 0:
            base_reasons.append("baseline step recorded 0 requests")
        if base_interrupt > 1.0:
            base_reasons.append(f"stream interruption rate {_fmt_num(base_interrupt, '%')} exceeded 1%")
        if base_err > 1.0:
            base_reasons.append(f"error rate {_fmt_num(base_err, '%')} exceeded 1%")
        return {
            "detected": True,
            "knee_concurrency": base_conc,
            "baseline_concurrency": base_conc,
            "metric": metric_name,
            "baseline_value_ms": base_val,
            "knee_value_ms": base_val,
            "ratio": 1.0 if isinstance(base_val, (int, float)) and base_val > 0 else None,
            "reason": "; ".join(base_reasons),
        }

    for rec in step_records[1:]:
        conc = rec["concurrency"]
        cur_val = rec["metrics"].get(metric_name)
        interrupt_rate = float(rec["metrics"].get("stream_interruption_rate") or 0.0)
        error_rate = float(rec["metrics"].get("error_rate") or 0.0)

        ratio: Optional[float] = None
        if isinstance(base_val, (int, float)) and base_val > 0 and isinstance(cur_val, (int, float)):
            ratio = round(cur_val / base_val, 2)

        reasons: list[str] = []
        if ratio is not None and ratio > 2.0:
            label = "TTFT P95" if is_llm else "P95"
            reasons.append(
                f"current {label} {_fmt_num(cur_val, 'ms')} exceeded 2x baseline {label} {_fmt_num(base_val, 'ms')} ({ratio}x)"
            )
        if interrupt_rate > 1.0:
            reasons.append(f"stream interruption rate {_fmt_num(interrupt_rate, '%')} exceeded 1%")
        if error_rate > 1.0:
            reasons.append(f"error rate {_fmt_num(error_rate, '%')} exceeded 1%")

        if reasons:
            return {
                "detected": True,
                "knee_concurrency": conc,
                "baseline_concurrency": base_conc,
                "metric": metric_name,
                "baseline_value_ms": base_val,
                "knee_value_ms": cur_val,
                "ratio": ratio,
                "reason": "; ".join(reasons),
            }

    return {
        "detected": False,
        "knee_concurrency": None,
        "baseline_concurrency": base_conc,
        "metric": metric_name,
        "baseline_value_ms": base_val,
        "knee_value_ms": step_records[-1]["metrics"].get(metric_name),
        "ratio": (
            round(step_records[-1]["metrics"][metric_name] / base_val, 2)
            if isinstance(base_val, (int, float))
            and base_val > 0
            and isinstance(step_records[-1]["metrics"].get(metric_name), (int, float))
            else None
        ),
        "reason": "No >2x latency knee or >1% interruption rate observed within tested concurrency steps.",
    }


def _extract_step_metrics(summary: DetailedTestSummary) -> dict[str, Any]:
    sm = summary.streaming_metrics
    percentiles = summary.percentiles or {}
    ttft_pct = (sm.ttft_percentiles if sm else {}) or {}
    p95 = summary.p95_response_time if summary.p95_response_time is not None else percentiles.get("p95")
    p99 = summary.p99_response_time if summary.p99_response_time is not None else percentiles.get("p99")
    return {
        "total_requests": summary.total_requests,
        "throughput": round(float(summary.throughput or 0.0), 2),
        "error_rate": round(float(summary.error_rate or 0.0), 2),
        "avg_response_time": round(float(summary.avg_response_time or 0.0), 2),
        "p50": percentiles.get("p50"),
        "p95": p95,
        "p99": p99,
        "ttft_avg": sm.ttft_avg_ms if sm else None,
        "ttft_p50": ttft_pct.get("p50"),
        "ttft_p95": ttft_pct.get("p95"),
        "ttft_p99": ttft_pct.get("p99"),
        "tpot_avg": sm.tpot_avg_ms if sm else None,
        "tpot_p95": sm.tpot_p95_ms if sm else None,
        "tokens_per_sec": sm.tokens_per_sec if sm else None,
        "total_output_tokens": sm.total_output_tokens if sm else 0,
        "stream_interruption_rate": sm.stream_interruption_rate if sm else 0.0,
        "protocol_errors": dict(sm.protocol_errors) if sm else {},
    }


def _build_step_markdown_section(rec: dict[str, Any], *, is_llm: bool) -> str:
    """Render a deterministic per-step Markdown block verifiable against that step's FactSheet."""
    m = rec["metrics"]
    conc = rec["concurrency"]
    lines = [
        f"#### Concurrency {conc} (`{rec['execution_id']}`)",
        "",
        "| Metric | Value |",
        "| --- | --- |",
    ]
    if is_llm:
        lines.extend(
            [
                f"| TTFT P50 | {_fmt_num(m['ttft_p50'], 'ms')} |",
                f"| TTFT P95 | {_fmt_num(m['ttft_p95'], 'ms')} |",
                f"| TTFT P99 | {_fmt_num(m['ttft_p99'], 'ms')} |",
                f"| TPOT Avg | {_fmt_num(m['tpot_avg'], 'ms')} |",
                f"| Tokens/s | {_fmt_num(m['tokens_per_sec'], ' tok/s')} |",
                f"| Stream Interruption Rate | {_fmt_num(m['stream_interruption_rate'], '%')} |",
            ]
        )
    lines.extend(
        [
            f"| P50 | {_fmt_num(m['p50'], 'ms')} |",
            f"| P95 | {_fmt_num(m['p95'], 'ms')} |",
            f"| P99 | {_fmt_num(m['p99'], 'ms')} |",
            f"| TPS | {_fmt_num(m['throughput'])} |",
            f"| Error Rate | {_fmt_num(m['error_rate'], '%')} |",
        ]
    )
    return "\n".join(lines)


def _format_prometheus_section(step_records: list[dict[str, Any]]) -> list[str]:
    has_prom = any(rec.get("prometheus") for rec in step_records)
    if not has_prom:
        return []
    lines = ["", "## Server Evidence (Prometheus)", ""]
    for rec in step_records:
        prom = rec.get("prometheus")
        if not prom:
            continue
        lines.append(f"### Concurrency {rec['concurrency']}")
        lines.append("")
        if prom.get("error"):
            lines.append(f"- Collection error: {_sanitize_urls_in_text(str(prom['error']))}")
            lines.append("")
            continue
        metrics_list = prom.get("metrics") or []
        if not metrics_list:
            lines.append("- No Prometheus series returned for this window.")
            lines.append("")
            continue
        lines.append("| Metric | Series | Unit | Peak | Avg | Saturated |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for item in metrics_list:
            name = _sanitize_markdown_text(str(item.get("name") or "metric"))
            series = _sanitize_markdown_text(str(item.get("series") or "-"))
            unit = _sanitize_markdown_text(str(item.get("unit") or ""))
            if item.get("error"):
                lines.append(
                    f"| {name} | {series} | {unit} | error | error | {_sanitize_urls_in_text(str(item['error']))} |"
                )
                continue
            if item.get("no_data"):
                lines.append(f"| {name} | {series} | {unit} | N/A | N/A | no data |")
                continue
            peak = _fmt_num(item.get("max"))
            avg = _fmt_num(item.get("avg"))
            above_pct = item.get("above_saturation_pct")
            threshold = item.get("saturation")
            if threshold is None or above_pct is None:
                sat = "N/A"
            elif above_pct > 0:
                sat = f"Yes ({_fmt_num(above_pct, '%')} >= {_fmt_num(threshold, unit)})"
            else:
                sat = f"No (< {_fmt_num(threshold, unit)})"
            lines.append(f"| {name} | {series} | {unit} | {peak} | {avg} | {sat} |")
        lines.append("")
    return lines


def build_benchmark_report(
    *,
    args: argparse.Namespace,
    endpoint_label: str,
    output_label: str,
    step_records: list[dict[str, Any]],
    step_facts: list[FactSheet],
    knee: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Build `benchmark_report.md` and run FactValidator self-check across every step."""
    is_llm = args.mode in ("demo", "llm-sse")
    validator = FactValidator()

    per_step_checks: list[dict[str, Any]] = []
    all_mismatches: list[dict[str, Any]] = []
    total_claims = 0
    step_sections: list[str] = []

    for rec, fact in zip(step_records, step_facts):
        sec_md = _build_step_markdown_section(rec, is_llm=is_llm)
        sec_md = _sanitize_markdown_text(sec_md)
        vr = validator.validate(sec_md, fact)
        step_check = {
            "concurrency": rec["concurrency"],
            "execution_id": rec["execution_id"],
            "valid": vr.is_valid,
            "claims_checked": len(vr.claims),
            "mismatch_count": len(vr.mismatches),
            "mismatches": list(vr.mismatches),
        }
        per_step_checks.append(step_check)
        total_claims += len(vr.claims)
        all_mismatches.extend(vr.mismatches)
        step_sections.append(sec_md)

    repro_cmd = _build_repro_command(args, output_label)

    lines: list[str] = [
        "# AI & MCP Stepped Concurrency Benchmark Report",
        "",
        f"- **Mode**: `{args.mode}`",
        f"- **Target**: `{endpoint_label}`",
    ]
    if is_llm:
        lines.append(f"- **Model / Protocol**: `{args.model}` (`{args.protocol}`)")
    else:
        lines.append(f"- **MCP Tool / Session Mode**: `{args.tool_name}` (`{args.session_mode}`)")
    lines.extend(
        [
            f"- **Concurrency Steps**: `{','.join(str(r['concurrency']) for r in step_records)}` | **Duration per Step**: `{args.duration}s`",
            "",
            "## Reproduction Command",
            "",
            "```bash",
            repro_cmd,
            "```",
            "",
            "## Stepped Concurrency Summary",
            "",
        ]
    )

    if is_llm:
        lines.extend(
            [
                "| Concurrency | Requests | TTFT P50 | TTFT P95 | TTFT P99 | TPOT Avg | Tokens/s | Interruption Rate | Error Rate |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for rec in step_records:
            m = rec["metrics"]
            lines.append(
                f"| {rec['concurrency']} | {m['total_requests']} | "
                f"{_fmt_num(m['ttft_p50'], 'ms')} | {_fmt_num(m['ttft_p95'], 'ms')} | {_fmt_num(m['ttft_p99'], 'ms')} | "
                f"{_fmt_num(m['tpot_avg'], 'ms')} | {_fmt_num(m['tokens_per_sec'], ' tok/s')} | "
                f"{_fmt_num(m['stream_interruption_rate'], '%')} | {_fmt_num(m['error_rate'], '%')} |"
            )
    else:
        lines.extend(
            [
                "| Concurrency | Requests | P50 | P95 | P99 | TPS | Error Rate | Interruption Rate |",
                "| --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for rec in step_records:
            m = rec["metrics"]
            lines.append(
                f"| {rec['concurrency']} | {m['total_requests']} | "
                f"{_fmt_num(m['p50'], 'ms')} | {_fmt_num(m['p95'], 'ms')} | {_fmt_num(m['p99'], 'ms')} | "
                f"{_fmt_num(m['throughput'])} | {_fmt_num(m['error_rate'], '%')} | "
                f"{_fmt_num(m['stream_interruption_rate'], '%')} |"
            )

    lines.extend(["", "## Knee Detection", ""])
    if knee.get("detected"):
        knee_line = (
            f"- **Detected Knee Concurrency**: `{knee['knee_concurrency']}` — "
            f"{knee['reason']} (baseline concurrency `{knee['baseline_concurrency']}`)"
        )
    else:
        knee_line = f"- **No Knee Detected**: {knee['reason']}"
    lines.append(knee_line)

    # Validate the knee conclusion line against the knee (or final) step FactSheet + baseline values
    if step_facts:
        knee_idx = 0
        if knee.get("detected"):
            for idx, rec in enumerate(step_records):
                if rec["concurrency"] == knee["knee_concurrency"]:
                    knee_idx = idx
                    break
        else:
            knee_idx = len(step_facts) - 1
        base_fact = step_facts[0]
        base_sm = base_fact.streaming_metrics
        base_extra: dict[str, dict[str, Any]] = {
            "baseline": {
                "overall": {
                    "ttft_p95": [base_sm.ttft_percentiles["p95"]]
                    if base_sm and "p95" in (base_sm.ttft_percentiles or {})
                    else [],
                    "p95": [base_fact.percentiles["p95"]] if "p95" in (base_fact.percentiles or {}) else [],
                    "stream_interruption_rate": [base_sm.stream_interruption_rate] if base_sm else [],
                    "error_rate": [base_fact.error_rate],
                }
            }
        }
        knee_vr = validator.validate(_sanitize_markdown_text(knee_line), step_facts[knee_idx], extra_values=base_extra)
        total_claims += len(knee_vr.claims)
        all_mismatches.extend(knee_vr.mismatches)

    lines.extend(_format_prometheus_section(step_records))

    lines.extend(["", "## Per-Step Fact-Verified Breakdown", ""])
    for sec in step_sections:
        lines.append(sec)
        lines.append("")

    fact_check_summary = {
        "valid": len(all_mismatches) == 0,
        "total_claims": total_claims,
        "mismatch_count": len(all_mismatches),
        "mismatches": all_mismatches,
        "per_step": per_step_checks,
    }

    lines.extend(
        [
            "## FactValidator Self-Check",
            "",
            f"- **Valid**: `{fact_check_summary['valid']}`",
            f"- **Claims Verified**: `{fact_check_summary['total_claims']}`",
            f"- **Mismatches**: `{fact_check_summary['mismatch_count']}`",
            "",
        ]
    )

    markdown = _sanitize_markdown_text("\n".join(lines))
    return markdown, fact_check_summary


async def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    """Execute the full stepped benchmark workflow and write JSON + Markdown artifacts."""
    concurrency_steps = parse_concurrency_steps(args.concurrency_steps)
    duration = float(args.duration)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("--duration must be a positive finite number")
    ramp_up = float(args.ramp_up)
    if not math.isfinite(ramp_up) or ramp_up < 0:
        raise ValueError("--ramp-up must be a non-negative finite number")

    tool_args: dict[str, Any] = {}
    if args.mode == "mcp":
        try:
            parsed_args = json.loads(args.tool_args_json or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError(f"--tool-args-json must be valid JSON: {exc}") from exc
        if not isinstance(parsed_args, dict):
            raise ValueError("--tool-args-json must decode to a JSON object")
        tool_args = parsed_args

    output_dir = Path(args.output_dir).resolve()
    runs_dir = output_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    # Relative label for Markdown reproduction command (never emit host absolute path)
    output_label = Path(args.output_dir).name or "benchmark_output"

    prom_config: Optional[server_metrics.MonitoringConfig] = None
    if args.prometheus_url:
        if not _SAFE_PROM_HOST_RE.match(args.prometheus_url.strip()):
            raise ValueError("--prometheus-url must start with http:// or https://")
        prom_config = server_metrics.MonitoringConfig(
            prometheus_url=args.prometheus_url.strip(),
            queries=list(server_metrics.PRESETS["node"]),
        )

    extra_body: dict[str, Any] = {}
    raw_extra_body = (getattr(args, "extra_body_json", "") or "").strip()
    if raw_extra_body:
        try:
            parsed_extra = json.loads(raw_extra_body)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--extra-body-json must be valid JSON: {exc}") from exc
        if not isinstance(parsed_extra, dict):
            raise ValueError("--extra-body-json must decode to a JSON object")
        extra_body = parsed_extra

    runtime_headers = _build_runtime_headers(args.protocol, args.api_key_env, getattr(args, "header", None))

    demo_server: Optional[LocalUvicornServer] = None
    target_url = (args.target_url or "").strip()
    if args.mode == "demo":
        knee_conc = concurrency_steps[1] if len(concurrency_steps) >= 2 else concurrency_steps[0] + 1
        demo_cfg = MockLLMConfig(
            base_ttft_ms=30.0,
            knee_concurrency=knee_conc,
            knee_delay_step_ms=110.0,
            tpot_ms=6.0,
            output_tokens=6,
            interruption_rate=0.0,
            knee_interruption_rate=0.0,
            model_name=args.model,
        )
        demo_server = LocalUvicornServer(create_mock_llm_app(demo_cfg))
        base_url = await demo_server.start()
        demo_path = "/v1/messages" if args.protocol == "anthropic_sse" else "/v1/chat/completions"
        target_url = f"{base_url}{demo_path}"
    elif not target_url:
        raise ValueError(f"--target-url is required when --mode is {args.mode!r}")

    if not sanitize_target_url(target_url):
        raise ValueError("Target URL must be a valid http(s) URL")
    # Persist/display only scheme://host[:port] (no path, query, or userinfo) to prevent CWE-200 path-token leaks
    endpoint_label = safe_endpoint_label(target_url)

    engine = AsyncStreamEngine()
    parser = ReportParser()
    run_id = uuid.uuid4().hex[:8]

    step_records: list[dict[str, Any]] = []
    step_facts: list[FactSheet] = []

    try:
        for idx, conc in enumerate(concurrency_steps, start=1):
            step_exec_id = f"bench-{run_id}-{args.mode}-c{conc}-s{idx}"
            step_dir = runs_dir / step_exec_id
            step_dir.mkdir(parents=True, exist_ok=True)
            workload_path = step_dir / "snapshot.workload.json"

            if args.mode in ("demo", "llm-sse"):
                workload_spec: dict[str, Any] = {
                    "workload_kind": "llm_sse",
                    "target_endpoint": endpoint_label,
                    "protocol": args.protocol,
                    "model": args.model,
                    "prompts": [args.prompt],
                    "concurrency": conc,
                    "duration_seconds": duration,
                    "ramp_up_seconds": ramp_up,
                    "max_tokens": args.max_tokens,
                    "include_usage": not bool(getattr(args, "no_include_usage", False)),
                    "first_token_timeout_seconds": max(5.0, min(30.0, duration + 5.0)),
                    "request_timeout_seconds": max(10.0, duration + 10.0),
                }
                if extra_body:
                    workload_spec["extra_body"] = extra_body
            else:
                workload_spec = {
                    "workload_kind": "mcp",
                    "target_endpoint": endpoint_label,
                    "tool_calls": [{"name": args.tool_name, "arguments": tool_args, "weight": 1}],
                    "concurrency": conc,
                    "duration_seconds": duration,
                    "ramp_up_seconds": ramp_up,
                    "session_mode": args.session_mode,
                    "request_timeout_seconds": max(10.0, duration + 10.0),
                }

            workload_path.write_text(json.dumps(workload_spec, indent=2, ensure_ascii=False), encoding="utf-8")

            step_start = datetime.now(timezone.utc)
            info = await engine.execute(
                str(workload_path),
                step_exec_id,
                runtime_headers=runtime_headers,
                runtime_target_url=target_url,
            )
            step_end = datetime.now(timezone.utc)

            engine_report_dir = Path(info.report_dir).resolve() if info.report_dir else None
            if (
                engine_report_dir is not None
                and engine_report_dir != step_dir.resolve()
                and engine_report_dir.name == step_exec_id
            ):
                for fname in ("result.jtl", STREAM_METRICS_FILE, "async_stream.log"):
                    src = engine_report_dir / fname
                    if src.is_file():
                        shutil.copy2(src, step_dir / fname)
                shutil.rmtree(engine_report_dir, ignore_errors=True)

            jtl_path = step_dir / "result.jtl"
            _sanitize_jtl_urls(jtl_path)
            stream_path = step_dir / STREAM_METRICS_FILE
            summary = parser.parse_jtl(str(jtl_path))
            fact = FactLedger.compute_from_summary(
                summary=summary,
                execution_id=step_exec_id,
                jtl_path=str(jtl_path),
                module=args.mode,
                version=args.model if args.mode in ("demo", "llm-sse") else args.tool_name,
                test_type="stepped_benchmark",
            )

            prom_data: Optional[dict[str, Any]] = None
            if prom_config is not None:
                try:
                    raw_prom = await server_metrics.collect(prom_config, step_start, step_end)
                    analyzed = server_metrics.analyze(raw_prom, summary)
                    analyzed["prometheus_url"] = safe_endpoint_label(args.prometheus_url)
                    prom_data = analyzed
                except Exception as exc:
                    prom_data = {"error": _sanitize_urls_in_text(f"{type(exc).__name__}: {exc}")}

            step_records.append(
                {
                    "concurrency": conc,
                    "execution_id": step_exec_id,
                    "status": info.status.value,
                    "artifacts": {
                        "jtl": f"runs/{step_exec_id}/result.jtl",
                        "stream_metrics": f"runs/{step_exec_id}/{STREAM_METRICS_FILE}" if stream_path.is_file() else None,
                    },
                    "metrics": _extract_step_metrics(summary),
                    "prometheus": prom_data,
                }
            )
            step_facts.append(fact)
    finally:
        if demo_server is not None:
            await demo_server.stop()

    knee = detect_ttft_knee(step_records, mode=args.mode)
    report_md, fact_check = build_benchmark_report(
        args=args,
        endpoint_label=endpoint_label,
        output_label=output_label,
        step_records=step_records,
        step_facts=step_facts,
        knee=knee,
    )

    all_steps_completed = bool(step_records) and all(rec["status"] == "completed" for rec in step_records)
    any_step_total_failure = any(
        int(rec["metrics"].get("total_requests") or 0) == 0
        or float(rec["metrics"].get("error_rate") or 0.0) >= 100.0
        for rec in step_records
    )
    summary_payload: dict[str, Any] = {
        "run_id": run_id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": args.mode,
        "target_endpoint": endpoint_label,
        "model": args.model if args.mode in ("demo", "llm-sse") else None,
        "protocol": args.protocol if args.mode in ("demo", "llm-sse") else "mcp_streamable_http",
        "tool_name": args.tool_name if args.mode == "mcp" else None,
        "session_mode": args.session_mode if args.mode == "mcp" else None,
        "concurrency_steps": concurrency_steps,
        "duration_seconds": duration,
        "all_steps_completed": all_steps_completed,
        "any_step_total_failure": any_step_total_failure,
        "knee_detection": knee,
        "fact_check": fact_check,
        "steps": step_records,
    }

    summary_path = output_dir / "benchmark_summary.json"
    report_path = output_dir / "benchmark_report.md"
    summary_path.write_text(json.dumps(summary_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    report_path.write_text(report_md, encoding="utf-8")
    return summary_payload


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Run reproducible stepped-concurrency LLM SSE / MCP Server benchmarks with FactValidator verification."
    )
    p.add_argument("--mode", choices=["demo", "llm-sse", "mcp"], default="demo")
    p.add_argument("--target-url", default="", help="Target LLM or MCP endpoint URL (auto-started in demo mode)")
    p.add_argument("--model", default="mock-gpt-4o-mini", help="Model name for llm-sse/demo mode")
    p.add_argument("--protocol", choices=["openai_sse", "anthropic_sse"], default="openai_sse")
    p.add_argument("--prompt", default="Summarize HTTP keep-alive in two sentences.", help="Prompt sent in llm-sse/demo mode")
    p.add_argument("--max-tokens", type=int, default=64)
    p.add_argument("--api-key-env", default="", help="Environment variable name holding the API key (never written to disk)")
    p.add_argument("--header", action="append", default=[], help="Extra HTTP header in 'Key: Value' format (repeatable, kept in memory only)")
    p.add_argument("--no-include-usage", action="store_true", default=False, help="Do not send stream_options.include_usage=true in OpenAI SSE requests")
    p.add_argument("--extra-body-json", default="", help='Optional JSON object merged into LLM SSE request body (e.g. {"max_completion_tokens": 64})')
    p.add_argument("--tool-name", default="query_metrics_window", help="MCP tool name for mcp mode")
    p.add_argument("--tool-args-json", default="{}", help="JSON object of arguments for the MCP tool call")
    p.add_argument("--session-mode", choices=["reuse_session", "new_session_per_request"], default="reuse_session")
    p.add_argument("--concurrency-steps", default="1,4,8,16", help="Comma-separated concurrency levels")
    p.add_argument("--duration", type=float, default=15.0, help="Duration in seconds per concurrency step")
    p.add_argument("--ramp-up", type=float, default=0.0, help="Ramp-up seconds per step")
    p.add_argument("--prometheus-url", default="", help="Optional Prometheus base URL for server-side CPU/memory evidence")
    p.add_argument("--output-dir", default="benchmarks/output/latest", help="Directory for JTL, JSON summary, and Markdown report")
    p.add_argument(
        "--include-literal-inputs",
        action="store_true",
        default=False,
        help="Include literal custom --prompt / --tool-args-json in the report reproduction command (redacted by default)",
    )
    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    summary = asyncio.run(run_benchmark(args))
    knee = summary["knee_detection"]
    fc = summary["fact_check"]
    ok = (
        bool(summary.get("all_steps_completed"))
        and bool(fc["valid"])
        and not bool(summary.get("any_step_total_failure"))
    )
    print(
        f"[benchmark] mode={summary['mode']} steps={summary['concurrency_steps']} "
        f"all_steps_completed={summary['all_steps_completed']} "
        f"knee_detected={knee['detected']} knee_concurrency={knee['knee_concurrency']} "
        f"fact_check_valid={fc['valid']} mismatches={fc['mismatch_count']}"
    )
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
