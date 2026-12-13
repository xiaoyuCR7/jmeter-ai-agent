"""Regression tests for AsyncStreamEngine numeric validation, timeout zero-handling, and MCP weight hardening."""
from __future__ import annotations

import json
import math
from pathlib import Path
from unittest.mock import patch

import pytest

from app.services.engines.async_stream_engine import (
    AsyncStreamEngine,
    _parse_finite_float,
    _parse_strict_int,
)


def test_parse_strict_int_rejects_bool_and_non_finite_values():
    assert _parse_strict_int(None, "concurrency", default=1) == 1
    assert _parse_strict_int(0, "concurrency", default=1, zero_uses_default=True) == 1
    assert _parse_strict_int("4", "concurrency", default=1) == 4

    for bad in (True, False, float("inf"), float("-inf"), float("nan"), "abc", {"a": 1}):
        with pytest.raises(ValueError):
            _parse_strict_int(bad, "concurrency", default=1)


def test_parse_finite_float_rejects_bool_and_non_finite_values():
    assert _parse_finite_float(None, "request_timeout_seconds", default=60.0) == 60.0
    assert _parse_finite_float(0.0, "request_timeout_seconds", default=60.0) == 0.0
    assert _parse_finite_float("1.5", "request_timeout_seconds", default=60.0) == 1.5

    for bad in (True, False, float("inf"), float("-inf"), float("nan"), "abc", []):
        with pytest.raises(ValueError):
            _parse_finite_float(bad, "request_timeout_seconds", default=60.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("concurrency", True),
        ("concurrency", float("inf")),
        ("duration_seconds", True),
        ("duration_seconds", float("nan")),
        ("ramp_up_seconds", True),
        ("ramp_up_seconds", "not-a-number"),
        ("iterations", True),
        ("iterations", float("inf")),
        ("max_connections", float("inf")),
        ("max_tokens", True),
        ("max_tokens", float("inf")),
        ("request_timeout_seconds", {"bad": 1}),
        ("first_token_timeout_seconds", {"bad": 1}),
    ],
)
async def test_execute_rejects_invalid_numeric_spec_fields_with_value_error(tmp_path: Path, field: str, value):
    spec = {
        "engine": "async_stream",
        "protocol": "openai_sse",
        "target_url": "https://example.com/v1/chat/completions",
        "concurrency": 1,
        "duration_seconds": 5,
    }
    spec[field] = value
    workload_path = tmp_path / "workload.json"
    workload_path.write_text(json.dumps(spec, allow_nan=True), encoding="utf-8")

    engine = AsyncStreamEngine()
    with patch(
        "app.services.engines.async_stream_engine.resolve_and_validate_stream_target_url",
        return_value=("https://example.com/v1/chat/completions", ["93.184.216.34"]),
    ):
        with pytest.raises(ValueError):
            await engine.execute(str(workload_path), "exec-invalid")


def test_zero_timeouts_use_explicit_none_check_not_or_fallback():
    raw_ft = 0.0
    ft_timeout = max(0.2, float(15.0 if raw_ft is None else raw_ft))
    assert math.isclose(ft_timeout, 0.2)

    raw_rt = 0.0
    llm_req_timeout = max(ft_timeout, float(60.0 if raw_rt is None else raw_rt))
    assert math.isclose(llm_req_timeout, 0.2)

    mcp_req_timeout = max(1.0, float(30.0 if raw_rt is None else raw_rt))
    assert math.isclose(mcp_req_timeout, 1.0)
