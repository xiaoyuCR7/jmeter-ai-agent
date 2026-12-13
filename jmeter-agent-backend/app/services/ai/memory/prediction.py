"""Predictions a later run can check: one metric, optionally of one request, under a stated load.

A prediction holding says only that the numbers moved as predicted. It does not prove the
explanation behind it, so the ledger keeps the explanation as a hypothesis either way.
"""
import math
import re
from typing import Optional

METRICS = (
    'p95', 'p99', 'avg', 'error_rate', 'throughput',
    'ttft_p95', 'ttft_p99', 'ttft_avg', 'tpot_avg', 'tokens_per_sec', 'stream_interruption_rate',
)
STREAMING_METRICS = (
    'ttft_p95', 'ttft_p99', 'ttft_avg', 'tpot_avg', 'tokens_per_sec', 'stream_interruption_rate',
)
CHANGES = ('decrease', 'increase', 'below', 'above')
_ALIASES = {
    'p95_response_time': 'p95', 'p99_response_time': 'p99', 'avg_response_time': 'avg', 'average': 'avg',
    '平均': 'avg', '平均响应时间': 'avg', 'tps': 'throughput', '吞吐量': 'throughput', '错误率': 'error_rate',
    'ttft_p95_ms': 'ttft_p95', 'ttft_p99_ms': 'ttft_p99', 'ttft_avg_ms': 'ttft_avg',
    'tpot_avg_ms': 'tpot_avg', 'tpot': 'tpot_avg',
    'tok/s': 'tokens_per_sec', 'tokens_per_second': 'tokens_per_sec', 'token_throughput': 'tokens_per_sec',
    'interruption_rate': 'stream_interruption_rate', '断流率': 'stream_interruption_rate',
}


def _stream_field(fact, getter):
    sm = getattr(fact, 'streaming_metrics', None)
    if sm is None:
        return None
    return getter(sm)


_TOTALS = {
    'p95': lambda f: f.percentiles.get('p95'),
    'p99': lambda f: f.percentiles.get('p99'),
    'avg': lambda f: f.avg_response_time,
    'error_rate': lambda f: f.error_rate,
    'throughput': lambda f: f.throughput,
    'ttft_p95': lambda f: _stream_field(f, lambda sm: (sm.ttft_percentiles or {}).get('p95')),
    'ttft_p99': lambda f: _stream_field(f, lambda sm: (sm.ttft_percentiles or {}).get('p99')),
    'ttft_avg': lambda f: _stream_field(f, lambda sm: sm.ttft_avg_ms),
    'tpot_avg': lambda f: _stream_field(f, lambda sm: sm.tpot_avg_ms),
    'tokens_per_sec': lambda f: _stream_field(f, lambda sm: sm.tokens_per_sec),
    'stream_interruption_rate': lambda f: _stream_field(f, lambda sm: sm.stream_interruption_rate),
}
_PER_LABEL = {
    'p95': 'p95_response_time', 'p99': 'p99_response_time', 'avg': 'avg_response_time',
    'error_rate': 'error_rate', 'throughput': 'throughput',
    'ttft_p95': 'ttft_p95_ms', 'ttft_p99': 'ttft_p99_ms', 'ttft_avg': 'ttft_avg_ms',
    'tpot_avg': 'tpot_avg_ms', 'tokens_per_sec': 'tokens_per_sec',
    'stream_interruption_rate': 'stream_interruption_rate',
}
_NAMES = {
    'p95': 'P95 ', 'p99': 'P99 ', 'avg': '平均响应时间', 'error_rate': '错误率', 'throughput': '吞吐量',
    'ttft_p95': 'TTFT P95 ', 'ttft_p99': 'TTFT P99 ', 'ttft_avg': '平均 TTFT ',
    'tpot_avg': '平均 TPOT ', 'tokens_per_sec': 'Tokens/s ', 'stream_interruption_rate': '断流率',
}
_UNITS = {
    'p95': 'ms', 'p99': 'ms', 'avg': 'ms', 'error_rate': '%', 'throughput': '/s',
    'ttft_p95': 'ms', 'ttft_p99': 'ms', 'ttft_avg': 'ms', 'tpot_avg': 'ms/tok',
    'tokens_per_sec': 'tok/s', 'stream_interruption_rate': '%',
}

# Allowable duration ratio when comparing two runs for overall/same-load predictions
MAX_DURATION_RATIO = 3.0


def _number(value) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def normalize(raw, labels) -> Optional[dict]:
    """A model's prediction in the one shape the ledger checks, or None when it cannot be checked."""
    if not isinstance(raw, dict):
        return None
    metric = str(raw.get('metric') or '').strip().lower()
    metric = _ALIASES.get(metric, metric)
    change = str(raw.get('change') or '').strip().lower()
    value = _number(raw.get('value'))
    if metric not in METRICS or change not in CHANGES or value is None or value < 0:
        return None
    if change in ('decrease', 'increase') and value > 1000:
        return None  # A percentage; anything larger is a misread threshold.
    prediction = {'metric': metric, 'change': change, 'value': value}
    label = str(raw.get('label') or '').strip()
    if label:
        if labels and label not in labels:
            return None  # A request this run does not have can never be compared.
        prediction['label'] = label
    after = str(raw.get('after') or '').strip()
    if after:
        prediction['after'] = after[:120]
    raw_threads = raw.get('threads')
    if raw_threads is not None and raw_threads != '':
        threads = _number(raw_threads)
        if threads is None or threads < 1 or threads != int(threads):
            return prediction if after else None
        prediction['threads'] = int(threads)
    return prediction


def checkable(prediction: Optional[dict]) -> bool:
    """A program can settle it: no change other than the thread count has to be made first.

    A prediction about a fix ("after warming the pool") read against a plain rerun would be
    refuted by a run that never made the fix, so it waits for a person instead.
    """
    return bool(prediction) and not prediction.get('after')


def signature(prediction: Optional[dict]) -> Optional[tuple]:
    """What two predictions must share to be the same claim, whatever numbers they state."""
    if not isinstance(prediction, dict):
        return None
    metric = prediction.get('metric')
    change = prediction.get('change')
    if not metric or not change:
        return None
    return (metric, prediction.get('label'), change, prediction.get('threads'),
            bool(prediction.get('after')))


def from_text(text: Optional[str]) -> Optional[dict]:
    """Older hypotheses wrote predictions as text; the two forms they were asked for still count."""
    text = (text or '').strip().lower()
    directional = re.fullmatch(
        r'(p99|throughput|tps|吞吐量)\s*(?:should\s*)?(decrease|下降|降低|increase|提升|增加)'
        r'(?:\s*(?:by\s*)?(?:>=|>|至少|超过)?\s*(\d+(?:\.\d+)?)%)?', text)
    if directional:
        metric, direction, value = directional.groups()
        parsed = float(value or 0)
        if not math.isfinite(parsed):
            return None
        return {'metric': 'p99' if metric == 'p99' else 'throughput',
                'change': 'decrease' if direction in ('decrease', '下降', '降低') else 'increase',
                'value': parsed}
    bound = re.fullmatch(r'(?:error_rate|错误率)\s*(?:should\s*)?(?:drop\s*)?(?:below|低于)\s*(\d+(?:\.\d+)?)%', text)
    if bound:
        parsed = float(bound.group(1))
        if not math.isfinite(parsed):
            return None
        return {'metric': 'error_rate', 'change': 'below', 'value': parsed}
    return None


def describe(prediction: Optional[dict]) -> str:
    if not prediction or not isinstance(prediction, dict):
        return ''
    target = f"{prediction['label']} 的" if prediction.get('label') else '整体'
    metric = prediction.get('metric')
    if metric not in _NAMES:
        return ''
    value = _number(prediction.get('value'))
    if value is None:
        return ''
    unit = _UNITS[metric]
    how = {'decrease': f'下降至少 {value:g}%', 'increase': f'上升至少 {value:g}%',
           'below': f'低于 {value:g}{unit}', 'above': f'高于 {value:g}{unit}'}.get(prediction.get('change'))
    if how is None:
        return ''
    when = f"（线程数 {prediction['threads']}）" if prediction.get('threads') else '（负载不变）'
    after = f"，前提：{prediction['after']}" if prediction.get('after') else ''
    return f"{target}{_NAMES[metric]}{how}{when}{after}"


def _value(fact, prediction) -> Optional[float]:
    if not isinstance(prediction, dict):
        return None
    label = prediction.get('label')
    metric = prediction.get('metric')
    if metric not in _TOTALS:
        return None
    if label:
        row = (fact.per_label or {}).get(label) or {}
        val = _number(row.get(_PER_LABEL[metric])) if row.get('count') else None
        if val is None and metric in STREAMING_METRICS:
            sm = getattr(fact, 'streaming_metrics', None)
            sm_per_label = (getattr(sm, 'per_label', None) or {}) if sm is not None else {}
            sm_row = sm_per_label.get(label) or {}
            if sm_row:
                raw_sm = sm_row.get(_PER_LABEL[metric])
                if raw_sm is None:
                    raw_sm = sm_row.get(metric)
                val = _number(raw_sm)
        return val
    return _number(_TOTALS[metric](fact))


def _same_duration_magnitude(source, run) -> bool:
    d1 = _number((getattr(source, 'load', None) or {}).get('duration_seconds'))
    d2 = _number((getattr(run, 'load', None) or {}).get('duration_seconds'))
    if d1 is not None and d1 > 0 and d2 is not None and d2 > 0:
        ratio = max(d1, d2) / min(d1, d2)
        if ratio > MAX_DURATION_RATIO:
            return False
    return True


def _base_compatible(prediction: dict, source, run) -> bool:
    if run.execution_id == source.execution_id or run.total_requests <= 0 or source.total_requests <= 0:
        return False
    if not source.project_id or source.project_id != run.project_id:
        return False
    if not source.environment_fingerprint or source.environment_fingerprint != run.environment_fingerprint:
        return False
    # Overall (unlabeled) predictions must match the same test plan (module) and engine,
    # preventing Plan B at the same thread count from falsely refuting Plan A.
    if not prediction.get('label'):
        if source.module and run.module and source.module != run.module:
            return False
        source_engine = str(getattr(source, 'engine', '') or '').strip().lower()
        run_engine = str(getattr(run, 'engine', '') or '').strip().lower()
        if source_engine and run_engine and source_engine != run_engine:
            return False
    if not _same_duration_magnitude(source, run):
        return False
    threads = _number((run.load or {}).get('threads'))
    raw_pred_threads = prediction.get('threads')
    if raw_pred_threads is not None and raw_pred_threads != '':
        pred_threads = _number(raw_pred_threads)
        return threads is not None and pred_threads is not None and threads == pred_threads
    # No load stated: the prediction is about running the same load again.
    source_threads = _number((source.load or {}).get('threads'))
    if threads is None or threads <= 0 or source_threads is None or threads != source_threads:
        return False
    raw_run_think = (run.load or {}).get('think_time_ms')
    raw_src_think = (source.load or {}).get('think_time_ms')
    if raw_run_think is None and raw_src_think is None:
        return True
    run_think = _number(raw_run_think)
    src_think = _number(raw_src_think)
    return run_think is not None and src_think is not None and run_think == src_think


def applies(prediction: dict, source, run) -> bool:
    """Whether ``run`` is the run the prediction was about: same project, environment, plan/engine, and stated load."""
    if not checkable(prediction):
        return False
    return _base_compatible(prediction, source, run)


def check_values(prediction: dict, source, run) -> Optional[tuple[bool, str]]:
    """Evaluate metric movement/threshold without requiring ``checkable(prediction)``."""
    if not isinstance(prediction, dict):
        return None
    change = prediction.get('change')
    value = _number(prediction.get('value'))
    if change not in CHANGES or value is None or value < 0 or (change in ('decrease', 'increase') and value > 1000):
        return None
    metric = prediction.get('metric')
    if not metric:
        return None
    new = _value(run, prediction)
    if new is None or new < 0 or (metric in ('error_rate', 'stream_interruption_rate') and new > 100):
        return None
    if change in ('below', 'above'):
        held = new < value if change == 'below' else new > value
        return held, f"只检查了预测：{describe(prediction)}；运行 {run.execution_id} 实测 {new:g}。"
    old = _value(source, prediction)
    if old is None or old <= 0:
        return None
    delta = (new - old) / old * 100
    if not math.isfinite(delta):
        return None
    held = (-delta if change == 'decrease' else delta) >= value
    return held, (f"只检查了预测：{describe(prediction)}；{old:g} → {new:g}（{delta:+.1f}%），"
                  f"运行 {source.execution_id} → {run.execution_id}。")


def check(prediction: dict, source, run) -> Optional[tuple[bool, str]]:
    """(held, note) when ``run`` can answer the prediction, otherwise None."""
    if not applies(prediction, source, run):
        return None
    return check_values(prediction, source, run)


def check_after_fix_candidate(prediction: Optional[dict], source, run) -> Optional[str]:
    """For an ``after``-gated hypothesis, return a human-review prompt when git_sha changed and metrics met target."""
    if not prediction or not prediction.get('after'):
        return None
    src_ver = str(getattr(source, 'version', '') or '').strip()
    run_ver = str(getattr(run, 'version', '') or '').strip()
    if not src_ver or not run_ver or src_ver == 'unknown' or run_ver == 'unknown' or src_ver == run_ver:
        return None
    if not _base_compatible(prediction, source, run):
        return None
    outcome = check_values(prediction, source, run)
    if outcome is None:
        return None
    held, detail = outcome
    if not held:
        return None
    return (
        f"待人工确认：检测到代码版本变更（{src_ver[:12]} → {run_ver[:12]}）且运行 {run.execution_id} 指标已达标"
        f"（{detail}），请确认前提「{prediction['after']}」是否已落实并一键决断。"
    )
