"""Runs that answer a question: verification runs, capacity searches, and the CI gate of a run."""
import asyncio
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.api.shared import _approval_needed
from app.models.schemas import TestExecutionInfo
from app.services import experiments
from app.services.jmeter.environment import ProductionRunNeedsConfirmation
from app.services.jmeter.script_risk import ScriptApprovalRequired

router = APIRouter(tags=['experiments'])


class CapacitySearchRequest(BaseModel):
    start_threads: int = Field(..., ge=1, le=100_000)
    max_threads: int = Field(..., ge=1, le=100_000)
    factor: float = Field(1.5, ge=1.1, le=4, allow_inf_nan=False)
    max_error_rate: float = Field(1.0, ge=0, le=100, allow_inf_nan=False, description='错误率超过这个百分比就停止')
    step_duration_seconds: Optional[int] = Field(None, ge=1, le=3600, description='原生负载每步持续时长（秒）')
    max_ttft_p95_ms: Optional[float] = Field(None, gt=0, allow_inf_nan=False, description='流式首字延迟 TTFT P95 上限（毫秒）')
    confirm_stop: bool = Field(True, description='在停止的负载上复测一次，排除偶然波动')
    refine_steps: int = Field(2, ge=0, le=experiments.MAX_REFINE_STEPS,
                              description='在最后通过和首次不通过的负载之间再试几步')


def _refusal(error: Exception) -> HTTPException:
    if isinstance(error, (ProductionRunNeedsConfirmation, ScriptApprovalRequired)):
        return _approval_needed(error)
    if isinstance(error, LookupError):
        return HTTPException(status_code=404, detail=str(error))
    return HTTPException(status_code=409, detail=str(error))


@router.post('/hypotheses/{hypothesis_id}/verification-run', response_model=TestExecutionInfo)
async def verification_run(hypothesis_id: str, approved_sha256: Optional[str] = Query(None),
                           confirm_production: bool = Query(False)):
    """按假设的预测重跑它的计划（预测里写了线程数就用那个线程数）；跑完后程序自动判定这条假设"""
    try:
        return await experiments.start_verification(hypothesis_id, approved_sha256=approved_sha256,
                                                     confirm_production=confirm_production)
    except (ProductionRunNeedsConfirmation, ScriptApprovalRequired, LookupError, ValueError,
            RuntimeError, FileExistsError) as error:
        raise _refusal(error) from error


@router.post('/test-plans/{plan_id}/capacity-searches', response_model=experiments.CapacitySearch)
async def start_capacity_search(plan_id: str, request: CapacitySearchRequest,
                                approved_sha256: Optional[str] = Query(None), confirm_production: bool = Query(False),
                                approval_ticket_id: Optional[str] = Query(None)):
    """逐级加压，在第一个不达标、错误率超限或吞吐量不再增长的负载处停下；先复测确认，再在通过和不通过之间细化"""
    via_ticket = False
    approved_max_threads = None
    expected_env_fingerprint = None
    if isinstance(approval_ticket_id, str) and approval_ticket_id.strip():
        try:
            experiments.validate_capacity_search_preflight(
                plan_id,
                start_threads=request.start_threads,
                max_threads=request.max_threads,
                factor=request.factor,
                step_duration_seconds=request.step_duration_seconds,
            )
        except (LookupError, ValueError, RuntimeError) as error:
            raise _refusal(error) from error
        from app.services.ai.agent.tools.jmeter import plan_run_preview
        from app.services.confirmations import confirmations
        ticket_args = {
            'plan_id': plan_id,
            'start_threads': request.start_threads,
            'max_threads': request.max_threads,
            'factor': request.factor,
            'max_error_rate': request.max_error_rate,
        }
        if request.confirm_stop is not True:
            ticket_args['confirm_stop'] = request.confirm_stop
        if request.refine_steps != 2:
            ticket_args['refine_steps'] = request.refine_steps
        if request.step_duration_seconds is not None:
            ticket_args['step_duration_seconds'] = request.step_duration_seconds
        if request.max_ttft_p95_ms is not None:
            ticket_args['max_ttft_p95_ms'] = request.max_ttft_p95_ms
        details = await plan_run_preview(ticket_args)
        outcome = await confirmations.ask_with_policy(
            'start_capacity_search', ticket_args, details, approval_ticket_id=approval_ticket_id.strip()
        )
        if outcome.status != 'approved' or not outcome.via_ticket:
            raise HTTPException(
                status_code=409,
                detail=outcome.reason or 'Approval ticket is invalid, mismatched, expired, or not approved',
            )
        via_ticket = True
        approved_max_threads = request.max_threads
        approved_sha256 = approved_sha256 or outcome.plan_sha256
        ticket_prod_approved = bool((outcome.env_fingerprint or {}).get('kind') == 'production')
        confirm_production = confirm_production or ticket_prod_approved
        expected_env_fingerprint = outcome.env_fingerprint
    try:
        return await experiments.start_capacity_search(
            plan_id, start_threads=request.start_threads, max_threads=request.max_threads, factor=request.factor,
            max_error_rate=request.max_error_rate, confirm_stop=request.confirm_stop,
            refine_steps=request.refine_steps,
            step_duration_seconds=request.step_duration_seconds,
            max_ttft_p95_ms=request.max_ttft_p95_ms,
            approved_sha256=approved_sha256,
            confirm_production=confirm_production,
            expected_env_fingerprint=expected_env_fingerprint,
            via_ticket=via_ticket, approved_max_threads=approved_max_threads)
    except (ProductionRunNeedsConfirmation, ScriptApprovalRequired, LookupError, ValueError,
            RuntimeError, FileExistsError) as error:
        raise _refusal(error) from error


@router.get('/test-plans/{plan_id}/capacity-searches', response_model=list[experiments.CapacitySearch])
async def list_capacity_searches(plan_id: str):
    return await asyncio.to_thread(experiments.list_searches, plan_id)


@router.get('/capacity-searches/{search_id}', response_model=experiments.CapacitySearch)
async def get_capacity_search(search_id: str):
    try:
        search = await asyncio.to_thread(experiments.load_search, search_id)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if search is None:
        raise HTTPException(status_code=404, detail='Capacity search not found')
    return search


@router.post('/capacity-searches/{search_id}/cancel')
async def cancel_capacity_search(search_id: str):
    if not await experiments.cancel_search(search_id):
        raise HTTPException(status_code=409, detail='This search is not running')
    return {'cancelled': True}


@router.get('/executions/{execution_id}/gate')
async def execution_gate(execution_id: str, strict: bool = Query(
        True, description='什么都没检查（没有需求也没有基线）算 error，有需求无法判定算 fail；false 时只给警告')):
    """CI 门禁：pass / fail / error；运行或报告还没结束时是 pending，轮询到它变化为止。压力机饱和的运行一律是 error"""
    try:
        return await experiments.gate(execution_id, strict=strict)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
