"""Execution engine protocol and shared artifact constants."""

from typing import Any, Callable, Optional, Protocol, runtime_checkable

from app.models.schemas import TestExecutionInfo

STREAM_METRICS_FILE = "stream_metrics.jsonl"


@runtime_checkable
class ExecutionEngine(Protocol):
    """Thin protocol implemented by JMeter and native async load engines."""

    name: str

    async def execute(
        self,
        plan_path: str,
        execution_id: str,
        progress_callback: Optional[Callable[[Optional[int]], None]] = None,
        **kwargs: Any,
    ) -> TestExecutionInfo:
        ...

    async def stop(self, execution_id: str) -> bool:
        ...

    def owns(self, execution_id: str) -> bool:
        ...

    def cleanup_failed(self, execution_id: str) -> bool:
        ...
