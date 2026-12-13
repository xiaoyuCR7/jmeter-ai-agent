"""Projects and their environments."""
import logging
import os
import stat
import shutil
import uuid
import asyncio
from datetime import datetime

from fastapi import APIRouter, HTTPException, Query
from app.core.config import settings
from app.services.db_store import db_store
from app.models.schemas import (
    TestExecutionStatus, ProjectInfo, ProjectEnvironment, ProjectEnvironments, EnvironmentConfig,
    SECRET_MASK, CreateProjectRequest, UpdateProjectRequest, CreateEnvironmentRequest,
    UpdateEnvironmentRequest,
)
from app.services.storage import store
from app.services.execution_lifecycle import default_environments, persist_project
from app.api.shared import DEFAULT_PROJECT_ID, _persist_project, dispose_contained_jmx, ensure_default_project

logger = logging.getLogger(__name__)
router = APIRouter()


async def _persist_project_or_404(project: ProjectInfo):
    try:
        await _persist_project(project)
    except LookupError as error:
        raise HTTPException(status_code=404, detail="Project not found") from error


# ===== Project CRUD =====
@router.post("/projects", response_model=ProjectInfo)
async def create_project(request: CreateProjectRequest):
    """创建新项目"""
    project_id = str(uuid.uuid4())[:8]
    now = datetime.now()
    environment = request.environment or ProjectEnvironment()
    environments = request.environments

    # If new multi-env format not provided, auto-create default env from legacy config
    if not environments:
        environments = default_environments(environment)

    project = ProjectInfo(
        id=project_id,
        name=request.name,
        description=request.description,
        environment=environment,
        environments=environments,
        created_at=now,
        updated_at=now
    )
    await persist_project(project, create=True)

    # Ensure project directory exists
    project_dir = os.path.join(settings.TEST_PLANS_DIR, project_id)
    os.makedirs(project_dir, exist_ok=True)

    return project


@router.get("/projects", response_model=dict)
async def list_projects(
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    """列出所有项目，支持分页"""
    await ensure_default_project()
    projects = list(store.projects.values())
    # Add test plan count to each project
    all_result = []
    for p in projects:
        plan_count = len([tp for tp in store.test_plans.values() if tp.project_id == p.id])
        all_result.append({
            **p.model_dump(),
            "test_plan_count": plan_count,
            "execution_count": len([e for e in store.executions.values() if e.project_id == p.id])
        })
    total = len(all_result)
    return {"projects": all_result[offset:offset + limit], "total": total, "offset": offset, "limit": limit}


@router.get("/projects/{project_id}", response_model=ProjectInfo)
async def get_project(project_id: str):
    """获取项目详情"""
    if project_id not in store.projects:
        raise HTTPException(status_code=404, detail="Project not found")
    project = store.projects[project_id]
    plan_count = len([tp for tp in store.test_plans.values() if tp.project_id == project_id])
    return {
        **project.model_dump(),
        "test_plan_count": plan_count,
        "execution_count": len([e for e in store.executions.values() if e.project_id == project_id])
    }


@router.put("/projects/{project_id}", response_model=ProjectInfo)
async def update_project(project_id: str, request: UpdateProjectRequest):
    """更新项目"""
    if project_id not in store.projects:
        raise HTTPException(status_code=404, detail="Project not found")

    project = store.projects[project_id].model_copy(deep=True)
    if request.name is not None:
        project.name = request.name
    if request.description is not None:
        project.description = request.description
    if request.environment is not None:
        project.environment = request.environment
    if request.environments is not None:
        existing_envs = {
            e.id: e
            for e in (project.environments.environments if project.environments else [])
        }
        merged_envs = []
        for incoming in request.environments.environments:
            env_copy = incoming.model_copy(deep=True)
            prev = existing_envs.get(env_copy.id)
            restored_secret_keys: set[str] = set()
            if prev is not None:
                prev_secrets = set(prev.secret_keys)
                for field in ('variables', 'headers'):
                    stored = getattr(prev, field)
                    merged_map = {}
                    for key, value in getattr(env_copy, field).items():
                        if value == SECRET_MASK and key in stored:
                            merged_map[key] = stored[key]
                            if key in prev_secrets:
                                restored_secret_keys.add(key)
                        else:
                            merged_map[key] = value
                    setattr(env_copy, field, merged_map)
            if restored_secret_keys:
                env_copy.secret_keys = sorted(set(env_copy.secret_keys) | restored_secret_keys)
            env_copy.secret_keys = _secret_keys(env_copy)
            merged_envs.append(env_copy)
        project.environments = request.environments.model_copy(update={"environments": merged_envs})
    project.updated_at = datetime.now()
    await _persist_project_or_404(project)
    return project


@router.delete("/projects/{project_id}")
async def delete_project(project_id: str):
    """删除项目及其所有测试计划和执行记录"""
    if project_id == DEFAULT_PROJECT_ID:
        raise HTTPException(status_code=400, detail="Cannot delete default project")
    if project_id not in store.projects:
        raise HTTPException(status_code=404, detail="Project not found")

    plans = [p for p in store.test_plans.values() if p.project_id == project_id]
    executions = [e for e in store.executions.values() if e.project_id == project_id]
    if any(e.status in (TestExecutionStatus.PENDING, TestExecutionStatus.RUNNING) for e in executions):
        raise HTTPException(409, 'Stop active executions before deleting their project')
    project_dir = os.path.join(settings.TEST_PLANS_DIR, project_id)
    await db_store.delete_project(project_id)
    for plan in plans:
        store.test_plans.pop(plan.id, None)
    for execution in executions:
        store.executions.pop(execution.id, None)
    store.projects.pop(project_id, None)
    plans_root = os.path.realpath(settings.TEST_PLANS_DIR)
    retained: list[str] = []
    for plan in plans:
        # Unlink failures must not skip report, memory, and WatchGoal cleanup below.
        left = dispose_contained_jmx(plan.jmx_path)
        if left:
            retained.append(left)
    alias = _directory_alias_kind(project_dir)
    if alias:
        link_parent = os.path.realpath(os.path.dirname(os.path.abspath(project_dir)))
        try:
            parent_inside = os.path.commonpath([link_parent, plans_root]) == plans_root
        except ValueError:
            parent_inside = False
        if parent_inside:
            try:
                if alias == "symlink":
                    os.unlink(project_dir)
                else:
                    os.rmdir(project_dir)
            except OSError as error:
                logger.warning('Could not remove project directory alias %s: %s', project_dir, error)
                if os.path.lexists(project_dir):
                    retained.append(project_dir)
        elif os.path.lexists(project_dir):
            retained.append(project_dir)
    elif os.path.exists(project_dir):
        real_proj = os.path.realpath(project_dir)
        try:
            inside_proj = real_proj != plans_root and os.path.commonpath([real_proj, plans_root]) == plans_root
        except ValueError:
            inside_proj = False
        if inside_proj:
            await asyncio.to_thread(shutil.rmtree, real_proj, ignore_errors=True)
            if os.path.lexists(project_dir):
                retained.append(project_dir)
        else:
            retained.append(project_dir)
    await _forget_project(project_id, executions)
    still_there = [path for path in retained if os.path.lexists(path)]
    result = {"success": True}
    if still_there:
        result["retained_paths"] = still_there
    return result


def _directory_alias_kind(path: str) -> str | None:
    """'symlink' or 'junction' when the project directory must be removed without following it.

    Python 3.12 has os.path.isjunction. Python 3.11 on Windows does not, and os.path.islink is false
    for a directory junction, so the reparse tag is checked before any recursive delete.
    """
    if os.path.islink(path):
        return "symlink"
    is_junction = getattr(os.path, "isjunction", None)
    if callable(is_junction):
        try:
            return "junction" if is_junction(path) else None
        except OSError:
            return None
    return "junction" if _reparse_junction(path) else None


def _reparse_junction(path: str) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    reparse_tag = getattr(st, "st_reparse_tag", 0)
    mount_point_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    return bool(reparse_tag == mount_point_tag)


async def _forget_project(project_id: str, executions: list):
    """Reports and memory of a deleted project; the project is already gone, so a failure is only logged."""
    reports_root = os.path.realpath(settings.REPORTS_DIR)
    norm_reports_root = os.path.normcase(reports_root)
    for execution in executions:
        if not execution.report_dir:
            continue
        report_dir = os.path.realpath(execution.report_dir)
        norm_report_dir = os.path.normcase(report_dir)
        try:
            inside = (
                norm_report_dir != norm_reports_root
                and os.path.commonpath([norm_report_dir, norm_reports_root]) == norm_reports_root
            )
        except ValueError:  # Another drive on Windows: certainly not ours.
            inside = False
        if inside:
            await asyncio.to_thread(shutil.rmtree, report_dir, ignore_errors=True)
    from app.services.ai.memory import experience, fact_ledger, hypothesis_ledger
    execution_ids = [execution.id for execution in executions]
    async def _forget_watch_goals():
        from sqlalchemy import delete, select
        from app.models.db import GoalRunLogModel, WatchGoalModel, get_session_factory
        from app.services.goal_runtime import goal_runtime

        factory = get_session_factory()
        async with factory() as session:
            goal_ids = list(
                (await session.execute(select(WatchGoalModel.id).where(WatchGoalModel.project_id == project_id))).scalars()
            )
            if goal_ids:
                await session.execute(delete(GoalRunLogModel).where(GoalRunLogModel.goal_id.in_(goal_ids)))
                await session.execute(delete(WatchGoalModel).where(WatchGoalModel.id.in_(goal_ids)))
                await session.commit()
                for gid in goal_ids:
                    goal_runtime._drop_lock_if_idle(gid)

    cleanup_tasks = (
        ('facts', fact_ledger.forget_project(project_id, execution_ids)),
        ('hypotheses', hypothesis_ledger.forget_project(project_id, execution_ids)),
        ('watch_goals', _forget_watch_goals()),
        ('lessons', asyncio.to_thread(experience.forget_project, project_id)),
    )
    results = await asyncio.gather(*(coro for _, coro in cleanup_tasks), return_exceptions=True)
    for (name, _), result in zip(cleanup_tasks, results):
        if isinstance(result, Exception):
            logger.warning('Could not remove the %s of deleted project %s: %s', name, project_id, result)


# ===== Environment CRUD =====
@router.get("/projects/{project_id}/environments", response_model=ProjectEnvironments)
async def list_environments(project_id: str):
    """获取项目所有环境配置"""
    if project_id not in store.projects:
        raise HTTPException(status_code=404, detail="Project not found")
    project = store.projects[project_id]
    return project.environments or ProjectEnvironments()


@router.post("/projects/{project_id}/environments", response_model=EnvironmentConfig)
async def create_environment(project_id: str, request: CreateEnvironmentRequest):
    """创建新环境"""
    if project_id not in store.projects:
        raise HTTPException(status_code=404, detail="Project not found")
    project = store.projects[project_id].model_copy(deep=True)
    if not project.environments:
        project.environments = ProjectEnvironments()

    env_id = str(uuid.uuid4())[:8]
    new_env = EnvironmentConfig(id=env_id, **request.model_dump(exclude={'copy_from'}))
    source = next((e for e in project.environments.environments if e.id == request.copy_from), None)
    if source is not None:
        # A copy made from the page only saw ******; its secrets come from the environment it copies.
        source_secrets = set(source.secret_keys)
        restored_secret_keys: set[str] = set()
        for field in ('variables', 'headers'):
            stored = getattr(source, field)
            merged_map = {}
            for key, value in getattr(new_env, field).items():
                if value == SECRET_MASK and key in stored:
                    merged_map[key] = stored[key]
                    if key in source_secrets:
                        restored_secret_keys.add(key)
                else:
                    merged_map[key] = value
            setattr(new_env, field, merged_map)
        if restored_secret_keys:
            new_env.secret_keys = sorted(set(new_env.secret_keys) | restored_secret_keys)
    new_env.secret_keys = _secret_keys(new_env)
    project.environments.environments.append(new_env)
    if not project.environments.active_id:
        project.environments.active_id = env_id
    project.updated_at = datetime.now()
    await _persist_project_or_404(project)
    return new_env


@router.put("/projects/{project_id}/environments/{env_id}", response_model=EnvironmentConfig)
async def update_environment(project_id: str, env_id: str, request: UpdateEnvironmentRequest):
    """更新环境配置"""
    if project_id not in store.projects:
        raise HTTPException(status_code=404, detail="Project not found")
    project = store.projects[project_id].model_copy(deep=True)
    if not project.environments:
        raise HTTPException(status_code=404, detail="No environments found")

    env = next((e for e in project.environments.environments if e.id == env_id), None)
    if not env:
        raise HTTPException(status_code=404, detail="Environment not found")

    prev_secrets = set(env.secret_keys)
    if request.secret_keys is not None:
        env.secret_keys = list(request.secret_keys)
    retained_secret_keys: set[str] = set()
    for field in ('variables', 'headers'):
        values = getattr(request, field)
        stored = getattr(env, field)
        if values is None:
            # Omitting the map keeps existing stored secret values intact; keep them marked secret.
            retained_secret_keys.update(key for key in stored if key in prev_secrets)
        else:
            # The page only ever saw ****** for a secret: sending it back means "keep it".
            merged_map = {}
            for key, value in values.items():
                if value == SECRET_MASK and key in stored:
                    merged_map[key] = stored[key]
                    if key in prev_secrets:
                        retained_secret_keys.add(key)
                else:
                    merged_map[key] = value
            setattr(env, field, merged_map)
    if retained_secret_keys:
        env.secret_keys = sorted(set(env.secret_keys) | retained_secret_keys)
    for field in ('name', 'base_url', 'kind', 'max_threads'):
        if getattr(request, field) is not None:
            setattr(env, field, getattr(request, field))
    if request.clear_max_threads:
        env.max_threads = None
    if 'prometheus_url' in request.model_fields_set:
        env.prometheus_url = request.prometheus_url or None
    env.secret_keys = _secret_keys(env)
    project.updated_at = datetime.now()
    await _persist_project_or_404(project)
    return env


def _secret_keys(env: EnvironmentConfig) -> list[str]:
    """Only names the environment has; a secret whose value is still ****** was never given one."""
    names = set(env.variables) | set(env.headers)
    return sorted(key for key in set(env.secret_keys) if key in names)


@router.delete("/projects/{project_id}/environments/{env_id}")
async def delete_environment(project_id: str, env_id: str):
    """删除环境配置"""
    if project_id not in store.projects:
        raise HTTPException(status_code=404, detail="Project not found")
    project = store.projects[project_id].model_copy(deep=True)
    if not project.environments:
        raise HTTPException(status_code=404, detail="No environments found")

    env = next((e for e in project.environments.environments if e.id == env_id), None)
    if not env:
        raise HTTPException(status_code=404, detail="Environment not found")

    project.environments.environments = [e for e in project.environments.environments if e.id != env_id]
    if project.environments.active_id == env_id:
        project.environments.active_id = project.environments.environments[0].id if project.environments.environments else None
    project.updated_at = datetime.now()
    await _persist_project_or_404(project)
    return {"success": True}


@router.put("/projects/{project_id}/environments/active/{env_id}")
async def set_active_environment(project_id: str, env_id: str):
    """设置当前激活的环境"""
    if project_id not in store.projects:
        raise HTTPException(status_code=404, detail="Project not found")
    project = store.projects[project_id].model_copy(deep=True)
    if not project.environments:
        raise HTTPException(status_code=404, detail="No environments found")

    env = next((e for e in project.environments.environments if e.id == env_id), None)
    if not env:
        raise HTTPException(status_code=404, detail="Environment not found")

    project.environments.active_id = env_id
    project.updated_at = datetime.now()
    await _persist_project_or_404(project)
    return {"success": True, "active_id": env_id}
