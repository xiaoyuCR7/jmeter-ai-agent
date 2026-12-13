"""Single-process read-only GoalRuntime for periodic regression watch & crash-resume.

Hard architectural invariant:
- GoalRuntime is strictly READ-ONLY with respect to load generation. It NEVER invokes
  ``ExecutionLifecycle.run`` / ``submit`` or triggers any JMeter / LLM / MCP load test.
- Each check only inspects the latest completed execution with a parsed summary via the
  code-level read-only ``WatchdogAgent``, records checkpoints/run logs in SQLite, and
  emits signed ``goal.alert`` webhooks when a regression is detected outside cooldown.
"""

from __future__ import annotations

import asyncio
import math
import anyio
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from typing import Any, Optional
from urllib.parse import urlsplit
import uuid

from sqlalchemy import delete, func, select, update

from app.core.config import settings
from app.core.ids import validate_id
from app.core.time import utc_now_naive
from app.models.db import (
    ExecutionModel,
    GoalRunLogModel,
    WatchGoalModel,
    get_session_factory,
)
from app.models.schemas import TestExecutionStatus
from app.services import notifications
from app.services.ai.agents.watchdog_agent import WatchdogAgent
from app.services.storage import store

logger = logging.getLogger(__name__)

VALID_GOAL_TYPES = ("watch_plan", "watch_project")
VALID_GOAL_STATUSES = ("active", "paused", "completed", "failed", "cancelled")
MAX_CONSECUTIVE_FAILURES = 5
MAX_BACKOFF_SECONDS = 3600
MAX_PENDING_ALERTS = 20
_DB_EXEC_PAGE_SIZE = 50


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if isinstance(dt, datetime) else None


def _parse_iso(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
        return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo is not None else dt
    except ValueError:
        return None


def _extract_pending_alerts(checkpoint: dict[str, Any]) -> list[dict[str, Any]]:
    """Return normalized list of pending alert delivery entries from a checkpoint."""
    items: list[dict[str, Any]] = []
    raw_list = checkpoint.get("pending_alerts")
    if isinstance(raw_list, list):
        for entry in raw_list:
            if isinstance(entry, dict) and isinstance(entry.get("payload"), dict):
                items.append(dict(entry))
    legacy = checkpoint.get("pending_alert")
    if isinstance(legacy, dict) and isinstance(legacy.get("payload"), dict):
        items.append(dict(legacy))
    return items


def _store_pending_alerts(checkpoint: dict[str, Any], items: list[dict[str, Any]]) -> None:
    checkpoint.pop("pending_alert", None)
    if items:
        checkpoint["pending_alerts"] = items[-MAX_PENDING_ALERTS:]
    else:
        checkpoint.pop("pending_alerts", None)


def _public_checkpoint(raw_cp: Any) -> dict[str, Any]:
    """Return checkpoint dict for read APIs without exposing raw queued webhook payloads."""
    cp = dict(raw_cp or {}) if isinstance(raw_cp, dict) else {}
    pending = _extract_pending_alerts(cp)
    cp.pop("pending_alert", None)
    cp.pop("pending_alerts", None)
    if pending:
        cp["pending_alerts_count"] = len(pending)
        cp["pending_alerts"] = [
            {
                "execution_id": item.get("execution_id"),
                "gate_status": item.get("gate_status"),
                "delivery_id": item.get("delivery_id"),
                "failed_destinations": list(item.get("failed_destinations") or []),
            }
            for item in pending
        ]
    return cp


def serialize_goal(row: WatchGoalModel) -> dict[str, Any]:
    """Serialize a WatchGoalModel without ever exposing ``callback_url_internal``."""
    return {
        "id": row.id,
        "project_id": row.project_id,
        "test_plan_id": row.test_plan_id,
        "name": row.name,
        "goal_type": row.goal_type,
        "status": row.status,
        "interval_seconds": row.interval_seconds,
        "max_runs": row.max_runs,
        "runs_completed": row.runs_completed,
        "consecutive_failures": row.consecutive_failures,
        "cooldown_seconds": row.cooldown_seconds,
        "deterministic_only": bool(row.deterministic_only),
        "callback_host": row.callback_host,
        "has_callback": bool(row.callback_url_internal),
        "checkpoint": _public_checkpoint(row.checkpoint_json),
        "next_run_at": _iso(row.next_run_at),
        "last_run_at": _iso(row.last_run_at),
        "last_error": row.last_error,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def serialize_run_log(row: GoalRunLogModel) -> dict[str, Any]:
    return {
        "id": row.id,
        "goal_id": row.goal_id,
        "execution_id": row.execution_id,
        "status": row.status,
        "gate_status": row.gate_status,
        "summary": dict(row.summary_json) if isinstance(row.summary_json, dict) else None,
        "error": row.error,
        "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at),
    }


def _failed_destinations_from_result(send_res: dict[str, Any]) -> list[str]:
    """Extract per-destination failure keys, compatible with simplified test doubles."""
    if "failed_destinations" in send_res:
        return [str(d) for d in (send_res.get("failed_destinations") or [])]
    attempted = int(send_res.get("attempted") or 0)
    delivered = bool(send_res.get("delivered"))
    if attempted > 0 and not delivered:
        return ["callback"]
    return []


def _require_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}") from exc
    if parsed < minimum or parsed > maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    return parsed


def _bounded_limit(value: Any, *, default: int = 50, maximum: int = 200) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"limit must be an integer between 1 and {maximum}")
    if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
        raise ValueError(f"limit must be an integer between 1 and {maximum}")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"limit must be an integer between 1 and {maximum}") from exc
    return max(1, min(parsed, maximum))


class GoalRuntime:
    """Lightweight asyncio watch loop backed by SQLite ``watch_goals`` & ``goal_run_logs``."""

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_refs: dict[str, int] = {}
        self._admission_lock = asyncio.Lock()
        self._owner_id = f"grt-{os.getpid()}-{uuid.uuid4().hex[:8]}"

    def _prune_locks(self) -> None:
        if len(self._locks) <= 256:
            return
        idle = [gid for gid, lk in self._locks.items() if self._lock_refs.get(gid, 0) == 0 and not lk.locked()]
        for gid in idle[: max(0, len(self._locks) - 128)]:
            self._locks.pop(gid, None)
            self._lock_refs.pop(gid, None)

    def _drop_lock_if_idle(self, goal_id: str) -> None:
        lk = self._locks.get(goal_id)
        if lk is not None and self._lock_refs.get(goal_id, 0) == 0 and not lk.locked():
            self._locks.pop(goal_id, None)
            self._lock_refs.pop(goal_id, None)

    def _lock_for(self, goal_id: str) -> asyncio.Lock:
        lock = self._locks.get(goal_id)
        if lock is None:
            self._prune_locks()
            lock = asyncio.Lock()
            self._locks[goal_id] = lock
        return lock

    @asynccontextmanager
    async def _hold_lock(self, goal_id: str):
        lock = self._lock_for(goal_id)
        self._lock_refs[goal_id] = self._lock_refs.get(goal_id, 0) + 1
        try:
            async with lock:
                yield
        finally:
            remaining = self._lock_refs.get(goal_id, 1) - 1
            if remaining <= 0:
                self._lock_refs.pop(goal_id, None)
            else:
                self._lock_refs[goal_id] = remaining

    async def _require_goal(self, goal_id: str) -> None:
        """Raise before waiting when the goal row is already gone.

        A watch cycle may still hold this goal's lock. Pause and status must not queue behind that
        cycle. An idle lock left after the cycle finishes is dropped here, once nothing is waiting.
        """
        if await self._goal_exists(goal_id):
            return
        self._drop_lock_if_idle(goal_id)
        raise LookupError(f"Watch goal not found: {goal_id}")

    async def _goal_exists(self, goal_id: str) -> bool:
        factory = get_session_factory()
        async with factory() as session:
            existing = await session.scalar(
                select(WatchGoalModel.id).where(WatchGoalModel.id == goal_id)
            )
            return existing is not None

    async def _acquire_lease(self, goal_id: str, now: datetime, lease_token: str) -> bool:
        lease_seconds = max(30, int(getattr(settings, "GOAL_LEASE_SECONDS", 300) or 300))
        lease_until = now + timedelta(seconds=lease_seconds)
        factory = get_session_factory()
        async with factory() as session:
            res = await session.execute(
                update(WatchGoalModel)
                .where(
                    WatchGoalModel.id == goal_id,
                    (WatchGoalModel.lease_until.is_(None))
                    | (WatchGoalModel.lease_until <= now),
                )
                .values(lease_owner=lease_token, lease_until=lease_until)
            )
            await session.commit()
            return int(res.rowcount or 0) == 1

    async def _renew_lease(self, goal_id: str, lease_token: str) -> bool:
        now = utc_now_naive()
        lease_seconds = max(30, int(getattr(settings, "GOAL_LEASE_SECONDS", 300) or 300))
        lease_until = now + timedelta(seconds=lease_seconds)
        factory = get_session_factory()
        async with factory() as session:
            res = await session.execute(
                update(WatchGoalModel)
                .where(
                    WatchGoalModel.id == goal_id,
                    WatchGoalModel.lease_owner == lease_token,
                )
                .values(lease_until=lease_until)
            )
            await session.commit()
            return int(res.rowcount or 0) == 1

    async def _lease_heartbeat(self, goal_id: str, lease_token: str, stop_evt: asyncio.Event) -> None:
        lease_seconds = max(30, int(getattr(settings, "GOAL_LEASE_SECONDS", 300) or 300))
        interval = max(5.0, lease_seconds / 3.0)
        while not stop_evt.is_set():
            try:
                await asyncio.wait_for(stop_evt.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                try:
                    renewed = await self._renew_lease(goal_id, lease_token)
                    if not renewed:
                        logger.warning("Lost lease ownership during watch goal %s execution", goal_id)
                        break
                except Exception as exc:
                    logger.warning("Failed to renew lease for watch goal %s: %s", goal_id, exc)

    async def _release_lease(self, goal_id: str, lease_token: str) -> None:
        factory = get_session_factory()
        try:
            async with factory() as session:
                await session.execute(
                    update(WatchGoalModel)
                    .where(
                        WatchGoalModel.id == goal_id,
                        WatchGoalModel.lease_owner == lease_token,
                    )
                    .values(lease_owner=None, lease_until=None)
                )
                await session.commit()
        except Exception as exc:
            logger.warning("Failed to release lease for watch goal %s: %s", goal_id, exc)

    @staticmethod
    async def _prune_old_run_logs(session, goal_id: str, keep: int = 200) -> None:
        keep_subquery = (
            select(GoalRunLogModel.id)
            .where(GoalRunLogModel.goal_id == goal_id)
            .order_by(GoalRunLogModel.started_at.desc(), GoalRunLogModel.id.desc())
            .limit(keep)
        )
        await session.execute(
            delete(GoalRunLogModel).where(
                GoalRunLogModel.goal_id == goal_id,
                GoalRunLogModel.id.notin_(keep_subquery),
            )
        )

    async def create_goal(
        self,
        *,
        project_id: str,
        name: str,
        goal_type: str = "watch_project",
        test_plan_id: Optional[str] = None,
        interval_seconds: int = 300,
        max_runs: Optional[int] = None,
        cooldown_seconds: int = 1800,
        deterministic_only: bool = True,
        callback_url: Optional[str] = None,
    ) -> dict[str, Any]:
        validate_id(project_id)
        cleaned_name = (name or "").strip()
        if not cleaned_name:
            raise ValueError("Goal name must not be empty")
        if len(cleaned_name) > 200:
            raise ValueError("Goal name must be at most 200 characters")

        gtype = (goal_type or "watch_project").strip()
        if gtype not in VALID_GOAL_TYPES:
            raise ValueError(f"goal_type must be one of {VALID_GOAL_TYPES}")

        plan_id = (test_plan_id or "").strip() or None
        if gtype == "watch_plan" and not plan_id:
            raise ValueError("watch_plan goal requires test_plan_id")
        if plan_id is not None:
            validate_id(plan_id)

        min_interval = max(1, int(settings.GOAL_MIN_INTERVAL_SECONDS))
        interval_val = _require_int(interval_seconds, "interval_seconds", min_interval, 31_536_000)
        max_runs_val: Optional[int] = (
            _require_int(max_runs, "max_runs", 1, 1_000_000) if max_runs is not None else None
        )
        cooldown_val = _require_int(cooldown_seconds, "cooldown_seconds", 0, 31_536_000)

        cb_internal: Optional[str] = None
        cb_host: Optional[str] = None
        if callback_url is not None and str(callback_url).strip():
            cb_internal = await asyncio.to_thread(
                notifications.validate_callback_url,
                str(callback_url).strip(),
                require_whitelist=True,
            )
            cb_host = (urlsplit(cb_internal).hostname or "").strip().lower() or None

        factory = get_session_factory()
        async with self._admission_lock:
            async with factory() as session:
                active_count = await session.scalar(
                    select(func.count()).select_from(WatchGoalModel).where(WatchGoalModel.status == "active")
                )
                if int(active_count or 0) >= int(settings.GOAL_MAX_ACTIVE):
                    raise ValueError(
                        f"Active watch goal limit reached ({settings.GOAL_MAX_ACTIVE}); pause or cancel an existing goal first"
                    )
                now = utc_now_naive()
                row = WatchGoalModel(
                    id=f"goal-{uuid.uuid4().hex[:12]}",
                    project_id=project_id,
                    test_plan_id=plan_id,
                    name=cleaned_name,
                    goal_type=gtype,
                    status="active",
                    interval_seconds=interval_val,
                    max_runs=max_runs_val,
                    runs_completed=0,
                    consecutive_failures=0,
                    cooldown_seconds=cooldown_val,
                    deterministic_only=bool(deterministic_only),
                    callback_url_internal=cb_internal,
                    callback_host=cb_host,
                    checkpoint_json={},
                    next_run_at=now,
                    last_run_at=None,
                    last_error=None,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                await session.commit()
                await session.refresh(row)
                return serialize_goal(row)

    async def list_goals(
        self,
        *,
        project_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if project_id is not None and project_id.strip():
            validate_id(project_id.strip())
        if status is not None and status.strip() and status.strip() not in VALID_GOAL_STATUSES:
            raise ValueError(f"status must be one of {VALID_GOAL_STATUSES}")
        capped_limit = _bounded_limit(limit, default=50, maximum=200)
        factory = get_session_factory()
        async with factory() as session:
            stmt = select(WatchGoalModel).order_by(WatchGoalModel.created_at.desc()).limit(capped_limit)
            if project_id and project_id.strip():
                stmt = stmt.where(WatchGoalModel.project_id == project_id.strip())
            if status and status.strip():
                stmt = stmt.where(WatchGoalModel.status == status.strip())
            rows = (await session.execute(stmt)).scalars().all()
            return [serialize_goal(r) for r in rows]

    async def get_goal(self, goal_id: str) -> Optional[dict[str, Any]]:
        validate_id(goal_id)
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(WatchGoalModel, goal_id)
            return serialize_goal(row) if row is not None else None

    async def list_goal_runs(self, goal_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        validate_id(goal_id)
        capped_limit = _bounded_limit(limit, default=50, maximum=200)
        factory = get_session_factory()
        async with factory() as session:
            goal = await session.get(WatchGoalModel, goal_id)
            if goal is None:
                raise LookupError(f"Watch goal not found: {goal_id}")
            stmt = (
                select(GoalRunLogModel)
                .where(GoalRunLogModel.goal_id == goal_id)
                .order_by(GoalRunLogModel.started_at.desc())
                .limit(capped_limit)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [serialize_run_log(r) for r in rows]

    async def update_status(self, goal_id: str, action: str) -> dict[str, Any]:
        validate_id(goal_id)
        act = (action or "").strip().lower()
        if act not in ("pause", "resume", "cancel"):
            raise ValueError("action must be one of: pause, resume, cancel")

        await self._require_goal(goal_id)

        async with self._hold_lock(goal_id), AsyncExitStack() as stack:
            if act == "resume":
                await stack.enter_async_context(self._admission_lock)
            factory = get_session_factory()
            async with factory() as session:
                row = await session.get(WatchGoalModel, goal_id)
                if row is None:
                    raise LookupError(f"Watch goal not found: {goal_id}")
                now = utc_now_naive()
                if act == "pause":
                    if row.status in ("completed", "cancelled"):
                        raise ValueError(f"Cannot pause a {row.status} watch goal")
                    row.status = "paused"
                    row.next_run_at = None
                elif act == "resume":
                    if row.status in ("completed", "cancelled"):
                        raise ValueError(f"Cannot resume a {row.status} watch goal")
                    if row.status != "active":
                        active_count = await session.scalar(
                            select(func.count()).select_from(WatchGoalModel).where(WatchGoalModel.status == "active")
                        )
                        if int(active_count or 0) >= int(settings.GOAL_MAX_ACTIVE):
                            raise ValueError(f"Active watch goal limit reached ({settings.GOAL_MAX_ACTIVE})")
                    row.status = "active"
                    row.consecutive_failures = 0
                    row.last_error = None
                    row.next_run_at = now
                elif act == "cancel":
                    row.status = "cancelled"
                    row.next_run_at = None
                row.updated_at = now
                await session.commit()
                await session.refresh(row)
                serialized = serialize_goal(row)
        if act == "cancel":
            self._drop_lock_if_idle(goal_id)
        return serialized

    async def _find_latest_completed_execution_id(
        self,
        project_id: str,
        test_plan_id: Optional[str],
    ) -> Optional[str]:
        """Return the newest COMPLETED execution ID across both memory cache and SQLite."""
        candidates_by_id: dict[str, datetime] = {}
        for exe in store.executions.values():
            if exe.project_id != project_id:
                continue
            if test_plan_id and exe.test_plan_id != test_plan_id:
                continue
            status_val = exe.status.value if hasattr(exe.status, "value") else str(exe.status)
            if status_val != TestExecutionStatus.COMPLETED.value:
                continue
            if not exe.summary or not getattr(exe.summary, "total_requests", 0):
                continue
            ts = exe.end_time or exe.start_time or datetime.min
            if isinstance(ts, datetime) and ts.tzinfo is not None:
                ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
            candidates_by_id[exe.id] = ts

        factory = get_session_factory()
        async with factory() as session:
            base_stmt = (
                select(ExecutionModel)
                .where(
                    ExecutionModel.project_id == project_id,
                    ExecutionModel.status == TestExecutionStatus.COMPLETED.value,
                    ExecutionModel.summary_data.is_not(None),
                )
                .order_by(ExecutionModel.end_time.desc(), ExecutionModel.created_at.desc(), ExecutionModel.id.desc())
            )
            if test_plan_id:
                base_stmt = base_stmt.where(ExecutionModel.test_plan_id == test_plan_id)

            offset = 0
            while True:
                rows = (
                    await session.execute(base_stmt.offset(offset).limit(_DB_EXEC_PAGE_SIZE))
                ).scalars().all()
                if not rows:
                    break
                found_usable = False
                for row in rows:
                    sdata = row.summary_data
                    if isinstance(sdata, dict) and int(sdata.get("total_requests") or 0) > 0:
                        ts = row.end_time or row.start_time or row.created_at or datetime.min
                        if isinstance(ts, datetime) and ts.tzinfo is not None:
                            ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
                        prev = candidates_by_id.get(row.id)
                        if prev is None or ts > prev:
                            candidates_by_id[row.id] = ts
                        found_usable = True
                        break
                if found_usable or len(rows) < _DB_EXEC_PAGE_SIZE:
                    break
                offset += _DB_EXEC_PAGE_SIZE

        if not candidates_by_id:
            return None
        ordered = sorted(candidates_by_id.items(), key=lambda item: (item[1], item[0]), reverse=True)
        return ordered[0][0]

    async def _drain_pending_alerts(
        self,
        *,
        goal_id: str,
        goal_callback: Optional[str],
        checkpoint: dict[str, Any],
    ) -> dict[str, Any]:
        """Retry queued undelivered alerts in FIFO order, reusing delivery_id & retrying only failed destinations."""
        pending = _extract_pending_alerts(checkpoint)
        if not pending:
            return {
                "attempted": 0,
                "delivered_count": 0,
                "remaining_count": 0,
                "last_execution_id": None,
                "last_gate_status": None,
            }

        remaining: list[dict[str, Any]] = []
        delivered_count = 0
        last_exec_id: Optional[str] = None
        last_gate: Optional[str] = None

        for idx, item in enumerate(pending):
            payload = item.get("payload")
            if not isinstance(payload, dict):
                continue
            item_exec_id = item.get("execution_id")
            item_gate = item.get("gate_status")
            delivery_id = item.get("delivery_id") or uuid.uuid4().hex
            only_dests = item.get("failed_destinations")
            dest_filter = [str(d) for d in only_dests] if isinstance(only_dests, list) and only_dests else None

            send_res = await notifications.send_goal_event(
                "goal.alert",
                payload,
                callback_url=goal_callback,
                subject_id=goal_id,
                delivery_id=delivery_id,
                only_destinations=dest_filter,
            )
            attempted = int(send_res.get("attempted") or 0)
            failed_dests = _failed_destinations_from_result(send_res)
            last_exec_id = item_exec_id or last_exec_id
            last_gate = item_gate or last_gate

            if attempted == 0 or not failed_dests:
                if attempted > 0:
                    delivered_count += 1
                    now_done = utc_now_naive()
                    # Order retried alerts against delivered alerts (alert_seq), not last_seen_execution_id.
                    existing_alerted = checkpoint.get("last_alerted_execution_id")
                    item_seq = item.get("alert_seq")
                    last_seq = checkpoint.get("last_alert_seq")
                    if isinstance(item_seq, int) and isinstance(last_seq, int):
                        should_advance = item_seq >= last_seq
                    elif isinstance(item_seq, int) and last_seq is None:
                        should_advance = True
                    else:
                        should_advance = (
                            not existing_alerted
                            or existing_alerted == item_exec_id
                            or item_exec_id == checkpoint.get("last_seen_execution_id")
                        )
                    if item_exec_id and should_advance:
                        checkpoint["last_alerted_execution_id"] = item_exec_id
                        checkpoint["last_alert_at"] = now_done.isoformat()
                        if isinstance(item_seq, int):
                            checkpoint["last_alert_seq"] = item_seq
                        if item.get("fingerprint"):
                            checkpoint["last_alert_fingerprint"] = item["fingerprint"]
            else:
                remaining.append(
                    {
                        "execution_id": item_exec_id,
                        "gate_status": item_gate,
                        "delivery_id": send_res.get("delivery_id") or delivery_id,
                        "failed_destinations": failed_dests,
                        "fingerprint": item.get("fingerprint"),
                        "alert_seq": item.get("alert_seq"),
                        "payload": payload,
                    }
                )
                # Stop draining after the first failed alert so an unavailable receiver
                # does not stall other goals in the sequential scheduler loop.
                remaining.extend(pending[idx + 1 :])
                break

        _store_pending_alerts(checkpoint, remaining)
        return {
            "attempted": len(pending),
            "delivered_count": delivered_count,
            "remaining_count": len(remaining),
            "last_execution_id": last_exec_id,
            "last_gate_status": last_gate,
        }

    async def run_goal_once(self, goal_id: str, *, force: bool = False) -> dict[str, Any]:
        """Execute one strictly read-only watch cycle for ``goal_id``."""
        validate_id(goal_id)
        await self._require_goal(goal_id)
        async with self._hold_lock(goal_id):
            factory = get_session_factory()
            now = utc_now_naive()
            lease_token = f"{self._owner_id}:{uuid.uuid4().hex[:8]}"
            lease_acquired = await self._acquire_lease(goal_id, now, lease_token)
            if not lease_acquired:
                async with factory() as session:
                    goal = await session.get(WatchGoalModel, goal_id)
                    if goal is None:
                        raise LookupError(f"Watch goal not found: {goal_id}")
                    return {"goal": serialize_goal(goal), "run": None, "skipped": True, "reason": "lease_held"}
            hb_stop = asyncio.Event()
            hb_task = asyncio.create_task(self._lease_heartbeat(goal_id, lease_token, hb_stop))
            try:
                return await self._run_goal_once_leased(goal_id, now=now, lease_token=lease_token, force=force)
            finally:
                with anyio.CancelScope(shield=True):
                    hb_stop.set()
                    hb_task.cancel()
                    await asyncio.gather(hb_task, return_exceptions=True)
                    await self._release_lease(goal_id, lease_token)

    async def _run_goal_once_leased(
        self, goal_id: str, *, now: datetime, lease_token: str, force: bool = False
    ) -> dict[str, Any]:
            factory = get_session_factory()
            run_id = f"grun-{uuid.uuid4().hex[:12]}"

            async with factory() as session:
                goal = await session.get(WatchGoalModel, goal_id)
                if goal is None:
                    raise LookupError(f"Watch goal not found: {goal_id}")
                checkpoint = dict(goal.checkpoint_json or {})
                initial_pending = _extract_pending_alerts(checkpoint)

                if goal.status == "completed":
                    if not initial_pending:
                        if force:
                            raise ValueError("Cannot run a completed watch goal")
                        return {"goal": serialize_goal(goal), "run": None, "skipped": True}
                    # Completed goal still has undelivered alerts: allow drain-only cycle.
                elif goal.status == "cancelled":
                    if force:
                        raise ValueError("Cannot run a cancelled watch goal")
                    return {"goal": serialize_goal(goal), "run": None, "skipped": True}
                elif not force and goal.status != "active":
                    return {"goal": serialize_goal(goal), "run": None, "skipped": True}

                goal_status_snapshot = goal.status
                goal_project_id = goal.project_id
                goal_plan_id = goal.test_plan_id
                goal_name = goal.name
                goal_interval = int(goal.interval_seconds)
                goal_cooldown = int(goal.cooldown_seconds)
                goal_deterministic = bool(goal.deterministic_only)
                goal_callback = goal.callback_url_internal

                has_pending_alerts = bool(initial_pending)
                last_seen_snapshot = checkpoint.get("last_seen_execution_id")

            # Fast-path noop watermark check outside the first session so nested BEGIN IMMEDIATE never self-locks.
            if not force and goal_status_snapshot != "completed" and not has_pending_alerts:
                latest_preview = await self._find_latest_completed_execution_id(goal_project_id, goal_plan_id)
                if not latest_preview or latest_preview == last_seen_snapshot:
                    finished = utc_now_naive()
                    reason = "no_completed_execution" if not latest_preview else "no_new_completed_execution"
                    async with factory() as session:
                        goal = await session.get(WatchGoalModel, goal_id)
                        if goal is not None and goal.lease_owner == lease_token:
                            goal.last_run_at = finished
                            if goal.status == "active":
                                goal.next_run_at = finished + timedelta(seconds=goal_interval)
                            goal.updated_at = finished
                            await session.commit()
                            await session.refresh(goal)
                        return {
                            "goal": serialize_goal(goal) if goal is not None else None,
                            "run": {
                                "id": None,
                                "goal_id": goal_id,
                                "execution_id": latest_preview,
                                "status": "noop",
                                "gate_status": checkpoint.get("last_gate_status"),
                                "summary": {"reason": reason},
                                "error": None,
                                "started_at": now.isoformat(),
                                "finished_at": finished.isoformat(),
                            },
                        }

            # Persist running log before doing any work so crashes are recoverable.
            async with factory() as session:
                run_log = GoalRunLogModel(
                    id=run_id,
                    goal_id=goal_id,
                    execution_id=None,
                    status="running",
                    gate_status=None,
                    summary_json=None,
                    error=None,
                    started_at=now,
                    finished_at=None,
                )
                session.add(run_log)
                await session.commit()

            try:
                # 1. Drain any previously queued undelivered alerts first (preserves E1 even if E2 arrives
                #    and also drains alerts for completed goals without running new investigations).
                drain_res = await self._drain_pending_alerts(
                    goal_id=goal_id,
                    goal_callback=goal_callback,
                    checkpoint=checkpoint,
                )

                if goal_status_snapshot == "completed":
                    finished = utc_now_naive()
                    still_pending = drain_res["remaining_count"] > 0
                    async with factory() as session:
                        goal = await session.get(WatchGoalModel, goal_id)
                        run_log = await session.get(GoalRunLogModel, run_id)
                        if goal is None or goal.lease_owner != lease_token:
                            logger.warning("Aborting stale-owner completed-drain commit for watch goal %s", goal_id)
                            if run_log is not None:
                                run_log.status = "interrupted"
                                run_log.error = "Lease ownership lost before cycle commit"
                                run_log.finished_at = finished
                                await session.commit()
                            return {
                                "goal": serialize_goal(goal) if goal is not None else None,
                                "run": None,
                                "skipped": True,
                                "reason": "lease_lost",
                            }
                        if run_log is not None:
                            run_log.execution_id = drain_res["last_execution_id"]
                            run_log.status = "alert_pending" if still_pending else "alerted"
                            run_log.gate_status = drain_res["last_gate_status"] or checkpoint.get("last_gate_status")
                            run_log.summary_json = {
                                "alert_retry": True,
                                "alert_delivered": drain_res["delivered_count"] > 0 and not still_pending,
                                "alert_pending": still_pending,
                                "pending_remaining": drain_res["remaining_count"],
                            }
                            run_log.finished_at = finished
                        if goal is not None:
                            goal.checkpoint_json = checkpoint
                            goal.last_run_at = finished
                            goal.next_run_at = (
                                finished + timedelta(seconds=goal_interval) if still_pending else None
                            )
                            goal.updated_at = finished
                        await self._prune_old_run_logs(session, goal_id)
                        await session.commit()
                        if goal is not None:
                            await session.refresh(goal)
                        if run_log is not None:
                            await session.refresh(run_log)
                        return {
                            "goal": serialize_goal(goal) if goal is not None else None,
                            "run": serialize_run_log(run_log) if run_log is not None else None,
                        }

                latest_exec_id = await self._find_latest_completed_execution_id(goal_project_id, goal_plan_id)
                last_seen = checkpoint.get("last_seen_execution_id")

                if not latest_exec_id or (not force and latest_exec_id == last_seen):
                    finished = utc_now_naive()
                    if drain_res["attempted"] > 0:
                        still_pending = drain_res["remaining_count"] > 0
                        run_status = "alert_pending" if still_pending else "alerted"
                        summary_payload = {
                            "alert_retry": True,
                            "alert_delivered": drain_res["delivered_count"] > 0 and not still_pending,
                            "alert_pending": still_pending,
                            "pending_remaining": drain_res["remaining_count"],
                        }
                        exec_ref = drain_res["last_execution_id"] or latest_exec_id
                        gate_ref = drain_res["last_gate_status"] or checkpoint.get("last_gate_status")
                    else:
                        reason = "no_completed_execution" if not latest_exec_id else "no_new_completed_execution"
                        run_status = "noop"
                        summary_payload = {"reason": reason}
                        exec_ref = latest_exec_id
                        gate_ref = checkpoint.get("last_gate_status")

                    async with factory() as session:
                        goal = await session.get(WatchGoalModel, goal_id)
                        run_log = await session.get(GoalRunLogModel, run_id)
                        if goal is None or goal.lease_owner != lease_token:
                            logger.warning("Aborting stale-owner drain/noop commit for watch goal %s", goal_id)
                            if run_log is not None:
                                run_log.status = "interrupted"
                                run_log.error = "Lease ownership lost before cycle commit"
                                run_log.finished_at = finished
                                await session.commit()
                            return {
                                "goal": serialize_goal(goal) if goal is not None else None,
                                "run": None,
                                "skipped": True,
                                "reason": "lease_lost",
                            }
                        if run_log is not None:
                            run_log.execution_id = exec_ref
                            run_log.status = run_status
                            run_log.gate_status = gate_ref
                            run_log.summary_json = summary_payload
                            run_log.finished_at = finished
                        if goal is not None:
                            goal.checkpoint_json = checkpoint
                            goal.last_run_at = finished
                            if goal.status == "active":
                                goal.next_run_at = finished + timedelta(seconds=goal_interval)
                            goal.updated_at = finished
                        await self._prune_old_run_logs(session, goal_id)
                        await session.commit()
                        if goal is not None:
                            await session.refresh(goal)
                        if run_log is not None:
                            await session.refresh(run_log)
                        return {
                            "goal": serialize_goal(goal) if goal is not None else None,
                            "run": serialize_run_log(run_log) if run_log is not None else None,
                        }

                # Strictly read-only regression triage via WatchdogAgent (never triggers load tests).
                report = await WatchdogAgent().investigate(
                    latest_exec_id,
                    deterministic_only=goal_deterministic,
                    persist_hypotheses=True,
                )
                finished = utc_now_naive()

                prev_gate_status = checkpoint.get("last_gate_status")
                checkpoint["last_seen_execution_id"] = latest_exec_id
                checkpoint["last_gate_status"] = report.gate_status

                is_regression = report.gate_status in ("fail", "error")
                became_recovered = prev_gate_status in ("fail", "error") and report.gate_status == "pass"
                regression_fp: Optional[str] = None
                if is_regression:
                    fp_items = sorted(
                        {
                            (
                                str(f.get("kind") or ""),
                                str(f.get("metric") or ""),
                                str(f.get("label") or f.get("transaction") or ""),
                                tuple(
                                    sorted(
                                        str(ml).strip()
                                        for ml in (f.get("matched_labels") or [])
                                        if str(ml).strip()
                                    )
                                ),
                            )
                            for f in (report.regression_findings or [])
                            if isinstance(f, dict)
                        }
                    )
                    fp_source = fp_items or sorted(str(r) for r in (report.gate_reasons or []))
                    regression_fp = hashlib.sha256(
                        json.dumps([report.gate_status, fp_source], ensure_ascii=False).encode("utf-8")
                    ).hexdigest()[:16]
                last_alerted_exec = checkpoint.get("last_alerted_execution_id")
                last_alert_fp = checkpoint.get("last_alert_fingerprint")
                last_alert_dt = _parse_iso(checkpoint.get("last_alert_at"))
                outside_cooldown = (
                    last_alert_dt is None
                    or (finished - last_alert_dt).total_seconds() >= goal_cooldown
                )
                fingerprint_changed = bool(
                    regression_fp and last_alert_fp and regression_fp != last_alert_fp
                )
                should_alert = is_regression and (
                    (latest_exec_id != last_alerted_exec and (outside_cooldown or fingerprint_changed))
                    or (latest_exec_id == last_alerted_exec and outside_cooldown)
                )

                alert_delivered = False
                alert_pending = False
                cycle_accounted = False
                became_completed = False
                completed_runs = 0
                max_runs_limit: Optional[int] = None
                if should_alert:
                    alert_payload = {
                        "goal_id": goal_id,
                        "goal_name": goal_name,
                        "project_id": goal_project_id,
                        "test_plan_id": goal_plan_id,
                        "execution_id": latest_exec_id,
                        "gate_status": report.gate_status,
                        "gate_reasons": list(report.gate_reasons or [])[:5],
                        "summary_metrics": dict(report.summary_metrics or {}),
                        "regression_findings": list(report.regression_findings or [])[:5],
                        "suspect_commits": list(report.suspect_commits or [])[:3],
                        "recommended_verification": report.recommended_verification,
                        "narrative": notifications._clip(report.narrative or "", notifications.CONCLUSION_LIMIT),
                    }
                    delivery_id = uuid.uuid4().hex
                    alert_seq = int(checkpoint.get("alert_seq") or 0) + 1
                    checkpoint["alert_seq"] = alert_seq

                    # Outbox pattern: persist the delivery_id + payload in SQLite BEFORE external delivery
                    # so a crash mid-delivery retries with the exact same delivery_id (idempotent receivers).
                    outbox_entry = {
                        "execution_id": latest_exec_id,
                        "gate_status": report.gate_status,
                        "delivery_id": delivery_id,
                        "failed_destinations": [],
                        "fingerprint": regression_fp,
                        "alert_seq": alert_seq,
                        "payload": alert_payload,
                    }
                    pending_list = _extract_pending_alerts(checkpoint)
                    pending_list.append(outbox_entry)
                    _store_pending_alerts(checkpoint, pending_list)
                    async with factory() as outbox_session:
                        outbox_goal = await outbox_session.get(WatchGoalModel, goal_id)
                        if outbox_goal is None or outbox_goal.lease_owner != lease_token:
                            logger.warning("Aborting stale-owner alert outbox write for watch goal %s", goal_id)
                            stale_log = await outbox_session.get(GoalRunLogModel, run_id)
                            if stale_log is not None:
                                stale_log.status = "interrupted"
                                stale_log.error = "Lease ownership lost before alert outbox commit"
                                stale_log.finished_at = finished
                                await outbox_session.commit()
                            return {
                                "goal": serialize_goal(outbox_goal) if outbox_goal is not None else None,
                                "run": None,
                                "skipped": True,
                                "reason": "lease_lost",
                            }
                        # Commit watermark + outbox alert + runs_completed accounting atomically so a
                        # mid-delivery crash never loses cycle accounting or exceeds max_runs on restart.
                        outbox_goal.runs_completed = int(outbox_goal.runs_completed or 0) + 1
                        completed_runs = outbox_goal.runs_completed
                        max_runs_limit = outbox_goal.max_runs
                        outbox_goal.consecutive_failures = 0
                        outbox_goal.last_error = None
                        outbox_goal.checkpoint_json = dict(checkpoint)
                        outbox_goal.last_run_at = finished
                        outbox_goal.updated_at = finished
                        if outbox_goal.max_runs is not None and outbox_goal.runs_completed >= int(outbox_goal.max_runs):
                            if outbox_goal.status != "completed":
                                became_completed = True
                            outbox_goal.status = "completed"
                            outbox_goal.next_run_at = finished + timedelta(seconds=goal_interval)
                        elif outbox_goal.status == "active":
                            outbox_goal.next_run_at = finished + timedelta(seconds=goal_interval)
                        await outbox_session.commit()
                        cycle_accounted = True

                    send_res = await notifications.send_goal_event(
                        "goal.alert",
                        alert_payload,
                        callback_url=goal_callback,
                        subject_id=goal_id,
                        delivery_id=delivery_id,
                    )
                    attempted = int(send_res.get("attempted") or 0)
                    failed_dests = _failed_destinations_from_result(send_res)
                    alert_delivered = attempted > 0 and len(failed_dests) == 0

                    current_pending = _extract_pending_alerts(checkpoint)
                    if alert_delivered or attempted == 0:
                        current_pending = [item for item in current_pending if item.get("delivery_id") != delivery_id]
                        _store_pending_alerts(checkpoint, current_pending)
                        checkpoint["last_alerted_execution_id"] = latest_exec_id
                        checkpoint["last_alert_at"] = finished.isoformat()
                        checkpoint["last_alert_seq"] = alert_seq
                        if regression_fp:
                            checkpoint["last_alert_fingerprint"] = regression_fp
                    else:
                        alert_pending = True
                        resolved_did = send_res.get("delivery_id") or delivery_id
                        updated_pending = []
                        for item in current_pending:
                            if item.get("delivery_id") == delivery_id:
                                item = dict(item)
                                item["delivery_id"] = resolved_did
                                item["failed_destinations"] = failed_dests
                            updated_pending.append(item)
                        _store_pending_alerts(checkpoint, updated_pending)

                has_any_pending = bool(_extract_pending_alerts(checkpoint))
                if should_alert:
                    run_status = "alert_pending" if alert_pending else "alerted"
                else:
                    run_status = "ok"
                run_summary = {
                    "gate_status": report.gate_status,
                    "gate_reasons": list(report.gate_reasons or [])[:5],
                    "regression_count": len(report.regression_findings or []),
                    "suspect_commit_count": len(report.suspect_commits or []),
                    "alert_triggered": should_alert,
                    "alert_delivered": alert_delivered,
                    "alert_pending": alert_pending,
                    "cooldown_suppressed": bool(is_regression and not should_alert),
                    "recovered": became_recovered,
                }

                async with factory() as session:
                    goal = await session.get(WatchGoalModel, goal_id)
                    run_log = await session.get(GoalRunLogModel, run_id)
                    if goal is None or goal.lease_owner != lease_token:
                        logger.warning("Aborting stale-owner final commit for watch goal %s", goal_id)
                        if run_log is not None:
                            run_log.status = "interrupted"
                            run_log.error = "Lease ownership lost before cycle commit"
                            run_log.finished_at = finished
                            await session.commit()
                        return {
                            "goal": serialize_goal(goal) if goal is not None else None,
                            "run": None,
                            "skipped": True,
                            "reason": "lease_lost",
                        }
                    if run_log is not None:
                        run_log.execution_id = latest_exec_id
                        run_log.status = run_status
                        run_log.gate_status = report.gate_status
                        run_log.summary_json = run_summary
                        run_log.finished_at = finished
                    if goal is not None:
                        if not cycle_accounted:
                            goal.runs_completed = int(goal.runs_completed or 0) + 1
                        completed_runs = int(goal.runs_completed or 0)
                        max_runs_limit = goal.max_runs
                        goal.consecutive_failures = 0
                        goal.last_error = None
                        goal.checkpoint_json = checkpoint
                        goal.last_run_at = finished
                        goal.updated_at = finished
                        if goal.max_runs is not None and goal.runs_completed >= int(goal.max_runs):
                            if goal.status != "completed":
                                became_completed = True
                            goal.status = "completed"
                            # Keep scheduled until queued pending alerts finish draining.
                            goal.next_run_at = (
                                finished + timedelta(seconds=goal_interval) if has_any_pending else None
                            )
                        elif goal.status == "active":
                            goal.next_run_at = finished + timedelta(seconds=goal_interval)
                    await self._prune_old_run_logs(session, goal_id)
                    await session.commit()
                    if goal is not None:
                        await session.refresh(goal)
                    if run_log is not None:
                        await session.refresh(run_log)
                    serialized_goal = serialize_goal(goal) if goal is not None else None
                    serialized_run = serialize_run_log(run_log) if run_log is not None else None

                if became_recovered:
                    try:
                        await notifications.send_goal_event(
                            "goal.recovered",
                            {
                                "goal_id": goal_id,
                                "goal_name": goal_name,
                                "project_id": goal_project_id,
                                "test_plan_id": goal_plan_id,
                                "execution_id": latest_exec_id,
                                "previous_gate_status": prev_gate_status,
                                "gate_status": report.gate_status,
                                "summary_metrics": dict(report.summary_metrics or {}),
                                "narrative": notifications._clip(report.narrative or "", notifications.CONCLUSION_LIMIT),
                            },
                            callback_url=goal_callback,
                            subject_id=goal_id,
                        )
                    except Exception as notify_exc:
                        logger.warning("Failed to send goal.recovered notification for %s: %s", goal_id, notify_exc)

                if became_completed:
                    try:
                        await notifications.send_goal_event(
                            "goal.completed",
                            {
                                "goal_id": goal_id,
                                "goal_name": goal_name,
                                "project_id": goal_project_id,
                                "test_plan_id": goal_plan_id,
                                "execution_id": latest_exec_id,
                                "runs_completed": completed_runs,
                                "max_runs": max_runs_limit,
                                "status": "completed",
                            },
                            callback_url=goal_callback,
                            subject_id=goal_id,
                        )
                    except Exception as notify_exc:
                        logger.warning("Failed to send goal.completed notification for %s: %s", goal_id, notify_exc)
                return {
                    "goal": serialized_goal,
                    "run": serialized_run,
                }

            except asyncio.CancelledError:
                finished = utc_now_naive()
                async def _mark_cancelled():
                    async with factory() as cancel_session:
                        cancel_log = await cancel_session.get(GoalRunLogModel, run_id)
                        if cancel_log is not None and cancel_log.status == "running":
                            cancel_log.status = "interrupted"
                            cancel_log.error = "Watch cycle cancelled"
                            cancel_log.finished_at = finished
                            await cancel_session.commit()
                try:
                    with anyio.CancelScope(shield=True):
                        await asyncio.shield(_mark_cancelled())
                except Exception:
                    logger.debug("Could not finalize cancelled run log %s", run_id, exc_info=True)
                raise

            except Exception as exc:
                finished = utc_now_naive()
                safe_err = notifications.safe_error(str(exc)) or type(exc).__name__
                logger.warning("Watch goal %s cycle failed: %s", goal_id, safe_err)
                became_auto_paused = False
                failures = 0
                async with factory() as session:
                    goal = await session.get(WatchGoalModel, goal_id)
                    run_log = await session.get(GoalRunLogModel, run_id)
                    if run_log is not None:
                        run_log.status = "failed"
                        run_log.error = safe_err
                        run_log.finished_at = finished
                    if goal is not None and goal.lease_owner == lease_token:
                        goal.last_error = safe_err
                        goal.last_run_at = finished
                        goal.updated_at = finished
                        if goal.status == "completed":
                            # Never transition a completed goal to paused on drain errors.
                            backoff = min(goal_interval * 2, MAX_BACKOFF_SECONDS)
                            goal.next_run_at = (
                                finished + timedelta(seconds=backoff)
                                if _extract_pending_alerts(dict(goal.checkpoint_json or {}))
                                else None
                            )
                        else:
                            failures = int(goal.consecutive_failures or 0) + 1
                            goal.consecutive_failures = failures
                            if failures >= MAX_CONSECUTIVE_FAILURES:
                                if goal.status != "paused":
                                    became_auto_paused = True
                                goal.status = "paused"
                                goal.next_run_at = None
                            elif goal.status == "active":
                                backoff = min(goal_interval * (2 ** min(failures, 4)), MAX_BACKOFF_SECONDS)
                                goal.next_run_at = finished + timedelta(seconds=backoff)
                    await self._prune_old_run_logs(session, goal_id)
                    await session.commit()
                    if goal is not None:
                        await session.refresh(goal)
                    if run_log is not None:
                        await session.refresh(run_log)
                    serialized_goal = serialize_goal(goal) if goal is not None else None
                    serialized_run = serialize_run_log(run_log) if run_log is not None else None

                if became_auto_paused:
                    try:
                        await notifications.send_goal_event(
                            "goal.failed",
                            {
                                "goal_id": goal_id,
                                "goal_name": goal_name,
                                "project_id": goal_project_id,
                                "test_plan_id": goal_plan_id,
                                "consecutive_failures": failures,
                                "status": "paused",
                                "error": safe_err,
                            },
                            callback_url=goal_callback,
                            subject_id=goal_id,
                        )
                    except Exception as notify_exc:
                        logger.warning("Failed to send goal.failed notification for goal %s: %s", goal_id, notify_exc)
                return {
                    "goal": serialized_goal,
                    "run": serialized_run,
                }

    async def recover_interrupted(self) -> dict[str, int]:
        """Mark leftover ``running`` logs as ``interrupted`` after restart and keep checkpoints intact."""
        now = utc_now_naive()
        factory = get_session_factory()
        async with factory() as session:
            result = await session.execute(
                update(GoalRunLogModel)
                .where(GoalRunLogModel.status == "running")
                .values(
                    status="interrupted",
                    error="Interrupted by process restart",
                    finished_at=now,
                )
            )
            interrupted_count = int(result.rowcount or 0)

            active_goals = (
                await session.execute(
                    select(WatchGoalModel).where(WatchGoalModel.status == "active")
                )
            ).scalars().all()
            for goal in active_goals:
                if goal.next_run_at is None:
                    goal.next_run_at = now
                    goal.updated_at = now

            # Also ensure completed goals with undelivered pending alerts remain scheduled to drain.
            completed_goals = (
                await session.execute(
                    select(WatchGoalModel).where(WatchGoalModel.status == "completed")
                )
            ).scalars().all()
            for goal in completed_goals:
                if _extract_pending_alerts(dict(goal.checkpoint_json or {})) and goal.next_run_at is None:
                    goal.next_run_at = now
                    goal.updated_at = now

            await session.execute(
                update(WatchGoalModel)
                .where(
                    (WatchGoalModel.lease_until <= now)
                    | (WatchGoalModel.lease_owner == self._owner_id)
                    | (WatchGoalModel.lease_owner.like(f"{self._owner_id}:%"))
                )
                .values(lease_owner=None, lease_until=None)
            )
            await session.commit()
            if interrupted_count:
                logger.info(
                    "GoalRuntime recovered %d interrupted run(s); %d active goal(s) ready to resume",
                    interrupted_count,
                    len(active_goals),
                )
            return {
                "interrupted_runs": interrupted_count,
                "active_goals": len(active_goals),
            }

    async def tick_once(self) -> int:
        """Process all due active goals (plus completed goals still draining pending alerts)."""
        now = utc_now_naive()
        factory = get_session_factory()
        async with factory() as session:
            stmt = (
                select(WatchGoalModel)
                .where(
                    WatchGoalModel.status.in_(("active", "completed")),
                    (WatchGoalModel.next_run_at.is_(None)) | (WatchGoalModel.next_run_at <= now),
                )
                .order_by(WatchGoalModel.next_run_at.asc())
            )
            rows = (await session.execute(stmt)).scalars().all()
            due_ids = [
                row.id
                for row in rows
                if row.status == "active" or bool(_extract_pending_alerts(dict(row.checkpoint_json or {})))
            ]

        if not due_ids:
            return 0
        max_conc = max(1, int(getattr(settings, "GOAL_MAX_CONCURRENCY", 4) or 4))
        sem = asyncio.Semaphore(max_conc)

        async def _run_one(gid: str) -> int:
            async with sem:
                try:
                    await self.run_goal_once(gid, force=False)
                    return 1
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    logger.warning("GoalRuntime tick skipped %s: %s", gid, notifications.safe_error(str(err)))
                    return 0

        results = await asyncio.gather(*(_run_one(gid) for gid in due_ids))
        return sum(results)

    async def _loop(self) -> None:
        stop_event = self._stop_event
        assert stop_event is not None
        while not stop_event.is_set():
            try:
                await self.tick_once()
            except asyncio.CancelledError:
                break
            except Exception as err:
                logger.warning("GoalRuntime loop error: %s", notifications.safe_error(str(err)))
            tick_s = max(1, int(settings.GOAL_TICK_SECONDS))
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=tick_s)
            except asyncio.TimeoutError:
                continue

    def start(self) -> None:
        if not settings.GOAL_RUNTIME_ENABLED:
            logger.info("GoalRuntime is disabled via GOAL_RUNTIME_ENABLED=false")
            return
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="goal-runtime")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._stop_event = None


goal_runtime = GoalRuntime()
