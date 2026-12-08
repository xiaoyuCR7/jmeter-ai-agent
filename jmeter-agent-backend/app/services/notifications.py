"""Webhook notifications for execution and capacity-search lifecycle events.

``register()`` subscribes this module to the execution lifecycle once at startup, so
every run notifies the same way whichever entry point started it (Web, agent tools,
scheduler, MCP). Deliveries run in the background: a slow or failing receiver never
holds up a run, and failed deliveries are retried.

Webhook payload format (POST JSON):
{
  "event": "test.started" | "test.completed" | "test.failed" | "test.cancelled"
           | "analysis.completed" | "capacity.completed" | "capacity.failed" | "capacity.cancelled",
  "delivery_id": "...",          # also X-JMeter-Agent-Delivery; unchanged across retries
  "timestamp": "2026-...",
  "execution_id": "...", "project_id": "...", "test_plan_id": "...", "test_plan_name": "...",
  "status": "running" | "completed" | "failed" | "cancelled",
  "start_time": "...", "end_time": "...", "duration_seconds": 60.2,
  "summary": { ... key metrics ... },
  "requirements": {"verdict": "pass" | "fail" | "incomplete" | "none", "passed": 3, "failed": 1, "missing": 0},
  "error": "...",                # first line only, local paths reduced to file names
  "callback_tag": "...",         # optional caller correlation tag
  "analysis": {"status": "...", "conclusion": "..."}   # analysis.completed only; the full
                                 # assessment too with WEBHOOK_INCLUDE_ANALYSIS
}

Every request carries X-JMeter-Agent-Timestamp (Unix seconds). With WEBHOOK_SECRET set,
X-JMeter-Agent-Signature is "sha256=" followed by the hex HMAC-SHA256, keyed with the
secret, of "<timestamp>." + the raw request body. Receivers should compare it in constant
time, reject timestamps more than 5 minutes old and drop delivery IDs already seen.
"""

import asyncio
import fnmatch
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import socket
import time
import uuid
from typing import Optional
from urllib.parse import urlsplit

import httpx

from app.core.config import settings
from app.core.time import utc_now_naive
from app.services.storage import store

logger = logging.getLogger(__name__)

FINISHED_EVENTS = {'completed': 'test.completed', 'failed': 'test.failed', 'cancelled': 'test.cancelled'}
CAPACITY_EVENTS = {'finished': 'capacity.completed', 'failed': 'capacity.failed', 'cancelled': 'capacity.cancelled'}
CALLBACK_EXECUTION_EVENTS = {'test.completed', 'test.failed', 'test.cancelled', 'analysis.completed'}
GOAL_EVENTS = {'goal.alert', 'goal.recovered', 'goal.heartbeat', 'goal.completed', 'goal.failed'}
APPROVAL_EVENTS = {'approval.required', 'approval.decided'}
# Seconds to wait before each retry; network errors, 408, 429 and 5xx are retried.
RETRY_DELAYS = (1.0, 5.0, 15.0)

ERROR_LIMIT = 300
CONCLUSION_LIMIT = 500
MAX_CALLBACK_URL_LEN = 2048
MAX_EXECUTION_CALLBACKS = 2000
# Windows drive paths and POSIX absolute paths, so receivers do not learn the host's layout.
_LOCAL_PATH = re.compile(r'(?<!\w)[A-Za-z]:[\\/][^\s\'"<>|]*|(?<![\w.:/])/(?:[^\s/\'"<>|]+/)+[^\s/\'"<>|]*')
LOOPBACK_HOSTS = {'localhost', '127.0.0.1', '::1'}
CLOUD_METADATA_IPS = {
    ipaddress.ip_address('169.254.169.254'),
    ipaddress.ip_address('169.254.170.2'),
    ipaddress.ip_address('fd00:ec2::254'),
}

_pending: set[asyncio.Task] = set()
# In-memory map of execution_id -> (validated callback_url, project_id) so tokenized URLs are not persisted to DB/API.
_execution_callbacks: dict[str, tuple[str, str]] = {}
_TERMINAL_EXECUTION_STATUSES = {'completed', 'failed', 'cancelled'}


def _reclaim_finished_callbacks() -> None:
    """Evict only callbacks whose execution is gone or already terminal; never evict active runs."""
    from app.services.storage import store
    reclaimable = []
    for eid in list(_execution_callbacks):
        exe = store.executions.get(eid)
        if exe is None:
            reclaimable.append(eid)
            continue
        status_val = exe.status.value if hasattr(exe.status, 'value') else str(exe.status)
        if status_val in _TERMINAL_EXECUTION_STATUSES:
            reclaimable.append(eid)
    for eid in reclaimable:
        _execution_callbacks.pop(eid, None)


def register_execution_callback(execution_id: str, callback_url: str, *, project_id: str = '') -> None:
    """Register a validated per-execution callback URL in memory without evicting unfinished runs."""
    if execution_id not in _execution_callbacks and len(_execution_callbacks) >= MAX_EXECUTION_CALLBACKS:
        _reclaim_finished_callbacks()
    if execution_id not in _execution_callbacks and len(_execution_callbacks) >= MAX_EXECUTION_CALLBACKS:
        raise ValueError('Too many active execution callbacks registered; wait for running executions to finish')
    _execution_callbacks[execution_id] = (callback_url, project_id or '')


def unregister_execution_callback(execution_id: str) -> None:
    """Remove any stale callback registration for an execution ID."""
    _execution_callbacks.pop(execution_id, None)


def _ip_is_blocked(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private: bool) -> bool:
    candidates = [ip_obj]
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        candidates.append(ip_obj.ipv4_mapped)
    for candidate in candidates:
        if candidate in CLOUD_METADATA_IPS:
            return True
        if not allow_private and (
            candidate.is_private
            or candidate.is_loopback
            or candidate.is_link_local
            or candidate.is_multicast
            or candidate.is_reserved
            or candidate.is_unspecified
            or not candidate.is_global
        ):
            return True
    return False


def resolve_and_validate_callback_url(url: str, *, require_whitelist: bool = True) -> tuple[str, tuple[str, ...]]:
    """Validate a dynamic callback URL against SSRF, scheme, whitelist, and DNS/IP rules.

    Returns ``(cleaned_url, validated_ips)`` so delivery can connect directly to an approved IP
    without re-resolving DNS (defending against DNS rebinding).
    Raises ``ValueError`` if the URL is malformed, uses an unsafe scheme, is not matched
    by ``WEBHOOK_ALLOWED_HOSTS`` (fail-closed when empty), cannot be resolved, or resolves
    to any blocked/private/loopback/metadata IP address.
    """
    if not isinstance(url, str):
        raise ValueError('Callback URL must be a string')
    cleaned = url.strip()
    if not cleaned or len(cleaned) > MAX_CALLBACK_URL_LEN:
        raise ValueError('Callback URL is empty or exceeds maximum length')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError('Callback URL contains invalid control characters')

    parts = urlsplit(cleaned)
    if parts.username or parts.password:
        raise ValueError('Callback URL must not contain embedded credentials')
    scheme = (parts.scheme or '').lower()
    host = (parts.hostname or '').strip().lower().rstrip('.')
    if not host:
        raise ValueError('Callback URL must include a valid hostname')

    is_local = host in LOOPBACK_HOSTS or host.endswith('.localhost')
    if scheme == 'https':
        pass
    elif scheme == 'http' and is_local and settings.WEBHOOK_ALLOW_PRIVATE_IPS:
        pass
    else:
        raise ValueError('Callback URL must use https (http is only permitted for localhost when WEBHOOK_ALLOW_PRIVATE_IPS=true)')

    try:
        port = parts.port or (443 if scheme == 'https' else 80)
    except ValueError as exc:
        raise ValueError('Callback URL has an invalid port') from exc

    if require_whitelist:
        patterns = [
            p.strip().lower().rstrip('.')
            for p in (settings.WEBHOOK_ALLOWED_HOSTS or [])
            if isinstance(p, str) and p.strip()
        ]
        if not patterns:
            raise ValueError('Dynamic callback_url is disabled: WEBHOOK_ALLOWED_HOSTS is empty')
        if not any(pat != '*' and fnmatch.fnmatch(host, pat) for pat in patterns):
            raise ValueError(f"Callback host '{host}' is not allowed by WEBHOOK_ALLOWED_HOSTS")

    try:
        addrinfos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Callback host '{host}' could not be resolved") from exc

    if not addrinfos:
        raise ValueError(f"Callback host '{host}' resolved to no addresses")

    validated_ips: list[str] = []
    for _family, _socktype, _proto, _canonname, sockaddr in addrinfos:
        raw_ip = sockaddr[0]
        try:
            ip_obj = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise ValueError(f"Callback host '{host}' resolved to invalid IP address") from exc
        if _ip_is_blocked(ip_obj, allow_private=bool(settings.WEBHOOK_ALLOW_PRIVATE_IPS)):
            raise ValueError(f"Callback host '{host}' resolved to a blocked private or metadata IP address")
        ip_str = str(ip_obj)
        if ip_str not in validated_ips:
            validated_ips.append(ip_str)

    return cleaned, tuple(validated_ips)


def validate_callback_url(url: str, *, require_whitelist: bool = True) -> str:
    """Validate a dynamic callback URL and return its normalized string form."""
    cleaned, _ = resolve_and_validate_callback_url(url, require_whitelist=require_whitelist)
    return cleaned


def _enabled(event: str) -> bool:
    if not settings.WEBHOOK_URL:
        return False
    return {
        'test.started': settings.WEBHOOK_ON_START,
        'test.completed': settings.WEBHOOK_ON_COMPLETE,
        'test.failed': settings.WEBHOOK_ON_FAILURE,
        'test.cancelled': settings.WEBHOOK_ON_FAILURE,
        'analysis.completed': settings.WEBHOOK_ON_ANALYSIS,
        'capacity.completed': settings.WEBHOOK_ON_COMPLETE,
        'capacity.failed': settings.WEBHOOK_ON_FAILURE,
        'capacity.cancelled': settings.WEBHOOK_ON_FAILURE,
    }[event]


def _key_metrics(summary: dict) -> dict:
    percentiles = summary.get('percentiles') if isinstance(summary.get('percentiles'), dict) else {}
    metrics = {
        'total_requests': summary.get('total_requests'),
        'avg_response_time': summary.get('avg_response_time'),
        'p95_response_time': summary.get('p95_response_time') or percentiles.get('p95'),
        'p99_response_time': summary.get('p99_response_time') or percentiles.get('p99'),
        'error_rate': summary.get('error_rate'),
        'throughput': summary.get('throughput'),
    }
    sm = summary.get('streaming_metrics')
    if isinstance(sm, dict) and sm:
        ttft_pct = sm.get('ttft_percentiles') if isinstance(sm.get('ttft_percentiles'), dict) else {}
        ttft_p95 = ttft_pct.get('p95') if ttft_pct.get('p95') is not None else sm.get('ttft_p95_ms')
        metrics['streaming_metrics'] = {
            'kind': sm.get('kind'),
            'ttft_p95_ms': ttft_p95,
            'tpot_avg_ms': sm.get('tpot_avg_ms'),
            'tokens_per_sec': sm.get('tokens_per_sec'),
            'stream_interruption_rate': sm.get('stream_interruption_rate'),
        }
    return metrics


async def _requirements_verdict(execution) -> Optional[dict]:
    from app.services import requirements as requirement_service
    try:
        stored = await requirement_service.get_requirements(execution.project_id or 'default')
        result = requirement_service.evaluate_run(stored, execution.summary, execution.jmx_path)
    except Exception as error:
        logger.warning('Requirement verdict unavailable for webhook of %s: %s', execution.id, error)
        return None
    return {'verdict': result.verdict, 'passed': result.passed, 'failed': result.failed, 'missing': result.missing}


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + '…'


def safe_error(message: str) -> str:
    """First line of an error, local paths reduced to their file names."""
    lines = [line.strip() for line in str(message).splitlines() if line.strip()]
    first = lines[0] if lines else ''
    return _clip(_LOCAL_PATH.sub(lambda m: re.split(r'[\\/]', m.group(0).rstrip('\\/'))[-1], first), ERROR_LIMIT)


def _execution_callback_meta(execution) -> tuple[Optional[str], Optional[str]]:
    snapshot = getattr(execution, 'context_snapshot', None)
    cb = snapshot.get('callback') if isinstance(snapshot, dict) else None
    tag = cb.get('tag') if isinstance(cb, dict) else None
    entry = _execution_callbacks.get(execution.id)
    url: Optional[str] = None
    if entry is not None:
        stored_url, owner_project = entry
        exec_project = getattr(execution, 'project_id', '') or ''
        if not owner_project or not exec_project or owner_project == exec_project:
            url = stored_url
    if not url and isinstance(cb, dict) and isinstance(cb.get('url'), str):
        url = cb['url']
    return url, (str(tag) if tag else None)


async def build_payload(event: str, execution) -> dict:
    plan = store.get_test_plan(execution.test_plan_id) if execution.test_plan_id else None
    payload = {
        'event': event,
        'delivery_id': uuid.uuid4().hex,
        'timestamp': utc_now_naive().isoformat(),
        'execution_id': execution.id,
        'project_id': execution.project_id,
        'test_plan_id': execution.test_plan_id,
        'test_plan_name': plan.name if plan else '',
        'status': execution.status.value,
        'start_time': execution.start_time.isoformat() if execution.start_time else None,
        'end_time': execution.end_time.isoformat() if execution.end_time else None,
        'duration_seconds': (round((execution.end_time - execution.start_time).total_seconds(), 1)
                             if execution.start_time and execution.end_time else None),
    }
    _, callback_tag = _execution_callback_meta(execution)
    if callback_tag:
        payload['callback_tag'] = callback_tag
    if execution.summary:
        payload['summary'] = _key_metrics(execution.summary.model_dump())
        payload['requirements'] = await _requirements_verdict(execution)
    if execution.error_message:
        payload['error'] = safe_error(execution.error_message)
    if event == 'analysis.completed' and execution.ai_analysis:
        analysis = execution.ai_analysis
        # Model-written text can quote endpoints and internals; send it in full only when asked.
        payload['analysis'] = {'status': analysis.analysis_status,
                               'conclusion': _clip(analysis.conclusion, CONCLUSION_LIMIT)}
        if settings.WEBHOOK_INCLUDE_ANALYSIS:
            payload['analysis']['overall_assessment'] = analysis.overall_assessment
        if analysis.requirements_verdict:
            payload['requirements'] = analysis.requirements_verdict
    return payload


def build_capacity_payload(event: str, search) -> dict:
    plan = store.get_test_plan(search.plan_id) if search.plan_id else None
    payload = {
        'event': event,
        'delivery_id': uuid.uuid4().hex,
        'timestamp': utc_now_naive().isoformat(),
        'search_id': search.id,
        'project_id': search.project_id,
        'test_plan_id': search.plan_id,
        'test_plan_name': plan.name if plan else '',
        'status': search.status,
        'capacity_threads': search.capacity_threads,
        'capacity_throughput': search.capacity_throughput,
        'stop_reason': safe_error(search.stop_reason) if search.stop_reason else '',
        'report_execution_id': search.report_execution_id,
        'steps_count': len(search.steps),
        'created_at': search.created_at.isoformat() if search.created_at else None,
        'finished_at': search.finished_at.isoformat() if search.finished_at else None,
    }
    if getattr(search, 'callback_tag', None):
        payload['callback_tag'] = search.callback_tag
    return payload


def sign(timestamp: str, body: bytes, secret: str) -> str:
    message = timestamp.encode('ascii') + b'.' + body
    return 'sha256=' + hmac.new(secret.encode('utf-8'), message, hashlib.sha256).hexdigest()


def _host(url: str) -> str:
    """Webhook URLs often carry their token in the path or query; logs name only the host."""
    return urlsplit(url).hostname or 'webhook'


def _log_safe(text: str) -> str:
    return _clip(' '.join(text.split()), 200)


IM_RESPONSE_MAX_BYTES = 16384


async def _post(client, url: str, body: bytes, headers: dict, *, max_bytes: int = 200) -> tuple[int, str]:
    """POST and read at most ``max_bytes`` of the reply."""
    async with client.stream('POST', url, content=body, headers=headers) as response:
        snippet = b''
        async for chunk in response.aiter_bytes():
            snippet += chunk
            if len(snippet) >= max_bytes:
                break
        return response.status_code, snippet[:max_bytes].decode('utf-8', errors='replace')


async def _post_bounded(client, url: str, body: bytes, headers: dict, *, max_bytes: int = IM_RESPONSE_MAX_BYTES) -> tuple[int, str, bool]:
    """POST and read up to ``max_bytes``, returning ``(status, text, truncated)``."""
    async with client.stream('POST', url, content=body, headers=headers) as response:
        chunks = bytearray()
        truncated = False
        async for chunk in response.aiter_bytes():
            chunks.extend(chunk)
            if len(chunks) > max_bytes:
                truncated = True
                del chunks[max_bytes:]
                break
        return response.status_code, bytes(chunks).decode('utf-8', errors='replace'), truncated


class _PinnedNetworkBackend:
    """Wrap an httpcore AsyncNetworkBackend so connect_tcp dials only a pre-validated IP.

    The original hostname stays on the HTTP request and TLS ``server_hostname`` so Host
    headers, TLS SNI, and certificate verification continue to validate the real hostname
    while eliminating any second DNS lookup (defending against DNS rebinding).
    """

    def __init__(self, inner, expected_host: str, pinned_ips: tuple[str, ...]):
        self._inner = inner
        self._expected_host = expected_host.strip().lower().rstrip('.')
        self._pinned_ips = pinned_ips

    async def connect_tcp(self, host: str, port: int, timeout=None, local_address=None, **kwargs):
        normalized = (host or '').strip().lower().rstrip('.')
        if normalized != self._expected_host:
            raise httpx.ConnectError(f'Unexpected callback host during connect: {host}')
        last_error: Exception | None = None
        for ip_str in self._pinned_ips:
            try:
                return await self._inner.connect_tcp(
                    ip_str, port, timeout=timeout, local_address=local_address, **kwargs
                )
            except Exception as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise httpx.ConnectError('No validated callback IP addresses available')

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


def _build_pinned_transport(expected_host: str, pinned_ips: tuple[str, ...]) -> httpx.AsyncHTTPTransport:
    transport = httpx.AsyncHTTPTransport()
    pool = getattr(transport, '_pool', None)
    backend = getattr(pool, '_network_backend', None) if pool is not None else None
    if backend is None:
        raise RuntimeError(
            'SSRF DNS pinning unavailable: httpx AsyncHTTPTransport does not expose _pool._network_backend'
        )
    pool._network_backend = _PinnedNetworkBackend(backend, expected_host, pinned_ips)
    return transport


async def _deliver_payload(url: str, event: str, payload: dict, *, subject_id: str, validate_ssrf: bool = False):
    body = json.dumps(payload, ensure_ascii=False, default=str).encode('utf-8')
    host = _host(url)
    problem = ''
    for attempt in range(len(RETRY_DELAYS) + 1):
        if attempt:
            logger.warning('Webhook %s for %s to %s failed (%s); retry %d in %ss',
                           event, subject_id, host, problem, attempt, RETRY_DELAYS[attempt - 1])
            await asyncio.sleep(RETRY_DELAYS[attempt - 1])
        client_kwargs: dict = {'timeout': httpx.Timeout(10.0), 'follow_redirects': False}
        target_url = url
        if validate_ssrf:
            # Re-resolve & validate right before every attempt and pin TCP dialing to approved IPs.
            try:
                target_url, pinned_ips = await asyncio.to_thread(
                    resolve_and_validate_callback_url, url, require_whitelist=True
                )
            except ValueError as err:
                problem = f'SSRF guard blocked delivery: {err}'
                break
            try:
                client_kwargs['transport'] = _build_pinned_transport(_host(target_url), pinned_ips)
            except RuntimeError as err:
                problem = f'SSRF guard blocked delivery: {err}'
                break
        # Signed afresh on every attempt, so a retry is never rejected as stale.
        timestamp = str(int(time.time()))
        headers = {'Content-Type': 'application/json', 'X-JMeter-Agent-Event': event,
                   'X-JMeter-Agent-Delivery': payload['delivery_id'], 'X-JMeter-Agent-Timestamp': timestamp}
        if settings.WEBHOOK_SECRET:
            headers['X-JMeter-Agent-Signature'] = sign(timestamp, body, settings.WEBHOOK_SECRET)
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                status, reply = await _post(client, target_url, body, headers)
        except httpx.HTTPError as error:
            problem = type(error).__name__  # its message may repeat the URL and its token
            continue
        if 200 <= status < 300:
            logger.info('Webhook fired: %s for %s', event, subject_id)
            return True
        if 300 <= status < 400:
            problem = f'HTTP {status}: the URL redirects; set WEBHOOK_URL to the final address'
            break
        problem = f'HTTP {status}: {_log_safe(reply)}'
        if status < 500 and status not in (408, 429):
            break  # the receiver rejected it; resending the same body will not help
    logger.error('Webhook %s for %s to %s not delivered: %s', event, subject_id, host, problem)
    return False


async def _deliver_im_adapter(adapter, event: str, payload: dict, *, subject_id: str) -> bool:
    """Deliver a one-way read-only IM card with SSRF/DNS pinning, no redirects, and retry logic."""
    url = adapter.target_url()
    if not url:
        return False
    host = _host(url)
    problem = ''
    for attempt in range(len(RETRY_DELAYS) + 1):
        if attempt:
            logger.warning(
                'IM %s notification %s for %s to %s failed (%s); retry %d in %ss',
                adapter.name, event, subject_id, host, problem, attempt, RETRY_DELAYS[attempt - 1],
            )
            await asyncio.sleep(RETRY_DELAYS[attempt - 1])
        try:
            target_url, pinned_ips = await asyncio.to_thread(
                resolve_and_validate_callback_url, url, require_whitelist=False
            )
        except ValueError as err:
            problem = f'SSRF guard blocked delivery: {err}'
            break
        try:
            pinned_transport = _build_pinned_transport(_host(target_url), pinned_ips)
        except RuntimeError as err:
            problem = f'SSRF guard blocked delivery: {err}'
            break
        client_kwargs: dict = {
            'timeout': httpx.Timeout(10.0),
            'follow_redirects': False,
            'transport': pinned_transport,
        }
        # Build body fresh on each attempt so time-based signatures (e.g., Feishu timestamp+sign) stay fresh.
        body_dict = adapter.build_body(event, payload)
        body = json.dumps(body_dict, ensure_ascii=False, default=str).encode('utf-8')
        headers = {'Content-Type': 'application/json'}
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                status, reply, truncated = await _post_bounded(client, target_url, body, headers)
        except httpx.HTTPError as error:
            problem = type(error).__name__  # never log full URL or embedded webhook token
            continue
        if 300 <= status < 400:
            problem = f'HTTP {status}: IM webhook URL redirects; configure the final endpoint'
            break
        if truncated:
            problem = f'HTTP {status}: IM webhook response exceeded {IM_RESPONSE_MAX_BYTES} bytes'
            if status in (408, 429) or status >= 500:
                continue
            break
        ok, detail = adapter.check_response(status, reply)
        if ok:
            logger.info('IM %s notification fired: %s for %s', adapter.name, event, subject_id)
            return True
        problem = detail or f'HTTP {status}: {_log_safe(reply)}'
        retryable_fn = getattr(adapter, 'is_retryable_response', None)
        should_retry = (
            bool(retryable_fn(status, reply))
            if callable(retryable_fn)
            else (status in (408, 429) or status >= 500)
        )
        if not should_retry:
            break
    logger.error('IM %s notification %s for %s to %s not delivered: %s', adapter.name, event, subject_id, host, problem)
    return False


async def _deliver(event: str, execution, *, targets: list[tuple[str, bool]], im_adapters: list | None = None):
    try:
        payload = await build_payload(event, execution)
    except Exception:
        logger.exception('Could not build %s webhook for %s', event, execution.id)
        return
    for url, validate_ssrf in targets:
        try:
            await _deliver_payload(url, event, payload, subject_id=execution.id, validate_ssrf=validate_ssrf)
        except Exception as err:
            logger.error('Webhook %s for %s to %s failed unexpectedly: %s', event, execution.id, _host(url), type(err).__name__)
    for adapter in (im_adapters or []):
        try:
            await _deliver_im_adapter(adapter, event, payload, subject_id=execution.id)
        except Exception as err:
            logger.error('IM %s notification %s for %s failed unexpectedly: %s', adapter.name, event, execution.id, type(err).__name__)


def _schedule(coro):
    task = asyncio.create_task(coro)
    _pending.add(task)
    task.add_done_callback(_pending.discard)


def _send(event: str, execution):
    from app.services.im_channels import get_configured_adapters, is_im_event_enabled

    targets: list[tuple[str, bool]] = []
    if _enabled(event) and settings.WEBHOOK_URL:
        targets.append((settings.WEBHOOK_URL, False))
    cb_url, _ = _execution_callback_meta(execution)
    if cb_url and event in CALLBACK_EXECUTION_EVENTS:
        if all(existing_url != cb_url for existing_url, _ in targets):
            targets.append((cb_url, True))
    im_adapters = get_configured_adapters() if is_im_event_enabled(event) else []
    if not targets and not im_adapters:
        return
    _schedule(_deliver(event, execution, targets=targets, im_adapters=im_adapters))


async def send_goal_event(
    event: str,
    payload: dict,
    *,
    callback_url: Optional[str] = None,
    subject_id: str = '',
    delivery_id: Optional[str] = None,
    only_destinations: Optional[list[str]] = None,
) -> dict:
    """Deliver a signed goal lifecycle/alert webhook + IM cards with per-destination status & SSRF/DNS pinning."""
    from app.services.im_channels import get_configured_adapters, is_im_event_enabled

    if event not in GOAL_EVENTS:
        raise ValueError(f'Unsupported goal event: {event}')
    allowed_keys = set(only_destinations) if only_destinations is not None else None
    targets: list[tuple[list[str], str, bool]] = []
    if settings.WEBHOOK_URL and (allowed_keys is None or 'global' in allowed_keys):
        targets.append((['global'], settings.WEBHOOK_URL, False))
    if callback_url and (allowed_keys is None or 'callback' in allowed_keys):
        matched = False
        for keys, existing_url, _ in targets:
            if existing_url == callback_url:
                keys.append('callback')
                matched = True
                break
        if not matched:
            targets.append((['callback'], callback_url, True))

    im_adapters = []
    if is_im_event_enabled(event):
        for adapter in get_configured_adapters():
            if allowed_keys is None or adapter.destination_key in allowed_keys:
                im_adapters.append(adapter)

    resolved_delivery_id = (delivery_id or '').strip() or uuid.uuid4().hex
    total_attempted = len(targets) + len(im_adapters)
    if total_attempted == 0:
        return {
            'delivered': False,
            'attempted': 0,
            'succeeded': 0,
            'delivery_id': resolved_delivery_id,
            'succeeded_destinations': [],
            'failed_destinations': [],
        }

    body_payload = dict(payload or {})
    body_payload['event'] = event
    body_payload['delivery_id'] = resolved_delivery_id
    body_payload['timestamp'] = utc_now_naive().isoformat()
    resolved_subject = subject_id or str(body_payload.get('goal_id') or 'goal')

    succeeded_destinations: list[str] = []
    failed_destinations: list[str] = []
    succeeded_requests = 0
    for dest_keys, url, validate_ssrf in targets:
        try:
            ok = await _deliver_payload(
                url,
                event,
                body_payload,
                subject_id=resolved_subject,
                validate_ssrf=validate_ssrf,
            )
        except Exception as err:
            logger.error('Goal webhook %s for %s to %s failed unexpectedly: %s', event, resolved_subject, _host(url), type(err).__name__)
            ok = False
        if ok:
            succeeded_requests += 1
            succeeded_destinations.extend(dest_keys)
        else:
            failed_destinations.extend(dest_keys)
    for adapter in im_adapters:
        try:
            ok = await _deliver_im_adapter(
                adapter,
                event,
                body_payload,
                subject_id=resolved_subject,
            )
        except Exception as err:
            logger.error('Goal IM %s notification %s for %s failed unexpectedly: %s', adapter.name, event, resolved_subject, type(err).__name__)
            ok = False
        if ok:
            succeeded_requests += 1
            succeeded_destinations.append(adapter.destination_key)
        else:
            failed_destinations.append(adapter.destination_key)
    return {
        'delivered': len(failed_destinations) == 0 and total_attempted > 0,
        'attempted': total_attempted,
        'succeeded': succeeded_requests,
        'delivery_id': resolved_delivery_id,
        'succeeded_destinations': succeeded_destinations,
        'failed_destinations': failed_destinations,
    }


def build_approval_payload(event: str, ticket: dict) -> dict:
    """Build a sanitized one-way notification payload for an approval ticket event."""
    return {
        'event': event,
        'delivery_id': uuid.uuid4().hex,
        'timestamp': utc_now_naive().isoformat(),
        'ticket_id': ticket.get('ticket_id'),
        'tool_name': ticket.get('tool_name'),
        'project': ticket.get('project'),
        'source': ticket.get('source'),
        'status': ticket.get('status'),
        'reason': safe_error(ticket.get('reason') or '') if ticket.get('reason') else '',
        'created_at': ticket.get('created_at'),
        'expires_at': ticket.get('expires_at'),
        'decided_at': ticket.get('decided_at'),
    }


async def send_approval_event(event: str, ticket: dict) -> dict:
    """Deliver a one-way approval.required / approval.decided notification to webhook + IM adapters."""
    from app.services.im_channels import get_configured_adapters, is_im_event_enabled

    if event not in APPROVAL_EVENTS:
        raise ValueError(f'Unsupported approval event: {event}')
    targets: list[tuple[str, bool]] = []
    if settings.WEBHOOK_URL:
        targets.append((settings.WEBHOOK_URL, False))
    im_adapters = get_configured_adapters() if is_im_event_enabled(event) else []
    total_attempted = len(targets) + len(im_adapters)
    payload = build_approval_payload(event, ticket)
    subject_id = str(payload.get('ticket_id') or 'ticket')
    if total_attempted == 0:
        return {'delivered': False, 'attempted': 0, 'succeeded': 0, 'delivery_id': payload['delivery_id']}

    succeeded = 0
    for url, validate_ssrf in targets:
        try:
            ok = await _deliver_payload(url, event, payload, subject_id=subject_id, validate_ssrf=validate_ssrf)
            if ok:
                succeeded += 1
        except Exception as err:
            logger.error('Approval webhook %s for %s to %s failed unexpectedly: %s', event, subject_id, _host(url), type(err).__name__)
    for adapter in im_adapters:
        try:
            ok = await _deliver_im_adapter(adapter, event, payload, subject_id=subject_id)
            if ok:
                succeeded += 1
        except Exception as err:
            logger.error('Approval IM %s notification %s for %s failed unexpectedly: %s', adapter.name, event, subject_id, type(err).__name__)
    return {
        'delivered': succeeded == total_attempted and total_attempted > 0,
        'attempted': total_attempted,
        'succeeded': succeeded,
        'delivery_id': payload['delivery_id'],
    }


def notify_approval_event(event: str, ticket: dict) -> None:
    """Schedule a background one-way notification for approval.required / approval.decided."""
    from app.services.im_channels import get_configured_adapters, is_im_event_enabled

    if event not in APPROVAL_EVENTS:
        return
    has_webhook = bool(settings.WEBHOOK_URL)
    has_im = bool(is_im_event_enabled(event) and get_configured_adapters())
    if not has_webhook and not has_im:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    _schedule(send_approval_event(event, dict(ticket)))


def notify_capacity_finished(search, *, callback_url: Optional[str] = None) -> None:
    """Send capacity.completed / capacity.failed / capacity.cancelled webhooks and IM cards."""
    from app.services.im_channels import get_configured_adapters, is_im_event_enabled

    event = CAPACITY_EVENTS.get(search.status, 'capacity.failed')
    targets: list[tuple[str, bool]] = []
    if _enabled(event) and settings.WEBHOOK_URL:
        targets.append((settings.WEBHOOK_URL, False))
    if callback_url:
        if all(existing_url != callback_url for existing_url, _ in targets):
            targets.append((callback_url, True))
    im_adapters = get_configured_adapters() if is_im_event_enabled(event) else []
    if not targets and not im_adapters:
        return
    payload = build_capacity_payload(event, search)

    async def _run_all():
        for url, validate_ssrf in targets:
            try:
                await _deliver_payload(url, event, payload, subject_id=search.id, validate_ssrf=validate_ssrf)
            except Exception as err:
                logger.error('Capacity webhook %s for %s to %s failed unexpectedly: %s', event, search.id, _host(url), type(err).__name__)
        for adapter in im_adapters:
            try:
                await _deliver_im_adapter(adapter, event, payload, subject_id=search.id)
            except Exception as err:
                logger.error('Capacity IM %s notification %s for %s failed unexpectedly: %s', adapter.name, event, search.id, type(err).__name__)

    _schedule(_run_all())


async def _on_started(execution):
    _send('test.started', execution)


async def _on_finished(execution):
    _send(FINISHED_EVENTS[execution.status.value], execution)


async def _on_analysis(execution):
    _send('analysis.completed', execution)


LISTENERS = (('started', _on_started), ('finished', _on_finished), ('analysis_completed', _on_analysis))


def config_warnings() -> list[str]:
    warnings: list[str] = []
    url = settings.WEBHOOK_URL
    if url:
        parts = urlsplit(url)
        host = parts.hostname or ''
        local = host in LOOPBACK_HOSTS or host.endswith('.localhost')
        if not settings.WEBHOOK_SECRET:
            warnings.append('WEBHOOK_SECRET is not set: receivers cannot verify that webhooks come from this app')
        if parts.scheme not in ('http', 'https'):
            warnings.append('WEBHOOK_URL is not an http(s) URL; deliveries will fail')
        elif parts.scheme == 'http' and not local:
            warnings.append(f'WEBHOOK_URL sends events to {host} over plain http; use https')

    for env_name, im_url in (
        ('SLACK_WEBHOOK_URL', settings.SLACK_WEBHOOK_URL),
        ('FEISHU_WEBHOOK_URL', settings.FEISHU_WEBHOOK_URL),
    ):
        cleaned = (im_url or '').strip()
        if not cleaned:
            continue
        parts = urlsplit(cleaned)
        host = parts.hostname or ''
        local = host in LOOPBACK_HOSTS or host.endswith('.localhost')
        if parts.scheme not in ('http', 'https'):
            warnings.append(f'{env_name} is not an http(s) URL; deliveries will fail')
        elif parts.scheme == 'http' and not local:
            warnings.append(f'{env_name} sends notifications to {host} over plain http; use https')

    if (settings.FEISHU_WEBHOOK_URL or '').strip() and not (settings.FEISHU_WEBHOOK_SECRET or '').strip():
        warnings.append('FEISHU_WEBHOOK_SECRET is not set: Feishu custom bot signatures are disabled')
    return warnings


def register(lifecycle):
    for warning in config_warnings():
        logger.warning(warning)
    for event, handler in LISTENERS:
        lifecycle.on(event, handler)


def unregister(lifecycle):
    for event, handler in LISTENERS:
        lifecycle.off(event, handler)


async def drain(timeout: Optional[float] = None):
    """Wait for deliveries in flight; on shutdown, give up on the rest after ``timeout``."""
    if not _pending:
        return
    _, unfinished = await asyncio.wait(list(_pending), timeout=timeout)
    for task in unfinished:
        task.cancel()
    await asyncio.gather(*unfinished, return_exceptions=True)
