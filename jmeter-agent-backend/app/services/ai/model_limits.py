"""How much context a configured model accepts.

Prefer what the provider reports for the exact model, then the documented size of
well-known models, else None (callers fall back to the conservative global budget).
Hard-coding one number per provider went stale quickly: names and sizes change often.
"""
import asyncio
import ipaddress
import json
import logging
import socket
import zlib
from typing import Optional
from urllib.parse import quote, urlsplit

import httpx

from app.core.config import resolve_api_key
from app.services.http_safety import _build_pinned_transport, _ip_is_blocked

logger = logging.getLogger(__name__)

# Documented by each provider (checked 2026-10-25). Only a fallback for APIs that
# do not report a size; a user-entered value always wins.
KNOWN_CONTEXT_WINDOWS = {
    'deepseek-flash': 1_048_576, 'deepseek-v4-pro': 1_048_576,
    'gpt-6-astra': 1_050_000, 'gpt-6.1-sol': 1_050_000, 'gpt-6-luna': 1_050_000,
    'claude-fable-5-1': 1_000_000, 'claude-opus-5-5': 1_000_000,
    'claude-sonnet-5-5': 1_000_000, 'claude-haiku-5-5': 1_000_000,
    'qwen-plus': 1_000_000, 'qwen-flash': 1_000_000, 'qwen-max': 32_768,
    'gemini-2.5-pro': 1_048_576, 'gemini-2.5-flash': 1_048_576, 'gemini-2.5-flash-lite': 1_048_576,
}
# Field names model-listing APIs use for the input/context size.
_REPORTED_FIELDS = ('context_window', 'max_input_tokens', 'context_length', 'max_context_length', 'max_model_len')
_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def _reported_size(entry: object) -> Optional[int]:
    if not isinstance(entry, dict):
        return None
    for field in _REPORTED_FIELDS:
        value = entry.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def _validated_api_base(raw_base: str) -> str:
    cleaned = raw_base.strip().rstrip('/')
    parts = urlsplit(cleaned)
    if parts.scheme.lower() not in ('http', 'https') or not parts.hostname:
        raise ValueError('Invalid model provider api_base URL')
    host = parts.hostname.strip().lower()
    try:
        ip_obj = ipaddress.ip_address(host.strip('[]'))
    except ValueError:
        ip_obj = None
    if ip_obj is not None and _ip_is_blocked(ip_obj, allow_private=True):
        raise ValueError('Blocked model provider api_base IP')
    return cleaned


async def _get_bounded_json(client: httpx.AsyncClient, url: str, headers: dict) -> object:
    req_headers = {**headers, 'Accept-Encoding': 'identity'}
    async with client.stream('GET', url, headers=req_headers) as response:
        response.raise_for_status()
        encoding = (response.headers.get('content-encoding') or '').strip().lower()
        buf = bytearray()
        if encoding in ('', 'identity'):
            async for chunk in response.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > _MAX_RESPONSE_BYTES:
                    raise ValueError('Model list response exceeded maximum allowed size')
            return json.loads(bytes(buf))
        if encoding not in ('gzip', 'x-gzip', 'deflate'):
            raise ValueError(f'Unsupported Content-Encoding: {encoding}')
        is_deflate = encoding == 'deflate'
        wbits = 16 + zlib.MAX_WBITS if encoding in ('gzip', 'x-gzip') else zlib.MAX_WBITS
        decomp = zlib.decompressobj(wbits)
        raw_total = 0
        raw_fallback_buf = bytearray() if is_deflate else None
        format_locked = not is_deflate
        if response.is_stream_consumed:
            raw_chunks = [response.content]
            async def _iter_raw():
                for c in raw_chunks:
                    yield c
            raw_iter = _iter_raw()
        else:
            raw_iter = response.aiter_raw()
        async for chunk in raw_iter:
            if not chunk:
                continue
            raw_total += len(chunk)
            if raw_total > _MAX_RESPONSE_BYTES:
                raise ValueError('Model list response exceeded maximum allowed size')
            if not format_locked and raw_fallback_buf is not None:
                raw_fallback_buf.extend(chunk)
            allowance = _MAX_RESPONSE_BYTES - len(buf) + 1
            try:
                decoded = decomp.decompress(chunk, allowance)
            except zlib.error:
                if format_locked or raw_fallback_buf is None:
                    raise
                decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                buf.clear()
                format_locked = True
                decoded = decomp.decompress(bytes(raw_fallback_buf), _MAX_RESPONSE_BYTES + 1)
                raw_fallback_buf.clear()
            else:
                if not format_locked and (decoded or len(raw_fallback_buf or b'') >= 2):
                    format_locked = True
                    if raw_fallback_buf is not None:
                        raw_fallback_buf.clear()
            buf.extend(decoded)
            if len(buf) > _MAX_RESPONSE_BYTES or decomp.unconsumed_tail:
                raise ValueError('Model list response exceeded maximum allowed size')
        tail = decomp.flush(_MAX_RESPONSE_BYTES - len(buf) + 1)
        buf.extend(tail)
        if len(buf) > _MAX_RESPONSE_BYTES:
            raise ValueError('Model list response exceeded maximum allowed size')
        return json.loads(bytes(buf))


async def _resolve_pinned_transport(
    base_url: str, *, trust_env: Optional[bool] = None
) -> httpx.AsyncHTTPTransport:
    parsed = httpx.URL(base_url)
    host = parsed.raw_host.decode('ascii').strip().lower()
    if not host:
        raise ValueError('Invalid model provider api_base URL')
    port = parsed.port or (443 if parsed.scheme.lower() == 'https' else 80)
    addrinfos = await asyncio.wait_for(
        asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM),
        timeout=_TIMEOUT.connect,
    )
    if not addrinfos:
        raise ValueError(f'Model provider host {host!r} resolved to no addresses')
    pinned_ips: list[str] = []
    seen: set[str] = set()
    for _fam, _st, _proto, _canon, sockaddr in addrinfos:
        raw_ip = sockaddr[0]
        ip_obj = ipaddress.ip_address(raw_ip)
        if _ip_is_blocked(ip_obj, allow_private=True):
            raise ValueError('Blocked model provider api_base IP')
        if raw_ip not in seen:
            seen.add(raw_ip)
            pinned_ips.append(raw_ip)
    return _build_pinned_transport(host, tuple(pinned_ips), trust_env=trust_env)


async def _ask_provider(config: dict, transport=None) -> Optional[int]:
    model, key = config['model'], resolve_api_key(config.get('api_key')) or ''
    is_anthropic = config.get('adapter_type') == 'anthropic'
    default_base = 'https://api.anthropic.com' if is_anthropic else 'https://api.openai.com/v1'
    base = _validated_api_base(config.get('api_base') or default_base)
    if key and httpx.URL(base).scheme.lower() != 'https':
        logger.warning('Skipping context window probe over non-HTTPS api_base when credentials are configured')
        return None
    active_transport = transport if transport is not None else await _resolve_pinned_transport(base, trust_env=False)
    async with httpx.AsyncClient(
        timeout=_TIMEOUT, transport=active_transport, follow_redirects=False, trust_env=False
    ) as client:
        if is_anthropic:
            encoded_model = quote(str(model), safe='')
            payload = await _get_bounded_json(
                client,
                f'{base}/v1/models/{encoded_model}',
                headers={'x-api-key': key, 'anthropic-version': '2023-06-01'},
            )
            return _reported_size(payload)
        payload = await _get_bounded_json(
            client,
            f'{base}/models',
            headers={'Authorization': f'Bearer {key}'} if key else {},
        )
        data = payload.get('data', []) if isinstance(payload, dict) else []
        if not isinstance(data, list):
            return None
        entry = next((m for m in data if isinstance(m, dict) and m.get('id') == model), None)
        return _reported_size(entry) if entry else None


async def detect_context_window(config: dict, *, transport=None) -> Optional[int]:
    """Best effort: never raises, so saving a model config cannot fail because of it."""
    if config.get('enabled') is False:
        return KNOWN_CONTEXT_WINDOWS.get(config.get('model', ''))
    try:
        reported = await _ask_provider(config, transport)
        if reported:
            return reported
    except Exception as error:
        logger.info('Context window not reported for %s: %s', config.get('model'), type(error).__name__)
    return KNOWN_CONTEXT_WINDOWS.get(config.get('model', ''))
