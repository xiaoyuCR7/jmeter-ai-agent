import asyncio
import json
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.engines.async_stream_engine import AsyncStreamEngine
from app.services.engines.sse_parser import _iter_bounded_sse_lines
from app.services.engines.stream_writer import AsyncBufferedStreamWriter


def test_sse_parser_raw_deflate_fallback():
    payload = b"data: hello\n\ndata: world\n\n"
    comp = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    raw_deflate = comp.compress(payload) + comp.flush()

    async def fake_iter():
        yield raw_deflate

    resp = SimpleNamespace(headers={"content-encoding": "deflate"})

    async def collect():
        lines = []
        async for line in _iter_bounded_sse_lines(
            resp,
            get_timeout=lambda: 5.0,
            stop_event=asyncio.Event(),
            raw_iter=fake_iter(),
        ):
            lines.append(line)
        return lines

    lines = asyncio.run(collect())
    assert "data: hello" in lines
    assert "data: world" in lines


def test_stream_writer_close_awaits_cancelled_writer_task(tmp_path):
    async def scenario():
        writer = AsyncBufferedStreamWriter(
            tmp_path / "result.jtl",
            tmp_path / "stream_metrics.jsonl",
            asyncio.Event(),
        )
        writer.start()

        orig_task = writer._task
        orig_task.cancel()
        await asyncio.gather(orig_task, return_exceptions=True)

        started = asyncio.Event()

        async def slow_writer():
            started.set()
            await asyncio.sleep(10)

        writer._task = asyncio.create_task(slow_writer())
        await started.wait()

        close_task = asyncio.create_task(writer.close())
        await asyncio.sleep(0)
        close_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await close_task
        assert writer._task.done()

    asyncio.run(scenario())


def test_async_stream_engine_cleans_up_client_and_registry_when_writer_close_fails(
    tmp_path, monkeypatch
):
    from app.services.engines import async_stream_engine as mod

    plan_file = tmp_path / "workload.json"
    plan_file.write_text(
        json.dumps(
            {
                "workload_kind": "llm_sse",
                "target_url": "http://127.0.0.1:18080/v1/chat/completions",
                "concurrency": 1,
                "duration_seconds": 1,
                "iterations": 1,
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(mod, "settings", SimpleNamespace(REPORTS_DIR=str(tmp_path / "reports")))
    monkeypatch.setattr(
        mod,
        "resolve_and_validate_stream_target_url",
        lambda url, allow_proxy_resolution=False: (url, ("127.0.0.1",)),
    )

    closed_flag = {"closed": False}

    class FakeClient:
        is_closed = False

        async def aclose(self):
            closed_flag["closed"] = True
            self.is_closed = True

    monkeypatch.setattr(mod.httpx, "AsyncClient", lambda **kwargs: FakeClient())
    monkeypatch.setattr(
        AsyncBufferedStreamWriter,
        "close",
        AsyncMock(side_effect=RuntimeError("close boom")),
    )

    engine = AsyncStreamEngine()
    monkeypatch.setattr(engine, "_run_llm_vu", AsyncMock(return_value=None))

    info = asyncio.run(engine.execute(str(plan_file), "exec_cleanup_01"))
    assert closed_flag["closed"] is True
    assert not engine.owns("exec_cleanup_01")
    assert Path(info.log_path).is_file()
