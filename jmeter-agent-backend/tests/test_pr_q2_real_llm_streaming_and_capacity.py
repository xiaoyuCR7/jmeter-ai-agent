"""PR-Q2 regression tests: Keep-Alive bounded drain, proxy/CA/IPv4-first, SSE/MCP diagnostics, CapacitySearch & CLI."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.services.engines.async_stream_engine import AsyncStreamEngine
from app.services.engines.sse_parser import (
    _UnsupportedContentEncoding,
    _iter_bounded_sse_lines,
    _parse_openai_sse_chunk,
    merge_headers_ci,
    read_bounded_error_summary,
    sanitize_error_snippet,
)
from app.services.experiments import CapacityStep, _prepare_native_spec_and_headers, judge_step
from app.services.http_safety import (
    _PinnedNetworkBackend,
    _order_ips_ipv4_first,
    build_benchmark_ssl_verify,
    drain_response_bounded,
    resolve_validated_env_proxy,
)
from app.services.jmeter.report_parser import ReportParser
from app.services.jmeter.stream_metrics_parser import parse_stream_metrics


# ---------------------------------------------------------------------------
# 1. HTTP/1.1 Keep-Alive bounded drain
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_drain_response_bounded_consumes_small_tail_and_respects_limit():
    chunks_read = 0

    class _FakeResp:
        is_closed = False
        is_stream_consumed = False

        async def aiter_raw(self):
            nonlocal chunks_read
            for c in (b"\r\n", b"x" * 2048, b"y" * 4096, b"z" * 4096):
                chunks_read += 1
                yield c

    await drain_response_bounded(_FakeResp(), max_bytes=4096, timeout=0.5)
    assert chunks_read == 3  # stopped once >= 4096 bytes consumed


@pytest.mark.asyncio
async def test_drain_response_bounded_times_out_cleanly():
    class _SlowResp:
        is_closed = False
        is_stream_consumed = False

        async def aiter_raw(self):
            await asyncio.sleep(2.0)
            yield b"late"

    await drain_response_bounded(_SlowResp(), max_bytes=4096, timeout=0.05)


# ---------------------------------------------------------------------------
# 2. Real network compatibility: IPv4-first, per-IP connect cap, proxy, CA
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pinned_network_backend_ipv4_first_and_per_ip_timeout_cap():
    assert _order_ips_ipv4_first(("::1", "2001:db8::1", "127.0.0.1", "10.0.0.2")) == (
        "127.0.0.1",
        "10.0.0.2",
        "::1",
        "2001:db8::1",
    )

    calls: list[tuple[str, float | None]] = []

    class _InnerBackend:
        async def connect_tcp(self, host: str, port: int, timeout=None, local_address=None, **kwargs):
            calls.append((host, timeout))
            if host == "10.0.0.1":
                raise httpx.ConnectTimeout("first IP hung")
            return "CONNECTED_STREAM"

    backend = _PinnedNetworkBackend(
        _InnerBackend(),
        "api.example.com",
        ("2001:db8::1", "10.0.0.1"),
        per_ip_connect_cap=2.5,
    )
    stream = await backend.connect_tcp("api.example.com", 443, timeout=15.0)
    assert stream == "CONNECTED_STREAM"
    assert calls[0][0] == "10.0.0.1"
    assert calls[0][1] is not None and calls[0][1] <= 2.5
    assert calls[1][0] == "2001:db8::1"


def test_env_proxy_opt_in_and_strict_validation(monkeypatch):
    for var in (
        "BENCH_USE_ENV_PROXY",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    assert resolve_validated_env_proxy("https://api.openai.com/v1/chat/completions") is None

    monkeypatch.setenv("BENCH_USE_ENV_PROXY", "true")
    assert resolve_validated_env_proxy("https://api.openai.com/v1/chat/completions") == "http://127.0.0.1:7890"

    # NO_PROXY preserves port matching
    monkeypatch.setenv("NO_PROXY", "api.example.com:8443")
    assert resolve_validated_env_proxy("https://api.example.com:8443/v1") is None
    monkeypatch.delenv("NO_PROXY", raising=False)

    # Reject HTTP proxy with credentials (cleartext Proxy-Authorization)
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pass@127.0.0.1:7890")
    with pytest.raises(ValueError, match="must use https"):
        resolve_validated_env_proxy("https://api.openai.com/v1/chat/completions")

    # Allow HTTPS proxy with credentials
    monkeypatch.setenv("HTTPS_PROXY", "https://user:pass@127.0.0.1:7890")
    assert resolve_validated_env_proxy("https://api.openai.com/v1/chat/completions") == "https://user:pass@127.0.0.1:7890"

    # Reject unsupported scheme
    monkeypatch.setenv("HTTPS_PROXY", "socks5://127.0.0.1:1080")
    with pytest.raises(ValueError, match="Unsupported proxy URL scheme"):
        resolve_validated_env_proxy("https://api.openai.com/v1/chat/completions")

    # Reject cloud metadata IP proxy
    monkeypatch.setenv("HTTPS_PROXY", "http://169.254.169.254:80")
    with pytest.raises(ValueError, match="cloud metadata"):
        resolve_validated_env_proxy("https://api.openai.com/v1/chat/completions")


def test_ssl_cert_file_validation(monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    assert build_benchmark_ssl_verify() is True

    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/nonexistent/requests-ca.pem")
    with pytest.raises(ValueError, match="REQUESTS_CA_BUNDLE"):
        build_benchmark_ssl_verify()

    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/ca-bundle.pem")
    with pytest.raises(ValueError, match="SSL_CERT_FILE"):
        build_benchmark_ssl_verify()


# ---------------------------------------------------------------------------
# 3. OpenAI reasoning models, mid-stream error, Content-Type, Retry-After, br
# ---------------------------------------------------------------------------

def test_openai_mid_stream_error_and_secret_redaction():
    state = {
        "ttft_ms": None,
        "last_token_mono": None,
        "chunk_tokens": 0,
        "usage_tokens": None,
        "stream_completed": False,
        "has_finish_reason": False,
        "finish_reason": None,
        "interrupted": False,
        "protocol_error_code": None,
        "error_detail": "",
    }
    payload = json.dumps({
        "error": {
            "type": "rate_limit_error",
            "message": "Rate limit exceeded for Bearer secret_token_12345678 and sk-proj-abcdefghijklmno",
        }
    })
    done = _parse_openai_sse_chunk(payload, now_mono=1.5, req_start_mono=1.0, state=state)
    assert done is True
    assert state["interrupted"] is True
    assert state["protocol_error_code"] == "rate_limit_error"
    assert "secret_token_12345678" not in state["error_detail"]
    assert "sk-proj-abcdefghijklmno" not in state["error_detail"]
    assert "[REDACTED]" in state["error_detail"]


def test_merge_headers_ci_deduplicates_and_strips_host():
    merged = merge_headers_ci(
        {"Content-Type": "application/json", "Accept": "text/event-stream", "Authorization": "Bearer old"},
        {"authorization": "Bearer new", "Host": "evil.example.com", "X-Custom": "1"},
    )
    assert "Host" not in merged
    assert "Authorization" not in merged
    assert merged["authorization"] == "Bearer new"
    assert merged["X-Custom"] == "1"


@pytest.mark.asyncio
async def test_unsupported_content_encoding_raises_distinct_error():
    class _RawAsyncStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"compressed-bytes"

    resp = httpx.Response(
        200,
        headers={"content-type": "text/event-stream", "content-encoding": "br"},
        stream=_RawAsyncStream(),
    )
    with pytest.raises(_UnsupportedContentEncoding) as exc_info:
        async for _ in _iter_bounded_sse_lines(resp, get_timeout=lambda: 5.0, stop_event=asyncio.Event()):
            pass
    assert exc_info.value.encoding == "br"


@pytest.mark.asyncio
async def test_read_bounded_error_summary_extracts_json_and_retry_after():
    body = json.dumps({"error": {"message": "Too many requests; key=sk-testsecret99999999"}}).encode("utf-8")
    resp = httpx.Response(
        429,
        headers={"content-type": "application/json", "retry-after": "30"},
        content=body,
    )
    summary = await read_bounded_error_summary(resp)
    assert "Too many requests" in summary
    assert "retry_after=30" in summary
    assert "sk-testsecret99999999" not in summary


@pytest.mark.asyncio
async def test_async_stream_engine_reasoning_model_and_content_type_check(tmp_path: Path):
    captured_bodies: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(request.content.decode("utf-8")))
        if request.url.path == "/v1/bad-ctype":
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=json.dumps({"error": {"message": "gateway returned json instead of sse"}}).encode("utf-8"),
            )
        sse_body = (
            'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":null}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"completion_tokens":5}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream; charset=utf-8"},
            content=sse_body.encode("utf-8"),
        )

    mock_transport = httpx.MockTransport(_handler)
    engine = AsyncStreamEngine()

    # 1. Reasoning model with max_completion_tokens strips max_tokens and honors include_usage=False
    spec_path = tmp_path / "reasoning.workload.json"
    spec_path.write_text(
        json.dumps({
            "workload_kind": "llm_sse",
            "target_url": "http://127.0.0.1:9999/v1/chat/completions",
            "model": "o3-mini",
            "protocol": "openai_sse",
            "prompts": ["hello"],
            "concurrency": 1,
            "duration_seconds": 5,
            "iterations": 1,
            "max_tokens": 128,
            "include_usage": False,
            "extra_body": {"max_completion_tokens": 256, "reasoning_effort": "low"},
        }),
        encoding="utf-8",
    )
    with patch(
        "app.services.engines.async_stream_engine._build_pinned_stream_transport",
        return_value=mock_transport,
    ):
        info = await engine.execute(str(spec_path), "prq2-reasoning-1")
    assert info.status.value == "completed"
    assert len(captured_bodies) == 1
    assert "max_tokens" not in captured_bodies[0]
    assert captured_bodies[0]["max_completion_tokens"] == 256
    assert "stream_options" not in captured_bodies[0]

    # 2. HTTP 200 with unexpected Content-Type application/json is flagged as unexpected_content_type
    bad_path = tmp_path / "bad_ctype.workload.json"
    bad_path.write_text(
        json.dumps({
            "workload_kind": "llm_sse",
            "target_url": "http://127.0.0.1:9999/v1/bad-ctype",
            "model": "gpt-4o",
            "protocol": "openai_sse",
            "prompts": ["hello"],
            "concurrency": 1,
            "duration_seconds": 5,
            "iterations": 1,
        }),
        encoding="utf-8",
    )
    with patch(
        "app.services.engines.async_stream_engine._build_pinned_stream_transport",
        return_value=mock_transport,
    ):
        info2 = await engine.execute(str(bad_path), "prq2-badctype-1")
    assert info2.status.value == "completed"
    summary2 = ReportParser().parse_jtl(str(Path(info2.report_dir) / "result.jtl"))
    assert summary2.error_rate == 100.0
    assert summary2.streaming_metrics is not None
    assert summary2.streaming_metrics.protocol_errors.get("unexpected_content_type") == 1


def test_stream_metrics_parser_aggregates_token_count_source(tmp_path: Path):
    parser = ReportParser()

    for name, sources, expected in [
        ("usage.jsonl", ["usage", "usage"], "usage"),
        ("est.jsonl", ["chunk_estimate"], "chunk_estimate"),
        ("mixed.jsonl", ["usage", "chunk_estimate"], "mixed"),
    ]:
        p = tmp_path / name
        lines = [
            json.dumps({
                "kind": "llm_sse",
                "label": "m1",
                "start_ts_ms": 1000 + i * 100,
                "end_ts_ms": 1050 + i * 100,
                "total_ms": 50.0,
                "ttft_ms": 10.0,
                "output_tokens": 5,
                "token_count_source": src,
                "stream_completed": True,
                "interrupted": False,
            })
            for i, src in enumerate(sources)
        ]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        sm = parse_stream_metrics(parser, str(p))
        assert sm is not None
        assert sm.token_count_source == expected


# ---------------------------------------------------------------------------
# 4. Native CapacitySearch & benchmarks/run_ai_benchmark.py
# ---------------------------------------------------------------------------

def test_prepare_native_spec_fast_fails_missing_api_key_env_and_overrides_duration(tmp_path: Path, monkeypatch):
    spec_file = tmp_path / "snapshot.workload.json"
    spec_file.write_text(
        json.dumps({
            "workload_kind": "llm_sse",
            "target_url": "https://api.example.com/v1/chat/completions",
            "protocol": "openai_sse",
            "model": "gpt-4o-mini",
            "concurrency": 2,
            "duration_seconds": 30,
            "api_key_env": "BENCH_MISSING_TEST_KEY",
        }),
        encoding="utf-8",
    )
    plan = SimpleNamespace(jmx_path=str(spec_file))
    monkeypatch.delenv("BENCH_MISSING_TEST_KEY", raising=False)
    with patch("app.services.experiments.settings.DEPLOY_MODE", "local"), patch(
        "app.services.experiments.settings.POLICY_FILE", ""
    ):
        with pytest.raises(ValueError, match="BENCH_MISSING_TEST_KEY"):
            _prepare_native_spec_and_headers(plan, threads=4)

        monkeypatch.setenv("BENCH_MISSING_TEST_KEY", "sk-dummy-val")
        spec, hdrs = _prepare_native_spec_and_headers(plan, threads=4, duration_seconds=12)
        assert spec["concurrency"] == 4
        assert spec["duration_seconds"] == 12.0
        assert hdrs["Authorization"] == "Bearer sk-dummy-val"


def test_judge_step_tokens_per_sec_priority_and_ttft_p95_ceiling():
    prev = CapacityStep(threads=2, throughput=10.0, tokens_per_sec=100.0, error_rate=0.0, ttft_p95=200.0)
    # Variable-length replies: req/s stayed flat (10.0) while tokens/s doubled (200.0) -> should PASS
    curr_good = CapacityStep(threads=4, throughput=10.0, tokens_per_sec=200.0, error_rate=0.0, ttft_p95=350.0)
    assert judge_step(curr_good, prev, max_error_rate=1.0, max_ttft_p95_ms=500.0) is None

    # TTFT P95 exceeds ceiling -> should STOP
    curr_slow_ttft = CapacityStep(threads=4, throughput=15.0, tokens_per_sec=200.0, error_rate=0.0, ttft_p95=650.0)
    reason = judge_step(curr_slow_ttft, prev, max_error_rate=1.0, max_ttft_p95_ms=500.0)
    assert reason is not None
    assert "TTFT P95" in reason


def test_run_ai_benchmark_detects_llm_error_rate_and_exits_nonzero_on_100pct_429():
    import sys

    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from benchmarks import run_ai_benchmark as rab

    # 1. llm-sse mode now flags error_rate > 1.0% (previously ignored)
    steps_429 = [
        {"concurrency": 1, "metrics": {"total_requests": 10, "ttft_p95": None, "error_rate": 100.0, "stream_interruption_rate": 0.0}},
        {"concurrency": 4, "metrics": {"total_requests": 20, "ttft_p95": None, "error_rate": 100.0, "stream_interruption_rate": 0.0}},
    ]
    knee = rab.detect_ttft_knee(steps_429, mode="llm-sse")
    assert knee["detected"] is True
    assert "error rate" in knee["reason"]

    # 2. CLI parser supports --header, --no-include-usage, --extra-body-json
    args = rab.build_arg_parser().parse_args([
        "--mode", "llm-sse",
        "--target-url", "https://api.example.com/v1/chat/completions",
        "--header", "X-Org: acme",
        "--header", "x-org: acme-v2",
        "--no-include-usage",
        "--extra-body-json", '{"max_completion_tokens": 64}',
    ])
    assert args.no_include_usage is True
    hdrs = rab._parse_cli_headers(args.header)
    assert hdrs == {"x-org": "acme-v2"}

    # 3. main() returns exit code 2 when any_step_total_failure is True (e.g. 100% HTTP 429)
    fake_summary = {
        "mode": "llm-sse",
        "concurrency_steps": [1],
        "all_steps_completed": True,
        "any_step_total_failure": True,
        "knee_detection": knee,
        "fact_check": {"valid": True, "mismatch_count": 0},
    }
    with patch.object(rab, "run_benchmark", AsyncMock(return_value=fake_summary)):
        rc = rab.main(["--mode", "llm-sse", "--target-url", "https://api.example.com/v1/chat/completions"])
    assert rc == 2


@pytest.mark.asyncio
async def test_drain_response_bounded_reuses_started_raw_iter():
    consumed = []

    class _StreamResp:
        is_closed = False
        is_stream_consumed = True  # httpx sets this as soon as iteration begins

        async def aiter_raw(self):
            yield b"first\n"
            yield b"tail\r\n"

    resp = _StreamResp()
    raw_iter = resp.aiter_raw()
    first = await raw_iter.__anext__()
    consumed.append(first)
    await drain_response_bounded(resp, raw_iter=raw_iter)
    # Iterator should now be exhausted
    with pytest.raises(StopAsyncIteration):
        await raw_iter.__anext__()


@pytest.mark.asyncio
async def test_gzip_zip_bomb_capped_and_basic_auth_redacted():
    import gzip
    from app.services.engines.sse_parser import read_bounded_error_summary

    assert "dXNlcjpwYXNz" not in sanitize_error_snippet('{"authorization": "Basic dXNlcjpwYXNz"}')

    bomb = gzip.compress(b"A" * 100_000)

    class _RawGzipResp:
        headers = httpx.Headers({"content-encoding": "gzip", "retry-after": "12"})
        is_stream_consumed = False

        async def aiter_raw(self):
            yield bomb

    summary = await read_bounded_error_summary(_RawGzipResp(), max_bytes=256)
    assert "AAAA" not in summary
    assert "retry_after=12" in summary


def test_parse_cli_headers_does_not_leak_raw_secret_and_demo_total_requests():
    import sys
    from pathlib import Path as _Path

    bench_dir = str(_Path(__file__).resolve().parents[2] / "benchmarks")
    if bench_dir not in sys.path:
        sys.path.insert(0, bench_dir)
    import run_ai_benchmark as bench

    with pytest.raises(ValueError) as exc_info:
        bench._parse_cli_headers(["Authorization Bearer super-secret-value-12345"])
    assert "super-secret-value-12345" not in str(exc_info.value)
    assert "position 1" in str(exc_info.value)

    # Record-level total_requests (as produced by demo_90s_runner.py) must not trigger false 0-request knee
    records = [
        {"concurrency": 1, "total_requests": 20, "metrics": {"ttft_p95": 100.0, "error_rate": 0.0, "stream_interruption_rate": 0.0}},
        {"concurrency": 4, "total_requests": 40, "metrics": {"ttft_p95": 150.0, "error_rate": 0.0, "stream_interruption_rate": 0.0}},
    ]
    knee = bench.detect_ttft_knee(records, mode="demo")
    assert knee["detected"] is False
