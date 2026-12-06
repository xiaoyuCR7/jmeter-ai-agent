"""Thin ExecutionEngine wrapper around the existing JMeterExecutor."""

from typing import Any, Callable, Optional

from app.models.schemas import TestExecutionInfo
from app.services.jmeter.executor import JMeterExecutor, get_executor


class JMeterEngine:
    """Delegates all execution operations transparently to JMeterExecutor."""

    name: str = "jmeter"

    def __init__(self, executor: Optional[JMeterExecutor] = None):
        self._executor = executor

    def _get_executor(self) -> JMeterExecutor:
        return self._executor if self._executor is not None else get_executor()

    async def execute(
        self,
        plan_path: str,
        execution_id: str,
        progress_callback: Optional[Callable[[Optional[int]], None]] = None,
        **kwargs: Any,
    ) -> TestExecutionInfo:
        return await self._get_executor().execute(
            plan_path,
            execution_id,
            progress_callback,
            **kwargs,
        )

    async def stop(self, execution_id: str) -> bool:
        return await self._get_executor().cancel(execution_id)

    def owns(self, execution_id: str) -> bool:
        return self._get_executor().owns(execution_id)

    def cleanup_failed(self, execution_id: str) -> bool:
        return self._get_executor().cleanup_failed(execution_id)
