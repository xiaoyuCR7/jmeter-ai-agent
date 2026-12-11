"""How much context a configured model accepts.

Prefer what the provider reports for the exact model, then the documented size of
well-known models, else None (callers fall back to the conservative global budget).
Hard-coding one number per provider went stale quickly: names and sizes change often.
"""
import ipaddress
import json
import logging
from typing import Optional
from urllib.parse import urlsplit

import httpx

from app.services.http_safety import _ip_is_blocked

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
    async with client.stream('GET', url, headers=headers) as response:
        response.raise_for_status()
        buf = bytearray()
        async for chunk in response.aiter_bytes():
            buf.extend(chunk)
            if len(buf) > _MAX_RESPONSE_BYTES:
                raise ValueError('Model list response exceeded maximum allowed size')
        return json.loads(bytes(buf).decode('utf-8', errors='replace'))


async def _ask_provider(config: dict, transport=None) -> Optional[int]:
    model, key = config['model'], config.get('api_key') or ''
    async with httpx.AsyncClient(
        timeout=_TIMEOUT, transport=transport, follow_redirects=False, trust_env=False
    ) as client:
        if config.get('adapter_type') == 'anthropic':
            base = _validated_api_base(config.get('api_base') or 'https://api.anthropic.com')
            payload = await _get_bounded_json(
                client,
                f'{base}/v1/models/{model}',
                headers={'x-api-key': key, 'anthropic-version': '2023-06-01'},
            )
            return _reported_size(payload)
        base = _validated_api_base(config.get('api_base') or 'https://api.openai.com/v1')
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
    try:
        reported = await _ask_provider(config, transport)
        if reported:
            return reported
    except Exception as error:
        logger.info('Context window not reported for %s: %s', config.get('model'), type(error).__name__)
    return KNOWN_CONTEXT_WINDOWS.get(config.get('model', ''))
