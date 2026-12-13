"""MCP / Agent operational tools for approval tickets, executions, and capacity searches."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from typing import Optional

from app.services import experiments
from app.services.ai.agent.tool_registry import Tool
from app.services.confirmations import confirmations
from app.services.db_store import db_store


async def list_approval_tickets(
    status: Optional[str] = "pending",
    project_id: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """List approval tickets with optional status/project filters and pagination."""
    norm_status = status.strip() if isinstance(status, str) and status.strip() else None
    if norm_status == "all":
        norm_status = None
    all_tickets = await confirmations.list_tickets(status=norm_status, limit=None, offset=0)
    if project_id and project_id.strip():
        pid = project_id.strip()
        from app.services.storage import store
        proj = store.get_project(pid)
        accepted = {pid}
        if proj is not None and proj.name:
            accepted.add(proj.name)
        filtered = [
            t for t in all_tickets
            if (t.get("project") or "") in accepted
            or ((t.get("arguments") or {}).get("project_id") == pid)
        ]
        total = len(filtered)
        page = filtered[offset : offset + limit]
    else:
        total = len(all_tickets)
        page = all_tickets[offset : offset + limit]
    return {
        "tickets": page,
        "count": len(page),
        "total": total,
        "limit": limit,
        "offset": offset,
    }


async def get_approval_ticket_status(ticket_id: str) -> dict:
    """Get the current status and metadata of a single approval ticket."""
    ticket = await confirmations.get_ticket(ticket_id.strip())
    if ticket is None:
        return {"error": f"Approval ticket not found: {ticket_id}", "code": "not_found"}
    return {"ticket": ticket}


def _parse_iso_utc(value) -> Optional[datetime]:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


async def list_executions(
    project_id: Optional[str] = None,
    test_plan_id: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """List test execution records with slim summary metadata (no bulky analysis payloads)."""
    raw = await db_store.list_executions(
        project_id=project_id.strip() if isinstance(project_id, str) and project_id.strip() else None,
        test_plan_id=test_plan_id.strip() if isinstance(test_plan_id, str) and test_plan_id.strip() else None,
        status=status.strip() if isinstance(status, str) and status.strip() else None,
        limit=limit,
        offset=offset,
    )
    from app.services.storage import store

    items = []
    for exe in raw.get("executions", []):
        raw_summary = exe.get("summary_data") if isinstance(exe.get("summary_data"), dict) else exe.get("summary")
        summary = raw_summary if isinstance(raw_summary, dict) else {}
        slim_summary = {}
        for k in ("total_requests", "error_rate", "throughput", "avg_response_time", "p95_response_time", "p99_response_time"):
            if k in summary:
                slim_summary[k] = summary[k]
        if isinstance(summary.get("streaming_metrics"), dict):
            sm = summary["streaming_metrics"]
            slim_summary["streaming_metrics"] = {
                k: sm.get(k)
                for k in ("kind", "ttft_avg_ms", "tpot_avg_ms", "tokens_per_sec", "stream_interruption_rate")
                if sm.get(k) is not None
            }
        plan_id = exe.get("test_plan_id")
        plan_name = exe.get("test_plan_name")
        if plan_name is None and isinstance(plan_id, str) and plan_id:
            plan = store.get_test_plan(plan_id)
            if plan is not None:
                plan_name = plan.name
        duration_seconds = exe.get("duration_seconds")
        if duration_seconds is None:
            start_dt = _parse_iso_utc(exe.get("start_time"))
            end_dt = _parse_iso_utc(exe.get("end_time"))
            if start_dt is not None and end_dt is not None:
                duration_seconds = max(0.0, round((end_dt - start_dt).total_seconds(), 3))
        items.append({
            "id": exe.get("id"),
            "project_id": exe.get("project_id"),
            "test_plan_id": plan_id,
            "test_plan_name": plan_name,
            "status": exe.get("status"),
            "start_time": exe.get("start_time"),
            "end_time": exe.get("end_time"),
            "duration_seconds": duration_seconds,
            "report_status": exe.get("report_status"),
            "summary": slim_summary or None,
        })
    return {
        "executions": items,
        "total": raw.get("total", len(items)),
        "limit": limit,
        "offset": offset,
    }


async def list_capacity_searches(
    plan_id: Optional[str] = None,
    project_id: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """List capacity search experiments, optionally filtered by plan, project, or status."""
    def _load_searches() -> list:
        if plan_id and plan_id.strip():
            return experiments.list_searches(plan_id.strip())
        loaded = []
        search_dir = experiments._searches_dir()
        if os.path.isdir(search_dir):
            for fname in os.listdir(search_dir):
                if not fname.endswith(".json"):
                    continue
                sid = fname[:-5]
                try:
                    s = experiments.load_search(sid)
                except (ValueError, OSError):
                    continue
                if s is not None:
                    loaded.append(s)
        loaded.sort(
            key=lambda s: s.created_at.isoformat() if hasattr(getattr(s, "created_at", None), "isoformat") else str(getattr(s, "created_at", "") or ""),
            reverse=True,
        )
        return loaded

    searches = await asyncio.to_thread(_load_searches)

    if project_id and project_id.strip():
        pid = project_id.strip()
        searches = [s for s in searches if getattr(s, "project_id", None) == pid]
    if status and status.strip():
        st = status.strip().lower()
        searches = [s for s in searches if str(getattr(s, "status", "")).lower() == st]

    total = len(searches)
    page = searches[offset : offset + limit]
    serialized = [
        {
            "id": s.id,
            "plan_id": s.plan_id,
            "project_id": s.project_id,
            "status": s.status,
            "capacity_threads": getattr(s, "capacity_threads", None),
            "capacity_throughput": getattr(s, "capacity_throughput", None),
            "stop_reason": getattr(s, "stop_reason", "") or "",
            "report_execution_id": getattr(s, "report_execution_id", None),
            "max_error_rate": getattr(s, "max_error_rate", None),
            "steps_count": len(getattr(s, "steps", []) or []),
            "created_at": s.created_at.isoformat() if hasattr(getattr(s, "created_at", None), "isoformat") else getattr(s, "created_at", None),
            "finished_at": s.finished_at.isoformat() if hasattr(getattr(s, "finished_at", None), "isoformat") else getattr(s, "finished_at", None),
        }
        for s in page
    ]
    return {
        "searches": serialized,
        "total": total,
        "limit": limit,
        "offset": offset,
    }


async def cancel_capacity_search(search_id: str) -> dict:
    """Cancel a running capacity search experiment."""
    sid = search_id.strip()
    existing = await asyncio.to_thread(experiments.load_search, sid)
    if existing is None:
        return {"error": f"Capacity search not found: {sid}", "code": "not_found"}
    cancelled = await experiments.cancel_search(sid)
    return {
        "search_id": sid,
        "cancelled": bool(cancelled),
        "search_status": "cancelled" if cancelled else getattr(existing, "status", "unknown"),
    }


operations_tools: list[Tool] = [
    Tool(
        name="list_approval_tickets",
        description="List headless/MCP approval tickets with optional status and project filters (arguments are redacted).",
        parameters={
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["pending", "approved", "denied", "expired", "consumed", "all"],
                    "default": "pending",
                    "description": "Filter by ticket status (default 'pending'; use 'all' for all statuses)",
                },
                "project_id": {"type": "string", "description": "Optional project filter"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
        },
        handler=list_approval_tickets,
        risk="read",
    ),
    Tool(
        name="get_approval_ticket_status",
        description="Check the current status (pending/approved/denied/expired/consumed) of a single approval ticket.",
        parameters={
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string", "description": "Approval ticket ID"},
            },
            "required": ["ticket_id"],
        },
        handler=get_approval_ticket_status,
        risk="read",
    ),
    Tool(
        name="list_executions",
        description="List recent load test executions with slim key metrics and pagination.",
        parameters={
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Optional project ID filter"},
                "test_plan_id": {"type": "string", "description": "Optional test plan ID filter"},
                "status": {
                    "type": "string",
                    "enum": ["pending", "running", "completed", "failed", "cancelled"],
                    "description": "Optional execution status filter",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
        },
        handler=list_executions,
        risk="read",
    ),
    Tool(
        name="list_capacity_searches",
        description="List capacity search experiments with optional plan, project, or status filters.",
        parameters={
            "type": "object",
            "properties": {
                "plan_id": {"type": "string", "description": "Optional test plan ID filter"},
                "project_id": {"type": "string", "description": "Optional project ID filter"},
                "status": {"type": "string", "description": "Optional status filter (e.g., running, finished, cancelled)"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
        },
        handler=list_capacity_searches,
        risk="read",
    ),
    Tool(
        name="cancel_capacity_search",
        description="Cancel a running capacity search experiment and stop any active step run.",
        parameters={
            "type": "object",
            "properties": {
                "search_id": {"type": "string", "description": "Capacity search ID to cancel"},
            },
            "required": ["search_id"],
        },
        handler=cancel_capacity_search,
        risk="write",
    ),
]
