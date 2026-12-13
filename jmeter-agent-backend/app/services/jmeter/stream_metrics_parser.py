"""Streaming metrics sidecar (stream_metrics.jsonl) parser.

Extracted from ``report_parser.py`` so streaming LLM SSE / MCP aggregation
is modular and independently testable.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from collections import Counter
from typing import Any, Optional

from app.models.schemas import StreamingMetricsSummary
from app.services.jmeter.jtl_accumulator import _MCP_MAINTENANCE_LABELS

logger = logging.getLogger(__name__)


def parse_stream_metrics(parser, jsonl_path: str) -> Optional[StreamingMetricsSummary]:
    """Stream-parse ``stream_metrics.jsonl`` into a deterministic ``StreamingMetricsSummary``."""
    if not jsonl_path or not os.path.isfile(jsonl_path) or os.path.getsize(jsonl_path) == 0:
        return None

    def _new_bucket() -> dict[str, Any]:
        return {
            "total": 0,
            "completed": 0,
            "interrupted": 0,
            "deadline_cutoffs": 0,
            "ttft_hist": Counter(),
            "ttft_sum": 0.0,
            "ttft_count": 0,
            "ttft_min": None,
            "ttft_max": None,
            "tpot_hist": Counter(),
            "tpot_sum": 0.0,
            "tpot_count": 0,
            "tokens": 0,
            "timed_tokens": 0,
            "per_stream_tps_sum": 0.0,
            "per_stream_tps_count": 0,
            "min_start_ts": None,
            "max_end_ts": None,
            "elapsed_sum_ms": 0.0,
            "protocol_errors": Counter(),
            "token_sources": Counter(),
        }

    def _num(val: Any) -> Optional[float]:
        if val is None or isinstance(val, bool):
            return None
        try:
            f = float(val)
        except (TypeError, ValueError, OverflowError):
            return None
        return f if math.isfinite(f) else None

    def _record_bucket(b: dict[str, Any], rec: dict[str, Any]) -> None:
        if bool(rec.get("deadline_cutoff")) or str(rec.get("protocol_error_code") or "").strip() == "benchmark_deadline":
            b["deadline_cutoffs"] += 1
            return
        b["total"] += 1
        interrupted = bool(rec.get("interrupted"))
        completed = bool(rec.get("stream_completed", not interrupted))
        if interrupted:
            b["interrupted"] += 1
        elif completed:
            b["completed"] += 1

        ttft = _num(rec.get("ttft_ms"))
        if ttft is not None and ttft >= 0:
            b["ttft_hist"][max(0, int(round(ttft)))] += 1
            b["ttft_sum"] += ttft
            b["ttft_count"] += 1
            b["ttft_min"] = ttft if b["ttft_min"] is None else min(b["ttft_min"], ttft)
            b["ttft_max"] = ttft if b["ttft_max"] is None else max(b["ttft_max"], ttft)

        try:
            out_tokens = parser._safe_int(rec.get("output_tokens"), 0)
        except ValueError:
            out_tokens = 0
        if out_tokens < 0:
            out_tokens = 0
        b["tokens"] += out_tokens

        tok_src = str(rec.get("token_count_source") or "").strip().lower()
        if tok_src in ("usage", "chunk_estimate"):
            b["token_sources"][tok_src] += 1

        elapsed_ms = _num(rec.get("total_ms"))
        if elapsed_ms is None:
            elapsed_ms = _num(rec.get("elapsed_ms"))
        if elapsed_ms is not None and elapsed_ms >= 0:
            b["elapsed_sum_ms"] += elapsed_ms

        tpot = _num(rec.get("tpot_ms"))
        if (
            tpot is None
            and not interrupted
            and out_tokens >= 2
            and elapsed_ms is not None
            and ttft is not None
            and elapsed_ms >= ttft
        ):
            try:
                tpot = (elapsed_ms - ttft) / (out_tokens - 1)
            except OverflowError:
                tpot = None
        if tpot is not None and tpot >= 0 and (out_tokens >= 2 or rec.get("tpot_ms") is not None):
            scaled_tpot = tpot * 10
            if math.isfinite(scaled_tpot):
                b["tpot_hist"][max(0, int(round(scaled_tpot)))] += 1
                b["tpot_sum"] += tpot
                b["tpot_count"] += 1

        tps = _num(rec.get("tokens_per_sec"))
        if tps is None and out_tokens > 0 and elapsed_ms is not None and elapsed_ms > 0:
            elapsed_s = elapsed_ms / 1000.0
            if elapsed_s > 0:
                try:
                    tps = out_tokens / elapsed_s
                except OverflowError:
                    tps = None
        if tps is not None and math.isfinite(tps) and tps >= 0:
            b["per_stream_tps_sum"] += tps
            b["per_stream_tps_count"] += 1

        start_ts = _num(rec.get("start_ts_ms"))
        if start_ts is None:
            start_ts = _num(rec.get("timestamp_ms"))
        end_ts = _num(rec.get("end_ts_ms"))
        if end_ts is None and start_ts is not None and elapsed_ms is not None:
            end_ts = start_ts + elapsed_ms
        has_timing = False
        if start_ts is not None and end_ts is not None and end_ts >= start_ts:
            b["min_start_ts"] = start_ts if b["min_start_ts"] is None else min(b["min_start_ts"], start_ts)
            b["max_end_ts"] = end_ts if b["max_end_ts"] is None else max(b["max_end_ts"], end_ts)
            has_timing = True
        elif elapsed_ms is not None and elapsed_ms > 0:
            has_timing = True
        if has_timing:
            b["timed_tokens"] += out_tokens

        err_code = rec.get("protocol_error_code")
        if err_code is not None and str(err_code).strip():
            b["protocol_errors"][str(err_code).strip()] += 1

    def _finalize_bucket(b: dict[str, Any]) -> dict[str, Any]:
        total = b["total"]
        if b["ttft_count"] > 0:
            p50, p90, p95, p99 = parser._histogram_percentiles(b["ttft_hist"], b["ttft_count"])
            ttft_pct: dict[str, Optional[float]] = {
                "p50": round(float(p50), 2),
                "p90": round(float(p90), 2),
                "p95": round(float(p95), 2),
                "p99": round(float(p99), 2),
            }
            raw_ttft_avg = b["ttft_sum"] / b["ttft_count"]
            ttft_avg: Optional[float] = round(raw_ttft_avg, 2) if math.isfinite(raw_ttft_avg) else None
            ttft_min: Optional[float] = round(float(b["ttft_min"] or 0.0), 2)
            ttft_max: Optional[float] = round(float(b["ttft_max"] or 0.0), 2)
        else:
            ttft_pct = {}
            ttft_avg = ttft_min = ttft_max = None

        if b["tpot_count"] > 0:
            raw_tpot_avg = b["tpot_sum"] / b["tpot_count"]
            tpot_avg = round(raw_tpot_avg, 2) if math.isfinite(raw_tpot_avg) else None
            tpot_p95_scaled = parser._histogram_percentiles(b["tpot_hist"], b["tpot_count"], points=(0.95,))[0]
            tpot_p95 = round(float(tpot_p95_scaled) / 10.0, 2)
        else:
            tpot_avg = None
            tpot_p95 = None

        if b["min_start_ts"] is not None and b["max_end_ts"] is not None:
            duration_s: Optional[float] = max((b["max_end_ts"] - b["min_start_ts"]) / 1000.0, 0.001)
        elif b["elapsed_sum_ms"] > 0:
            duration_s = max(b["elapsed_sum_ms"] / 1000.0, 0.001)
        else:
            duration_s = None

        if duration_s is None:
            tokens_per_sec: Optional[float] = None
        elif b["timed_tokens"] > 0:
            try:
                raw_tps = b["timed_tokens"] / duration_s
            except OverflowError:
                tokens_per_sec = None
            else:
                tokens_per_sec = round(raw_tps, 2) if math.isfinite(raw_tps) else None
        else:
            tokens_per_sec = 0.0
        if b["per_stream_tps_count"] > 0:
            raw_pst = b["per_stream_tps_sum"] / b["per_stream_tps_count"]
            per_stream_tps_avg = round(raw_pst, 2) if math.isfinite(raw_pst) else 0.0
        else:
            per_stream_tps_avg = 0.0
        interruption_rate = round((b["interrupted"] / total) * 100.0, 2) if total > 0 else 0.0

        sources = b["token_sources"]
        has_usage = sources.get("usage", 0) > 0
        has_est = sources.get("chunk_estimate", 0) > 0
        if has_usage and has_est:
            token_count_source: Optional[str] = "mixed"
        elif has_usage:
            token_count_source = "usage"
        elif has_est:
            token_count_source = "chunk_estimate"
        else:
            token_count_source = None

        return {
            "total_streams": total,
            "completed_streams": b["completed"],
            "interrupted_streams": b["interrupted"],
            "deadline_cutoff_streams": b["deadline_cutoffs"],
            "stream_interruption_rate": interruption_rate,
            "ttft_avg_ms": ttft_avg,
            "ttft_min_ms": ttft_min,
            "ttft_max_ms": ttft_max,
            "ttft_percentiles": ttft_pct,
            "tpot_avg_ms": tpot_avg,
            "tpot_p95_ms": tpot_p95,
            "total_output_tokens": b["tokens"],
            "tokens_per_sec": tokens_per_sec,
            "per_stream_tokens_per_sec_avg": per_stream_tps_avg,
            "token_count_source": token_count_source,
            "token_count_source_counts": dict(sources),
            "protocol_errors": dict(b["protocol_errors"]),
        }

    overall = _new_bucket()
    maintenance_overall = _new_bucket()
    by_label: dict[str, dict[str, Any]] = {}
    detected_kind: Optional[str] = None
    hasher = hashlib.sha256()

    with open(jsonl_path, "rb") as raw_file:
        for line_no, raw_line in enumerate(raw_file, start=1):
            hasher.update(raw_line)
            text_line = raw_line.decode("utf-8", errors="replace").strip()
            if not text_line:
                continue
            try:
                rec = json.loads(text_line)
            except json.JSONDecodeError:
                logger.warning("Skipping malformed JSON line %d in %s", line_no, jsonl_path)
                continue
            if not isinstance(rec, dict):
                logger.warning("Skipping non-object JSON line %d in %s", line_no, jsonl_path)
                continue
            if detected_kind is None and rec.get("kind") in ("llm_sse", "mcp"):
                detected_kind = str(rec["kind"])
            label = str(rec.get("label") or "").strip() or "Unnamed"
            is_maintenance = label in _MCP_MAINTENANCE_LABELS or label.startswith("mcp-lifecycle:")
            if is_maintenance:
                _record_bucket(maintenance_overall, rec)
            else:
                _record_bucket(overall, rec)
            if label not in by_label:
                by_label[label] = _new_bucket()
            _record_bucket(by_label[label], rec)

    if overall["total"] == 0 and overall["deadline_cutoffs"] == 0:
        if maintenance_overall["total"] > 0 or maintenance_overall["deadline_cutoffs"] > 0:
            overall = maintenance_overall
        else:
            return None

    agg = _finalize_bucket(overall)
    per_label_summary: dict[str, dict[str, Any]] = {}
    for lbl, bucket in by_label.items():
        lbl_agg = _finalize_bucket(bucket)
        pct = lbl_agg["ttft_percentiles"]
        per_label_summary[lbl] = {
            "total_streams": lbl_agg["total_streams"],
            "completed_streams": lbl_agg["completed_streams"],
            "interrupted_streams": lbl_agg["interrupted_streams"],
            "deadline_cutoff_streams": lbl_agg["deadline_cutoff_streams"],
            "stream_interruption_rate": lbl_agg["stream_interruption_rate"],
            "ttft_avg": lbl_agg["ttft_avg_ms"],
            "ttft_avg_ms": lbl_agg["ttft_avg_ms"],
            "ttft_min_ms": lbl_agg["ttft_min_ms"],
            "ttft_max": lbl_agg["ttft_max_ms"],
            "ttft_max_ms": lbl_agg["ttft_max_ms"],
            "ttft_p50": pct.get("p50"),
            "ttft_p90": pct.get("p90"),
            "ttft_p95": pct.get("p95"),
            "ttft_p99": pct.get("p99"),
            "tpot_avg": lbl_agg["tpot_avg_ms"],
            "tpot_avg_ms": lbl_agg["tpot_avg_ms"],
            "tpot_p95": lbl_agg["tpot_p95_ms"],
            "tpot_p95_ms": lbl_agg["tpot_p95_ms"],
            "total_output_tokens": lbl_agg["total_output_tokens"],
            "tokens_per_sec": lbl_agg["tokens_per_sec"],
            "per_stream_tokens_per_sec_avg": lbl_agg["per_stream_tokens_per_sec_avg"],
            "token_count_source": lbl_agg["token_count_source"],
            "token_count_source_counts": lbl_agg["token_count_source_counts"],
            "protocol_errors": lbl_agg["protocol_errors"],
        }

    return StreamingMetricsSummary(
        kind="mcp" if detected_kind == "mcp" else "llm_sse",
        per_label=per_label_summary or None,
        stream_metrics_sha256=hasher.hexdigest(),
        **agg,
    )
