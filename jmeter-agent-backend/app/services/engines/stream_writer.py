"""Async buffered JTL + stream_metrics.jsonl writer for native streaming engines.

Extracted from ``async_stream_engine.py`` so disk I/O batching and queue drain
semantics are isolated and independently testable.
"""

from __future__ import annotations

import asyncio
import csv
import json
import threading
from pathlib import Path
from typing import Any, Optional

JTL_FIELDNAMES = [
    "timeStamp",
    "elapsed",
    "label",
    "responseCode",
    "responseMessage",
    "threadName",
    "dataType",
    "success",
    "failureMessage",
    "bytes",
    "sentBytes",
    "grpThreads",
    "allThreads",
    "URL",
    "Latency",
    "IdleTime",
    "Connect",
]


class AsyncBufferedStreamWriter:
    """Bounded-queue background writer that batches JTL CSV rows and JSONL stream records."""

    def __init__(
        self,
        jtl_path: Path,
        stream_path: Path,
        stop_event: asyncio.Event,
        *,
        queue_maxsize: int = 2048,
        batch_size: int = 64,
    ) -> None:
        self._jtl_path = jtl_path
        self._stream_path = stream_path
        self._stop_event = stop_event
        self._batch_size = max(1, int(batch_size))
        self._queue: asyncio.Queue[Optional[tuple[Optional[dict[str, Any]], dict[str, Any]]]] = asyncio.Queue(
            maxsize=max(1, int(queue_maxsize))
        )
        self._jtl_file = None
        self._stream_file = None
        self._jtl_writer: Optional[csv.DictWriter] = None
        self._task: Optional[asyncio.Task] = None
        self._io_lock = threading.Lock()
        self.writer_errors: list[BaseException] = []
        self.sample_count: int = 0

    def _close_handles(self) -> None:
        with self._io_lock:
            for handle in (self._jtl_file, self._stream_file):
                if handle is not None:
                    try:
                        handle.close()
                    except OSError as exc:
                        self.writer_errors.append(exc)
            self._jtl_file = None
            self._stream_file = None
            self._jtl_writer = None

    def start(self) -> None:
        try:
            self._jtl_file = self._jtl_path.open("w", encoding="utf-8", newline="")
            self._stream_file = self._stream_path.open("w", encoding="utf-8")
            self._jtl_writer = csv.DictWriter(self._jtl_file, fieldnames=JTL_FIELDNAMES)
            self._jtl_writer.writeheader()
            self._jtl_file.flush()
            self._task = asyncio.create_task(self._writer_loop())
        except BaseException:
            self._close_handles()
            raise

    def _flush_batch(self, batch: list[tuple[Optional[dict[str, Any]], dict[str, Any]]]) -> None:
        with self._io_lock:
            if self._jtl_writer is None or self._jtl_file is None or self._stream_file is None:
                return
            for jtl_row, stream_rec in batch:
                if jtl_row is not None:
                    self._jtl_writer.writerow(jtl_row)
                self._stream_file.write(json.dumps(stream_rec, ensure_ascii=False) + "\n")
            self._jtl_file.flush()
            self._stream_file.flush()

    async def _writer_loop(self) -> None:
        while True:
            item = await self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            batch = [item]
            eof = False
            while len(batch) < self._batch_size:
                try:
                    nxt = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if nxt is None:
                    self._queue.task_done()
                    eof = True
                    break
                batch.append(nxt)
            try:
                await asyncio.to_thread(self._flush_batch, batch)
            except BaseException as exc:
                if not isinstance(exc, asyncio.CancelledError):
                    self.writer_errors.append(exc)
                    self._stop_event.set()
                raise
            finally:
                for _ in batch:
                    self._queue.task_done()
            if eof:
                return

    async def record_sample(self, jtl_row: Optional[dict[str, Any]], stream_rec: dict[str, Any]) -> None:
        while True:
            if self.writer_errors:
                raise self.writer_errors[0]
            if self._task is not None and self._task.done():
                exc = self._task.exception() if not self._task.cancelled() else None
                raise (exc or RuntimeError("Sample writer exited unexpectedly"))
            try:
                self._queue.put_nowait((jtl_row, stream_rec))
                self.sample_count += 1
                return
            except asyncio.QueueFull:
                if self._stop_event.is_set():
                    return
                await asyncio.sleep(0.005)

    async def close(self) -> None:
        put_task: Optional[asyncio.Task] = None
        try:
            if self._task is not None:
                if not self._task.done():
                    try:
                        self._queue.put_nowait(None)
                    except asyncio.QueueFull:
                        put_task = asyncio.create_task(self._queue.put(None))
                        _, pending_set = await asyncio.wait(
                            {put_task, self._task}, return_when=asyncio.FIRST_COMPLETED
                        )
                        if put_task in pending_set:
                            put_task.cancel()
                            await asyncio.gather(put_task, return_exceptions=True)
                        put_task = None
                writer_results = await asyncio.gather(self._task, return_exceptions=True)
                if (
                    writer_results
                    and isinstance(writer_results[0], BaseException)
                    and not isinstance(writer_results[0], asyncio.CancelledError)
                ):
                    if not self.writer_errors:
                        self.writer_errors.append(writer_results[0])
        except BaseException:
            pending_tasks = []
            if put_task is not None and not put_task.done():
                put_task.cancel()
                pending_tasks.append(put_task)
            if self._task is not None and not self._task.done():
                self._task.cancel()
                pending_tasks.append(self._task)
            if pending_tasks:
                drain = asyncio.gather(*pending_tasks, return_exceptions=True)
                while not drain.done():
                    try:
                        await asyncio.shield(drain)
                    except asyncio.CancelledError:
                        pass
            raise
        finally:
            # Offload _close_handles to a worker thread so waiting for an in-flight
            # _flush_batch to release _io_lock never blocks the asyncio event loop.
            # Keep awaiting completion even if additional cancellation arrives during
            # shutdown, then re-raise the cancellation once handles are safely closed.
            close_future = asyncio.get_running_loop().run_in_executor(None, self._close_handles)
            cancelled_exc: Optional[asyncio.CancelledError] = None
            while not close_future.done():
                try:
                    await asyncio.shield(close_future)
                except asyncio.CancelledError as exc:
                    if cancelled_exc is None:
                        cancelled_exc = exc
            if cancelled_exc is not None:
                raise cancelled_exc
