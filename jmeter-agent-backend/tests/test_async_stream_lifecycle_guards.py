"""Regression tests for AsyncBufferedStreamWriter lifecycle and AsyncStreamEngine numeric/cancel guards."""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from app.services.engines.async_stream_engine import AsyncStreamEngine
from app.services.engines.stream_writer import AsyncBufferedStreamWriter


@pytest.mark.asyncio
async def test_stream_writer_start_closes_jtl_handle_when_stream_open_fails(tmp_path):
    jtl_path = tmp_path / "result.jtl"
    # A directory path causes Path.open("w") to raise IsADirectoryError after jtl_path is opened.
    stream_dir = tmp_path / "stream_dir"
    stream_dir.mkdir()

    writer = AsyncBufferedStreamWriter(jtl_path, stream_dir, asyncio.Event())
    with pytest.raises(OSError):
        writer.start()

    assert writer._jtl_file is None
    assert writer._stream_file is None
    assert writer._jtl_writer is None
    assert writer._task is None


@pytest.mark.asyncio
async def test_stream_writer_close_cancellation_does_not_race_or_block_event_loop(tmp_path):
    jtl_path = tmp_path / "result.jtl"
    stream_path = tmp_path / "stream.jsonl"
    writer = AsyncBufferedStreamWriter(jtl_path, stream_path, asyncio.Event())
    writer.start()

    flush_started = threading.Event()
    release_flush = threading.Event()
    flush_errors: list[BaseException] = []
    original_flush = writer._flush_batch

    def slow_flush(batch):
        with writer._io_lock:
            flush_started.set()
            release_flush.wait(timeout=2.0)
        try:
            original_flush(batch)
        except BaseException as exc:
            flush_errors.append(exc)
            raise

    writer._flush_batch = slow_flush  # type: ignore[method-assign]
    await writer.record_sample(None, {"ok": True})

    # Wait until the worker thread is actively inside slow_flush.
    for _ in range(100):
        if flush_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert flush_started.is_set()

    close_task = asyncio.create_task(writer.close())
    await asyncio.sleep(0.02)
    close_task.cancel()

    # Release the worker thread from an independent OS thread so a blocked event loop cannot mask it.
    unblock_timer = threading.Timer(0.15, release_flush.set)
    unblock_timer.start()

    ticks = 0
    stop_ticker = asyncio.Event()

    async def _ticker():
        nonlocal ticks
        while not stop_ticker.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    ticker_task = asyncio.create_task(_ticker())
    try:
        with pytest.raises(asyncio.CancelledError):
            await close_task
    finally:
        stop_ticker.set()
        await ticker_task
        unblock_timer.cancel()

    # Give the worker thread a moment to settle if it exited after lock release.
    await asyncio.sleep(0.02)
    assert ticks >= 3, f"Event loop stalled during close() cleanup (ticks={ticks})"
    assert not flush_errors
    assert writer._jtl_file is None
    assert writer._stream_file is None
    assert writer._task is not None and writer._task.done()


@pytest.mark.asyncio
async def test_stream_writer_close_waits_for_handles_when_cancelled_during_finally(tmp_path):
    jtl_path = tmp_path / "result.jtl"
    stream_path = tmp_path / "stream.jsonl"
    writer = AsyncBufferedStreamWriter(jtl_path, stream_path, asyncio.Event())
    writer.start()

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_io_lock():
        with writer._io_lock:
            lock_acquired.set()
            release_lock.wait(timeout=2.0)

    # Drain writer task first so close() enters finally directly and blocks on _io_lock.
    assert writer._task is not None
    await writer._queue.put(None)
    await writer._task

    holder = threading.Thread(target=hold_io_lock, daemon=True)
    holder.start()
    assert lock_acquired.wait(timeout=1.0)

    close_task = asyncio.create_task(writer.close())
    await asyncio.sleep(0.02)
    # Cancel while close() is awaiting the shielded _close_handles executor future.
    close_task.cancel()
    await asyncio.sleep(0.02)
    assert not close_task.done(), "close() must not return while handles are still open"

    unblock_timer = threading.Timer(0.12, release_lock.set)
    unblock_timer.start()

    ticks = 0
    stop_ticker = asyncio.Event()

    async def _ticker():
        nonlocal ticks
        while not stop_ticker.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    ticker_task = asyncio.create_task(_ticker())
    try:
        with pytest.raises(asyncio.CancelledError):
            await close_task
    finally:
        stop_ticker.set()
        await ticker_task
        unblock_timer.cancel()
        holder.join(timeout=1.0)

    assert ticks >= 2, f"Event loop stalled during cancelled finally cleanup (ticks={ticks})"
    assert writer._jtl_file is None
    assert writer._stream_file is None
    assert writer._jtl_writer is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,bad_value,expected_msg",
    [
        ("duration_seconds", "nan", "duration_seconds"),
        ("duration_seconds", "inf", "duration_seconds"),
        ("duration_seconds", "-inf", "duration_seconds"),
        ("ramp_up_seconds", "nan", "ramp_up_seconds"),
        ("ramp_up_seconds", "inf", "ramp_up_seconds"),
        ("request_timeout_seconds", "nan", "request_timeout_seconds"),
        ("request_timeout_seconds", "inf", "request_timeout_seconds"),
    ],
)
async def test_async_stream_engine_rejects_non_finite_numeric_bounds(
    tmp_path, monkeypatch, field, bad_value, expected_msg
):
    import app.services.engines.async_stream_engine as mod

    monkeypatch.setattr(
        mod,
        "resolve_and_validate_stream_target_url",
        lambda url, allow_proxy_resolution=False: (url, ("127.0.0.1",)),
    )
    workload = {
        "workload_kind": "llm_sse",
        "target_url": "http://127.0.0.1:8000/v1/chat/completions",
        "duration_seconds": 5,
        "concurrency": 1,
        "ramp_up_seconds": 0,
        "request_timeout_seconds": 10,
        "prompt_samples": ["hello"],
    }
    workload[field] = bad_value
    workload_path = tmp_path / "workload.json"
    workload_path.write_text(json.dumps(workload), encoding="utf-8")

    engine = AsyncStreamEngine()
    with pytest.raises(ValueError, match=expected_msg):
        await engine.execute(str(workload_path), "exec_nonfinite_1")
