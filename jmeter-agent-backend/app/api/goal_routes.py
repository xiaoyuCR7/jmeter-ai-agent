"""HTTP API routes for read-only regression watch goals (GoalRuntime)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from app.services.goal_runtime import goal_runtime

router = APIRouter(tags=["goals"])


class CreateWatchGoalRequest(BaseModel):
    project_id: str = Field(default="default", min_length=1, max_length=50)
    test_plan_id: Optional[str] = Field(default=None, max_length=50)
    name: str = Field(..., min_length=1, max_length=200)
    goal_type: str = Field(default="watch_project")
    interval_seconds: int = Field(default=300, ge=1, le=31_536_000)
    max_runs: Optional[int] = Field(default=None, ge=1, le=1_000_000)
    cooldown_seconds: int = Field(default=1800, ge=0, le=31_536_000)
    deterministic_only: bool = Field(default=True)
    callback_url: Optional[str] = Field(default=None, max_length=2048)

    @field_validator("interval_seconds", "max_runs", "cooldown_seconds", mode="before")
    @classmethod
    def _reject_bool_int(cls, v):
        if isinstance(v, bool):
            raise ValueError("must be an integer, not a boolean")
        return v


@router.get("/goals")
async def list_watch_goals(
    project_id: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
):
    try:
        items = await goal_runtime.list_goals(project_id=project_id, status=status, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"goals": items, "total": len(items)}


@router.post("/goals")
async def create_watch_goal(body: CreateWatchGoalRequest):
    try:
        goal = await goal_runtime.create_goal(
            project_id=body.project_id,
            test_plan_id=body.test_plan_id,
            name=body.name,
            goal_type=body.goal_type,
            interval_seconds=body.interval_seconds,
            max_runs=body.max_runs,
            cooldown_seconds=body.cooldown_seconds,
            deterministic_only=body.deterministic_only,
            callback_url=body.callback_url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return goal


@router.get("/goals/{goal_id}")
async def get_watch_goal(goal_id: str):
    try:
        goal = await goal_runtime.get_goal(goal_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if goal is None:
        raise HTTPException(status_code=404, detail=f"Watch goal not found: {goal_id}")
    return goal


@router.get("/goals/{goal_id}/runs")
async def list_watch_goal_runs(goal_id: str, limit: int = Query(default=50, ge=1, le=200)):
    try:
        runs = await goal_runtime.list_goal_runs(goal_id, limit=limit)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"goal_id": goal_id, "runs": runs, "total": len(runs)}


@router.post("/goals/{goal_id}/pause")
async def pause_watch_goal(goal_id: str):
    try:
        return await goal_runtime.update_status(goal_id, "pause")
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/goals/{goal_id}/resume")
async def resume_watch_goal(goal_id: str):
    try:
        return await goal_runtime.update_status(goal_id, "resume")
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/goals/{goal_id}/cancel")
async def cancel_watch_goal(goal_id: str):
    try:
        return await goal_runtime.update_status(goal_id, "cancel")
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/goals/{goal_id}/run-now")
async def run_watch_goal_now(goal_id: str):
    try:
        return await goal_runtime.run_goal_once(goal_id, force=True)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
