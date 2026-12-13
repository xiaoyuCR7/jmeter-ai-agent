"""Server-side evidence: Prometheus metrics for a run's time window, aligned with JMeter.

The Prometheus URL and queries come only from the project's monitoring
configuration that the user saved (the URL possibly from the environment the run used, also
saved by the user); requests and AI tool arguments can never
point the server at another URL. Raw query results are cached next to the JTL
so later analyses see the same evidence even after Prometheus retention ends.
"""
import asyncio
import ipaddress
import json
import logging
import math
import os
import socket
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator

from app.models.schemas import DetailedTestSummary
from app.services.http_safety import (
    _build_pinned_transport,
    _ip_is_blocked,
    env_proxy_enabled,
    resolve_validated_env_proxy,
)

logger = logging.getLogger(__name__)

CACHE_FILE = 'server_metrics.json'
MAX_SERIES_PER_QUERY = 8
MAX_POINTS = 240
MAX_QUERY_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_PROBE_RESPONSE_BYTES = 256 * 1024
MAX_CACHE_LOCKS = 256
# Below 8 points even r = 0.7 can easily come from chance (p > 0.05).
MIN_CORRELATION_POINTS = 8
STRONG_CORRELATION = 0.7


class MetricQuery(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    promql: str = Field(..., min_length=1, max_length=2000)
    unit: str = Field('', max_length=20)
    saturation: Optional[float] = Field(None, allow_inf_nan=False, description='Values at or above this count as saturated')

    @field_validator('saturation', mode='before')
    @classmethod
    def _reject_bool_saturation(cls, value):
        if isinstance(value, bool):
            raise ValueError('saturation must be a finite number')
        return value


class MonitoringConfig(BaseModel):
    prometheus_url: str = Field(..., max_length=500)
    queries: list[MetricQuery] = Field(default_factory=list, max_length=30)
    step_seconds: Optional[int] = Field(None, ge=1, le=3600)

    @field_validator('prometheus_url')
    @classmethod
    def _http_url(cls, value):
        cleaned = value.strip()
        try:
            parts = urlsplit(cleaned)
            _ = parts.port
        except ValueError as error:
            raise ValueError('prometheus_url must be a valid http(s) URL without credentials') from error
        if parts.scheme not in ('http', 'https') or not parts.netloc or parts.username or parts.password:
            raise ValueError('prometheus_url must be an http(s) URL without credentials')
        _validate_prometheus_url(cleaned)
        return cleaned.rstrip('/')


PRESETS: dict[str, list[MetricQuery]] = {
    'node': [
        MetricQuery(name='CPU 使用率', unit='%', saturation=85,
                    promql='100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[1m])))'),
        MetricQuery(name='内存使用率', unit='%', saturation=90,
                    promql='100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)'),
        MetricQuery(name='磁盘 IO 繁忙度', unit='%', saturation=80,
                    promql='100 * max by (instance) (rate(node_disk_io_time_seconds_total[1m]))'),
        MetricQuery(name='网络入流量', unit='MB/s',
                    promql='sum by (instance) (rate(node_network_receive_bytes_total{device!="lo"}[1m])) / 1048576'),
        MetricQuery(name='1 分钟负载', unit='', promql='node_load1'),
    ],
    'jvm': [
        MetricQuery(name='JVM 堆使用率', unit='%', saturation=85,
                    promql='100 * sum by (instance) (jvm_memory_used_bytes{area="heap"}) / sum by (instance) (jvm_memory_max_bytes{area="heap"})'),
        MetricQuery(name='GC 停顿占比', unit='%', saturation=10,
                    promql='100 * sum by (instance) (rate(jvm_gc_pause_seconds_sum[1m]))'),
        MetricQuery(name='活跃线程数', unit='', promql='sum by (instance) (jvm_threads_live_threads)'),
        MetricQuery(name='连接池等待数', unit='', saturation=1,
                    promql='sum by (instance) (hikaricp_connections_pending)'),
    ],
    'mysql': [
        MetricQuery(name='MySQL 连接数', unit='', promql='mysql_global_status_threads_connected'),
        MetricQuery(name='MySQL 运行线程', unit='', promql='mysql_global_status_threads_running'),
        MetricQuery(name='MySQL 慢查询', unit='/s', saturation=1,
                    promql='rate(mysql_global_status_slow_queries[1m])'),
    ],
}


# ── Persistence ──────────────────────────────────────────────

async def get_config(project_id: str) -> Optional[MonitoringConfig]:
    from app.models.db import MonitoringConfigModel
    from app.services.db_store import db_store
    async with await db_store._session() as session:
        row = await session.get(MonitoringConfigModel, project_id)
        return MonitoringConfig.model_validate(row.data) if row else None


async def _get_raw_config_dict(project_id: str) -> Optional[dict]:
    from app.models.db import MonitoringConfigModel
    from app.services.db_store import db_store
    async with await db_store._session() as session:
        row = await session.get(MonitoringConfigModel, project_id)
        return dict(row.data) if row and isinstance(row.data, dict) else None


async def save_config(project_id: str, config: MonitoringConfig) -> MonitoringConfig:
    from app.models.db import MonitoringConfigModel
    from app.services.db_store import db_store
    async with await db_store._session() as session:
        row = await session.get(MonitoringConfigModel, project_id)
        if row is None:
            session.add(MonitoringConfigModel(project_id=project_id, data=config.model_dump()))
        else:
            row.data = config.model_dump()
        await session.commit()
    return config


async def delete_config(project_id: str) -> bool:
    from app.models.db import MonitoringConfigModel
    from app.services.db_store import db_store
    async with await db_store._session() as session:
        row = await session.get(MonitoringConfigModel, project_id)
        if row is None:
            return False
        await session.delete(row)
        await session.commit()
        return True


def _validate_prometheus_url(url: str) -> httpx.URL:
    cleaned = (url or '').strip()
    try:
        parsed = httpx.URL(cleaned)
    except Exception as error:
        raise ValueError('prometheus_url must be a valid http(s) URL without credentials') from error
    if parsed.scheme not in ('http', 'https') or not parsed.host or parsed.userinfo:
        raise ValueError('prometheus_url must be an http(s) URL without credentials')
    host = parsed.host.strip().lower().rstrip('.')
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None and _ip_is_blocked(literal_ip, allow_private=True):
        raise ValueError('prometheus_url targets a blocked cloud metadata IP address')
    return parsed


def _ascii_host(parsed: httpx.URL) -> str:
    raw = (parsed.raw_host or b'').decode('ascii', errors='strict').strip().lower()
    return raw or parsed.host.strip().lower()


def _resolve_prometheus_ips(parsed: httpx.URL, *, allow_proxy_resolution: bool = False) -> tuple[str, ...]:
    host = _ascii_host(parsed)
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    try:
        addrinfos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as error:
        if allow_proxy_resolution and resolve_validated_env_proxy(str(parsed)) is not None:
            return ()
        raise ValueError('Prometheus host could not be resolved') from error
    if not addrinfos:
        if allow_proxy_resolution and resolve_validated_env_proxy(str(parsed)) is not None:
            return ()
        raise ValueError('Prometheus host resolved to no addresses')
    pinned: list[str] = []
    seen: set[str] = set()
    for _fam, _st, _proto, _canon, sockaddr in addrinfos:
        ip_str = sockaddr[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError as error:
            raise ValueError('Prometheus host resolved to an invalid IP address') from error
        if _ip_is_blocked(ip_obj, allow_private=True):
            raise ValueError('Prometheus host resolved to a blocked cloud metadata IP address')
        if ip_str not in seen:
            seen.add(ip_str)
            pinned.append(ip_str)
    return tuple(pinned)


async def _build_prometheus_transport(prometheus_url: str):
    parsed = _validate_prometheus_url(prometheus_url)
    proxy = await asyncio.to_thread(resolve_validated_env_proxy, str(parsed))
    pinned_ips = await asyncio.to_thread(
        _resolve_prometheus_ips,
        parsed,
        allow_proxy_resolution=proxy is not None,
    )
    return _build_pinned_transport(
        _ascii_host(parsed),
        pinned_ips,
        fail_closed=True,
        proxy=proxy,
    )


def _normalize_dt(value: datetime) -> datetime:
    """Convert aware or local-naive datetimes to timezone-aware UTC without shifting the instant."""
    return value.astimezone(timezone.utc)


# ── Collection ───────────────────────────────────────────────

def _has_ambient_proxy_env() -> bool:
    return any(
        bool(os.environ.get(name, '').strip())
        for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy')
    )


def _describe(error: Exception) -> str:
    """One readable line; httpx status errors otherwise append a documentation link."""
    if isinstance(error, httpx.HTTPStatusError):
        return f'HTTP {error.response.status_code} {error.response.reason_phrase} from {error.request.url}'[:300]
    text = f'{type(error).__name__}: {error}'
    if (
        not env_proxy_enabled()
        and _has_ambient_proxy_env()
        and (
            isinstance(error, (httpx.ConnectError, httpx.TimeoutException, OSError))
            or 'could not be resolved' in text
            or 'resolved to no addresses' in text
        )
    ):
        text += ' (ambient HTTP(S) proxy is disabled by default; set BENCH_USE_ENV_PROXY=1 to opt in)'
    return text[:300]


def _series_label(labels: dict) -> str:
    shown = {k: v for k, v in labels.items() if k != '__name__'}
    return ','.join(f'{k}={v}' for k, v in sorted(shown.items())) or 'all'


async def _get_bounded_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
    params: Optional[dict] = None,
) -> dict:
    headers = {'Accept-Encoding': 'identity'}
    async with client.stream('GET', url, params=params, headers=headers) as response:
        response.raise_for_status()
        content_length = response.headers.get('content-length')
        if content_length:
            try:
                if int(content_length) > max_bytes:
                    raise ValueError(f'Prometheus response exceeds {max_bytes} bytes limit')
            except ValueError as exc:
                if 'exceeds' in str(exc):
                    raise
        content_encoding = (response.headers.get('content-encoding') or '').strip().lower()
        if content_encoding and content_encoding != 'identity':
            raise ValueError(f'Unsupported Prometheus Content-Encoding: {content_encoding}')
        chunks = bytearray()
        async for chunk in response.aiter_bytes():
            chunks.extend(chunk)
            if len(chunks) > max_bytes:
                raise ValueError(f'Prometheus response exceeds {max_bytes} bytes limit')
    parsed = json.loads(chunks.decode('utf-8'))
    if not isinstance(parsed, dict):
        raise ValueError('Prometheus response JSON must be an object')
    return parsed


async def _query_range(client: httpx.AsyncClient, base: str, promql: str, start: float, end: float, step: int):
    body = await _get_bounded_json(
        client,
        f'{base}/api/v1/query_range',
        max_bytes=MAX_QUERY_RESPONSE_BYTES,
        params={'query': promql, 'start': start, 'end': end, 'step': step},
    )
    if body.get('status') != 'success':
        raise ValueError(body.get('error') or 'Prometheus query failed')
    data = body.get('data')
    if not isinstance(data, dict) or not isinstance(data.get('result'), list):
        raise ValueError('Prometheus query returned malformed data')
    results = data['result']
    series = []
    for item in results[:MAX_SERIES_PER_QUERY]:
        if not isinstance(item, dict):
            continue
        points = []
        for entry in item.get('values', []):
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            timestamp, value = entry[0], entry[1]
            if isinstance(timestamp, bool) or isinstance(value, bool):
                continue
            try:
                ts = float(timestamp)
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(ts) and math.isfinite(number):
                points.append([ts, number])
        if points:
            series.append({'labels': _series_label(item.get('metric', {})), 'points': points})
    return series


async def collect(config: MonitoringConfig, start: datetime, end: datetime, *, transport=None) -> dict:
    """Query every configured metric for the run window plus one minute either side."""
    window_start = (start - timedelta(seconds=60)).timestamp()
    window_end = (end + timedelta(seconds=60)).timestamp()
    step = config.step_seconds or max(5, math.ceil((window_end - window_start) / MAX_POINTS))
    metrics = []
    try:
        _validate_prometheus_url(config.prometheus_url)
        effective_transport = transport if transport is not None else await _build_prometheus_transport(config.prometheus_url)
    except Exception as error:
        reason = _describe(error)
        for query in config.queries:
            entry = query.model_dump()
            entry['series'] = []
            entry['error'] = reason
            metrics.append(entry)
        return {'collected_at': datetime.now().isoformat(timespec='seconds'), 'prometheus_url': config.prometheus_url,
                'test_start': start.timestamp(), 'test_end': end.timestamp(), 'step': step, 'metrics': metrics}

    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0), transport=effective_transport,
                                 follow_redirects=False, trust_env=False) as client:
        for query in config.queries:
            entry = query.model_dump()
            try:
                entry['series'] = await _query_range(client, config.prometheus_url, query.promql,
                                                     window_start, window_end, step)
            except Exception as error:
                entry['series'] = []
                entry['error'] = _describe(error)
            metrics.append(entry)
    return {'collected_at': datetime.now().isoformat(timespec='seconds'), 'prometheus_url': config.prometheus_url,
            'test_start': start.timestamp(), 'test_end': end.timestamp(), 'step': step, 'metrics': metrics}


async def probe(prometheus_url: str, *, transport=None) -> dict:
    """Check that the URL answers like Prometheus, separately from whether each query matches anything."""
    try:
        _validate_prometheus_url(prometheus_url)
        cleaned_url = prometheus_url.strip().rstrip('/')
        effective_transport = transport if transport is not None else await _build_prometheus_transport(cleaned_url)
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0), transport=effective_transport,
                                     follow_redirects=False, trust_env=False) as client:
            body = await _get_bounded_json(
                client,
                f'{cleaned_url}/api/v1/status/buildinfo',
                max_bytes=MAX_PROBE_RESPONSE_BYTES,
            )
        if body.get('status') != 'success':
            raise ValueError('response is not from the Prometheus HTTP API')
        data = body.get('data') if isinstance(body.get('data'), dict) else {}
        return {'reachable': True, 'version': data.get('version'), 'error': None}
    except Exception as error:
        return {'reachable': False, 'version': None, 'error': _describe(error)}


def run_environment(report_dir: Optional[str]) -> dict:
    """The environment a run used, as recorded when it started; {} for older runs."""
    try:
        with open(os.path.join(report_dir or '', 'environment.json'), encoding='utf-8') as source:
            data = json.load(source)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_cached(report_dir: Optional[str]) -> Optional[dict]:
    if not report_dir:
        return None
    try:
        with open(os.path.join(report_dir, CACHE_FILE), encoding='utf-8') as stream:
            return json.load(stream)
    except (OSError, ValueError):
        return None


_CACHE_LOCKS_GUARD = threading.Lock()
_CACHE_LOCKS: dict[str, threading.Lock] = {}
_CACHE_NEXT_GEN: dict[str, int] = {}
_CACHE_COMMITTED_GEN: dict[str, int] = {}
_CACHE_REPLACE_RETRIES = 6


def _cache_lock_for(path: str) -> threading.Lock:
    key = os.path.realpath(path)
    with _CACHE_LOCKS_GUARD:
        lock = _CACHE_LOCKS.get(key)
        if lock is not None:
            return lock
        if len(_CACHE_LOCKS) >= MAX_CACHE_LOCKS:
            evictable = [k for k, existing in _CACHE_LOCKS.items() if not existing.locked()]
            for k in evictable[: max(1, len(_CACHE_LOCKS) - MAX_CACHE_LOCKS + 1)]:
                _CACHE_LOCKS.pop(k, None)
        lock = threading.Lock()
        _CACHE_LOCKS[key] = lock
        return lock


def _next_cache_generation(report_dir: Optional[str]) -> Optional[int]:
    if not report_dir:
        return None
    key = os.path.abspath(os.path.join(report_dir, CACHE_FILE))
    with _CACHE_LOCKS_GUARD:
        gen = _CACHE_NEXT_GEN.get(key, 0) + 1
        _CACHE_NEXT_GEN[key] = gen
        return gen


def store_cache(report_dir: Optional[str], raw: dict, *, generation: Optional[int] = None) -> None:
    if not report_dir or not os.path.isdir(report_dir):
        return
    # Only complete collections are cached; a Prometheus outage is retried next time.
    if any(metric.get('error') for metric in raw.get('metrics', [])):
        return
    path = os.path.join(report_dir, CACHE_FILE)
    key = os.path.abspath(path)
    with _cache_lock_for(path):
        if generation is not None:
            with _CACHE_LOCKS_GUARD:
                committed = _CACHE_COMMITTED_GEN.get(key, 0)
            if generation < committed:
                return
        fd, tmp_path = tempfile.mkstemp(dir=report_dir, prefix=f'.{CACHE_FILE}.', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(raw, stream, ensure_ascii=False)
            for attempt in range(_CACHE_REPLACE_RETRIES):
                try:
                    os.replace(tmp_path, path)
                    break
                except PermissionError:
                    if attempt == _CACHE_REPLACE_RETRIES - 1:
                        raise
                    time.sleep(0.01 * (2 ** attempt))
            with _CACHE_LOCKS_GUARD:
                if generation is not None:
                    _CACHE_COMMITTED_GEN[key] = max(_CACHE_COMMITTED_GEN.get(key, 0), generation)
                else:
                    next_gen = _CACHE_NEXT_GEN.get(key, 0) + 1
                    _CACHE_NEXT_GEN[key] = next_gen
                    _CACHE_COMMITTED_GEN[key] = max(_CACHE_COMMITTED_GEN.get(key, 0), next_gen)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise


# ── Analysis ─────────────────────────────────────────────────

def _is_finite_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _pearson(xs: list[float], ys: list[float]) -> Optional[float]:
    if len(xs) < 4 or len(xs) != len(ys):
        return None
    if not all(_is_finite_number(x) and _is_finite_number(y) for x, y in zip(xs, ys)):
        return None
    try:
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
        sy = math.sqrt(sum((y - my) ** 2 for y in ys))
        if sx == 0 or sy == 0 or not (math.isfinite(sx) and math.isfinite(sy)):
            return None
        r = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy)
    except OverflowError:
        return None
    return round(r, 2) if math.isfinite(r) else None


def _percentile(values: list[float], p: float) -> float:
    data = sorted(values)
    k = (len(data) - 1) * p
    low, high = int(k), min(int(k) + 1, len(data) - 1)
    return data[low] if low == high else data[low] * (high - k) + data[high] * (k - low)


def _timeline_buckets(summary: DetailedTestSummary) -> tuple[dict[int, tuple[float, float]], int]:
    """Map each segment's start offset to (avg response time, error rate), plus the segment width."""
    buckets, width = {}, 30
    for segment in summary.timeline_segments:
        try:
            start, end = (int(part) for part in segment.time_range.rstrip('s').split('-'))
        except ValueError:
            continue
        buckets[start] = (segment.avg_response_time, segment.error_rate)
        width = max(end - start, 1)
    return buckets, width


def analyze(raw: dict, summary: DetailedTestSummary) -> dict:
    if not isinstance(raw, dict):
        return {'status': 'no_data', 'metrics': [], 'findings': [], 'chart': []}
    test_start, test_end = raw.get('test_start'), raw.get('test_end')
    if not (_is_finite_number(test_start) and _is_finite_number(test_end) and test_end >= test_start):
        return {'status': 'no_data', 'collected_at': raw.get('collected_at'), 'prometheus_url': raw.get('prometheus_url'),
                'step': raw.get('step'), 'metrics': [], 'findings': [], 'chart': []}
    buckets, width = _timeline_buckets(summary)
    rows, findings, chart = [], [], []
    for metric in raw.get('metrics') or []:
        if not isinstance(metric, dict):
            continue
        metric_name = metric.get('name') or 'metric'
        if metric.get('error'):
            rows.append({'name': metric_name, 'unit': metric.get('unit', ''), 'error': metric['error']})
            continue
        series_list = [s for s in (metric.get('series') or []) if isinstance(s, dict)]
        cleaned_series = []
        for series in series_list:
            pts = []
            for entry in (series.get('points') or []):
                if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                    continue
                raw_t, raw_v = entry[0], entry[1]
                if isinstance(raw_t, bool) or isinstance(raw_v, bool):
                    continue
                try:
                    t_val, v_val = float(raw_t), float(raw_v)
                except (TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(t_val) and math.isfinite(v_val):
                    pts.append((t_val, v_val))
            cleaned_series.append((series, pts))
        if not any(test_start <= t <= test_end for _, pts in cleaned_series for t, _ in pts):
            # The query ran but matched nothing in the window: wrong labels, exporter missing, or past retention.
            rows.append({'name': metric_name, 'unit': metric.get('unit', ''), 'no_data': True})
            continue
        for series, points in cleaned_series:
            labels = series.get('labels', '')
            inside = [(t, v) for t, v in points if test_start <= t <= test_end]
            if not inside:
                continue
            values = [v for _, v in inside]
            peak_t, peak_v = max(inside, key=lambda point: point[1])
            row = {
                'name': metric_name, 'unit': metric.get('unit', ''), 'series': labels,
                'avg': round(sum(values) / len(values), 2), 'max': round(peak_v, 2),
                'p95': round(_percentile(values, 0.95), 2), 'peak_at_s': int(peak_t - test_start),
                'saturation': metric.get('saturation'), 'above_saturation_pct': None, 'corr_response_time': None,
                'corr_points': 0, 'corr_strong': False,
            }
            sat = metric.get('saturation')
            if _is_finite_number(sat):
                row['above_saturation_pct'] = round(
                    sum(v >= sat for v in values) / len(values) * 100, 1)
            else:
                row['saturation'] = None
            # Average the metric inside each JMeter segment, then correlate.
            per_bucket = {}
            for t, v in inside:
                per_bucket.setdefault(int((t - test_start) // width) * width, []).append(v)
            common = sorted(set(per_bucket) & set(buckets))
            row['corr_response_time'] = _pearson([sum(per_bucket[b]) / len(per_bucket[b]) for b in common],
                                                 [buckets[b][0] for b in common])
            row['corr_points'] = len(common)
            row['corr_strong'] = (row['corr_response_time'] is not None and len(common) >= MIN_CORRELATION_POINTS
                                  and row['corr_response_time'] >= STRONG_CORRELATION)
            rows.append(row)
            chart.append({'name': metric_name, 'unit': metric.get('unit', ''), 'series': labels,
                          'points': [[round(t - test_start), round(v, 3)] for t, v in points]})
            label = f"{metric_name}[{labels}]"
            if row['above_saturation_pct']:
                findings.append(f"{label} 有 {row['above_saturation_pct']}% 的时间达到饱和阈值 "
                                f"{metric['saturation']}{row['unit']}（峰值 {row['max']}{row['unit']}，第 {row['peak_at_s']}s）")
            if row['corr_strong']:
                findings.append(f"{label} 与响应时间强正相关（r={row['corr_response_time']}，{row['corr_points']} 个时间段）")
    return {'status': 'ok', 'collected_at': raw.get('collected_at'), 'prometheus_url': raw.get('prometheus_url'),
            'step': raw.get('step'), 'metrics': rows, 'findings': findings, 'chart': chart}


async def evidence_for(execution, summary: DetailedTestSummary, *, force_refresh: bool = False) -> dict:
    get = execution.get if isinstance(execution, dict) else lambda key, default=None: getattr(execution, key, default)
    project_id = get('project_id') or 'default'
    report_dir = get('report_dir')
    raw_project_url = ''
    queries: list[MetricQuery] = []
    step_seconds: Optional[int] = None
    try:
        config = await get_config(project_id)
    except ValidationError:
        # Stored project URL may now fail current URL checks; still allow offline cached
        # snapshots or a valid run-specific environment override to work.
        raw_cfg = await _get_raw_config_dict(project_id)
        if not raw_cfg:
            return {'status': 'not_configured'}
        raw_project_url = str(raw_cfg.get('prometheus_url') or '').strip().rstrip('/')
        try:
            queries = [MetricQuery.model_validate(q) for q in (raw_cfg.get('queries') or [])]
        except ValidationError:
            queries = []
        raw_step = raw_cfg.get('step_seconds')
        step_seconds = raw_step if isinstance(raw_step, int) and not isinstance(raw_step, bool) else None
    else:
        if config is None or not config.queries:
            return {'status': 'not_configured'}
        raw_project_url = config.prometheus_url
        queries = list(config.queries)
        step_seconds = config.step_seconds

    if not queries:
        return {'status': 'not_configured'}

    environment_url = (await asyncio.to_thread(run_environment, report_dir)).get('prometheus_url')
    target_url = str(environment_url).strip().rstrip('/') if environment_url else raw_project_url

    start, end = get('start_time'), get('end_time')
    try:
        if isinstance(start, str):
            start = datetime.fromisoformat(start)
        if isinstance(end, str):
            end = datetime.fromisoformat(end)
    except ValueError:
        return {'status': 'error', 'error': 'Execution has no usable start/end time'}
    if not start or not end:
        return {'status': 'error', 'error': 'Execution has no usable start/end time'}
    if (start.tzinfo is None) != (end.tzinfo is None):
        start, end = _normalize_dt(start), _normalize_dt(end)
    if end <= start:
        return {'status': 'error', 'error': 'Execution has no usable start/end time'}

    raw = None if force_refresh else await asyncio.to_thread(load_cached, report_dir)
    cached_url = str(raw.get('prometheus_url') or '').strip().rstrip('/') if isinstance(raw, dict) else None
    if raw is None or cached_url != target_url:
        try:
            validated_url = MonitoringConfig._http_url(target_url)
        except ValueError as error:
            return {'status': 'error', 'error': str(error)}
        effective_config = MonitoringConfig.model_construct(
            prometheus_url=validated_url,
            queries=queries,
            step_seconds=step_seconds,
        )
        cache_gen = _next_cache_generation(report_dir)
        raw = await collect(effective_config, start, end)
        try:
            await asyncio.to_thread(store_cache, report_dir, raw, generation=cache_gen)
        except OSError as error:
            logger.warning('Could not cache server metrics: %s', error)
    result = analyze(raw, summary)
    if result['metrics'] and all(row.get('error') for row in result['metrics']):
        result['status'] = 'error'
        result['error'] = result['metrics'][0]['error']
    elif not any('avg' in row for row in result['metrics']):
        result['status'] = 'no_data'
    return result


def format_for_prompt(evidence: Optional[dict], *, operator_owns_target: bool = True) -> str:
    if not evidence or evidence.get('status') == 'not_configured':
        if not operator_owns_target:
            return ('## 服务端指标\n未配置服务端监控。目标是公开示例接口，操作者不能在对端采集 CPU、内存、GC 或连接池。'
                    '根因只能由客户端数据推测，必须以【假设】形式给出。'
                    '建议只谈这份计划的负载和已经测到的客户端结果，不要建议部署服务端监控或提高并发。')
        return ('## 服务端指标\n未配置服务端监控。根因只能由客户端数据推测，必须以【假设】形式给出，'
                '并建议需要采集的服务端指标（CPU、内存、GC、连接池、慢查询等）。')
    if evidence.get('status') == 'error':
        return f"## 服务端指标\n采集失败：{evidence.get('error')}。不要编造服务端数据。"
    if evidence.get('status') == 'no_data':
        return ('## 服务端指标\nPrometheus 可访问，但压测时间窗内所有查询都没有数据。'
                '根因只能以【假设】形式给出，不要编造服务端数据。')
    lines =['## 服务端指标（Prometheus，压测时间窗内，确定性计算）']
    for row in evidence.get('metrics', []):
        if row.get('error'):
            lines.append(f"- {row['name']}：采集失败（{row['error']}）")
            continue
        if row.get('no_data'):
            lines.append(f"- {row['name']}：压测时间窗内无数据")
            continue
        unit = row['unit']
        extra = []
        if row.get('above_saturation_pct') is not None:
            extra.append(f"≥{row['saturation']}{unit} 的时间占 {row['above_saturation_pct']}%")
        if row.get('corr_response_time') is not None:
            points = row.get('corr_points', 0)
            extra.append(f"与响应时间相关系数 {row['corr_response_time']}（{points} 个时间段"
                         + ('' if points >= MIN_CORRELATION_POINTS else '，点数太少，不可作为证据') + '）')
        lines.append(f"- {row['name']}[{row['series']}]：平均 {row['avg']}{unit}，P95 {row['p95']}{unit}，"
                     f"峰值 {row['max']}{unit}（第 {row['peak_at_s']}s）" + ('；' + '；'.join(extra) if extra else ''))
    if evidence.get('findings'):
        lines.append('关键信号：' + '；'.join(evidence['findings']))
    lines.append('根因判断须引用上述服务端指标；指标与现象不一致时要明确指出。'
                 '相关不等于因果：爬坡时负载和响应时间会一起上升，要结合时间点判断。')
    return '\n'.join(lines)
