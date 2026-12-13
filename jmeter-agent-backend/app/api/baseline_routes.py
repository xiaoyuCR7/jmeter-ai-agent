"""Performance baseline management endpoints."""

import math
from typing import Any, Optional
from fastapi import APIRouter, HTTPException, Path as FastAPIPath, Query

from app.services import baseline_compare
from app.services.db_store import db_store

router = APIRouter(tags=["baselines"])


def _reject_non_finite(value: Any, field_name: str) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise HTTPException(status_code=422, detail=f"{field_name} must not contain NaN or Infinity")
    if isinstance(value, dict):
        for item in value.values():
            _reject_non_finite(item, field_name)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_non_finite(item, field_name)


@router.post("/baselines")
async def create_baseline(
    project_id: str,
    name: str,
    test_plan_id: Optional[str] = None,
    execution_id: Optional[str] = None,
    description: str = "",
    thresholds: Optional[dict] = None,
    metrics_snapshot: Optional[dict] = None,
):
    """Create a performance baseline (expected P99, error rate...) for regression checks."""
    _reject_non_finite(thresholds, "thresholds")
    _reject_non_finite(metrics_snapshot, "metrics_snapshot")
    return await baseline_compare.create_baseline(project_id, name, test_plan_id, execution_id, description,
                                                  thresholds, metrics_snapshot)


@router.post("/executions/{execution_id}/promote-baseline")
async def promote_execution_to_baseline(execution_id: str):
    """One click on a report: make this run the active baseline of its test plan."""
    return await baseline_compare.promote_execution(execution_id)


@router.get("/baselines")
async def list_baselines(
    project_id: Optional[str] = Query(None, description="Filter by project"),
):
    """List all performance baselines, optionally filtered by project."""
    return await db_store.list_baselines(project_id=project_id)


@router.get("/baselines/active")
async def get_active_baseline(
    project_id: str = Query(..., description="Project ID"),
    test_plan_id: Optional[str] = Query(None, description="Test plan ID"),
):
    """Get the currently active baseline for a project/test plan."""
    baseline = await db_store.get_active_baseline(project_id, test_plan_id)
    if not baseline:
        raise HTTPException(status_code=404, detail="No active baseline found")
    return baseline


@router.post("/baselines/{baseline_id}/activate")
async def activate_baseline(
    baseline_id: int = FastAPIPath(..., ge=1, le=(1 << 63) - 1),
):
    """Activate a baseline; other baselines in the same scope are deactivated."""
    baseline = await db_store.set_active_baseline(baseline_id)
    if not baseline:
        raise HTTPException(status_code=404, detail="Baseline not found")
    return baseline


@router.delete("/baselines/{baseline_id}")
async def delete_baseline(
    baseline_id: int = FastAPIPath(..., ge=1, le=(1 << 63) - 1),
):
    """Delete a performance baseline."""
    deleted = await db_store.delete_baseline(baseline_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Baseline not found")
    return {"message": "Baseline deleted"}
