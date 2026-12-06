"""Registry for pluggable load execution engines."""

from typing import Callable

from app.services.engines.async_stream_engine import AsyncStreamEngine
from app.services.engines.base import ExecutionEngine
from app.services.engines.jmeter_engine import JMeterEngine

_ENGINE_FACTORIES: dict[str, Callable[[], ExecutionEngine]] = {}
_ENGINE_INSTANCES: dict[str, ExecutionEngine] = {}


def register_engine(name: str, factory: Callable[[], ExecutionEngine]) -> None:
    """Register an engine factory under ``name`` and reset any cached instance."""
    key = (name or "").strip().lower()
    if not key:
        raise ValueError("Engine name must be non-empty")
    _ENGINE_FACTORIES[key] = factory
    _ENGINE_INSTANCES.pop(key, None)


def get_engine(name: str = "jmeter") -> ExecutionEngine:
    """Return the singleton engine instance registered for ``name``."""
    key = (name or "jmeter").strip().lower()
    if key not in _ENGINE_FACTORIES:
        raise ValueError(f"Unknown execution engine: {name}")
    instance = _ENGINE_INSTANCES.get(key)
    if instance is None:
        instance = _ENGINE_FACTORIES[key]()
        _ENGINE_INSTANCES[key] = instance
    return instance


def list_engines() -> list[str]:
    """Return sorted names of all registered execution engines."""
    return sorted(_ENGINE_FACTORIES.keys())


register_engine("jmeter", JMeterEngine)
register_engine("async_stream", AsyncStreamEngine)
