"""Validators — extract numeric claims from LLM output and verify against ground-truth facts.

The rule is simple: LLM is allowed to make numeric statements, but every statement
must be re-derivable from the FactSheet. If it cannot be re-derived, it is rejected.
"""

import math
import re
import logging
from typing import Iterable, Optional
from dataclasses import dataclass

from app.models.schemas import FactSheet, MetricClaim, ValidationResult

logger = logging.getLogger(__name__)


# Tolerance for floating point comparison
DEFAULT_TOLERANCE = 0.05  # 5% relative or absolute
ABSOLUTE_TOLERANCE_MS = 50  # Most a rounded response time may be off by ("1.2 s" for 1234 ms)...
MIN_ABSOLUTE_MS = 5  # ...shrinking with the value, so 55 ms never passes for a 10 ms request.
RESPONSE_TIME_METRICS = (
    "avg_response_time", "max_response_time", "p99", "p95", "p90", "p50",
    "ttft_p50", "ttft_p90", "ttft_p95", "ttft_p99", "ttft_avg", "ttft_max",
    "tpot_avg", "tpot_p95",
)


# Only these may stand between a metric and its value. "P99 恶化了 30%" or "P95、P99 分别为" are
# not statements of the metric's value, and an open gap would read them as if they were.
_GAP = (r"(?:\s|[:：=≈~（(]|[*_]|响应时间|耗时|延迟|实测|实际|整体|总体|约为|大约|大概|约|为|是|达到|高达|达|仅"
        r"|response\s+times?|latency|overall|measured|reached|around|about|approximately|roughly|only"
        r"|of|is|was|were|at)*")
# A number followed by a range mark is a time span ("错误率 5-10 s 为 72%"), not the metric's value.
# "30 线程" or "30 users" is a load, not the metric's value ("49 TPS（30 线程）" once read as 30 TPS).
_NOT_VALUE = (r"(?!\s*(?:[%％倍\-–—~至到]|\d|\.\d|x\b|times"
              r"|个?线程|个?用户|并发|threads?\b|users?\b|vus?\b))")
_NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
_INT_NUM = r"(\d{1,3}(?:,\d{3})+|\d+)"
_TIME = _GAP + _NUM + r"[*_]*\s*(ms/tok(?:en)?|毫秒/tok(?:en)?|ms|毫秒|seconds?\b|s\b|秒)?" + _NOT_VALUE
_RATE = _GAP + _NUM + r"[*_]*\s*(req/s|requests?/s(?:ec)?|rps|tps|请求/秒)?" + _NOT_VALUE
_TOKEN_RATE = _GAP + _NUM + r"[*_]*\s*(tok/s|tokens?/s(?:ec)?|token/秒|词元/秒)?" + _NOT_VALUE
_PERCENT = _GAP + _NUM + r"[*_]*\s*(%|％|percent)?(?!\s*(?:[倍\-–—~至到]|\d|\.\d|x\b|times))"
_TTFT_PREFIX = r"(?:(?<![a-z])ttft|首字(?:延迟|耗时)?(?:\s*[（(]\s*ttft\s*[）)])?)"
_TPOT_PREFIX = r"(?:(?<![a-z])tpot|单\s*token\s*(?:延迟|耗时)(?:\s*[（(]\s*tpot\s*[）)])?)"
_P_SEP = r"(?:[\s_/\-]|[*_])*[（(]?\s*"

# A clause that names another run or a target may quote its numbers.
_COMPARISON = re.compile(
    r"基线|上次|上一次|之前|此前|历史|以前|前一次|对比|相比|较|比|从|由|需求|目标|阈值|要求|限值|上限|预期|SLA"
    r"|baseline|previous|prior|earlier|last\s+run|history|compared|than|from|versus|vs\.?|target|requirement"
    r"|threshold|limit|expected|goal", re.IGNORECASE)
_OVERALL = re.compile(r"整体|总体|全部请求|所有请求|全局|overall|in\s+total|all\s+requests", re.IGNORECASE)
_SEGMENT_END = re.compile(r"[，,、]")
_CONTINUATION_SEP_RE = re.compile(r'[\s,;:、，；：\-–—/|()（）\[\]【】]+')
_CONTINUATION_EN_WORDS = frozenset({
    "and", "or", "but", "with", "plus", "while", "whereas", "then", "also",
    "vs", "vs.", "versus", "compared", "than", "from", "to", "at", "of",
    "for", "in", "is", "was", "are", "were", "the", "a", "an",
})
_CONTINUATION_ZH_TOKENS = (
    "以及", "同时", "并且", "但是", "其中", "对比", "相比",
    "和", "与", "及", "且", "并", "而", "但", "其", "为", "是", "的", "较", "比",
)


_MARKDOWN_EMPHASIS_RE = re.compile(r'(?<!\w)[*_]+|[*_]+(?!\w)')


def _is_continuation_only(text: str) -> bool:
    """Linear-time check that intervening text contains only continuation words/punctuation."""
    normalized = _MARKDOWN_EMPHASIS_RE.sub(' ', text)
    for part in _CONTINUATION_SEP_RE.split(normalized):
        if not part:
            continue
        if part.lower() in _CONTINUATION_EN_WORDS:
            continue
        pos = 0
        end = len(part)
        while pos < end:
            for tok in _CONTINUATION_ZH_TOKENS:
                if part.startswith(tok, pos):
                    pos += len(tok)
                    break
            else:
                return False
    return True
_AFTER_CONJUNCTION = re.compile(r"\b(?:and|but|while|whereas|versus|vs\.?)\b|而|但|且|以及|对比|相比", re.I)
_CLAUSE_END = re.compile(r"[。；;！？!?\n]|\.(?=\s|$)|，(?=\s*(?:而|但|其中|整体|总体))")


_SUBJECT_BASELINE = re.compile(r"基线|\bbaseline(?:\s+(?:run|test|execution|result|value)s?)?\b", re.I)
_SUBJECT_PREVIOUS = re.compile(r"上次|上一次|之前|此前|历史|以前|前一次|\b(?:(?:previous|prior|earlier)(?:\s+(?:run|test|execution|result|value)s?)?|last\s+run|history)\b", re.I)
_SUBJECT_REQUIREMENT = re.compile(r"需求|目标|阈值|要求|限值|上限|预期|\b(?:target|requirement|threshold|limit|expected|goal|sla)\b", re.I)
_SUBJECT_CURRENT = re.compile(r"本次|当前|\b(?:current(?:\s+(?:run|test|execution|result|value)s?)?|this\s+run)\b", re.I)
_COMPARISON_INTRO = re.compile(
    r"(?:(?:对比|相比|compared\s+(?:with|to))\s+(?:the\s+)?(?:基线|上次|baseline|previous))"
    r"|(?:(?:较|比|versus|\bvs\.?)\s+(?:the\s+)?(?:基线|上次|baseline|previous)"
    r"(?=\s*[,，]|\s+(?:整体|总体|全部请求|所有请求|全局|本次|当前|overall|current|this\s+run)\b))",
    re.I,
)


def _detect_subject(text: str) -> Optional[str]:
    """Identify the run subject ('baseline'|'previous'|'requirement'|'current') owning a phrase, or None."""
    if not text:
        return None
    # Strip introductory comparison phrases like "Compared with the baseline ..." that qualify a current claim,
    # while preserving "vs baseline P95 500 ms" where "baseline" introduces another measurement.
    cleaned = _COMPARISON_INTRO.sub("", text)
    hits: list[tuple[int, str]] = []
    for pat, subj in (
        (_SUBJECT_BASELINE, "baseline"),
        (_SUBJECT_PREVIOUS, "previous"),
        (_SUBJECT_REQUIREMENT, "requirement"),
        (_SUBJECT_CURRENT, "current"),
    ):
        for m in pat.finditer(cleaned):
            hits.append((m.end(), subj))
    if not hits:
        return None
    hits.sort(key=lambda item: item[0])
    return hits[-1][1]


@dataclass
class _Span:
    claim: MetricClaim
    start: int
    end: int
    table_subject: Optional[str] = None  # 'baseline' | 'previous' | 'requirement' | 'current' | None
    table_overall: bool = False


class MetricClaimExtractor:
    """Extract numeric metric claims from analysis text, in Chinese or English."""

    # metric_name_pattern -> (canonical_name, unit)
    METRIC_PATTERNS = [
        # Streaming / AI metrics MUST appear before generic p99/p95/p90/p50/avg/max/throughput/error_rate
        # so claimed_ranges prevents generic patterns from double-matching "TTFT P95 420ms".
        (_TTFT_PREFIX + _P_SEP + r"p99[）)]?" + _TIME, "ttft_p99", "ms"),
        (_TTFT_PREFIX + _P_SEP + r"p95[）)]?" + _TIME, "ttft_p95", "ms"),
        (_TTFT_PREFIX + _P_SEP + r"p90[）)]?" + _TIME, "ttft_p90", "ms"),
        (_TTFT_PREFIX + _P_SEP + r"(?:p50|median)[）)]?" + _TIME, "ttft_p50", "ms"),
        (r"(?:(?<![a-z])(?:max|maximum|peak)[\s_\-]*ttft|" + _TTFT_PREFIX + r"[\s_\-]*(?:max|maximum|peak)|最大首字(?:延迟|耗时))" + _TIME, "ttft_max", "ms"),
        (r"(?:(?<![a-z])(?:average|avg|mean)[\s_\-]*ttft|" + _TTFT_PREFIX + r"[\s_\-]*(?:average|avg|mean)|平均首字(?:延迟|耗时)|首字平均(?:延迟|耗时)|" + _TTFT_PREFIX + r")" + _TIME, "ttft_avg", "ms"),
        (_TPOT_PREFIX + _P_SEP + r"p95[）)]?" + _TIME, "tpot_p95", "ms"),
        (r"(?:(?<![a-z])(?:average|avg|mean)[\s_\-]*tpot|" + _TPOT_PREFIX + r"[\s_\-]*(?:average|avg|mean)|平均\s*tpot|单\s*token\s*(?:平均)?(?:延迟|耗时)|" + _TPOT_PREFIX + r")" + _TIME, "tpot_avg", "ms"),
        (r"(?:(?<![a-z])tokens?\s*(?:/\s*s(?:ec)?|per\s+second|throughput|吞吐量?|生成速率)|(?<![a-z\d.])(?<![\d.]\s)tok/s|token\s*吞吐量?)" + _TOKEN_RATE, "tokens_per_sec", "tok/s"),
        (r"(?:流中断率|断流率|(?<![a-z])stream\s+interruption\s+rate|(?<![a-z])interruption\s+rate)" + _PERCENT, "stream_interruption_rate", "%"),
        (r"(?<![a-z])p99" + _TIME, "p99", "ms"),
        (r"(?<![a-z])p95" + _TIME, "p95", "ms"),
        (r"(?<![a-z])p90" + _TIME, "p90", "ms"),
        (r"(?<![a-z])p50" + _TIME, "p50", "ms"),
        (r"(?<![a-z])median" + _TIME, "p50", "ms"),
        (r"平均(?:响应时间|延迟|耗时)" + _TIME, "avg_response_time", "ms"),
        (r"(?<![a-z])(?:average|avg|mean)\s+(?:response\s+times?|latency)" + _TIME, "avg_response_time", "ms"),
        (r"最大(?:响应时间|延迟|耗时)" + _TIME, "max_response_time", "ms"),
        (r"(?<![a-z])(?:max|maximum|peak)\s+(?:response\s+times?|latency)" + _TIME, "max_response_time", "ms"),
        (r"吞吐量?" + _RATE, "throughput", "req/s"),
        (r"(?<![a-z])throughput" + _RATE, "throughput", "req/s"),
        # After a number, TPS is that number's unit, not the name of the next one.
        (r"(?<![a-z\d.])(?<![\d.]\s)TPS" + _RATE, "throughput", "req/s"),
        (r"(?<![a-z\d.])(?<![\d.]\s)RPS" + _RATE, "throughput", "req/s"),
        (r"错误率" + _PERCENT, "error_rate", "%"),
        (r"(?<![a-z])(?:error|failure)\s+rate" + _PERCENT, "error_rate", "%"),
        (r"总请求数?" + _GAP + _INT_NUM + r"(?![\d.%％倍]|,\d)", "total_requests", ""),
        (r"(?<![a-z])total\s+(?:of\s+)?requests" + _GAP + _INT_NUM + r"(?![\d.%％倍]|,\d)", "total_requests", ""),
    ]

    # Value-first phrasing (e.g. "0.2% error rate", "84.5 TPS", "42.5 tok/s", "1.5% 断流率").
    # Evaluated AFTER _table_spans so Markdown comparison tables preserve column subject tags
    # (baseline vs current) instead of having bare unit cells claimed as current-run prose.
    VALUE_FIRST_PATTERNS = [
        (r"(?<![\d.,])" + _NUM + r"[*_]*\s*(%|％|percent)[*_]*\s*(?:的)?\s*(?:流中断率|断流率|(?:stream\s+interruption\s+rate|interruption\s+rate)\b)", "stream_interruption_rate", "%"),
        (r"(?<![\d.,])" + _NUM + r"[*_]*\s*(%|％|percent)[*_]*\s*(?:的)?\s*(?:错误率|(?:error|failure)\s+rate\b)", "error_rate", "%"),
        (r"(?<![\d.,])" + _NUM + r"[*_]*\s*((?:tok/s|tokens?/s(?:ec)?)\b|token/秒|词元/秒)", "tokens_per_sec", "tok/s"),
        (r"(?<![\d.,])" + _NUM + r"[*_]*\s*((?:req/s|requests?/s(?:ec)?|rps|tps)\b|请求/秒)", "throughput", "req/s"),
    ]

    _VALUE_FIRST_EXCLUDED_PREFIX = re.compile(
        r"(?:[-–—~至到]|(?:提升|提高|增加|增长|上升|降低|下降|减少|变化|波动|改善|恶化|多|少|高|低)了?|"
        r"\b(?:increased|decreased|dropped|grew|rose|fell|improved|degraded|changed|up|down)(?:\s+by)?)"
        r"\s*$",
        re.IGNORECASE,
    )

    def extract(self, text: str) -> list[MetricClaim]:
        """Extract all metric claims from analysis text."""
        return [span.claim for span in self.spans(text)]

    def _collect_pattern_spans(
        self,
        text: str,
        patterns: list[tuple[str, str, str]],
        code: list[tuple[int, int]],
        claimed_ranges: list[tuple[int, int]],
        *,
        is_value_first: bool = False,
    ) -> list[_Span]:
        out: list[_Span] = []
        for pattern, canonical_name, default_unit in patterns:
            for match in re.finditer(pattern, text, re.IGNORECASE):
                if any(start <= match.start(1) < end for start, end in code):
                    continue
                if any(not (match.end() <= s or match.start() >= e) for s, e in claimed_ranges):
                    continue
                if is_value_first:
                    prefix = text[max(0, match.start() - 32):match.start()]
                    if self._VALUE_FIRST_EXCLUDED_PREFIX.search(prefix):
                        continue
                value_str = match.group(1)
                unit_group = match.group(2) if match.lastindex and match.lastindex >= 2 else None
                try:
                    value = float(value_str.replace(",", ""))
                except ValueError:
                    continue

                unit = default_unit
                if unit_group:
                    unit = self._normalize_unit(unit_group)

                # Convert seconds to milliseconds if needed
                if unit == "s" and canonical_name in RESPONSE_TIME_METRICS:
                    value *= 1000
                    unit = "ms"
                if not math.isfinite(value):
                    continue

                claimed_ranges.append((match.start(), match.end()))
                out.append(_Span(MetricClaim(
                    metric_name=canonical_name,
                    claimed_value=value,
                    unit=unit,
                    context=text[max(0, match.start() - 20):match.end() + 20],
                ), match.start(), match.end()))
        return out

    def spans(self, text: str) -> list[_Span]:
        """The claims with where they stand, so the validator can read the clause around each."""
        claimed_ranges: list[tuple[int, int]] = []
        # Inline code quotes the plan or a setting (`throughput=3000`), not a measured value.
        code = [(m.start(), m.end()) for m in re.finditer(r"`[^`\n]*`", text)]
        spans = self._collect_pattern_spans(text, self.METRIC_PATTERNS, code, claimed_ranges)
        for tspan in self._table_spans(text, code, claimed_ranges):
            spans.append(tspan)
            claimed_ranges.append((tspan.start, tspan.end))
        spans.extend(self._collect_pattern_spans(text, self.VALUE_FIRST_PATTERNS, code, claimed_ranges, is_value_first=True))
        return sorted(spans, key=lambda span: span.start)

    _TABLE_METRIC_CELLS = (
        (re.compile(r"^(?:(?:ttft|首字(?:延迟|耗时)?(?:\s*[（(]\s*ttft\s*[）)])?)[\s_/\-]*[（(]?\s*p99[）)]?)$", re.I), "ttft_p99", "ms"),
        (re.compile(r"^(?:(?:ttft|首字(?:延迟|耗时)?(?:\s*[（(]\s*ttft\s*[）)])?)[\s_/\-]*[（(]?\s*p95[）)]?)$", re.I), "ttft_p95", "ms"),
        (re.compile(r"^(?:(?:ttft|首字(?:延迟|耗时)?(?:\s*[（(]\s*ttft\s*[）)])?)[\s_/\-]*[（(]?\s*p90[）)]?)$", re.I), "ttft_p90", "ms"),
        (re.compile(r"^(?:(?:ttft|首字(?:延迟|耗时)?(?:\s*[（(]\s*ttft\s*[）)])?)[\s_/\-]*[（(]?\s*(?:p50|median)[）)]?)$", re.I), "ttft_p50", "ms"),
        (re.compile(r"^(?:(?:max|maximum|peak)[\s_\-]*ttft|ttft[\s_\-]*(?:max|maximum|peak)|最大首字(?:延迟|耗时))$", re.I), "ttft_max", "ms"),
        (re.compile(r"^(?:(?:average|avg|mean)[\s_\-]*ttft|ttft[\s_\-]*(?:average|avg|mean)|平均首字(?:延迟|耗时)|ttft)$", re.I), "ttft_avg", "ms"),
        (re.compile(r"^(?:(?:tpot|单\s*token\s*(?:延迟|耗时)(?:\s*[（(]\s*tpot\s*[）)])?)[\s_/\-]*[（(]?\s*p95[）)]?)$", re.I), "tpot_p95", "ms"),
        (re.compile(r"^(?:(?:average|avg|mean)[\s_\-]*tpot|tpot[\s_\-]*(?:average|avg|mean)|平均\s*tpot|tpot)$", re.I), "tpot_avg", "ms"),
        (re.compile(r"^(?:tokens?\s*(?:/\s*s(?:ec)?|per\s+second|throughput|吞吐量?)|tok/s)$", re.I), "tokens_per_sec", "tok/s"),
        (re.compile(r"^(?:流中断率|断流率|stream\s*interruption\s*rate|interruption\s*rate)$", re.I), "stream_interruption_rate", "%"),
        (re.compile(r"^(?:p99(?:\s*(?:latency|response\s*time|延迟|耗时|响应时间))?)$", re.I), "p99", "ms"),
        (re.compile(r"^(?:p95(?:\s*(?:latency|response\s*time|延迟|耗时|响应时间))?)$", re.I), "p95", "ms"),
        (re.compile(r"^(?:p90(?:\s*(?:latency|response\s*time|延迟|耗时|响应时间))?)$", re.I), "p90", "ms"),
        (re.compile(r"^(?:(?:p50|median)(?:\s*(?:latency|response\s*time|延迟|耗时|响应时间))?)$", re.I), "p50", "ms"),
        (re.compile(r"^(?:平均(?:响应时间|延迟|耗时)|(?:average|avg|mean)\s*(?:response\s*times?|latency))$", re.I), "avg_response_time", "ms"),
        (re.compile(r"^(?:最大(?:响应时间|延迟|耗时)|(?:max|maximum|peak)\s*(?:response\s*times?|latency))$", re.I), "max_response_time", "ms"),
        (re.compile(r"^(?:吞吐量?|throughput|tps|rps)$", re.I), "throughput", "req/s"),
        (re.compile(r"^(?:错误率|(?:error|failure)\s*rate)$", re.I), "error_rate", "%"),
        (re.compile(r"^(?:总请求数?|total\s*(?:of\s*)?requests)$", re.I), "total_requests", ""),
    )
    _TABLE_SEP_ROW = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")
    _CELL_VALUE_RE = re.compile(
        r"^\s*(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(ms/tok(?:en)?|毫秒/tok(?:en)?|ms|毫秒|seconds?\b|s\b|秒|req/s|requests?/s(?:ec)?|rps|tps|请求/秒|tok/s|tokens?/s(?:ec)?|token/秒|词元/秒|%|％|percent)?\s*$",
        re.I,
    )

    _DECLARED_UNIT_RE = re.compile(
        r"\s*[（(](ms/tok(?:en)?|毫秒/tok(?:en)?|ms|毫秒|seconds?|s|秒|req/s|requests?/s(?:ec)?|rps|tps|请求/秒|tok/s|tokens?/s(?:ec)?|token/秒|词元/秒|%|％|percent)[）)]\s*$",
        re.I,
    )

    def _match_table_metric_name(self, cell_text: str):
        cleaned = re.sub(r"[*_`]", "", cell_text).strip()
        declared_unit = None
        unit_match = self._DECLARED_UNIT_RE.search(cleaned)
        if unit_match:
            declared_unit = self._normalize_unit(unit_match.group(1))
            cleaned = cleaned[:unit_match.start()].strip()
        for pat, canonical, default_unit in self._TABLE_METRIC_CELLS:
            if pat.match(cleaned):
                return canonical, (declared_unit or default_unit)
        stripped = re.sub(r"\s*[（(][^）)]*[）)]\s*$", "", cleaned).strip()
        if stripped != cleaned:
            for pat, canonical, default_unit in self._TABLE_METRIC_CELLS:
                if pat.match(stripped):
                    return canonical, (declared_unit or default_unit)
        return None

    def _table_spans(self, text: str, code: list[tuple[int, int]], existing_ranges: list[tuple[int, int]]) -> list[_Span]:
        """Extract metric claims from same-row Markdown table cells without crossing newlines."""
        spans: list[_Span] = []
        col_headers: dict[int, tuple[str, str]] = {}
        # col_idx -> (subject, declared_unit, is_overall)
        col_meta: dict[int, tuple[str, Optional[str], bool]] = {}
        pending_headers: dict[int, tuple[str, str]] | None = None
        pending_meta: dict[int, tuple[str, Optional[str], bool]] | None = None
        offset = 0

        def _overlaps(start: int, end: int) -> bool:
            return any(not (end <= s or start >= e) for s, e in existing_ranges)

        def _parse_column_meta(header_text: str) -> Optional[tuple[str, Optional[str], bool]]:
            cleaned = re.sub(r"[*_`]", "", header_text).strip()
            declared_unit = None
            unit_match = self._DECLARED_UNIT_RE.search(cleaned)
            if unit_match:
                declared_unit = self._normalize_unit(unit_match.group(1))
            is_overall = bool(_OVERALL.search(cleaned))
            # Classify the primary subject outside parenthetical qualifiers so "Current (vs. baseline)" -> "current".
            primary = re.sub(r"\([^)]*\)", "", cleaned).strip()
            if _SUBJECT_CURRENT.search(primary):
                return ("current", declared_unit, is_overall)
            if _SUBJECT_BASELINE.search(primary):
                return ("baseline", declared_unit, is_overall)
            if _SUBJECT_PREVIOUS.search(primary):
                return ("previous", declared_unit, is_overall)
            if _SUBJECT_REQUIREMENT.search(primary):
                return ("requirement", declared_unit, is_overall)
            role_only = _OVERALL.sub("", primary).strip()
            if re.match(r"^(?:value|(?:actual|measured)(?:\s+value)?|数值|值|实测值?|实际值?)$", role_only, re.I):
                return ("current", declared_unit, is_overall)
            return None

        for line in text.splitlines(keepends=True):
            line_start = offset
            offset += len(line)
            stripped = line.strip()
            if "|" not in stripped:
                col_headers = {}
                col_meta = {}
                pending_headers = None
                pending_meta = None
                continue
            if self._TABLE_SEP_ROW.match(stripped):
                if pending_headers is not None:
                    col_headers = pending_headers
                if pending_meta is not None:
                    col_meta = pending_meta
                pending_headers = None
                pending_meta = None
                continue

            # Split row into (cell_text, cell_start, cell_end)
            parts = line.rstrip("\r\n").split("|")
            cursor = line_start
            raw_cells = []
            for part in parts:
                raw_cells.append((part, cursor, cursor + len(part)))
                cursor += len(part) + 1
            if raw_cells and not raw_cells[0][0].strip():
                raw_cells = raw_cells[1:]
            if raw_cells and not raw_cells[-1][0].strip():
                raw_cells = raw_cells[:-1]
            cells = raw_cells

            header_map: dict[int, tuple[str, str]] = {}
            meta_map: dict[int, tuple[str, Optional[str], bool]] = {}
            for idx, (cell_text, _, _) in enumerate(cells):
                matched = self._match_table_metric_name(cell_text)
                if matched:
                    header_map[idx] = matched
                meta = _parse_column_meta(cell_text)
                if meta:
                    meta_map[idx] = meta

            # Key-value row: | Metric | Value | or | Metric | Baseline | Current |
            row_emitted_cols: set[int] = set()
            for idx in range(len(cells) - 1):
                matched = self._match_table_metric_name(cells[idx][0])
                if not matched:
                    continue
                canonical, metric_unit = matched
                for val_idx in range(idx + 1, len(cells)):
                    if self._match_table_metric_name(cells[val_idx][0]):
                        break
                    # When the table header declares explicit value columns (e.g. Baseline, Current),
                    # skip unrelated numeric columns such as Threads.
                    if col_meta and val_idx not in col_meta:
                        continue
                    val_text, val_start, val_end = cells[val_idx]
                    cleaned_val = re.sub(r"[*_]", "", val_text).strip()
                    m = self._CELL_VALUE_RE.match(cleaned_val)
                    if not m:
                        continue
                    if any(s <= val_start < e for s, e in code) or _overlaps(val_start, val_end):
                        continue
                    col_subj, col_unit, col_overall = col_meta.get(val_idx, (None, None, False))
                    try:
                        value = float(m.group(1).replace(",", ""))
                    except ValueError:
                        continue
                    unit = self._normalize_unit(m.group(2)) if m.group(2) else (col_unit or metric_unit)
                    if unit == "s" and canonical in RESPONSE_TIME_METRICS:
                        value *= 1000
                        unit = "ms"
                    if not math.isfinite(value):
                        continue
                    existing_ranges.append((val_start, val_end))
                    row_emitted_cols.add(val_idx)
                    spans.append(_Span(MetricClaim(
                        metric_name=canonical,
                        claimed_value=value,
                        unit=unit,
                        context=text[max(0, line_start):min(len(text), val_end + 10)],
                    ), val_start, val_end, table_subject=col_subj, table_overall=col_overall))
                    if not col_meta:
                        break

            # Columnar data row: header defined metric columns above a separator row
            if col_headers:
                for col_idx, (canonical, metric_unit) in col_headers.items():
                    if col_idx in row_emitted_cols or col_idx >= len(cells):
                        continue
                    val_text, val_start, val_end = cells[col_idx]
                    cleaned_val = re.sub(r"[*_]", "", val_text).strip()
                    m = self._CELL_VALUE_RE.match(cleaned_val)
                    if not m:
                        continue
                    if any(s <= val_start < e for s, e in code) or _overlaps(val_start, val_end):
                        continue
                    col_subj, col_unit, col_overall = col_meta.get(col_idx, (None, None, False))
                    try:
                        value = float(m.group(1).replace(",", ""))
                    except ValueError:
                        continue
                    unit = self._normalize_unit(m.group(2)) if m.group(2) else (col_unit or metric_unit)
                    if unit == "s" and canonical in RESPONSE_TIME_METRICS:
                        value *= 1000
                        unit = "ms"
                    if not math.isfinite(value):
                        continue
                    existing_ranges.append((val_start, val_end))
                    spans.append(_Span(MetricClaim(
                        metric_name=canonical,
                        claimed_value=value,
                        unit=unit,
                        context=text[max(0, line_start):min(len(text), val_end + 10)],
                    ), val_start, val_end, table_subject=col_subj, table_overall=col_overall))

            if not row_emitted_cols:
                pending_headers = header_map if header_map else None
                pending_meta = meta_map if meta_map else None
            else:
                pending_headers = None
                pending_meta = None

        return spans

    @staticmethod
    def _normalize_unit(unit_str: str) -> str:
        u = unit_str.lower().strip()
        if u in ("ms", "毫秒", "ms/tok", "ms/token", "毫秒/tok", "毫秒/token"):
            return "ms"
        if u in ("s", "秒", "second", "seconds"):
            return "s"
        if u in ("req/s", "rps", "tps", "请求/秒") or u.startswith("request"):
            return "req/s"
        if u in ("tok/s", "tokens/s", "token/s", "tokens/sec", "token/sec", "token/秒", "词元/秒"):
            return "tok/s"
        if u in ("%", "％", "percent"):
            return "%"
        return u


_SCOPE_KEYS = {"p99": "p99_response_time", "p95": "p95_response_time", "p90": "p90_response_time",
               "p50": "p50_response_time", "total_requests": "count"}


class FactValidator:
    """Validate LLM analysis claims against a deterministic FactSheet.

    Each claim is read with its clause. A clause that names a request is checked against that
    request only; one that says "overall" against the whole run only; one that names a baseline,
    an earlier run or a target may also quote ``extra_values``. Anything else may match any scope
    the run measured, and is counted as unbound.
    """

    def __init__(self, tolerance: float = DEFAULT_TOLERANCE, absolute_ms: float = ABSOLUTE_TOLERANCE_MS):
        self.tolerance = tolerance
        self.absolute_ms = absolute_ms
        self.extractor = MetricClaimExtractor()

    @staticmethod
    def _get_fact_value(fact: FactSheet, metric_name: str) -> Optional[float]:
        """Resolve a canonical metric name to its ground-truth value."""
        if metric_name == "total_requests":
            return float(fact.total_requests)
        if metric_name == "avg_response_time":
            return fact.avg_response_time
        if metric_name == "max_response_time":
            return fact.max_response_time
        if metric_name == "error_rate":
            return fact.error_rate
        if metric_name == "throughput":
            return fact.throughput
        if metric_name in fact.percentiles:
            return fact.percentiles[metric_name]
        sm = fact.streaming_metrics or (fact.raw_summary.streaming_metrics if fact.raw_summary is not None else None)
        if sm is not None:
            if metric_name in ("ttft_p50", "ttft_p90", "ttft_p95", "ttft_p99"):
                val = (sm.ttft_percentiles or {}).get(metric_name.split("_", 1)[1])
                return FactValidator._finite_float(val)
            sm_map = {
                "ttft_avg": sm.ttft_avg_ms,
                "ttft_max": sm.ttft_max_ms,
                "tpot_avg": sm.tpot_avg_ms,
                "tpot_p95": sm.tpot_p95_ms,
                "tokens_per_sec": sm.tokens_per_sec,
                "stream_interruption_rate": sm.stream_interruption_rate,
            }
            if metric_name in sm_map:
                val = sm_map[metric_name]
                return FactValidator._finite_float(val)
        return None

    @staticmethod
    def _finite_float(val: object) -> Optional[float]:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        try:
            fval = float(val)
        except OverflowError:
            return None
        return fval if math.isfinite(fval) else None

    @staticmethod
    def _values(scopes: list, metric_name: str) -> list[float]:
        key = _SCOPE_KEYS.get(metric_name, metric_name)
        out: list[float] = []
        for scope in scopes:
            if isinstance(scope, dict):
                fval = FactValidator._finite_float(scope.get(key))
                if fval is not None:
                    out.append(fval)
        return out

    @classmethod
    def _label_values(cls, fact: FactSheet, label: str, metric_name: str) -> list[float]:
        stats = (fact.per_label or {}).get(label) or {}
        scopes = [stats, stats.get("success") or {}]
        if fact.raw_summary is not None:
            steady = (fact.raw_summary.diagnostics or {}).get("steady") or {}
            scopes.append((steady.get("labels") or {}).get(label) or {})
        sm = fact.streaming_metrics or (fact.raw_summary.streaming_metrics if fact.raw_summary is not None else None)
        if sm is not None and sm.per_label:
            scopes.append(sm.per_label.get(label) or {})
        return cls._values(scopes, metric_name)

    @classmethod
    def _overall_values(cls, fact: FactSheet, metric_name: str) -> list[float]:
        """The whole run at other cuts: successes only, the steady window, the timing phases of a request."""
        summary = fact.raw_summary
        values = []
        if summary is not None:
            steady = (summary.diagnostics or {}).get("steady") or {}
            values += cls._values([summary.success or {}, steady], metric_name)
            if metric_name == "avg_response_time":
                # "新建连接平均耗时 933ms" is an average too, of one phase of the request.
                timing = (summary.diagnostics or {}).get("timing") or {}
                values += [
                    fval
                    for value in timing.values()
                    if (fval := cls._finite_float(value)) is not None
                ]
        sm = fact.streaming_metrics or (summary.streaming_metrics if summary is not None else None)
        if sm is not None and metric_name == "tokens_per_sec":
            per_stream = cls._finite_float(sm.per_stream_tokens_per_sec_avg)
            if per_stream is not None:
                values.append(per_stream)
        return values

    @classmethod
    def _also_measured(cls, fact: FactSheet, metric_name: str) -> list[float]:
        """The same metric at every scope: per transaction, per time segment, steady window, successes only."""
        sm = fact.streaming_metrics or (fact.raw_summary.streaming_metrics if fact.raw_summary is not None else None)
        all_labels = dict.fromkeys([*(fact.per_label or {}).keys(), *((sm.per_label or {}).keys() if sm else [])])
        values = [value for label in all_labels for value in cls._label_values(fact, label, metric_name)]
        values += cls._values([segment.model_dump() | {"count": segment.request_count}
                               for segment in fact.timeline_segments], metric_name)
        return values + cls._overall_values(fact, metric_name)

    @staticmethod
    def _matches(claimed: float, actual: float, metric_name: str, absolute_ms: float, tolerance: float) -> bool:
        """Compare claimed vs actual with domain-aware tolerance."""
        if (
            isinstance(claimed, bool)
            or isinstance(actual, bool)
            or not isinstance(claimed, (int, float))
            or not isinstance(actual, (int, float))
            or not (math.isfinite(claimed) and math.isfinite(actual))
        ):
            return False
        diff = abs(claimed - actual)
        if metric_name in RESPONSE_TIME_METRICS:
            # Rounding to a coarser unit is fine; the allowance shrinks with the value.
            if diff <= min(absolute_ms, max(MIN_ABSOLUTE_MS, abs(actual) * 0.1)):
                return True
        # Relative / percentage tolerance for others
        if actual == 0:
            return diff <= tolerance
        return diff / abs(actual) <= tolerance

    @staticmethod
    def _clause(text: str, span: _Span) -> tuple[str, str]:
        """The clause up to the claim, and the whole clause it stands in."""
        starts = [m.end() for m in _CLAUSE_END.finditer(text, 0, span.start)]
        begin = starts[-1] if starts else 0
        tail = _CLAUSE_END.search(text, span.end)
        return text[begin:span.start], text[begin:tail.start() if tail else len(text)]

    @staticmethod
    def _named_label(fact: FactSheet, before: str) -> Optional[str]:
        """The request named last before the claim in its clause; of two at one place, the longer."""
        best, best_at = None, -1
        lowered = before.lower()
        sm = fact.streaming_metrics or (fact.raw_summary.streaming_metrics if fact.raw_summary is not None else None)
        labels = dict.fromkeys([*(fact.per_label or {}).keys(), *((sm.per_label or {}).keys() if sm else [])])
        for label in labels:
            if len(label) < 2:
                continue
            at = lowered.rfind(label.lower())
            if at > best_at or (at == best_at >= 0 and len(label) > len(best or '')):
                best, best_at = label, at
        return best if best_at >= 0 else None

    def validate(self, analysis_text: str, fact: FactSheet,
                 extra_values: Iterable[float] | dict[str, Iterable[float]] = ()) -> ValidationResult:
        """Validate all numeric claims in analysis_text against fact.

        ``extra_values`` are measurements of other runs or requirement limits the text may quote.
        May be a flat iterable (legacy) or a dict keyed by canonical metric name.
        """
        structured_extra: dict[str, dict] | None = None
        extra_by_metric: dict[str, list[float]] | None = None
        flat_extra: list[float] = []
        def _clean_floats(values: object) -> list[float]:
            if values is None or isinstance(values, (str, bytes, dict)):
                return []
            try:
                seq = list(values)
            except TypeError:
                return []
            return [fval for v in seq if (fval := self._finite_float(v)) is not None]

        if isinstance(extra_values, dict):
            if any(k in extra_values for k in ("baseline", "previous", "requirement")) and all(
                isinstance(v, dict) for v in extra_values.values()
            ):
                structured_extra = extra_values
            else:
                extra_by_metric = {k: _clean_floats(v) for k, v in extra_values.items()}
        else:
            flat_extra = _clean_floats(extra_values)

        def _comparison_candidates(subject: str, metric_name: str, lbl: Optional[str], is_overall_scope: bool) -> list[float]:
            alt_key = _SCOPE_KEYS.get(metric_name)

            def _lookup(bucket: dict) -> list[float]:
                vals = _clean_floats(bucket.get(metric_name))
                if alt_key and alt_key != metric_name:
                    for v in _clean_floats(bucket.get(alt_key)):
                        if v not in vals:
                            vals.append(v)
                return vals

            if structured_extra is not None:
                subj_data = structured_extra.get(subject) or {}
                if lbl is not None:
                    return _lookup((subj_data.get("labels") or {}).get(lbl) or {})
                if is_overall_scope:
                    return _lookup(subj_data.get("overall") or {})
                return _lookup(subj_data.get("overall") or {})
            if extra_by_metric is not None:
                return _lookup(extra_by_metric)
            return list(flat_extra)

        spans = self.extractor.spans(analysis_text)
        mismatches = []
        missing_fields = []
        unbound = 0

        for span in spans:
            claim = span.claim
            actual = self._get_fact_value(fact, claim.metric_name)

            before, clause = self._clause(analysis_text, span)
            clause_start = span.start - len(before)
            clause_end = clause_start + len(clause)
            prev_span_end = max((other.end for other in spans if other.end <= span.start), default=clause_start)
            next_span_start = min((other.start for other in spans if other.start >= span.end), default=clause_end)
            after_in_clause = analysis_text[span.end:min(clause_end, next_span_start)]
            after_seg_end = _SEGMENT_END.search(after_in_clause)
            after_segment = after_in_clause[:after_seg_end.start()] if after_seg_end else after_in_clause
            conj_end = _AFTER_CONJUNCTION.search(after_segment)
            if conj_end:
                after_segment = after_segment[:conj_end.start()]
            label = self._named_label(fact, before)
            seg_rel_start = max((m.end() for m in _SEGMENT_END.finditer(before)), default=0)
            segment = before[seg_rel_start:]
            own_before_start = max(clause_start + seg_rel_start, prev_span_end)
            own_before = analysis_text[own_before_start:span.start]
            listed = label is not None and self._named_label(fact, segment) is None
            if listed:
                own_before_no_subject = own_before
                for _subj_pat in (
                    _COMPARISON_INTRO,
                    _SUBJECT_BASELINE,
                    _SUBJECT_PREVIOUS,
                    _SUBJECT_REQUIREMENT,
                    _SUBJECT_CURRENT,
                ):
                    own_before_no_subject = _subj_pat.sub("", own_before_no_subject)
                if not _is_continuation_only(own_before_no_subject):
                    # Segment introduces an unmeasured label name rather than continuing the prior label.
                    label = None
                    listed = False
            explicit_overall = bool(_OVERALL.search(before)) or span.table_overall

            # Resolve run subject separately from metric scope (overall vs label) before deciding whether to skip.
            comparison_subject: Optional[str] = None
            strict_comparison = False
            if span.table_subject in ("baseline", "previous", "requirement"):
                comparison_subject = span.table_subject
                strict_comparison = True
            elif span.table_subject == "current":
                comparison_subject = None
            else:
                subj_own_before = own_before
                subj_after = after_segment
                if label:
                    label_pat = re.compile(re.escape(label), re.I)
                    subj_own_before = label_pat.sub("", subj_own_before)
                    subj_after = label_pat.sub("", subj_after)
                if prev_span_end > clause_start + seg_rel_start:
                    conj_matches = list(_AFTER_CONJUNCTION.finditer(subj_own_before))
                    if conj_matches:
                        subj_own_before = subj_own_before[conj_matches[-1].end():]
                own_before_subj = _detect_subject(subj_own_before)
                if own_before_subj == "current":
                    comparison_subject = None
                elif own_before_subj in ("baseline", "previous", "requirement"):
                    comparison_subject = own_before_subj
                    strict_comparison = True
                else:
                    after_subj = _detect_subject(subj_after)
                    if after_subj in ("baseline", "previous", "requirement"):
                        comparison_subject = after_subj
                        strict_comparison = True

            label_vals = self._label_values(fact, label, claim.metric_name) if label is not None else []
            if comparison_subject is None and actual is None and (explicit_overall or not label_vals):
                missing_fields.append(claim.metric_name)
                continue

            actual_list = [actual] if actual is not None else []
            if label is not None and listed:
                scope = label
                known = [*label_vals, *actual_list,
                         *self._also_measured(fact, claim.metric_name)]
            elif label is not None:
                scope, known = label, label_vals
                if not known and comparison_subject is None:
                    missing_fields.append(claim.metric_name)
                    continue
            elif explicit_overall:
                scope, known = "overall", [*actual_list, *self._overall_values(fact, claim.metric_name)]
            else:
                if comparison_subject is None:
                    unbound += 1
                scope, known = "", [*actual_list, *self._also_measured(fact, claim.metric_name)]

            if comparison_subject is not None:
                comp_vals = _comparison_candidates(comparison_subject, claim.metric_name, label, explicit_overall)
                if strict_comparison:
                    known = comp_vals
                else:
                    known += comp_vals

            if not any(self._matches(
                claimed=claim.claimed_value,
                actual=value,
                metric_name=claim.metric_name,
                absolute_ms=self.absolute_ms,
                tolerance=self.tolerance,
            ) for value in known):
                actual_for_report = known[0] if known else (None if strict_comparison else actual)
                mismatches.append({
                    "metric": claim.metric_name,
                    "claimed": claim.claimed_value,
                    "actual": actual_for_report,
                    "unit": claim.unit or "",
                    "scope": comparison_subject or scope,
                    "context": claim.context,
                })

        is_valid = not mismatches and not missing_fields

        corrected_summary = None
        if not is_valid:
            lines = ["以下数字声明与原始 JTL 计算结果不符："]
            for m in mismatches:
                where = f"（{m['scope']}）" if m["scope"] else ""
                if m["actual"] is None:
                    lines.append(f"- {m['metric']}{where}: LLM 声明 {m['claimed']}{m['unit']}，未找到对应的参考实测值")
                else:
                    lines.append(f"- {m['metric']}{where}: LLM 声明 {m['claimed']}{m['unit']}，实际 {m['actual']}{m['unit']}")
            corrected_summary = "\n".join(lines)

        return ValidationResult(
            is_valid=is_valid,
            claims=[span.claim for span in spans],
            mismatches=mismatches,
            missing_fields=list(set(missing_fields)),
            unbound_claims=unbound,
            corrected_summary=corrected_summary,
        )


def correction_request(mismatches: list[dict], output_shape: str, lang: str = 'zh-CN') -> str:
    """Ask the model to fix the numbers the validator could not find in the facts, once."""
    lines = []
    for m in mismatches:
        unit = m.get('unit', '')
        scope = m.get('scope') or '整体'
        actual = m.get('actual')
        actual_text = f"{scope}未找到对应参考实测值" if actual is None else f"{scope}实测 {actual}{unit}"
        lines.append(
            f"- {m['metric']} 写成了 {m['claimed']}{unit}"
            f"（{actual_text}），"
            f"原文：「{m.get('context', '').strip()}」"
        )
    return ("程序核对了你写的数字，下面这些在事实表和证据里都找不到对应的值：\n" + "\n".join(lines) +
            "\n\n逐个改正：换成事实表或证据里对应范围的值；找不到依据的就删掉这个数字。"
            f"其它内容保持不变。{output_shape}"
            + ("Keep writing in English." if lang == "en" else ""))


class HypothesisExtractor:
    """Extract structured hypotheses from LLM analysis text.

    In the future this can be replaced by a structured LLM call (response_format=json).
    For now, use lightweight regex/markers to avoid introducing extra LLM latency.
    """

    def extract(self, analysis_text: str, execution_id: str, module: str, version: Optional[str] = None) -> list:
        """Extract hypothesis objects from text.

        Returns a list of dicts that can be passed to HypothesisLedger.add().
        """
        from app.models.schemas import Hypothesis, HypothesisCategory, HypothesisStatus
        hypotheses = []

        # Look for explicit hypothesis markers
        # Pattern: 【假设】... 或 "假设：..." 或 "初步判断：..."
        marker_patterns = [
            r"【假设】[:：]?\s*(.+?)(?=\n\n|\n【|\Z)",
            r"假设[:：]\s*(.+?)(?=\n\n|\n\d+\.|[##]|\Z)",
            r"初步判断[:：]\s*(.+?)(?=\n\n|\n\d+\.|[##]|\Z)",
            r"瓶颈[:：]\s*(.+?)(?=\n\n|\n\d+\.|[##]|\Z)",
        ]

        seen = set()
        for pattern in marker_patterns:
            for match in re.finditer(pattern, analysis_text, re.DOTALL | re.IGNORECASE):
                statement = match.group(1).strip()
                if len(statement) < 10 or statement in seen:
                    continue
                seen.add(statement)

                category = HypothesisCategory.BOTTLENECK
                if any(k in statement for k in ("建议", "优化", "推荐", "应该", "可以")):
                    category = HypothesisCategory.RECOMMENDATION
                elif any(k in statement for k in ("根因", "原因", "由于", "因为")):
                    category = HypothesisCategory.ROOT_CAUSE

                hypotheses.append(Hypothesis(
                    hypothesis_id="",
                    source_execution_id=execution_id,
                    module=module,
                    version=version or "unknown",
                    category=category,
                    statement=statement,
                    confidence=0.5,
                    status=HypothesisStatus.UNTESTED,
                ))

        return hypotheses


# Module singletons
claim_extractor = MetricClaimExtractor()
fact_validator = FactValidator()
hypothesis_extractor = HypothesisExtractor()
