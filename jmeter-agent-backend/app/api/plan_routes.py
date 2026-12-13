"""Test plans: templates, generation, the tree editor, downloads and trial runs."""
import logging
import os
import uuid
import asyncio
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Optional

from app.core.errors import ServiceError
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from app.models.schemas import (
    GenerateTestPlanRequest, TestPlanInfo, TestTemplate, TestType, UpdateJMXTreeRequest,
)
from app.services.ai import usage as ai_usage
from app.services.ai.adapters.factory import AIAdapterFactory
from app.services.jmeter import jmx_lint
from app.services.jmeter.jmx_generator import JMXGenerator
from app.services.jmeter.jmx_parser import parse_jmx
from app.services.jmeter.jmx_builder import build_jmx
from app.services.jmeter.script_risk import ScriptApprovalRequired
from app.services.jmeter.environment import ProductionRunNeedsConfirmation
from app.services.storage import store
from app.services.execution_lifecycle import active_environment
from app.services import trial_run
from app.api.shared import (
    DEFAULT_PROJECT_ID, _approval_needed, _delete_test_plan_from_db, _persist_test_plan,
    dispose_contained_jmx, ensure_default_project,
)
from app.core.text import tr

logger = logging.getLogger(__name__)
router = APIRouter()

# One save of a plan at a time: its file swap, the stored load, and a rollback stay in that order.
_plan_save_guard = asyncio.Lock()
_plan_save_locks: dict[str, asyncio.Lock] = {}
_MAX_JMX_READ_BYTES = 10 * 1024 * 1024


async def _plan_save_lock(plan_id: str) -> asyncio.Lock:
    async with _plan_save_guard:
        lock = _plan_save_locks.get(plan_id)
        if lock is None:
            lock = asyncio.Lock()
            _plan_save_locks[plan_id] = lock
        return lock


# ===== Test Templates =====
def _build_templates() -> list[TestTemplate]:
    return [
        TestTemplate(
            id="baseline",
            name=tr("基准测试", "Baseline test"),
            test_type=TestType.BASELINE,
            description=tr("低并发长时间运行，获取系统基础性能指标", "Low load for a long time, to measure how the system normally performs"),
            default_config={"test_type": TestType.BASELINE, "concurrent_users": 5, "ramp_up_seconds": 30,
                           "duration_seconds": 600, "target_rps": 10, "think_time_ms": 1000},
            icon="📊"
        ),
        TestTemplate(
            id="concurrency",
            name=tr("高并发测试", "Concurrency test"),
            test_type=TestType.CONCURRENCY,
            description=tr("高并发用户数，测试系统最大承载能力", "Many users at once, to see how much the system carries"),
            default_config={"test_type": TestType.CONCURRENCY, "concurrent_users": 500, "ramp_up_seconds": 120,
                           "duration_seconds": 300, "target_rps": 1000, "think_time_ms": 0},
            icon="🔥"
        ),
        TestTemplate(
            id="ramp_up",
            name=tr("阶梯加压测试", "Ramp-up test"),
            test_type=TestType.RAMP_UP,
            description=tr("逐步增加负载，找到系统性能拐点", "Load raised step by step, to find where performance turns"),
            default_config={"test_type": TestType.RAMP_UP, "concurrent_users": 200, "ramp_up_seconds": 600,
                           "duration_seconds": 600, "target_rps": 500, "think_time_ms": 100,
                           "step_users": 20, "step_duration": 60},
            icon="📈"
        ),
        TestTemplate(
            id="stress",
            name=tr("压力测试", "Stress test"),
            test_type=TestType.STRESS,
            description=tr("超过正常负载的并发，测试系统极限", "More load than normal, to find the system's limit"),
            default_config={"test_type": TestType.STRESS, "concurrent_users": 1000, "ramp_up_seconds": 60,
                           "duration_seconds": 300, "target_rps": 2000, "think_time_ms": 0},
            icon="⚡"
        ),
        TestTemplate(
            id="stability",
            name=tr("稳定性测试", "Stability test"),
            test_type=TestType.STABILITY,
            description=tr("中等并发长时间运行，验证系统稳定性", "Moderate load for a long time, to check the system stays stable"),
            default_config={"test_type": TestType.STABILITY, "concurrent_users": 100, "ramp_up_seconds": 60,
                           "duration_seconds": 3600, "target_rps": 200, "think_time_ms": 500},
            icon="🛡️"
        ),
        TestTemplate(
            id="spike",
            name=tr("尖峰测试", "Spike test"),
            test_type=TestType.SPIKE,
            description=tr("短时间内大量用户涌入，测试突发流量应对能力", "Many users arriving at once, to see how a sudden burst is handled"),
            default_config={"test_type": TestType.SPIKE, "concurrent_users": 2000, "ramp_up_seconds": 10,
                           "duration_seconds": 120, "target_rps": 5000, "think_time_ms": 0},
            icon="🚀"
        ),
        TestTemplate(
            id="custom",
            name=tr("自定义测试", "Custom test"),
            test_type=TestType.CUSTOM,
            description=tr("完全自定义并发、Ramp-up、持续时间等所有测试参数", "Every setting your own: users, ramp-up, duration and the rest"),
            default_config={"test_type": TestType.CUSTOM, "concurrent_users": 100, "ramp_up_seconds": 60,
                           "duration_seconds": 300, "target_rps": 100, "think_time_ms": 0},
            icon="⚙️"
        ),
    ]


TEST_TEMPLATES = _build_templates()


# ===== Test Plans =====
@router.get("/templates", response_model=list)
async def get_templates():
    """获取测试模板列表"""
    return _build_templates()


@router.post("/test-plans/generate", response_model=TestPlanInfo)
@router.post("/projects/{project_id}/test-plans/generate", response_model=TestPlanInfo)
async def generate_test_plan(request: GenerateTestPlanRequest, project_id: str = DEFAULT_PROJECT_ID):
    """生成测试计划（支持指定的项目ID或路径参数）"""
    try:
        # Ensure project exists before running generation or writing JMX files
        if project_id == DEFAULT_PROJECT_ID and project_id not in store.projects:
            await ensure_default_project()
        if project_id not in store.projects:
            raise HTTPException(status_code=404, detail="Project not found")

        generator = JMXGenerator(model_type=request.ai_model)

        # Determine base_url: the request's, else the active environment's, else the project's old single one.
        base_url = request.base_url
        if project_id in store.projects:
            project = store.projects[project_id]
            _, active = active_environment(project)
            base_url = base_url or (active.base_url if active else '') or project.environment.base_url

        # Use AI to generate if endpoints are provided or for complex scenarios
        if request.endpoints and len(request.endpoints) > 0 and base_url:
            # Use basic generator for simple cases
            jmx_content = generator.generate_basic_jmx(
                endpoints=request.endpoints,
                test_config=request.test_config,
                base_url=base_url,
                test_name=f"{request.test_config.test_type.value}_test"
            )
        else:
            # Use AI for complex generation
            jmx_content = await generator.generate_from_ai(
                api_doc=request.api_doc,
                endpoints=request.endpoints,
                test_config=request.test_config,
                base_url=base_url
            )

        # Nothing is saved until the plan can actually run.
        failures = jmx_lint.errors(jmx_lint.lint(jmx_content))
        loaded = await asyncio.to_thread(jmx_lint.load_check, jmx_content) if not failures else None
        if failures or (loaded and loaded['checked'] and not loaded['ok']):
            raise HTTPException(status_code=422, detail=jmx_lint.describe(failures) or tr(f"JMeter 无法加载：{loaded['error']}", f"JMeter cannot load the plan: {loaded['error']}"))

        # Save JMX under project directory. The id is only 8 hex characters and the file is created
        # exclusively, so a collision with a plan already on disk cannot overwrite or delete that file.
        plan_id = None
        jmx_path = None
        for _attempt in range(8):
            candidate = uuid.uuid4().hex[:8]
            if candidate in store.test_plans:
                continue
            plan_name = f"{request.test_config.test_type.value}_test_{candidate}"
            try:
                jmx_path = await asyncio.to_thread(
                    generator.save_jmx,
                    jmx_content, name=plan_name, project_id=project_id, plan_id=candidate, exclusive=True,
                )
            except FileExistsError:
                continue
            plan_id = candidate
            break
        else:
            raise HTTPException(status_code=409, detail="Could not reserve a new test plan file")

        info = TestPlanInfo(
            id=plan_id,
            project_id=project_id,
            name=plan_name,
            description=tr(f"AI生成的{request.test_config.test_type.value}测试计划",
                           f"AI-written {request.test_config.test_type.value} test plan"),
            jmx_path=jmx_path,
            created_at=datetime.now(),
            test_config=request.test_config,
            endpoints_count=len(request.endpoints) if request.endpoints else 0
        )

        persist_task = asyncio.create_task(_persist_test_plan(info))
        try:
            await asyncio.shield(persist_task)
        except asyncio.CancelledError:
            def _cleanup_if_failed(done_task: asyncio.Task) -> None:
                if not done_task.cancelled() and done_task.exception() is not None:
                    _release_unregistered_jmx(jmx_path)
            if persist_task.done():
                _cleanup_if_failed(persist_task)
            else:
                persist_task.add_done_callback(_cleanup_if_failed)
            raise
        except BaseException:
            _release_unregistered_jmx(jmx_path)
            raise
        return info
    except (HTTPException, ServiceError):
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception("Failed to generate test plan")
        raise HTTPException(status_code=500, detail=f"Failed to generate test plan: {type(e).__name__}") from e


@router.get("/test-plans", response_model=dict)
async def list_test_plans(
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    """列出所有测试计划，支持分页"""
    plans = list(store.test_plans.values())
    total = len(plans)
    return {"test_plans": plans[offset:offset + limit], "total": total, "offset": offset, "limit": limit}


@router.get("/projects/{project_id}/test-plans", response_model=list)
async def list_project_test_plans(project_id: str):
    """列出指定项目下的测试计划"""
    await ensure_default_project()
    return [p for p in store.test_plans.values() if p.project_id == project_id]


@router.get("/test-plans/{plan_id}", response_model=TestPlanInfo)
async def get_test_plan(plan_id: str):
    """获取测试计划详情"""
    if plan_id not in store.test_plans:
        raise HTTPException(status_code=404, detail="Test plan not found")
    return store.test_plans[plan_id]


@router.delete("/test-plans/{plan_id}")
async def delete_test_plan(plan_id: str):
    """删除测试计划"""
    if plan_id not in store.test_plans:
        raise HTTPException(status_code=404, detail="Test plan not found")
    
    lock = await _plan_save_lock(plan_id)
    async with lock:
        plan = store.test_plans.get(plan_id)
        if plan is None:
            raise HTTPException(status_code=404, detail="Test plan not found")
        await _delete_test_plan_from_db(plan_id)
        retained = dispose_contained_jmx(plan.jmx_path)
    async with _plan_save_guard:
        if _plan_save_locks.get(plan_id) is lock and not lock.locked():
            _plan_save_locks.pop(plan_id, None)
    result = {"success": True}
    if retained:
        result["retained_paths"] = [retained]
    return result


def _release_unregistered_jmx(path: str | None) -> None:
    """Remove a file this request created when registration did not keep it.

    A path that still belongs to a registered plan is left alone. Generation opens the destination
    with O_EXCL, so this never deletes a file that already existed when the request started.
    """
    if not path or os.path.islink(path) or not os.path.isfile(path):
        return
    try:
        real = os.path.realpath(path)
    except OSError:
        return
    for existing in store.test_plans.values():
        other = getattr(existing, "jmx_path", None)
        if not other:
            continue
        try:
            if os.path.realpath(other) == real:
                logger.warning("Kept %s because plan %s is still registered there", path, existing.id)
                return
        except OSError:
            continue
    try:
        os.remove(path)
    except OSError:
        pass


@router.put("/test-plans/{plan_id}/tree")
async def update_jmx_tree(plan_id: str, request: UpdateJMXTreeRequest):
    """更新 JMX 文件的树形结构"""
    if plan_id not in store.test_plans:
        raise HTTPException(status_code=404, detail="Test plan not found")

    async with await _plan_save_lock(plan_id):
        # The cached plan may have been replaced while this request waited.
        plan = store.test_plans.get(plan_id)
        if plan is None:
            raise HTTPException(status_code=404, detail="Test plan not found")
        return await _update_jmx_tree_locked(plan, request)


async def _update_jmx_tree_locked(plan, request):
    """Store the new load, then publish the file. Callers hold the plan's save lock.

    The live JMX stays untouched until the record commits, so a run cannot snapshot a file
    that a failed save would have to take back. The bytes are written in binary so a platform
    newline translation cannot disagree with the bytes just produced.
    """
    # Not plan.jmx.tmp: a trial fix publishes that same name and does not take this lock.
    temp_path = f'{plan.jmx_path}.{uuid.uuid4().hex}.tmp'
    published = False
    try:
        tree_payload = request.tree.model_dump() if hasattr(request.tree, "model_dump") else request.tree

        def _stage_tree() -> dict:
            jmx_content = build_jmx(tree_payload)
            written = jmx_content.encode('utf-8')
            with open(temp_path, "wb") as handle:
                handle.write(written)
            return jmx_lint.executed_load(written)

        executed = await asyncio.to_thread(_stage_tree)
        unresolved = set(executed.pop('_unresolved', ()) or ())
        executed.pop('open_loop', None)
        # An unreadable count stays out of the stored plan. Writing null would make a later
        # suggestion treat "unknown" as the default of 10 users. Analysis still reads the file.
        for key in unresolved:
            executed.pop(key, None)
        # iterations=None is a resolved open loop (loops=-1). Unresolved fields were already removed.
        load_fields = {key: value for key, value in executed.items()
                       if key in plan.test_config.model_fields and (value is not None or key == 'iterations')}
        config = plan.test_config.model_copy(update=load_fields) if load_fields else plan.test_config
        fields = {}
        if request.name and request.name != plan.name:
            fields['name'] = request.name
        if config.model_dump() != plan.test_config.model_dump():
            fields['test_config'] = config
        if store.test_plans.get(plan.id) is None:
            raise HTTPException(status_code=404, detail="Test plan not found")
        if fields:
            await _persist_test_plan(plan.model_copy(update=fields))
        try:
            await asyncio.to_thread(os.replace, temp_path, plan.jmx_path)
            published = True
        except Exception:
            if fields:
                current = store.test_plans.get(plan.id)
                if current is not None:
                    await _persist_test_plan(current.model_copy(update={
                        'name': plan.name, 'test_config': plan.test_config}))
            raise
        return {"success": True, "message": "JMX updated successfully"}
    except Exception as error:
        if isinstance(error, (ServiceError, HTTPException)):
            raise
        if isinstance(error, ValueError):
            raise HTTPException(status_code=400, detail=str(error)) from error
        logger.exception("Failed to update JMX for plan %s", plan.id)
        raise HTTPException(status_code=500, detail=f"Failed to update JMX: {type(error).__name__}") from error
    finally:
        if not published and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


@router.get("/test-plans/{plan_id}/parse")
async def parse_test_plan(plan_id: str):
    """解析测试计划 JMX 为树结构（编辑器读取）"""
    if plan_id not in store.test_plans:
        raise HTTPException(status_code=404, detail="Test plan not found")
    plan = store.test_plans[plan_id]
    if not os.path.isfile(plan.jmx_path):
        raise HTTPException(status_code=404, detail="JMX file not found")

    def _read_and_parse_jmx(path: str):
        with open(path, "rb") as f:
            raw = f.read(_MAX_JMX_READ_BYTES + 1)
        if len(raw) > _MAX_JMX_READ_BYTES:
            raise HTTPException(status_code=413, detail="JMX file exceeds 10 MiB limit")
        if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
            content = raw.decode('utf-16')
        else:
            content = raw.decode('utf-8-sig')
        return parse_jmx(content, allow_file_path=False)

    try:
        return await asyncio.to_thread(_read_and_parse_jmx, plan.jmx_path)
    except HTTPException:
        raise
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail="JMX file not found") from e
    except (ET.ParseError, ValueError) as e:
        raise HTTPException(status_code=400, detail="Invalid JMX file") from e
    except Exception as e:
        logger.exception("Failed to parse JMX for plan %s", plan_id)
        raise HTTPException(status_code=500, detail=f"Failed to parse JMX: {type(e).__name__}") from e


@router.get("/test-plans/{plan_id}/jmx/content")
async def get_jmx_content(plan_id: str):
    """获取 JMX 文件的原始内容"""
    if plan_id not in store.test_plans:
        raise HTTPException(status_code=404, detail="Test plan not found")
    
    plan = store.test_plans[plan_id]
    if not os.path.isfile(plan.jmx_path):
        raise HTTPException(status_code=404, detail="JMX file not found")

    def _read_jmx(path: str) -> str:
        with open(path, "rb") as f:
            raw = f.read(_MAX_JMX_READ_BYTES + 1)
        if len(raw) > _MAX_JMX_READ_BYTES:
            raise HTTPException(status_code=413, detail="JMX file exceeds 10 MiB limit")
        if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
            return raw.decode('utf-16', errors='replace')
        return raw.decode('utf-8-sig', errors='replace')

    try:
        content = await asyncio.to_thread(_read_jmx, plan.jmx_path)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail="JMX file not found") from e
    
    return {"content": content}


@router.get("/test-plans/{plan_id}/download")
async def download_test_plan(plan_id: str):
    """下载测试计划 JMX 文件"""
    if plan_id not in store.test_plans:
        raise HTTPException(status_code=404, detail="Test plan not found")
    
    plan = store.test_plans[plan_id]
    if not os.path.isfile(plan.jmx_path):
        raise HTTPException(status_code=404, detail="JMX file not found")
    
    return FileResponse(
        plan.jmx_path,
        media_type="application/xml",
        filename=os.path.basename(plan.jmx_path)
    )


def _plan(plan_id: str) -> TestPlanInfo:
    plan = store.test_plans.get(plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="Test plan not found")
    return plan


@router.post("/test-plans/{plan_id}/trial")
async def trial_run_plan(plan_id: str, approved_sha256: Optional[str] = Query(None),
                         confirm_production: bool = Query(False)):
    """试跑：一个用户、每个请求一次，返回每个请求的结果和响应开头；不记入运行历史"""
    plan = _plan(plan_id)
    try:
        return await trial_run.run(plan, approved_sha256, confirm_production)
    except (ProductionRunNeedsConfirmation, ScriptApprovalRequired) as error:
        raise _approval_needed(error) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (ValueError, RuntimeError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/test-plans/{plan_id}/trial/diagnosis")
async def diagnose_trial(plan_id: str, lang: str = 'zh-CN', ai_model: Optional[str] = Query(None)):
    """让模型根据最近一次试跑的响应说明失败原因；提取路径建议会先用响应核对"""
    plan = _plan(plan_id)
    try:
        with ai_usage.metered() as used:
            diagnosis = await trial_run.diagnose(plan, AIAdapterFactory.get_adapter(ai_model), lang)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except Exception as error:
        logger.exception("Trial diagnosis failed for plan %s", plan_id)
        raise HTTPException(status_code=502, detail=tr(f"诊断失败：{type(error).__name__}", f"Diagnosis failed: {type(error).__name__}")) from error
    return {**diagnosis, 'usage': used}


@router.post("/test-plans/{plan_id}/trial/fixes/{fix_id}")
async def apply_trial_fix(plan_id: str, fix_id: int):
    """把一条已被试跑响应证实的提取器修改写进计划"""
    _plan(plan_id)
    async with await _plan_save_lock(plan_id):
        plan = _plan(plan_id)
        try:
            return await asyncio.to_thread(trial_run.apply_fix, plan, fix_id)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
