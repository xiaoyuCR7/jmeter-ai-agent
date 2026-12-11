"""Streaming JTL accumulator and latency statistics helpers.

Extracted from ``report_parser.py`` while keeping all original symbols
re-exported from ``report_parser`` for 100% backward compatibility.
"""

from __future__ import annotations

import heapq
from collections import Counter, defaultdict
from typing import Optional

from app.models.schemas import DetailedTestSummary, ErrorDetail, TimelineSegment

_RT_BANDS = (
    ("0-100ms", 100),
    ("100-300ms", 300),
    ("300-500ms", 500),
    ("500ms-1s", 1000),
    ("1s-3s", 3000),
    ("3s-5s", 5000),
    (">5s", None),
)
_BUCKET_SECONDS = (5, 10, 15, 30, 60, 120, 300, 600, 1800, 3600)
_MAX_SEGMENTS = 60
_TRANSACTION_MESSAGE = "Number of samples in transaction"
# The steady window must be long enough to stand for the run; a step test only touches its peak briefly.
_MIN_STEADY_SHARE = 0.3
_MIN_STEADY_SAMPLES = 30
_SLOWEST_SAMPLES = 8

_MCP_MAINTENANCE_LABELS = frozenset({
    "mcp-lifecycle:initialize",
    "mcp-lifecycle:notifications/initialized",
    "mcp-lifecycle:session_cleanup",
})


def _latency_stats(parser, histogram: Counter, total: int, seconds: float) -> dict:
    """Latency and rate of a group of samples; None rather than 0 when the group is empty."""
    count = sum(histogram.values())
    if not count:
        return {
            "count": 0,
            "avg_response_time": None,
            "max_response_time": None,
            "p50_response_time": None,
            "p90_response_time": None,
            "p95_response_time": None,
            "p99_response_time": None,
            "throughput": 0.0,
        }
    p50, p90, p95, p99 = parser._histogram_percentiles(histogram, count)
    return {
        "count": count,
        "avg_response_time": round(total / count, 2),
        "max_response_time": max(histogram),
        "p50_response_time": round(p50, 2),
        "p90_response_time": round(p90, 2),
        "p95_response_time": round(p95, 2),
        "p99_response_time": round(p99, 2),
        "throughput": round(count / seconds, 2),
    }


class _Accumulator:
    """Streaming JTL aggregation shared by the CSV and XML readers.

    Nothing is kept per sample, so memory follows the run's length in seconds and its distinct
    response times, not its number of requests (per-sample arrays used to cost 29 bytes a request:
    gigabytes for a long soak test). Response times are integer milliseconds, so percentiles come
    exactly from histograms.

    When the run started, how long it lasted and when it was at peak concurrency are only known once
    the whole file has been read, so the timeline and the steady window are built by a second read:
    ``wants_second_pass``, then ``add_again`` for every row.
    """

    def __init__(self, *, is_maintenance: bool = False):
        self._is_maintenance = is_maintenance
        self.total = self.errors = self.received = self.sent = 0
        self.elapsed_sum = self.failed_sum = 0
        self.histogram = Counter()
        self.failed_histogram = Counter()  # Successes are the difference; failures are usually few.
        self.transactions = None  # Parent rows of Transaction Controllers, kept out of the totals.
        self.maintenance = None  # MCP handshake/cleanup rows, kept in per_label and out of tool aggregates.
        self.bands = dict.fromkeys((name for name, _ in _RT_BANDS), 0)
        self.labels = {}
        self.error_details = defaultdict(lambda: {"count": 0, "messages": [], "labels": Counter()})
        # Samples with a timestamp: what the timeline and the diagnostics are built from.
        self.timed = 0
        self.first = self.last_end = None
        self.width = 0  # Seconds per timeline segment, chosen from the run's duration.
        self.buckets = {}  # segment -> count, sum, max, errors, connect, latency, threads, wait
        self.timed_elapsed = self.connect_sum = self.latency_sum = self.wait_sum = self.new_connections = 0
        self.peak = 0
        self.peak_start = self.peak_end = None  # First and last request sent at peak concurrency.
        self.slowest = []  # Min-heap of the _SLOWEST_SAMPLES slowest requests.
        self.steady_window = None
        self.steady_groups = None

    @property
    def has_samples(self) -> bool:
        return bool(self.total or self.transactions or self.maintenance)

    def add(self, *, elapsed, label, success, code, message, received, sent, ts,
            failure="", connect=0, latency=0, threads=0):
        if message.startswith(_TRANSACTION_MESSAGE):
            # The parent repeats its children, so counting both would double every total.
            if self.transactions is None:
                self.transactions = _Accumulator()
            self.transactions.add(elapsed=elapsed, label=label, success=success, code=code, message="",
                                  received=received, sent=sent, ts=ts, failure=failure or message,
                                  connect=connect, latency=latency, threads=threads)
            return
        if not self._is_maintenance and label in _MCP_MAINTENANCE_LABELS:
            # Keep MCP handshake/cleanup metrics in per_label without diluting tool aggregates.
            if self.maintenance is None:
                self.maintenance = _Accumulator(is_maintenance=True)
            self.maintenance.add(elapsed=elapsed, label=label, success=success, code=code, message=message,
                                 received=received, sent=sent, ts=ts, failure=failure,
                                 connect=connect, latency=latency, threads=threads)
            return
        self.total += 1
        self.elapsed_sum += elapsed
        self.histogram[elapsed] += 1
        for name, limit in _RT_BANDS:
            if limit is None or elapsed < limit:
                self.bands[name] += 1
                break
        stats = self.labels.get(label)
        if stats is None:
            stats = self.labels[label] = {
                "count": 0, "errors": 0, "sum": 0, "received": 0, "histogram": Counter(),
                "failed_sum": 0, "failed_histogram": Counter(),
            }
        stats["count"] += 1
        stats["sum"] += elapsed
        stats["received"] += received
        stats["histogram"][elapsed] += 1
        if not success:
            self.failed_sum += elapsed
            self.failed_histogram[elapsed] += 1
            stats["failed_sum"] += elapsed
            stats["failed_histogram"][elapsed] += 1
            self.errors += 1
            stats["errors"] += 1
            # An assertion fails a 200 OK response; the reason is only in failureMessage.
            reason = failure or message
            key = f"{code}: {reason}" if code else reason
            if not key or key == ": ":
                key = "Unknown Error"
            detail = self.error_details[key]
            detail["count"] += 1
            detail["labels"][label] += 1
            if len(detail["messages"]) < 3:
                detail["messages"].append(reason or "No message")
        self.received += received
        self.sent += sent
        if ts > 0:
            self._add_timed(ts, elapsed, success, connect, latency, threads, label)

    def _add_timed(self, ts, elapsed, success, connect, latency, threads, label):
        if self.first is None:
            self.first, self.last_end = ts, ts + max(elapsed, 0)
        else:
            self.first = min(self.first, ts)
            self.last_end = max(self.last_end, ts + max(elapsed, 0))
        wait = max(latency - connect, 0)
        self.timed_elapsed += elapsed
        self.connect_sum += connect
        self.latency_sum += latency
        self.wait_sum += wait
        if connect > 0:
            self.new_connections += 1
        if threads > self.peak:
            self.peak, self.peak_start, self.peak_end = threads, ts, ts
        elif threads == self.peak and threads:
            self.peak_start, self.peak_end = min(self.peak_start, ts), max(self.peak_end, ts)
        # Slowest first; of equally slow requests the earliest, then the one read first.
        entry = (elapsed, -ts, -self.timed, connect, wait, label, threads, success)
        self.timed += 1
        if len(self.slowest) < _SLOWEST_SAMPLES:
            heapq.heappush(self.slowest, entry)
        elif entry > self.slowest[0]:
            heapq.heapreplace(self.slowest, entry)

    def _duration(self) -> float:
        return max((self.last_end - self.first) / 1000.0, 0.001) if self.timed else 1.0

    def _timeline(self):
        """Use the earliest start and latest end, independent of row order."""
        if not self.timed:
            return 1.0, []
        duration, width = self._duration(), self.width
        segments = []
        for index in sorted(self.buckets):
            count, total, peak, errors, connect, latency, threads, wait = self.buckets[index]
            start = index * width
            window = max(min(float(width), duration - start), 0.001)  # Tail buckets use their observed duration
            segments.append(TimelineSegment(
                time_range=f"{start}-{start + width}s",
                avg_response_time=round(total / count, 2),
                max_response_time=peak,
                throughput=round(count / window, 2),
                error_rate=round(errors / count * 100, 2),
                request_count=count,
                active_threads=threads or None,
                avg_connect_time=round(connect / count, 2),
                avg_latency=round(latency / count, 2),
                avg_wait_time=round(wait / count, 2),
            ))
        return duration, segments

    def wants_second_pass(self) -> bool:
        """Whether the file must be read again; call once every row has been added."""
        tx_wanted = self.transactions is not None and self.transactions.wants_second_pass()
        maint_wanted = self.maintenance is not None and self.maintenance.wants_second_pass()
        wanted = tx_wanted or maint_wanted
        if not self.timed:
            return wanted
        duration = self._duration()
        # Short runs need short segments: a 60 s test in 30 s buckets hides every event in it.
        self.width = next((w for w in _BUCKET_SECONDS if duration / w <= _MAX_SEGMENTS), _BUCKET_SECONDS[-1])
        if self.peak:
            seconds = max((self.peak_end - self.peak_start) / 1000.0, 0.001)
            if seconds >= duration * _MIN_STEADY_SHARE:
                self.steady_window = (self.peak_start, self.peak_end, seconds)
                # Every request in the window, and only those on a connection already open.
                self.steady_groups = {
                    reused: {"overall": [Counter(), 0], "labels": {}, "samples": 0, "failures": 0}
                    for reused in (True, False)
                }
        return True

    def add_again(self, *, elapsed, label, success, message, ts, connect=0, latency=0, threads=0, **_):
        if message.startswith(_TRANSACTION_MESSAGE):
            if self.transactions is not None:
                self.transactions.add_again(elapsed=elapsed, label=label, success=success, message="",
                                            ts=ts, connect=connect, latency=latency, threads=threads)
            return
        if not self._is_maintenance and label in _MCP_MAINTENANCE_LABELS:
            if self.maintenance is not None:
                self.maintenance.add_again(elapsed=elapsed, label=label, success=success, message=message,
                                           ts=ts, connect=connect, latency=latency, threads=threads)
            return
        if ts <= 0 or not self.width:
            return
        index = (ts - self.first) // (self.width * 1000)
        bucket = self.buckets.get(index)
        if bucket is None:
            bucket = self.buckets[index] = [0, 0, 0, 0, 0, 0, 0, 0]
        bucket[0] += 1
        bucket[1] += elapsed
        bucket[2] = max(bucket[2], elapsed)
        bucket[3] += 0 if success else 1
        bucket[4] += connect
        bucket[5] += latency
        bucket[6] = max(bucket[6], threads)
        bucket[7] += max(latency - connect, 0)
        if self.steady_window is None or not self.steady_window[0] <= ts <= self.steady_window[1]:
            return
        for reused_only, group in self.steady_groups.items():
            if reused_only and connect:
                continue
            group["samples"] += 1
            if not success:
                group["failures"] += 1
                continue
            for target in (group["overall"], group["labels"].setdefault(label, [Counter(), 0])):
                target[0][elapsed] += 1
                target[1] += elapsed

    def _steady(self, parser) -> tuple[Optional[dict], Optional[dict]]:
        """The window at peak concurrency, and what the run measured inside it."""
        if self.steady_window is None:
            return None, None
        start, end, seconds = self.steady_window
        # A new connection costs far more than the request it carries; the first request of a
        # late-starting user would otherwise set the steady P99. Without keep-alive none are reused.
        group = self.steady_groups[True]
        if group["samples"] < _MIN_STEADY_SAMPLES:
            group = self.steady_groups[False]
        if group["samples"] < _MIN_STEADY_SAMPLES:
            return None, None
        window = {
            "start_s": round((start - self.first) / 1000.0, 1),
            "end_s": round((end - self.first) / 1000.0, 1),
            "seconds": round(seconds, 1),
        }
        stats = _latency_stats(parser, group["overall"][0], group["overall"][1], seconds)
        stats["error_rate"] = round(group["failures"] / group["samples"] * 100, 2)
        stats["labels"] = {
            name: _latency_stats(parser, values[0], values[1], seconds)
            for name, values in group["labels"].items()
        }
        return window, stats

    def _diagnostics(self, parser, duration: float) -> Optional[dict]:
        if not self.timed:
            return None
        count = self.timed
        window, steady = self._steady(parser)
        return {
            "load": {"peak_threads": self.peak or None, "duration_seconds": round(duration, 1),
                     "steady_window": window},
            "steady": steady,
            "timing": {
                "avg_connect_time": round(self.connect_sum / count, 2),
                "avg_latency": round(self.latency_sum / count, 2),
                "avg_wait_time": round(self.wait_sum / count, 2),
                "avg_download_time": round((self.timed_elapsed - self.latency_sum) / count, 2),
                "new_connections": self.new_connections,
                "avg_connect_when_new": (
                    round(self.connect_sum / self.new_connections, 2) if self.new_connections else None
                ),
            },
            "slowest": [
                {
                    "offset_s": round((-negative_ts - self.first) / 1000.0, 1),
                    "elapsed": elapsed,
                    "connect": connect,
                    "wait": wait,
                    "label": label,
                    "threads": threads,
                    "success": bool(success),
                }
                for elapsed, negative_ts, _, connect, wait, label, threads, success
                in sorted(self.slowest, reverse=True)
            ],
        }

    def summary(self, parser) -> DetailedTestSummary:
        if not self.total:
            if self.transactions is not None:
                return self.transactions.summary(parser)  # The plan only recorded parent samples.
            if self.maintenance is not None:
                return self.maintenance.summary(parser)  # Handshake failed before any tool sample ran.
            return parser._empty_summary()
        duration, segments = self._timeline()
        per_label = {}
        for label, stats in self.labels.items():
            p90, p95, p99 = parser._histogram_percentiles(stats["histogram"], stats["count"], (0.9, 0.95, 0.99))
            per_label[label] = {
                "count": stats["count"],
                "avg_response_time": round(stats["sum"] / stats["count"], 2),
                "min_response_time": min(stats["histogram"]),
                "max_response_time": max(stats["histogram"]),
                "p90_response_time": round(p90, 2),
                "p95_response_time": round(p95, 2),
                "p99_response_time": round(p99, 2),
                "error_rate": round(stats["errors"] / stats["count"] * 100, 2),
                "throughput": round(stats["count"] / duration, 2),
                "bytes_per_sec": round(stats["received"] / duration, 2),
                "success": _latency_stats(
                    parser,
                    stats["histogram"] - stats["failed_histogram"],
                    stats["sum"] - stats["failed_sum"],
                    duration,
                ),
            }
        if self.transactions is not None:
            for label, stats in (self.transactions.summary(parser).per_label or {}).items():
                per_label.setdefault(label, {**stats, "is_transaction": True})
        if self.maintenance is not None:
            for label, stats in (self.maintenance.summary(parser).per_label or {}).items():
                per_label.setdefault(label, {**stats, "is_maintenance": True})
        p50, p90, p95, p99 = (round(v, 2) for v in parser._histogram_percentiles(self.histogram, self.total))
        errors = [
            ErrorDetail(
                error_type=key[:100],
                count=data["count"],
                percentage=round(data["count"] / self.total * 100, 2),
                sample_messages=data["messages"][:3],
                labels=dict(data["labels"].most_common(5)),
            )
            for key, data in sorted(self.error_details.items(), key=lambda x: x[1]["count"], reverse=True)[:10]
        ]
        return DetailedTestSummary(
            total_requests=self.total,
            avg_response_time=round(self.elapsed_sum / self.total, 2),
            min_response_time=min(self.histogram),
            max_response_time=max(self.histogram),
            p95_response_time=p95,
            p99_response_time=p99,
            error_rate=round(self.errors / self.total * 100, 2),
            throughput=round(self.total / duration, 2),
            received_bytes_per_sec=round(self.received / duration, 2),
            sent_bytes_per_sec=round(self.sent / duration, 2),
            percentiles={"p50": p50, "p90": p90, "p95": p95, "p99": p99},
            error_details=errors,
            timeline_segments=segments,
            performance_trend=parser._analyze_trend(segments),
            response_time_distribution={k: round(v / self.total * 100, 2) for k, v in self.bands.items() if v > 0},
            per_label=per_label or None,
            success=_latency_stats(
                parser,
                self.histogram - self.failed_histogram,
                self.elapsed_sum - self.failed_sum,
                duration,
            ),
            diagnostics=self._diagnostics(parser, duration),
        )
