"""Execution persistence, environment limit checks, and load-planning helpers.

Extracted from ``execution_lifecycle.py`` while keeping all original symbols
re-exported from ``execution_lifecycle`` for 100% backward compatibility.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from app.core.config import settings
from app.core.text import tr
from app.models.schemas import ProjectInfo, TestExecutionInfo
from app.services.db_store import db_store
from app.services.jmeter import jmx_lint, load_variants
from app.services.jmeter.environment import ProductionRunNeedsConfirmation
from app.services.storage import store

logger = logging.getLogger(__name__)


def _policy_source_hosts(content: bytes) -> tuple[list[str], bool]:
    """Hosts named in the plan bytes that will be snapshotted, before an environment rewrite."""
    import xml.etree.ElementTree as ET
    from app.services.policy import _extract_jmx_hosts
    try:
        hosts, _unresolved = _extract_jmx_hosts(ET.fromstring(content))
    except ET.ParseError:
        return [], True
    return list(dict.fromkeys(hosts)), False


def active_environment(project):
    """(id, config) of the project's active environment; ('legacy', None) for a project from before environments."""
    envs = getattr(project, "environments", None)
    active_id = getattr(envs, "active_id", None) if envs else None
    if not project or not envs or not active_id:
        return "legacy", None
    return active_id, next((env for env in envs.environments if env.id == active_id), None)


def default_environments(environment):
    """A new project's one environment, from its base URL, headers and variables.

    Runs apply only the active environment: a project without one sent none of the headers the
    document requires on every request (an AI-written project's X-Tenant-Id: every request got 400).
    """
    from app.models.schemas import EnvironmentConfig, ProjectEnvironments
    return ProjectEnvironments(environments=[EnvironmentConfig(
        id="env_default", name="默认环境", base_url=environment.base_url,
        variables=environment.variables, headers=environment.headers)], active_id="env_default")


def check_environment_thread_and_production_limits(environment, threads: int, confirm_production: bool):
    """Enforce an environment's thread cap and production confirmation gate for any engine."""
    if environment.max_threads and threads > environment.max_threads:
        raise ValueError(tr(
            f"计划共 {threads} 个线程，超过环境「{environment.name}」允许的上限 "
            f"{environment.max_threads}；降低线程数或在环境设置里调整上限",
            f'The plan has {threads} threads, more than the {environment.max_threads} that environment '
            f'"{environment.name}" allows; use fewer threads or raise the limit in the environment settings'))
    if environment.kind == "production" and not confirm_production:
        raise ProductionRunNeedsConfirmation(environment.name, environment.base_url, threads)


def check_environment_limits(environment, content: bytes, confirm_production: bool):
    """An environment's thread cap always holds; a production one also waits for an explicit yes."""
    threads = sum(group["threads"] for group in jmx_lint.planned_load(content))
    check_environment_thread_and_production_limits(environment, threads, confirm_production)


def _directory_project(path):
    """Plans live in TEST_PLANS_DIR/<project_id>/; infer that project when it exists."""
    root = Path(settings.TEST_PLANS_DIR).resolve()
    try:
        relative = Path(path).resolve().relative_to(root)
    except ValueError:
        return None
    if len(relative.parts) < 2:
        return None
    return relative.parts[0] if relative.parts[0] in store.projects else None


def _planned_load(jmx_path: str) -> tuple:
    """Planned duration (None when the run ends by loop count) and threads, for the live view; never fails a run."""
    try:
        content = Path(jmx_path).read_bytes()
        return load_variants.planned_seconds(content), load_variants.total_threads(content)
    except Exception as error:
        logger.warning("Planned load unknown for %s: %s", jmx_path, error)
        return None, 0


def _owns(executor, execution_id) -> bool:
    """Whether the executor still holds this run's process; an executor that cannot say holds nothing."""
    owns = getattr(executor, "owns", None)
    return bool(owns and owns(execution_id))


def _cleanup_failed(executor, execution_id) -> bool:
    check = getattr(executor, "cleanup_failed", None)
    return bool(check and check(execution_id))


async def persist_project(project: ProjectInfo, *, create=None):
    # Stored with the real values; responses mask the secret ones.
    data = project.model_dump(context={"reveal_secrets": True})
    data["environment_data"] = data.pop("environment")
    data["environments_data"] = data.pop("environments")
    data["base_url"] = data["environment_data"].get("base_url", "")
    data["storage_version"] = project.storage_version
    if create is True:
        persisted = await db_store.create_project(data)
    elif create is False:
        persisted = await db_store.update_project(project.id, data)
        if persisted is None:
            raise LookupError(f"Project not registered: {project.id}")
    elif await db_store.get_project(project.id):
        persisted = await db_store.update_project(project.id, data)
        if persisted is None:
            raise LookupError(f"Project not registered: {project.id}")
    else:
        # Compatibility for internal import/fixture callers. Request handlers
        # pass an explicit create/update intent so stale cache cannot resurrect.
        persisted = await db_store.create_project(data)
    project.storage_version = persisted["storage_version"]
    store.set_project(project.id, project.model_copy(deep=True))


async def persist_execution(execution: TestExecutionInfo, *, create=False):
    if not execution.detail_loaded:
        # A copy from a scan of the run cache has no summary detail or AI report; saving it would erase them.
        raise RuntimeError(f"Execution {execution.id} is a headline copy; load it by ID before saving")
    data = execution.model_dump()
    data["status"] = execution.status.value
    data["ai_analysis_data"] = data.pop("ai_analysis")
    data["summary_data"] = data.pop("summary")
    data["storage_version"] = execution.storage_version
    del_gen = getattr(store.executions, "deletion_generation", None)
    if create:
        persisted = await db_store.create_execution(data)
    else:
        persisted = await db_store.update_execution(execution.id, data)
        if not persisted:
            raise LookupError(f"Execution not registered: {execution.id}")
    execution.storage_version = persisted["storage_version"]
    if (
        not create
        and del_gen is not None
        and getattr(store.executions, "deletion_generation", None) != del_gen
        and execution.id not in store.executions
    ):
        # The execution was deleted and evicted while the DB update was in flight; do not republish it.
        return
    store.set_execution(execution.id, execution.model_copy(deep=True), persisted=True)


_native_slots: asyncio.Semaphore | None = None


@asynccontextmanager
async def _native_queued_slot():
    global _native_slots
    cap = max(4, int(settings.RESOURCE_MAX_CONCURRENT_TESTS or 1) * 4)
    if _native_slots is None:
        _native_slots = asyncio.Semaphore(cap)
    async with _native_slots:
        yield
