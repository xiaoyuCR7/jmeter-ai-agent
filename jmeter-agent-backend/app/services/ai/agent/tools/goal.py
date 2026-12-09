"""MCP / Agent tools for managing read-only regression watch goals (GoalRuntime)."""

from __future__ import annotations

from typing import Optional

from app.services.ai.agent.tool_registry import Tool
from app.services.goal_runtime import goal_runtime


async def list_watch_goals(
    project_id: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 50,
) -> dict:
    goals = await goal_runtime.list_goals(project_id=project_id, status=status, limit=limit)
    return {"goals": goals, "total": len(goals)}


async def get_watch_goal(goal_id: str, include_runs: bool = True, runs_limit: int = 20) -> dict:
    goal = await goal_runtime.get_goal(goal_id)
    if goal is None:
        return {"error": f"Watch goal not found: {goal_id}"}
    result = {"goal": goal}
    if include_runs:
        result["runs"] = await goal_runtime.list_goal_runs(goal_id, limit=runs_limit)
    return result


async def create_watch_goal(
    project_id: str,
    name: str,
    goal_type: str = "watch_project",
    test_plan_id: Optional[str] = None,
    interval_seconds: int = 300,
    max_runs: Optional[int] = None,
    cooldown_seconds: int = 1800,
    deterministic_only: bool = True,
    callback_url: Optional[str] = None,
) -> dict:
    return await goal_runtime.create_goal(
        project_id=project_id,
        name=name,
        goal_type=goal_type,
        test_plan_id=test_plan_id,
        interval_seconds=interval_seconds,
        max_runs=max_runs,
        cooldown_seconds=cooldown_seconds,
        deterministic_only=deterministic_only,
        callback_url=callback_url,
    )


async def update_watch_goal_status(goal_id: str, action: str) -> dict:
    act = (action or "").strip().lower()
    if act == "run_now":
        run_result = await goal_runtime.run_goal_once(goal_id, force=True)
        updated = await goal_runtime.get_goal(goal_id)
        run_obj = run_result.get("run") if isinstance(run_result, dict) else None
        if isinstance(run_obj, dict) and run_obj.get("status") == "failed":
            return {
                "goal": updated,
                "run": run_result,
                "error": run_obj.get("error") or "Watch goal run failed",
            }
        return {"goal": updated, "run": run_result}
    updated = await goal_runtime.update_status(goal_id, action)
    return {"goal": updated}


goal_tools: list[Tool] = [
    Tool(
        name="list_watch_goals",
        description="List read-only periodic regression watch goals and their checkpoints (never echoes callback URLs).",
        parameters={
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Optional project ID filter"},
                "status": {
                    "type": "string",
                    "enum": ["active", "paused", "completed", "failed", "cancelled"],
                    "description": "Optional goal status filter",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
        },
        handler=list_watch_goals,
        risk="read",
    ),
    Tool(
        name="get_watch_goal",
        description="Get a single watch goal's status, checkpoint, and recent run logs.",
        parameters={
            "type": "object",
            "properties": {
                "goal_id": {"type": "string", "description": "Watch goal ID"},
                "include_runs": {"type": "boolean", "default": True},
                "runs_limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
            },
            "required": ["goal_id"],
        },
        handler=get_watch_goal,
        risk="read",
    ),
    Tool(
        name="create_watch_goal",
        description=(
            "Create a strictly read-only periodic regression watch goal that inspects newly completed executions "
            "with WatchdogAgent and sends signed goal.alert webhooks on regressions (never triggers load tests)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Project ID to watch"},
                "name": {"type": "string", "description": "Human-readable goal name"},
                "goal_type": {
                    "type": "string",
                    "enum": ["watch_project", "watch_plan"],
                    "default": "watch_project",
                },
                "test_plan_id": {"type": "string", "description": "Required when goal_type='watch_plan'"},
                "interval_seconds": {"type": "integer", "minimum": 1, "default": 300},
                "max_runs": {"type": "integer", "minimum": 1},
                "cooldown_seconds": {"type": "integer", "minimum": 0, "default": 1800},
                "deterministic_only": {"type": "boolean", "default": True},
                "callback_url": {
                    "type": "string",
                    "description": "Optional HTTPS webhook URL allowed by WEBHOOK_ALLOWED_HOSTS",
                },
            },
            "required": ["project_id", "name"],
        },
        handler=create_watch_goal,
        risk="write",
    ),
    Tool(
        name="update_watch_goal_status",
        description="Pause, resume, cancel, or immediately run (run_now) an existing read-only regression watch goal.",
        parameters={
            "type": "object",
            "properties": {
                "goal_id": {"type": "string", "description": "Watch goal ID"},
                "action": {
                    "type": "string",
                    "enum": ["pause", "resume", "cancel", "run_now"],
                    "description": "Lifecycle transition or immediate read-only inspection (run_now)",
                },
            },
            "required": ["goal_id", "action"],
        },
        handler=update_watch_goal_status,
        risk="write",
    ),
]
