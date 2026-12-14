"""Runs: starting them, their reports and analyses, and questions about a finished run."""
import logging
import os
import json
import asyncio
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Optional

from app.core.errors import ServiceError
from fastapi import APIRouter, HTTPException, BackgroundTasks, Query, Request
from fastapi.responses import FileResponse
from fastapi.responses import StreamingResponse
from app.core.config import settings
from app.core.ids import validate_id
from app.models.schemas import (
    TestExecutionInfo, TestReport, TestExecutionStatus, RunQuestion, ReanalyzeRequest,
)
from app.services.ai import usage as ai_usage
from app.services.ai.adapters.factory import AIAdapterFactory
from app.services.jmeter.script_risk import ScriptApprovalRequired
from app.services.jmeter import live_stats
from app.services.jmeter.environment import ProductionRunNeedsConfirmation
from app.services.jmeter.sla_engine import SLAEngine, SLAConfig
from app.services.ai.agents import AnalysisAgent
from app.services.ai.agents.analysis_agent import AnalysisExecutionError
from app.services.storage import store
from app.services.execution_lifecycle import execution_lifecycle, persist_execution
from app.services import run_diagnostics, server_metrics
from app.services import post_run
from app.services.post_run import save_analysis_markdown
from app.api.shared import _approval_needed, _report_parser, ensure_default_project

logger = logging.getLogger(__name__)
router = APIRouter()


MAX_FOLLOW_UP_CONTEXT = 3  # Earlier answers a follow-up question can build on.
_question_lock = asyncio.Lock()  # One answer saved at a time; saving is a quick write.

def _cached_execution_no_io(execution_id: str):
    """Read a cached execution (hot or headline) without triggering a synchronous DB load."""
    cache = store.executions
    hot_map = getattr(cache, '_hot', None)
    if isinstance(hot_map, dict) and execution_id in hot_map:
        return hot_map[execution_id]
    light_map = getattr(cache, '_light', None)
    if isinstance(light_map, dict) and execution_id in light_map:
        return light_map[execution_id]
    if isinstance(cache, dict):
        return cache.get(execution_id)
    return None


def _analysis_identity(ai_analysis) -> str:
    """Canonical fingerprint of the report analysis content (excluding follow-ups/usage)."""
    if ai_analysis is None:
        return ''
    return json.dumps(
        ai_analysis.model_dump(exclude={'follow_ups', 'fact_check', 'usage'}),
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )


def _source_analysis_id_from_context(context: str) -> Optional[str]:
    """Extract the canonical report fingerprint embedded in ``_question_setup`` context."""
    if not isinstance(context, str) or not context.startswith('{'):
        return None
    try:
        parsed = json.loads(context)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get('report'), dict):
        return None
    return json.dumps(parsed['report'], sort_keys=True, ensure_ascii=False, default=str)


async def _get_execution_async(execution_id: str, *, allow_headline_fallback: bool = False):
    """Load full execution asynchronously without blocking the event loop on cold cache misses."""
    custom_get = getattr(store, '__dict__', {}).get('get_execution')
    class_get = getattr(type(store), 'get_execution', None)
    if custom_get is not None and getattr(custom_get, '__func__', None) is not class_get:
        execution = custom_get(execution_id)
        if execution is None or not getattr(execution, 'detail_loaded', True):
            try:
                execution = await store.get_execution_full(execution_id) or execution
            except Exception as error:
                if not allow_headline_fallback:
                    raise
                logger.warning(
                    "Full execution load failed for %s; falling back to cached metadata: %s",
                    execution_id,
                    error,
                )
                execution = execution or _cached_execution_no_io(execution_id)
        return execution
    try:
        return await store.get_execution_full(execution_id)
    except Exception as error:
        if not allow_headline_fallback:
            raise
        logger.warning(
            "Full execution load failed for %s; falling back to cached metadata: %s",
            execution_id,
            error,
        )
        return _cached_execution_no_io(execution_id)


def _naive_utc(dt: Optional[datetime]) -> datetime:
    if dt is None:
        return datetime.min
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


# ===== Test Execution =====
@router.post("/test-plans/{plan_id}/execute", response_model=TestExecutionInfo)
async def execute_test_plan(
    plan_id: str,
    background_tasks: BackgroundTasks,
    ai_model: Optional[str] = Query(None, description="AI model for analysis"),
    approved_sha256: Optional[str] = Query(None, description="The plan content the user approved to run on this machine"),
    confirm_production: bool = Query(False, description="The user confirmed running against a production environment"),
):
    """执行测试计划"""
    if plan_id not in store.test_plans:
        raise HTTPException(status_code=404, detail="Test plan not found")
    
    plan = store.test_plans[plan_id]
    # The user chose to run it now, so a busy machine is recorded for the report (as for every run), not waited on.
    try:
        return await execution_lifecycle.submit(
            plan.jmx_path, test_plan_id=plan_id, approved_sha256=approved_sha256,
            confirm_production=confirm_production, ai_model=ai_model)
    except (ProductionRunNeedsConfirmation, ScriptApprovalRequired) as error:
        raise _approval_needed(error) from error
    except (ValueError, FileExistsError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.get("/executions", response_model=dict)
async def list_executions(
    project_id: Optional[str] = Query(None, description="按项目过滤"),
    status: Optional[TestExecutionStatus] = Query(None, description="按状态过滤"),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    """列出执行记录（新的在前），每行附带计划名、需求判定与 AI 分析状态，供执行列表直接展示。"""
    from app.services import requirements as requirements_service
    execs = [e for e in store.executions.values()
             if (not project_id or e.project_id == project_id) and (status is None or e.status == status)]
    execs.sort(key=lambda e: _naive_utc(e.start_time), reverse=True)
    # The scan gives headline copies; the rows shown need the whole run (per-request numbers for the verdict).
    page = [(await _get_execution_async(e.id, allow_headline_fallback=True)) or e for e in execs[offset:offset + limit]]
    project_requirements = {}
    for pid in {e.project_id for e in page}:
        try:
            project_requirements[pid] = await requirements_service.get_requirements(pid)
        except Exception:
            logger.warning("Failed to load requirements for project %s", pid, exc_info=True)
            project_requirements[pid] = None
    def _build_page_rows():
        built = []
        for e in page:
            plan = store.test_plans.get(e.test_plan_id)
            project = store.projects.get(e.project_id)
            summary = e.summary
            verdict = None
            if summary and summary.total_requests:
                evaluation = requirements_service.evaluate_run(project_requirements.get(e.project_id), summary, e.jmx_path)
                verdict = {"verdict": evaluation.verdict, "passed": evaluation.passed,
                           "failed": evaluation.failed, "missing": evaluation.missing}
            built.append({
                "id": e.id,
                "project_id": e.project_id,
                "project_name": project.name if project else "",
                "test_plan_id": e.test_plan_id,
                "test_plan_name": plan.name if plan else "",
                "status": e.status.value if hasattr(e.status, 'value') else str(e.status),
                "start_time": e.start_time.isoformat() if e.start_time else None,
                "end_time": e.end_time.isoformat() if e.end_time else None,
                "progress": e.progress,
                "error_message": e.error_message,
                "metrics": {
                    "total_requests": summary.total_requests,
                    "avg_response_time": summary.avg_response_time,
                    "p95_response_time": summary.p95_response_time,
                    "error_rate": summary.error_rate,
                    "throughput": summary.throughput,
                } if summary else None,
                "requirements": verdict,
                "has_ai_analysis": bool(e.ai_analysis),
                "has_markdown": bool(e.report_dir and os.path.isfile(os.path.join(e.report_dir, "ai_analysis.md"))),
            })
        return built

    rows = await asyncio.to_thread(_build_page_rows)
    return {"executions": rows, "total": len(execs), "offset": offset, "limit": limit}


@router.get("/projects/{project_id}/executions", response_model=list)
async def list_project_executions(project_id: str, offset: int = Query(0, ge=0),
                                  limit: int = Query(50, ge=1, le=200)):
    """列出指定项目下的执行记录（新的在前，分页）"""
    await ensure_default_project()
    # A page at a time: every run of a project, whole, used to be read from the database and returned at once.
    execs = sorted((e for e in store.executions.values() if e.project_id == project_id),
                   key=lambda e: _naive_utc(e.start_time), reverse=True)
    return [(await _get_execution_async(e.id, allow_headline_fallback=True)) or e for e in execs[offset:offset + limit]]


@router.get("/executions/{execution_id}", response_model=TestExecutionInfo)
async def get_execution(execution_id: str):
    """获取执行状态"""
    execution = await _get_execution_async(execution_id, allow_headline_fallback=True)
    if execution is None:
        raise HTTPException(status_code=404, detail="Execution not found")
    return execution


@router.get("/executions/{execution_id}/junit.xml")
async def get_execution_junit(execution_id: str):
    """这次运行的 JUnit XML：每个请求一个用例，有失败请求的记为失败，供 CI 展示测试结果"""
    from fastapi.responses import Response
    from app.services.jmeter.junit import junit_xml
    execution = await _get_execution_async(execution_id, allow_headline_fallback=True)
    if execution is None:
        raise HTTPException(status_code=404, detail="Execution not found")
    if not execution.summary or not execution.summary.total_requests:
        raise HTTPException(status_code=409, detail="Execution has no usable parsed report")
    plan = store.get_test_plan(execution.test_plan_id)
    content = junit_xml(execution.summary, plan.name if plan else execution.id,
                        execution.start_time.isoformat() if execution.start_time else None)
    return Response(content, media_type="application/xml")


@router.get("/executions/{execution_id}/pr-comment")
async def get_execution_pr_comment(
    execution_id: str,
    test_plan_id: Optional[str] = Query(None, description="Optional test plan ID override for idempotent PR marker"),
):
    """生成用于 GitHub PR 评论区的幂等性能门禁报告（含基线对比、需求结论、Git 归因与 FactValidator 核验）"""
    from app.core.ids import validate_id
    from app.services import pr_reporter
    from app.services.confirmations import confirmations

    try:
        validate_id(execution_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    exe = await _get_execution_async(execution_id, allow_headline_fallback=True)
    if exe is None:
        raise HTTPException(status_code=404, detail=f"Execution not found: {execution_id}")
    if not exe.summary or not exe.summary.total_requests:
        raise HTTPException(status_code=409, detail="Execution has no usable parsed report yet")

    pending_tickets: list[dict] = []
    exec_project_id = (exe.project_id or '').strip()
    if exec_project_id:
        try:
            all_pending = await confirmations.list_tickets(status="pending", limit=None)
            for tk in all_pending:
                args = tk.get("arguments") if isinstance(tk.get("arguments"), dict) else {}
                tk_pid = str(args.get("project_id") or "").strip()
                if not tk_pid:
                    plan_id = args.get("plan_id") or args.get("test_plan_id")
                    if isinstance(plan_id, str) and plan_id.strip():
                        plan_obj = store.get_test_plan(plan_id.strip())
                        if plan_obj and plan_obj.project_id:
                            tk_pid = str(plan_obj.project_id).strip()
                if not tk_pid and isinstance(args.get("jmx_path"), str) and args["jmx_path"].strip():
                    for p in store.test_plans.values():
                        if p.jmx_path == args["jmx_path"].strip() and p.project_id:
                            tk_pid = str(p.project_id).strip()
                            break
                if tk_pid and tk_pid == exec_project_id:
                    pending_tickets.append(tk)
        except Exception:
            pending_tickets = []
    try:
        return await pr_reporter.build_pr_comment(
            execution_id,
            test_plan_id=test_plan_id,
            pending_tickets=pending_tickets,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        msg = str(exc)
        status_code = 409 if 'parsed report' in msg.lower() else 400
        raise HTTPException(status_code=status_code, detail=msg) from exc


LIVE_PUSH_SECONDS = 2.0   # How often the stream looks for something new to send.
LIVE_KEEPALIVE_SECONDS = 15.0


async def _live_view(execution_id: str):
    """What the live panel shows for a run right now; None when the run is unknown."""
    execution = await _get_execution_async(execution_id, allow_headline_fallback=True)
    if execution is None:
        return None
    live = live_stats.get(execution_id)
    plan = store.get_test_plan(execution.test_plan_id)
    base = {
        'execution_id': execution_id, 'status': execution.status.value, 'progress': execution.progress or 0,
        'plan_name': plan.name if plan else '', 'project_id': execution.project_id,
        'start_time': execution.start_time.isoformat() if execution.start_time else None,
        'purpose': (execution.context_snapshot or {}).get('purpose'),
        'guard': {'enabled': settings.RUN_GUARD_ENABLED, 'error_rate': settings.RUN_GUARD_ERROR_RATE},
    }
    if live is None:
        return base | {'available': False}
    return base | {'available': True} | live.snapshot()


@router.get("/executions/{execution_id}/live")
async def get_execution_live(execution_id: str):
    """A running execution's numbers so far, in 5-second steps; ``available`` is false before and after the run."""
    view = await _live_view(execution_id)
    if view is None:
        raise HTTPException(status_code=404, detail="Execution not found")
    return view


@router.get("/executions/{execution_id}/live/stream")
async def stream_execution_live(execution_id: str, request: Request):
    """The same view as an event stream: sent when it changes, until the run ends.

    The panel used to ask every three seconds whether or not anything was new. Here the server sends a
    view only when it differs from the last one, a comment line now and then so proxies keep the
    connection, and closes after the view in which the run has ended.
    """
    if await _live_view(execution_id) is None:
        raise HTTPException(status_code=404, detail="Execution not found")

    async def events():
        sent, quiet = None, 0.0
        while True:
            view = await _live_view(execution_id)
            if view is None:
                return  # Deleted while being watched.
            encoded = json.dumps(view, ensure_ascii=False, default=str)
            if encoded != sent:
                sent, quiet = encoded, 0.0
                yield f"data: {encoded}\n\n"
            elif quiet >= LIVE_KEEPALIVE_SECONDS:
                quiet = 0.0
                yield ": keep-alive\n\n"
            if view['status'] not in ('pending', 'running') or await request.is_disconnected():
                return
            await asyncio.sleep(LIVE_PUSH_SECONDS)
            quiet += LIVE_PUSH_SECONDS

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.post("/executions/{execution_id}/cancel")
async def cancel_execution(execution_id: str):
    """取消测试执行"""
    if execution_id not in store.executions:
        raise HTTPException(status_code=404, detail="Execution not found")

    success = await execution_lifecycle.cancel(execution_id)
    return {"success": success, "message": "" if success else "Execution already ended or could not be stopped"}


@router.get("/executions/{execution_id}/report", response_model=TestReport)
async def get_report(execution_id: str):
    """获取测试报告"""
    execution = await _get_execution_async(execution_id, allow_headline_fallback=True)
    if execution is None:
        raise HTTPException(status_code=404, detail="Execution not found")
    # Reports are available for completed, failed, and cancelled executions
    # so users can inspect partial results and logs.
    if execution.status not in (
        TestExecutionStatus.COMPLETED,
        TestExecutionStatus.FAILED,
        TestExecutionStatus.CANCELLED,
    ):
        raise HTTPException(status_code=400, detail="Test not completed yet")
    
    # Parse JTL file — fall back to cached summary on parse failure
    jtl_path = os.path.join(execution.report_dir, "result.jtl") if execution.report_dir else None
    summary = getattr(execution, "summary", None)
    if summary is None and jtl_path and os.path.exists(jtl_path):
        try:
            summary = await asyncio.to_thread(_report_parser.parse_jtl, jtl_path)
        except Exception as e:
            logger.warning("Report JTL re-parse failed for %s: %s", execution_id, e)
    if summary is None:
        summary = _report_parser._empty_summary()

    # Get HTML report path
    html_path = _report_parser.get_html_report_url(execution.report_dir)

    # SLA evaluation (best-effort)
    sla_result = None
    if summary and summary.total_requests > 0:
        try:
            sla_config = SLAConfig.standard_api_sla()
            sla_engine = SLAEngine()
            sla_result = asdict(sla_engine.evaluate(summary, sla_config))
        except Exception as e:
            logger.warning("SLA evaluation failed for %s: %s", execution_id, e)

    plan = store.test_plans.get(execution.test_plan_id)

    failure_diagnosis = None
    if (execution.status == TestExecutionStatus.FAILED or summary.total_requests == 0
            or (execution.status == TestExecutionStatus.CANCELLED and execution.error_message)):
        log_text = await asyncio.to_thread(_report_parser.read_log, execution.log_path, 200) if execution.log_path else ''
        failure_diagnosis = run_diagnostics.diagnose_failure(execution.error_message, log_text)

    evidence = None
    if summary.total_requests > 0:
        from app.services.evidence import build_evidence
        try:
            evidence = (await build_evidence(execution, summary)).model_dump()
        except Exception as e:
            logger.warning("Evidence assembly failed for %s: %s", execution_id, e)

    run_env = await asyncio.to_thread(server_metrics.run_environment, execution.report_dir) or None
    report = TestReport(
        execution_id=execution_id,
        project_id=execution.project_id or "default",
        test_plan_id=execution.test_plan_id,
        test_plan_name=plan.name if plan else "Unknown",
        start_time=execution.start_time,
        end_time=execution.end_time or datetime.now(),
        duration_seconds=(_naive_utc(execution.end_time) - _naive_utc(execution.start_time)).total_seconds() if execution.end_time and execution.start_time else 0,
        summary=summary,
        raw_data_path=jtl_path,
        html_report_path=html_path,
        ai_analysis=getattr(execution, 'ai_analysis', None),
        sla_result=sla_result,
        evidence=evidence,
        failure_diagnosis=failure_diagnosis,
        environment=run_env,
        status=execution.status,
        report_status=execution.report_status,
        report_error=execution.report_error,
        analysis_enabled=settings.AUTO_ANALYSIS_ENABLED,
    )

    return report


@router.post("/executions/{execution_id}/analysis", status_code=202)
async def reanalyze_execution(execution_id: str, request: Optional[ReanalyzeRequest] = None,
                              lang: Optional[str] = None):
    """重新生成这次运行的 AI 分析，用页面的语言；后台进行，报告页轮询 report_status"""
    try:
        execution = await post_run.start_reanalysis(execution_id, request.model if request else None,
                                                     (request.lang if request else None) or lang)
    except LookupError:
        raise HTTPException(status_code=404, detail="Execution not found") from None
    except (ValueError, RuntimeError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {'report_status': execution.report_status}


async def _question_setup(execution_id: str, request: RunQuestion):
    """The evidence, the report context and the agent for a question; refuses before anything runs."""
    try:
        evidence = await AnalysisAgent.resolve_execution(execution_id)
    except AnalysisExecutionError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error
    execution = await _get_execution_async(execution_id)
    if execution is None or execution.ai_analysis is None:
        raise HTTPException(status_code=409, detail="This run has no analysis to ask about")
    if execution.report_status == 'running':
        raise HTTPException(status_code=409, detail="The analysis is being written; ask when it is done")
    earlier = execution.ai_analysis.follow_ups[-MAX_FOLLOW_UP_CONTEXT:]
    context = json.dumps({'report': execution.ai_analysis.model_dump(exclude={'follow_ups', 'fact_check', 'usage'}),
                          'earlier_questions': [{'question': item.get('question'), 'answer': item.get('answer')}
                                                for item in earlier]}, ensure_ascii=False, default=str)
    try:
        agent = AnalysisAgent(AIAdapterFactory.create(request.model))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return evidence, context, agent


async def _save_answer(
    execution_id: str,
    question: str,
    result,
    used: dict,
    *,
    source_analysis_id: Optional[str] = None,
) -> dict:
    validation = (result.analysis or {}).get('validation') or {}
    answer = {'question': question, 'answer': result.output, 'asked_at': datetime.now().isoformat(),
              'mismatches': validation.get('mismatches') or [],
              'corrected_from': (result.analysis or {}).get('corrected_from') or 0, 'usage': used}
    async with _question_lock:
        # Read again: the run may have been deleted or re-analysed while the model was answering.
        current = await _get_execution_async(execution_id)
        if (
            current is None
            or current.ai_analysis is None
            or current.report_status == 'running'
            or (source_analysis_id is not None and _analysis_identity(current.ai_analysis) != source_analysis_id)
        ):
            raise HTTPException(status_code=409, detail="The run or its analysis changed while answering; ask again")
        execution = current.model_copy(deep=True)
        execution.ai_analysis.follow_ups.append(answer)
        await persist_execution(execution)
        try:
            await asyncio.to_thread(save_analysis_markdown, execution.report_dir, execution_id, execution.ai_analysis)
        except OSError as error:
            logger.warning("Could not write analysis markdown for %s: %s", execution_id, error)
    return answer


QUESTION_PHASES = {
    'preparation': ('正在准备这次运行的证据', "Gathering this run's evidence"),
    'postprocessing': ('正在核对回答里的数字', 'Checking the numbers in the answer'),
    'correction': ('有数字与实测不符，正在让模型改正', 'Some numbers did not match; asking the model to fix them'),
}
QUESTION_TOOLS = {
    'find_samples': ('查看单个样本', 'Looking at individual samples'),
    'read_run_log': ('查看 JMeter 日志', 'Reading the JMeter log'),
    'describe_plan': ('查看测试计划', 'Reading the test plan'),
    'detect_anomalies': ('查找时间线上的突变', 'Looking for spikes and drops'),
    'list_runs': ('查找早先的运行', 'Finding earlier runs'),
    'compare_with_run': ('和早先的运行对比', 'Comparing with an earlier run'),
}


@router.post("/executions/{execution_id}/questions/stream")
async def ask_about_execution_stream(execution_id: str, request: RunQuestion, lang: str = 'zh-CN'):
    """追问，并以 SSE 报告进度；最后一条是保存好的问答（step=answer）或错误（step=error）"""
    evidence, context, agent = await _question_setup(execution_id, request)
    source_analysis_id = _source_analysis_id_from_context(context)
    en = lang == 'en'

    def progress(event):
        data = event.data or {}
        if event.type == 'analysis_phase' and data.get('phase') in QUESTION_PHASES:
            return QUESTION_PHASES[data['phase']][en]
        if event.type == 'tool_call':
            return QUESTION_TOOLS.get(data.get('tool'), ('查看更多数据', 'Looking further'))[en]
        if event.type == 'queued':
            return 'Other AI tasks are running; waiting for one to finish' if en else '其它 AI 任务正在运行，正在排队'
        return None

    async def events():
        from contextlib import aclosing
        with ai_usage.metered() as used:
            outcome = {}

            async def answer():
                outcome['result'] = await agent.run_analysis(request.question, evidence, context=context,
                                                             lang=lang)
                return outcome['result']

            stream_error = None
            try:
                async with aclosing(agent.stream(answer)) as stream:
                    async for event in stream:
                        message = progress(event)
                        if message:
                            yield f"data: {json.dumps({'step': 'progress', 'message': message}, ensure_ascii=False)}\n\n"
            except Exception as error:
                logger.exception("Follow-up question stream failed for execution %s", execution_id)
                stream_error = str(error) or type(error).__name__
            result = outcome.get('result')
            if stream_error is not None:
                payload = {'step': 'error', 'message': stream_error}
            elif result is None or not result.success:
                payload = {'step': 'error', 'message': (result.error if result else None) or 'The model did not answer'}
            else:
                try:
                    save_kwargs = {'source_analysis_id': source_analysis_id} if source_analysis_id is not None else {}
                    payload = {'step': 'answer', 'answer': await _save_answer(execution_id, request.question, result, used, **save_kwargs)}
                except (HTTPException, ServiceError) as error:
                    payload = {'step': 'error', 'message': error.detail}
                except LookupError as error:
                    payload = {'step': 'error', 'message': str(error)}
                except Exception as error:
                    logger.exception("Failed to save follow-up answer for execution %s", execution_id)
                    payload = {'step': 'error', 'message': str(error) or type(error).__name__}
            yield f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")


@router.get("/executions/{execution_id}/log")
async def get_execution_log(
    execution_id: str,
    lines: int = Query(100, ge=1, le=10000),
):
    """获取执行日志"""
    execution = await _get_execution_async(execution_id, allow_headline_fallback=True)
    if execution is None:
        cache = store.executions
        light_map = getattr(cache, '_light', None)
        if isinstance(light_map, dict):
            execution = light_map.get(execution_id)
        elif isinstance(cache, dict):
            execution = cache.get(execution_id)
    if execution is None:
        raise HTTPException(status_code=404, detail="Execution not found")
    if not execution.log_path or not os.path.exists(execution.log_path):
        return {"log": "No log available"}
    
    log_content = await asyncio.to_thread(_report_parser.read_log, execution.log_path, lines)
    return {"log": log_content}


@router.get("/analysis/reports/{execution_id}/download")
async def download_analysis_report(execution_id: str):
    """下载AI分析报告的Markdown文件"""
    try:
        validate_id(execution_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    e = await _get_execution_async(execution_id, allow_headline_fallback=True)
    if e is None:
        raise HTTPException(status_code=404, detail="Execution not found")
    if not e.report_dir:
        raise HTTPException(status_code=404, detail="Report directory not found")

    md_path = os.path.join(e.report_dir, "ai_analysis.md")
    if os.path.islink(md_path) or not os.path.isfile(md_path):
        raise HTTPException(status_code=404, detail="AI analysis markdown not found")
    reports_root = os.path.realpath(settings.REPORTS_DIR)
    resolved_md = os.path.realpath(md_path)
    try:
        if os.path.commonpath([reports_root, resolved_md]) != reports_root:
            raise HTTPException(status_code=403, detail="Access denied")
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="Access denied") from exc

    return FileResponse(
        resolved_md,
        media_type="text/markdown",
        filename=f"ai_analysis_{execution_id}.md"
    )
