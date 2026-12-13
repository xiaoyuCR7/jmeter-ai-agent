import logging
import asyncio
from typing import Optional, Dict

from app.core.config import settings, get_all_model_configs
from app.services.ai.adapters.base import BaseAIAdapter
from app.services.ai.adapters.openai_adapter import AzureOpenAIAdapter, OpenAIAdapter
from app.services.ai.providers import ANTHROPIC, AZURE_OPENAI, LOCAL_KEY, OPENAI_COMPATIBLE, needs_key
from app.services.ai.adapters.anthropic_adapter import AnthropicAdapter

logger = logging.getLogger(__name__)
HEALTH_CHECK_TIMEOUT_SECONDS = 15


class AIAdapterFactory:
    """AI adapter factory with caching and health check."""

    _adapters: Dict[str, BaseAIAdapter] = {}
    _retired: set[BaseAIAdapter] = set()

    @classmethod
    async def invalidate(cls, model_type: Optional[str] = None, *extra_model_types: str):
        """Drop cached adapter(s) so the next create() rebuilds from disk config.

        Call this after model configs are added, updated, or deleted.
        Pass None to clear the entire cache.
        """
        if model_type is None and not extra_model_types:
            retired = list(cls._adapters.values())
            cls._adapters.clear()
        else:
            keys = [k for k in (model_type, *extra_model_types) if k is not None]
            retired = []
            for key in keys:
                adapter = cls._adapters.pop(key, None)
                if adapter is not None:
                    retired.append(adapter)
        cls._retired.update(retired)
        first_error: Optional[Exception] = None
        try:
            for adapter in retired:
                try:
                    await adapter.retire()
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
        finally:
            cls._retired = {adapter for adapter in cls._retired if not getattr(adapter, '_closed', False)}
        if first_error is not None:
            raise first_error

    @classmethod
    async def close_all(cls):
        first_error: Optional[Exception] = None
        try:
            await cls.invalidate()
        except Exception as exc:
            first_error = exc
        try:
            for adapter in list(cls._retired):
                try:
                    await adapter.retire()
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
        finally:
            cls._retired = {adapter for adapter in cls._retired if not getattr(adapter, '_closed', False)}
        if first_error is not None:
            raise first_error
        if cls._retired:
            raise RuntimeError('AI clients still active or could not be closed')

    @classmethod
    def create(cls, model_type: Optional[str] = None) -> BaseAIAdapter:
        """Create or return a cached adapter for the given model."""
        model = model_type or settings.DEFAULT_AI_MODEL

        if model in cls._adapters:
            return cls._adapters[model]

        configs = [c for c in get_all_model_configs() if isinstance(c, dict)]
        config_map = {
            c["id"]: c for c in configs
            if isinstance(c.get("id"), str) and c["id"].strip()
        }

        cfg = config_map.get(model)
        if not cfg and not model_type:
            # Model IDs come from the UI (e.g. "deepseek-flash"), so a fixed default name rarely
            # exists; without this, post-run analysis failed for anyone who had not set one.
            cfg = next(
                (c for c in configs if c.get("enabled", True) and isinstance(c.get("id"), str) and c["id"].strip()),
                None,
            )
            if cfg is None:
                raise ValueError("No AI model configured; add one in Settings -> AI models")
            model = cfg["id"]
            if model in cls._adapters:
                return cls._adapters[model]
        if not cfg:
            raise ValueError(f"AI model not configured: {model}")

        if not cfg.get("enabled", True):
            raise ValueError(f"AI model is disabled: {model}")

        adapter_type = cfg.get("adapter_type", OPENAI_COMPATIBLE)
        from app.core.config import resolve_api_key
        api_key = resolve_api_key(cfg.get("api_key"))
        model_name = cfg.get("model")
        if not isinstance(model_name, str) or not model_name.strip():
            raise ValueError(f"AI model name not configured: {model}")
        api_base = cfg.get("api_base")

        if not api_key:
            if needs_key(cfg):
                raise ValueError(f"API key not configured for model: {model}")
            api_key = LOCAL_KEY

        if adapter_type == ANTHROPIC:
            adapter = AnthropicAdapter(
                api_key=api_key, model=model_name, api_base=api_base,
            )
        elif adapter_type == AZURE_OPENAI:
            if not api_base:
                raise ValueError(f"Azure OpenAI needs the resource endpoint: {model}")
            adapter = AzureOpenAIAdapter(
                api_key=api_key, model=model_name, api_base=api_base, api_version=cfg.get("api_version"),
            )
        else:
            adapter = OpenAIAdapter(
                api_key=api_key, model=model_name, api_base=api_base,
            )

        adapter.set_context_window(cfg.get("context_window"))
        cls._adapters[model] = adapter
        return adapter

    @classmethod
    async def health_check(cls, model_id: str) -> dict:
        """Send a minimal request to verify the model is reachable."""
        import time
        from app.models.schemas import AIChatMessage
        try:
            adapter = cls.create(model_id)
            start = time.monotonic()
            await asyncio.wait_for(adapter.chat(
                [AIChatMessage(role="user", content="ping")],
                max_tokens=5, temperature=0, max_retries=0,
            ), timeout=HEALTH_CHECK_TIMEOUT_SECONDS)
            latency = (time.monotonic() - start) * 1000
            return {"healthy": True, "latency_ms": round(latency, 1), "error": None}
        except Exception as e:
            return {"healthy": False, "latency_ms": 0, "error": type(e).__name__}

    @staticmethod
    def get_adapter(model_type: Optional[str] = None) -> BaseAIAdapter:
        return AIAdapterFactory.create(model_type)

    @staticmethod
    def get_available_models() -> list:
        configs = get_all_model_configs()
        return [
            {"id": c["id"], "name": c.get("name") or c["id"], "model": c["model"]}
            for c in configs
            if isinstance(c, dict)
            and c.get("enabled", True)
            and isinstance(c.get("id"), str) and c["id"].strip()
            and isinstance(c.get("model"), str) and c["model"].strip()
        ]

    @staticmethod
    def get_model_config(model_id: str) -> Optional[dict]:
        configs = get_all_model_configs()
        for cfg in configs:
            if isinstance(cfg, dict) and cfg.get("id") == model_id:
                return cfg
        return None
