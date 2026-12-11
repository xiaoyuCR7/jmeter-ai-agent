import asyncio
import gzip
import httpx

from app.services import server_metrics
from app.services.engines.sse_parser import read_bounded_error_summary
from app.services.jmeter.jtl_accumulator import _Accumulator, _MCP_MAINTENANCE_LABELS, _TRANSACTION_MESSAGE


def test_read_bounded_error_summary_preserves_already_decoded_gzip_body():
    compressed = gzip.compress(b'{"error": {"message": "invalid api key"}}')
    resp = httpx.Response(
        status_code=400,
        headers={"content-encoding": "gzip", "content-type": "application/json"},
        content=compressed,
    )
    assert resp.is_stream_consumed is True
    snippet = asyncio.run(read_bounded_error_summary(resp))
    assert "invalid api key" in snippet


def test_probe_normalizes_trailing_slash_and_whitespace():
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(200, json={"status": "success", "data": {"version": "2.51.0"}})

    result = asyncio.run(
        server_metrics.probe(
            "  http://127.0.0.1:9090/  ",
            transport=httpx.MockTransport(handler),
        )
    )
    assert result["reachable"] is True
    assert result["version"] == "2.51.0"
    assert seen_urls == ["http://127.0.0.1:9090/api/v1/status/buildinfo"]


def test_accumulator_wants_second_pass_initializes_maintenance_alongside_transactions():
    acc = _Accumulator()
    maint_label = next(iter(_MCP_MAINTENANCE_LABELS))
    tx_msg = f"{_TRANSACTION_MESSAGE} 1"
    acc.add(elapsed=100, label="TC_Login", success=True, code="200", message=tx_msg,
            received=50, sent=10, ts=1000, connect=0, latency=50, threads=1)
    acc.add(elapsed=120, label="TC_Login", success=True, code="200", message=tx_msg,
            received=60, sent=12, ts=10000, connect=0, latency=60, threads=1)
    acc.add(elapsed=80, label=maint_label, success=True, code="200", message="OK",
            received=40, sent=8, ts=1000, connect=0, latency=40, threads=1)
    acc.add(elapsed=90, label=maint_label, success=True, code="200", message="OK",
            received=45, sent=9, ts=10000, connect=0, latency=45, threads=1)

    assert acc.wants_second_pass() is True
    assert acc.maintenance is not None
    assert acc.maintenance.width > 0
