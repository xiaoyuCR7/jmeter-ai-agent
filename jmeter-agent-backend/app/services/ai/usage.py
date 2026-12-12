"""Tokens a piece of AI work used, as the providers report them.

``with metered() as used:`` counts every model call made inside it, including calls from tasks it
starts, into ``used``. Calls outside any meter are not counted.
"""

import math
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Optional

_meter: ContextVar[Optional[dict]] = ContextVar('ai_usage', default=None)


def empty() -> dict:
    return {'calls': 0, 'input_tokens': 0, 'output_tokens': 0}


@contextmanager
def metered():
    used = empty()
    token = _meter.set(used)
    try:
        yield used
    finally:
        try:
            _meter.reset(token)
        except ValueError:
            pass  # A streaming response closed from another context; that context never saw the meter.


def _safe_int(value) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else 0
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return 0
        return int(parsed) if math.isfinite(parsed) else 0


def record(input_tokens, output_tokens) -> None:
    used = _meter.get()
    if used is None:
        return
    in_tok = _safe_int(input_tokens)
    out_tok = _safe_int(output_tokens)
    used['calls'] += 1
    used['input_tokens'] += in_tok
    used['output_tokens'] += out_tok


def record_openai(response) -> None:
    usage = getattr(response, 'usage', None)
    record(getattr(usage, 'prompt_tokens', 0), getattr(usage, 'completion_tokens', 0))


def record_anthropic(response) -> None:
    if _meter.get() is None:
        return
    usage = getattr(response, 'usage', None)
    # input_tokens leaves out what was written to or read from the prompt cache.
    cached = [getattr(usage, name, 0) for name in ('cache_creation_input_tokens', 'cache_read_input_tokens')]
    total_in = _safe_int(getattr(usage, 'input_tokens', 0)) + sum(_safe_int(value) for value in cached)
    record(total_in, getattr(usage, 'output_tokens', 0))
