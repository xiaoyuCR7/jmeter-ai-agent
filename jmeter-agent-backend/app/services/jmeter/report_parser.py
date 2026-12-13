import os
import re
import csv
import hashlib
import heapq
import json
import math
import time
import logging
from typing import Any, Optional
from collections import Counter, defaultdict

from app.models.schemas import (
    DetailedTestSummary,
    ErrorDetail,
    PerformanceTrend,
    StreamingMetricsSummary,
    TimelineSegment,
)
from app.services.engines.base import STREAM_METRICS_FILE
from app.core.text import tr

logger = logging.getLogger(__name__)


class ReportParser:
    """JMeter报告解析器"""

    @staticmethod
    def _safe_int(val: Any, default: int = 0) -> int:
        """Convert field to int, returning default on empty/None/invalid.

        Raises ValueError when replacement-decoded corrupt UTF-8 bytes appear in a numeric field.
        """
        if val is None or val == "" or isinstance(val, bool):
            return default
        if isinstance(val, str) and "\ufffd" in val:
            raise ValueError(f"Corrupt numeric field in JTL: {val!r}")
        try:
            return int(val)
        except (ValueError, TypeError, OverflowError):
            return default

    @staticmethod
    def _safe_str(val: Any, default: str = "") -> str:
        """Convert field to str, returning default on None."""
        if val is None:
            return default
        return str(val)

    @staticmethod
    def _reject_corrupt_text(val: Any, field_name: str, default: str = "") -> str:
        """Convert field to str and reject replacement-decoded corrupt UTF-8 bytes."""
        text = default if val is None else str(val)
        if "\ufffd" in text:
            raise ValueError(f"Corrupt {field_name} field in JTL: {text!r}")
        return text

    @staticmethod
    def _bucket_sort_key(key: str) -> int:
        """Safe sort key for time-bucket strings like '0-30s' or '-30-0s'."""
        match = re.match(r"^\s*(-?\d+)", key or "")
        return int(match.group(1)) if match else 0

    def parse_jtl(self, jtl_path: str) -> DetailedTestSummary:
        """解析JTL结果文件，返回详细的测试摘要"""
        if not os.path.exists(jtl_path):
            raise FileNotFoundError(f"JTL file not found: {jtl_path}")

        # A file JMeter is still flushing must settle first; finished reports need no wait.
        if time.time() - os.path.getmtime(jtl_path) < self.SETTLED_AFTER_SECONDS:
            self._wait_file_stable(jtl_path)

        with open(jtl_path, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
            first_line = f.readline().strip()
            f.seek(0)

            if first_line.startswith("<"):
                summary = self._parse_xml_jtl(f)
            else:
                summary = self._parse_csv_jtl(f)

        sidecar = os.path.join(os.path.dirname(jtl_path), STREAM_METRICS_FILE)
        if os.path.isfile(sidecar) and os.path.getsize(sidecar) > 0:
            summary.streaming_metrics = self.parse_stream_metrics(sidecar)
        return summary

    def parse_stream_metrics(self, jsonl_path: str) -> Optional[StreamingMetricsSummary]:
        """Stream-parse stream_metrics.jsonl into a deterministic StreamingMetricsSummary."""
        from app.services.jmeter.stream_metrics_parser import parse_stream_metrics as _parse_stream_metrics
        return _parse_stream_metrics(self, jsonl_path)

    SETTLED_AFTER_SECONDS = 2.0

    def _wait_file_stable(self, path: str, max_wait: float = 5.0, interval: float = 0.5):
        """Wait until file size stops changing (JMeter finished flushing)."""
        deadline = time.time() + max_wait
        last_size = -1
        while time.time() < deadline:
            try:
                cur_size = os.path.getsize(path)
            except OSError:
                time.sleep(interval)
                continue
            if cur_size == last_size and cur_size > 0:
                return
            last_size = cur_size
            time.sleep(interval)
        logger.debug("File stabilization timeout for %s (size=%s)", path, last_size)

    def _parse_csv_jtl(self, file) -> DetailedTestSummary:
        """解析CSV格式的JTL，生成详细的分析报告数据"""
        return self._summarize(file, self._csv_rows)

    def _parse_xml_jtl(self, file) -> DetailedTestSummary:
        """解析XML格式的JTL；流式读取，处理完的元素立即释放。"""
        return self._summarize(file, self._xml_rows)

    def _summarize(self, file, rows) -> DetailedTestSummary:
        acc = _Accumulator()
        for row in rows(file):
            acc.add(**row)
        if not acc.has_samples:
            return self._empty_summary()
        if acc.wants_second_pass():
            # The timeline and the steady window need the run's start, length and peak: known only now.
            file.seek(0)
            for row in rows(file):
                acc.add_again(**row)
        return acc.summary(self)

    def _csv_rows(self, file):
        # restval="" prevents None values in DictReader when rows are incomplete
        # (JMeter may still be flushing the CSV buffer when we start reading)
        cleaned = (line.replace("\x00", "") for line in file)
        reader = csv.DictReader(cleaned, restval="")
        try:
            fieldnames = reader.fieldnames
        except csv.Error as exc:
            raise ValueError(f"Malformed CSV header in JTL: {exc}") from exc
        if fieldnames and any("\ufffd" in name for name in fieldnames if isinstance(name, str)):
            raise ValueError("Corrupt CSV header in JTL: invalid UTF-8 bytes")
        while True:
            try:
                row = next(reader)
            except StopIteration:
                break
            except csv.Error as exc:
                raise ValueError(f"Malformed CSV row in JTL: {exc}") from exc
            yield dict(
                elapsed=self._safe_int(row.get("elapsed")),
                label=self._reject_corrupt_text(row.get("label"), "label", "Unnamed") or "Unnamed",
                success=self._reject_corrupt_text(row.get("success"), "success", "true").lower() == "true",
                code=self._safe_str(row.get("responseCode")),
                message=self._safe_str(row.get("responseMessage")),
                received=self._safe_int(row.get("bytes")),
                sent=self._safe_int(row.get("sentBytes")),
                ts=self._safe_int(row.get("timeStamp")),
                failure=self._safe_str(row.get("failureMessage")),
                connect=self._safe_int(row.get("Connect")),
                latency=self._safe_int(row.get("Latency")),
                threads=self._safe_int(row.get("allThreads")),
            )

    def _xml_rows(self, file):
        import xml.etree.ElementTree as ET

        depth = 0
        root = None
        try:
            for event, sample in ET.iterparse(file, events=("start", "end")):
                if root is None and event == "start":
                    root = sample
                if sample.tag not in {"sample", "httpSample", "sampleResult"}:
                    continue
                if event == "start":
                    depth += 1
                    continue
                depth -= 1
                if depth:
                    continue  # A nested sub-result is part of its parent's elapsed time.
                failure = next(filter(None, (item.findtext("failureMessage")
                                             for item in sample.iter("assertionResult"))), "")
                yield dict(
                    elapsed=self._safe_int(sample.get("t")),
                    label=self._reject_corrupt_text(sample.get("lb"), "label", "") or "Unnamed",
                    success=self._reject_corrupt_text(sample.get("s"), "success", "true") == "true",
                    code=sample.get("rc", ""),
                    message=sample.get("rm", ""),
                    received=self._safe_int(sample.get("by")),
                    sent=self._safe_int(sample.get("sb")),
                    ts=self._safe_int(sample.get("ts")),
                    failure=failure,
                    connect=self._safe_int(sample.get("ct")),
                    latency=self._safe_int(sample.get("lt")),
                    threads=self._safe_int(sample.get("na")),
                )
                sample.clear()
                if root is not None and root is not sample:
                    root.clear()
        except ET.ParseError as exc:
            raise ValueError(f"Truncated or malformed XML JTL: {exc}") from exc

    def _analyze_trend(self, segments: list) -> Optional[PerformanceTrend]:
        """分析性能趋势"""
        # A few samples in a ramp-up or tail segment say nothing about the trend.
        counts = sorted(s.request_count for s in segments)
        typical = counts[len(counts) // 2] if counts else 0
        segments = [s for s in segments if s.request_count >= typical * 0.1]
        if len(segments) < 3:
            return None

        def weighted(part, field):
            total = sum(s.request_count for s in part)
            return sum(getattr(s, field) * s.request_count for s in part) / total if total else 0

        # Outer thirds, so a steady climb reads as a direction rather than as noise.
        third = max(len(segments) // 3, 1)
        first_half_avg = weighted(segments[:third], "avg_response_time")
        second_half_avg = weighted(segments[-third:], "avg_response_time")
        first_half_err = weighted(segments[:third], "error_rate")
        second_half_err = weighted(segments[-third:], "error_rate")

        rt_values = [s.avg_response_time for s in segments]
        rt_variance = max(rt_values) - min(rt_values)
        rt_mean = sum(rt_values) / len(rt_values)
        fluctuation_ratio = rt_variance / rt_mean if rt_mean > 0 else 0
        middle_avg = weighted(segments[third:-third], "avg_response_time") if len(segments) > third * 2 else rt_mean
        low, high = sorted((first_half_avg, second_half_avg))
        directional = low * 0.8 <= middle_avg <= high * 1.2

        if first_half_avg > 0 and second_half_avg > first_half_avg * 1.3 and directional:
            trend = "degrading"
            growth = (second_half_avg / first_half_avg - 1) * 100
            desc = tr(f"性能呈恶化趋势，后半段平均响应时间({second_half_avg:.0f}ms)比前半段({first_half_avg:.0f}ms)增加了 {growth:.0f}%",
                      f"Getting slower: the average response time of the last part ({second_half_avg:.0f} ms) is "
                      f"{growth:.0f}% above the first part ({first_half_avg:.0f} ms)")
            if second_half_err > first_half_err * 1.5 and second_half_err > 1:
                desc += tr(f"，且后半段错误率({second_half_err:.1f}%)显著上升",
                           f", and the error rate rose clearly towards the end ({second_half_err:.1f}%)")
        elif first_half_avg > 0 and second_half_avg < first_half_avg * 0.8 and directional:
            trend = "improving"
            drop = (1 - second_half_avg / first_half_avg) * 100
            desc = tr(f"性能呈改善趋势，后半段平均响应时间({second_half_avg:.0f}ms)比前半段({first_half_avg:.0f}ms)降低了 {drop:.0f}%",
                      f"Getting faster: the average response time of the last part ({second_half_avg:.0f} ms) is "
                      f"{drop:.0f}% below the first part ({first_half_avg:.0f} ms)")
        elif fluctuation_ratio > 0.5:
            trend = "fluctuating"
            desc = tr(f"性能波动较大，响应时间在 {min(rt_values):.0f}ms ~ {max(rt_values):.0f}ms 之间大幅变化，系统稳定性不足",
                      f"Unsteady: response times swing between {min(rt_values):.0f} ms and {max(rt_values):.0f} ms")
        else:
            trend = "stable"
            desc = tr(f"性能总体稳定，前后半段平均响应时间分别为 {first_half_avg:.0f}ms 和 {second_half_avg:.0f}ms",
                      f"Steady: the average response time was {first_half_avg:.0f} ms in the first part and "
                      f"{second_half_avg:.0f} ms in the last")
            if second_half_err > 5:
                desc += tr(f"，但存在 {second_half_err:.1f}% 的持续错误率",
                           f", with a lasting error rate of {second_half_err:.1f}%")
        
        return PerformanceTrend(trend_direction=trend, description=desc)

    @staticmethod
    def _histogram_percentiles(histogram: Counter, count: int, points=(0.5, 0.9, 0.95, 0.99)) -> list:
        """Exact linear-interpolated percentiles from an integer-millisecond histogram."""
        if not count:
            return [0 for _ in points]
        wanted = {}
        for p in points:
            k = (count - 1) * p
            wanted.setdefault(int(k), None)
            wanted.setdefault(min(int(k) + 1, count - 1), None)
        targets = sorted(wanted)
        seen, index = 0, 0
        for value in sorted(histogram):
            seen += histogram[value]
            while index < len(targets) and targets[index] < seen:
                wanted[targets[index]] = value
                index += 1
            if index == len(targets):
                break
        result = []
        for p in points:
            k = (count - 1) * p
            low, high = int(k), min(int(k) + 1, count - 1)
            result.append(wanted[low] if low == high else wanted[low] * (high - k) + wanted[high] * (k - low))
        return result

    def _percentile(self, sorted_data: list, p: float) -> float:
        """计算百分位数"""
        if not sorted_data:
            return 0
        k = (len(sorted_data) - 1) * p
        f = int(k)
        c = f + 1 if f + 1 < len(sorted_data) else f
        if f == c:
            return sorted_data[f]
        return sorted_data[f] * (c - k) + sorted_data[c] * (k - f)

    def _empty_summary(self) -> DetailedTestSummary:
        return DetailedTestSummary(
            total_requests=0,
            avg_response_time=0,
            min_response_time=0,
            max_response_time=0,
            p95_response_time=0,
            p99_response_time=0,
            error_rate=0,
            throughput=0,
            received_bytes_per_sec=0,
            sent_bytes_per_sec=0,
            percentiles={"p50": 0, "p90": 0, "p95": 0, "p99": 0},
            error_details=[],
            timeline_segments=[],
            performance_trend=None,
            response_time_distribution={}
        )

    def _generate_chart_insights(self, transactions: list, total: dict) -> list[str]:
        """Generate human-readable insights from dashboard chart data."""
        insights = []
        if not total:
            return insights

        # Overall health
        error_pct = total.get("error_pct", 0)
        if error_pct == 0:
            insights.append("✅ Zero errors — test ran cleanly")
        elif error_pct < 1:
            insights.append(f"⚠️ Low error rate: {error_pct}%")
        else:
            insights.append(f"🚨 High error rate: {error_pct}% — investigate errors")

        # Throughput vs latency
        p99 = total.get("p99_response_time", 0)
        tps = total.get("throughput", 0)
        avg = total.get("avg_response_time", 0)

        if avg > 0 and p99 > 0:
            if p99 > avg * 5:
                insights.append(
                    f"📊 High tail latency: P99 ({p99}ms) is {p99/avg:.0f}x the average ({avg}ms) "
                    f"— possible GC pauses, lock contention, or external dependency slowdown"
                )
            elif p99 > avg * 3:
                insights.append(
                    f"📊 Moderate tail latency: P99 ({p99}ms) vs avg ({avg}ms)"
                )

        if tps > 0:
            insights.append(f"📈 Throughput: {tps} req/s across {total.get('sample_count', 0)} samples")

        # Identify slowest transactions
        non_total = [t for t in transactions if t["name"] != "Total" and t.get("avg_response_time", 0) > 0]
        if non_total:
            slowest = sorted(non_total, key=lambda t: t["avg_response_time"], reverse=True)[:3]
            insights.append(
                "🐌 Slowest endpoints: " +
                ", ".join(f"{t['name']} (avg={t['avg_response_time']}ms, P99={t['p99_response_time']}ms)"
                          for t in slowest)
            )

            # Error hotspots
            error_txs = [t for t in non_total if t.get("error_pct", 0) > 0]
            if error_txs:
                insights.append(
                    "🔴 Error hotspots: " +
                    ", ".join(f"{t['name']} ({t['error_pct']}%)" for t in error_txs[:5])
                )

        return insights

    def get_html_report_url(self, report_dir: Optional[str]) -> Optional[str]:
        """获取HTML报告路径"""
        if not report_dir:
            return None
        html_dir = os.path.join(report_dir, "html")
        index_path = os.path.join(html_dir, "index.html")
        if os.path.exists(index_path):
            return index_path
        return None

    @staticmethod
    def _validate_tail_lines(tail_lines: int) -> None:
        if isinstance(tail_lines, bool) or not isinstance(tail_lines, int) or not 1 <= tail_lines <= 10000:
            raise ValueError('tail_lines must be within [1, 10000]')

    @classmethod
    def _read_log_stream(cls, stream, tail_lines: int = 100) -> str:
        cls._validate_tail_lines(tail_lines)
        stream.seek(0, os.SEEK_END)
        stream.seek(max(0, stream.tell() - 65536))
        text = stream.read(65536).decode('utf-8', errors='replace')
        return ''.join(text.splitlines(keepends=True)[-tail_lines:])

    def read_log(self, log_path: str, tail_lines: int = 100) -> str:
        """读取日志文件尾部"""
        self._validate_tail_lines(tail_lines)
        if not os.path.exists(log_path):
            return ""
        with open(log_path, 'rb') as stream:
            return self._read_log_stream(stream, tail_lines)


from app.services.jmeter.jtl_accumulator import (  # noqa: E402,F401
    _Accumulator,
    _BUCKET_SECONDS,
    _MAX_SEGMENTS,
    _MCP_MAINTENANCE_LABELS,
    _MIN_STEADY_SAMPLES,
    _MIN_STEADY_SHARE,
    _RT_BANDS,
    _SLOWEST_SAMPLES,
    _TRANSACTION_MESSAGE,
    _latency_stats,
)
