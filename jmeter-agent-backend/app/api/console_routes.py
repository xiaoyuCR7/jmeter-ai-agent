"""Strictly read-only, sanitized aggregation endpoints for the optional Evidence & Approval Console.

Every response strips host absolute paths, internal webhook URLs, and raw secrets.
Write operations are never exposed here; approval decisions go through the dedicated
privileged ``POST /api/v1/approvals/{ticket_id}/decide`` endpoint.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query

from app.core.config import settings
from app.services import im_channels, pr_reporter, requirements as requirements_service
import asyncio
from app.services.ai.memory import experience as experience_store
from app.services.ai.memory.fact_ledger import fact_ledger
from app.services.ai.memory.hypothesis_ledger import hypothesis_ledger
from app.services.confirmations import confirmations
from app.services.db_store import db_store
from app.services.goal_runtime import goal_runtime
from app.services.notifications import _key_metrics, safe_error
from app.services.storage import store

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/console", tags=["console"])

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _sanitize_text(text: Any, *, limit: int = 300) -> str:
    if not text:
        return ""
    return im_channels.sanitize_im_text(str(text), limit=limit)


def _compact_summary(summary_obj: Any) -> Optional[dict[str, Any]]:
    if summary_obj is None:
        return None
    raw = summary_obj.model_dump() if hasattr(summary_obj, "model_dump") else (
        dict(summary_obj) if isinstance(summary_obj, dict) else None
    )
    if not raw:
        return None
    return _key_metrics(raw)


def _derive_gate_status(status_val: str, req_verdict: Optional[dict[str, Any]]) -> str:
    """Return gate status without falsely marking unchecked runs as passing."""
    if isinstance(req_verdict, dict) and req_verdict.get("verdict") in ("pass", "fail", "incomplete"):
        return str(req_verdict["verdict"])
    if status_val == "failed":
        return "fail"
    if status_val == "completed":
        return "unevaluated"
    return status_val or "unknown"


def _project_requirements_verdict(
    raw_verdict: Any,
    *,
    evaluation_source: str,
) -> Optional[dict[str, Any]]:
    """Dedicated sanitized projection of requirements evaluation (strips verbatim source clauses)."""
    if raw_verdict is None:
        return None
    data = raw_verdict.model_dump() if hasattr(raw_verdict, "model_dump") else (
        dict(raw_verdict) if isinstance(raw_verdict, dict) else None
    )
    if not data:
        return None
    items_out: list[dict[str, Any]] = []
    for it in (data.get("items") or [])[:50]:
        it_dict = it.model_dump() if hasattr(it, "model_dump") else (dict(it) if isinstance(it, dict) else {})
        if not it_dict:
            continue
        status_val = it_dict.get("status")
        threshold = it_dict.get("threshold")
        if threshold is None and "expected" in it_dict:
            threshold = it_dict.get("expected")
        passed = it_dict.get("passed")
        if passed is None and status_val is not None:
            passed = status_val == "pass"
        gap_percent = it_dict.get("gap_percent")
        if gap_percent is None and "gap_pct" in it_dict:
            gap_percent = it_dict.get("gap_pct")
        items_out.append(
            {
                "id": it_dict.get("id") or it_dict.get("requirement_id"),
                "metric": it_dict.get("metric"),
                "operator": it_dict.get("operator"),
                "threshold": threshold,
                "actual": it_dict.get("actual"),
                "passed": passed,
                "status": status_val,
                "gap_percent": gap_percent,
            }
        )
    return {
        "verdict": data.get("verdict"),
        "passed": int(data.get("passed") or 0),
        "failed": int(data.get("failed") or 0),
        "missing": int(data.get("missing") or 0),
        "evaluation_source": evaluation_source,
        "items": items_out,
    }


def _sanitize_git_context(raw_ctx: Any) -> Optional[dict[str, Any]]:
    """Return metadata-only Git context (never code diffs or local repository paths)."""
    if not isinstance(raw_ctx, dict) or not raw_ctx:
        return None
    commits_out: list[dict[str, Any]] = []
    for item in (raw_ctx.get("commits") or [])[:10]:
        if not isinstance(item, dict):
            continue
        sha = str(item.get("git_sha") or item.get("sha") or "")[:12]
        commits_out.append(
            {
                "sha": sha,
                "author": _sanitize_text(item.get("author"), limit=80),
                "subject": _sanitize_text(item.get("commit_message") or item.get("subject") or item.get("title"), limit=140),
                "committed_at": _iso(item.get("committed_at") or item.get("date")),
                "files_changed": item.get("files_changed") if isinstance(item.get("files_changed"), int) and not isinstance(item.get("files_changed"), bool) else None,
            }
        )
    return {
        "branch": _sanitize_text(raw_ctx.get("branch"), limit=80) or None,
        "head_sha": str(raw_ctx.get("head_sha") or raw_ctx.get("git_sha") or raw_ctx.get("sha") or "")[:12] or None,
        "base_sha": str(raw_ctx.get("base_sha") or "")[:12] or None,
        "commits": commits_out,
    }


def _serialize_hypothesis(hyp: Any) -> dict[str, Any]:
    return {
        "hypothesis_id": hyp.hypothesis_id,
        "source_execution_id": hyp.source_execution_id,
        "project_id": hyp.project_id,
        "module": _sanitize_text(hyp.module, limit=80),
        "version": _sanitize_text(hyp.version, limit=60) or None,
        "category": hyp.category.value if hasattr(hyp.category, "value") else str(hyp.category),
        "statement": _sanitize_text(hyp.statement, limit=280),
        "confidence": hyp.confidence,
        "status": hyp.status.value if hasattr(hyp.status, "value") else str(hyp.status),
        "testable_prediction": _sanitize_text(hyp.testable_prediction, limit=200) or None,
        "verified_by_execution_id": hyp.verified_by_execution_id,
        "refuted_by_execution_id": hyp.refuted_by_execution_id,
        "updated_at": _iso(hyp.updated_at),
    }


def _serialize_fact_sheet(fact: Any) -> Optional[dict[str, Any]]:
    """Return deterministic FactSheet metrics without leaking host ``jtl_path``."""
    if fact is None:
        return None
    sm = fact.streaming_metrics
    streaming_out = None
    if sm is not None:
        streaming_out = {
            "kind": sm.kind,
            "ttft_avg_ms": sm.ttft_avg_ms,
            "ttft_percentiles": dict(sm.ttft_percentiles or {}),
            "tpot_avg_ms": sm.tpot_avg_ms,
            "tpot_p95_ms": sm.tpot_p95_ms,
            "tokens_per_sec": sm.tokens_per_sec,
            "total_output_tokens": sm.total_output_tokens,
            "stream_interruption_rate": sm.stream_interruption_rate,
            "protocol_errors": dict(sm.protocol_errors or {}),
        }
    failed_requests = getattr(fact, "failed_requests", None)
    if failed_requests is None:
        raw_sum = getattr(fact, "raw_summary", None)
        if raw_sum is not None:
            failed_requests = getattr(raw_sum, "error_count", None)
        if failed_requests is None and fact.total_requests is not None and fact.error_rate is not None:
            failed_requests = round(fact.total_requests * fact.error_rate / 100.0)
        if failed_requests is None and getattr(fact, "error_details", None):
            failed_requests = sum(int(getattr(d, "count", 0) or 0) for d in fact.error_details)
    computed_iso = _iso(getattr(fact, "computed_at", None) or getattr(fact, "created_at", None))
    return {
        "execution_id": fact.execution_id,
        "module": _sanitize_text(fact.module, limit=80),
        "version": _sanitize_text(fact.version, limit=60) or None,
        "test_type": fact.test_type,
        "total_requests": fact.total_requests,
        "error_count": failed_requests,
        "failed_requests": failed_requests,
        "error_rate": fact.error_rate,
        "avg_response_time": fact.avg_response_time,
        "min_response_time": fact.min_response_time,
        "max_response_time": fact.max_response_time,
        "throughput": fact.throughput,
        "percentiles": dict(fact.percentiles or {}),
        "streaming_metrics": streaming_out,
        "computed_at": computed_iso,
        "created_at": computed_iso,
    }


def _serialize_experience(doc: Any) -> dict[str, Any]:
    v = experience_store.view(doc)
    return {
        "id": v["id"],
        "kind": v["kind"],
        "project_id": v["project_id"],
        "title": _sanitize_text(v["title"], limit=140),
        "content": _sanitize_text(v["content"], limit=500),
        "labels": [_sanitize_text(lb, limit=80) for lb in (v.get("labels") or [])[:20]],
        "source_execution_id": v.get("source_execution_id"),
        "status": v.get("status"),
        "cited_count": v.get("cited_count", 0),
        "last_cited_at": v.get("last_cited_at"),
        "needs_review": bool(v.get("needs_review")),
        "retired_reason": _sanitize_text(v.get("retired_reason"), limit=200) or None,
        "reviewed_at": v.get("reviewed_at"),
        "updated_at": v.get("updated_at"),
    }


async def _load_console_experiences(
    project_id: Optional[str],
    *,
    query: Optional[str] = None,
    include_retired: bool = False,
    limit: int = 20,
) -> list[dict[str, Any]]:
    try:
        if project_id:
            if query and query.strip():
                docs = await asyncio.to_thread(
                    experience_store.search,
                    project_id,
                    query.strip(),
                    None,
                    include_retired=include_retired,
                    limit=limit,
                )
            else:
                docs = await asyncio.to_thread(
                    experience_store.for_project,
                    project_id,
                    include_retired=include_retired,
                    limit=limit,
                )
            return [_serialize_experience(d) for d in docs]
        # No project filter: aggregate across all known & persisted experience projects (read-only)
        all_docs = []
        clean_query = (query or "").strip()
        persisted_pids = await asyncio.to_thread(experience_store.project_ids)
        project_ids_all = sorted(set(store.projects.keys()) | set(persisted_pids))
        for pid in project_ids_all:
            if clean_query:
                docs = await asyncio.to_thread(
                    experience_store.search,
                    pid,
                    clean_query,
                    None,
                    include_retired=include_retired,
                    limit=limit,
                )
            else:
                docs = await asyncio.to_thread(
                    experience_store.for_project,
                    pid,
                    include_retired=include_retired,
                    limit=limit,
                )
            all_docs.extend(docs)
        all_docs.sort(key=lambda d: d.updated_at, reverse=True)
        return [_serialize_experience(d) for d in all_docs[:limit]]
    except Exception as exc:
        logger.warning("Console could not load experiences: %s", exc)
        return []


async def _load_recent_hypotheses(project_id: Optional[str], limit: int) -> list[dict[str, Any]]:
    try:
        if project_id:
            items = await hypothesis_ledger.list_for_project(project_id, limit=limit)
        else:
            items = await hypothesis_ledger.list_recent(limit=limit)
        return [_serialize_hypothesis(h) for h in items]
    except Exception as exc:
        logger.warning("Console overview could not load recent hypotheses: %s", exc)
        return []


async def _load_execution_hypotheses(execution_id: str) -> list[dict[str, Any]]:
    try:
        items = await hypothesis_ledger.list_for_execution(execution_id, limit=30)
        return [_serialize_hypothesis(h) for h in items]
    except Exception as exc:
        logger.warning("Console execution detail could not load hypotheses for %s: %s", execution_id, exc)
        return []


def _extract_stored_req_verdict(raw: dict[str, Any]) -> Optional[dict[str, Any]]:
    ai_analysis = raw.get("ai_analysis")
    if ai_analysis is None:
        ai_analysis = raw.get("ai_analysis_data")
    if isinstance(ai_analysis, dict):
        rv = ai_analysis.get("requirements_verdict")
        return rv if isinstance(rv, dict) else None
    if hasattr(ai_analysis, "requirements_verdict"):
        rv = ai_analysis.requirements_verdict
        if hasattr(rv, "model_dump"):
            return rv.model_dump()
        return rv if isinstance(rv, dict) else None
    return None


def _format_execution_row(raw: dict[str, Any], plan_names: dict[str, str]) -> dict[str, Any]:
    plan_id = raw.get("test_plan_id") or ""
    plan_name = raw.get("test_plan_name") or plan_names.get(plan_id, "")
    status_val = raw.get("status") or ""
    if hasattr(status_val, "value"):
        status_val = status_val.value
    snapshot = raw.get("context_snapshot") if isinstance(raw.get("context_snapshot"), dict) else {}
    engine = snapshot.get("engine") or raw.get("engine") or "jmeter"
    summary_compact = _compact_summary(raw.get("summary") or raw.get("summary_data"))
    req_verdict = _extract_stored_req_verdict(raw)
    return {
        "id": raw.get("id"),
        "project_id": raw.get("project_id") or "",
        "test_plan_id": plan_id,
        "test_plan_name": _sanitize_text(plan_name, limit=120),
        "status": str(status_val),
        "report_status": str(raw.get("report_status") or ""),
        "start_time": _iso(raw.get("start_time")),
        "end_time": _iso(raw.get("end_time")),
        "engine": _sanitize_text(engine, limit=40),
        "summary": summary_compact,
        "gate_status": _derive_gate_status(str(status_val), req_verdict),
        "error": safe_error(raw["error_message"]) if raw.get("error_message") else None,
    }


def _ticket_matches_project(ticket: dict[str, Any], project_id: str, project_name: Optional[str]) -> bool:
    args = ticket.get("arguments") if isinstance(ticket.get("arguments"), dict) else {}
    if args.get("project_id") == project_id:
        return True
    ticket_proj = ticket.get("project")
    if ticket_proj == project_id:
        return True
    if project_name and ticket_proj == project_name:
        return True
    return False


@router.get("/overview")
async def get_console_overview(
    project_id: Optional[str] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
) -> dict[str, Any]:
    """Read-only sanitized overview for the Evidence & Approval Console."""
    clean_project = project_id.strip() if isinstance(project_id, str) and project_id.strip() else None

    plan_names: dict[str, str] = {
        pid: plan.name for pid, plan in store.test_plans.items() if getattr(plan, "name", None)
    }

    exec_by_id: dict[str, dict[str, Any]] = {}
    try:
        db_resp = await db_store.list_executions(project_id=clean_project, limit=limit)
        db_rows = db_resp.get("executions", []) if isinstance(db_resp, dict) else db_resp
        for row in db_rows:
            if isinstance(row, dict) and row.get("id"):
                exec_by_id[row["id"]] = row
    except Exception as exc:
        logger.warning("Console overview DB execution query failed: %s", exc)

    cold_ids: set[str] = set()
    for eid, exe in list(store.executions.items()):
        if clean_project and exe.project_id != clean_project:
            continue
        # Avoid overwriting a full DB row or hydrating all cold entries before slicing [:limit]
        if not getattr(exe, "detail_loaded", True):
            if eid not in exec_by_id:
                exec_by_id[eid] = exe.model_dump()
                cold_ids.add(eid)
        else:
            exec_by_id[eid] = exe.model_dump()
            cold_ids.discard(eid)

    sorted_execs = sorted(
        exec_by_id.values(),
        key=lambda r: str(_iso(r.get("start_time")) or _iso(r.get("created_at")) or ""),
        reverse=True,
    )[:limit]
    for idx, row in enumerate(sorted_execs):
        eid = row.get("id")
        if eid and eid in cold_ids:
            try:
                db_row = await db_store.get_execution(eid)
                if isinstance(db_row, dict):
                    sorted_execs[idx] = db_row
            except Exception as exc:
                logger.warning("Console overview failed to hydrate cold execution %s: %s", eid, exc)
    executions_out = [_format_execution_row(r, plan_names) for r in sorted_execs]

    pending_tickets = await confirmations.list_tickets(status="pending", limit=None)
    if clean_project:
        proj_obj = store.projects.get(clean_project)
        proj_name = getattr(proj_obj, "name", None) if proj_obj is not None else None
        pending_tickets = [t for t in pending_tickets if _ticket_matches_project(t, clean_project, proj_name)]

    try:
        goals = await goal_runtime.list_goals(project_id=clean_project, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hypotheses = await _load_recent_hypotheses(clean_project, limit=limit)
    experiences = await _load_console_experiences(clean_project, include_retired=False, limit=max(limit, 30))

    return {
        "service": {
            "app_name": settings.APP_NAME,
            "version": settings.APP_VERSION,
            "deploy_mode": settings.DEPLOY_MODE,
            "goal_runtime_enabled": bool(settings.GOAL_RUNTIME_ENABLED),
            "configured_im_channels": im_channels.configured_channel_names(),
        },
        "executions": executions_out,
        "pending_approvals": pending_tickets,
        "watch_goals": goals,
        "recent_hypotheses": hypotheses,
        "experiences": experiences,
    }


@router.get("/experiences")
async def get_console_experiences(
    project_id: Optional[str] = Query(default=None),
    query: Optional[str] = Query(default=None),
    include_retired: bool = Query(default=False),
    limit: int = Query(default=30, ge=1, le=100),
) -> dict[str, Any]:
    """Read-only sanitized team experiences (lessons) ledger view for the console."""
    clean_project = project_id.strip() if isinstance(project_id, str) and project_id.strip() else None
    items = await _load_console_experiences(
        clean_project,
        query=query,
        include_retired=include_retired,
        limit=limit,
    )
    return {
        "project_id": clean_project,
        "experiences": items,
        "total": len(items),
        "needs_review_count": sum(1 for item in items if item.get("needs_review")),
    }


@router.get("/executions/{execution_id}")
async def get_console_execution_detail(execution_id: str) -> dict[str, Any]:
    """Read-only sanitized evidence bundle for a single execution."""
    if not _SAFE_ID_RE.match(execution_id or ""):
        raise HTTPException(status_code=404, detail="Execution not found")

    exe = store.get_execution(execution_id)
    if exe is None or not getattr(exe, "detail_loaded", True):
        hydrated = await store.get_execution_full(execution_id)
        if hydrated is not None:
            exe = hydrated
    raw_dict: Optional[dict[str, Any]] = None
    if exe is not None:
        raw_dict = exe.model_dump()
    else:
        raw_dict = await db_store.get_execution(execution_id)
        if raw_dict is None:
            raise HTTPException(status_code=404, detail="Execution not found")

    plan_id = raw_dict.get("test_plan_id") or ""
    plan = store.get_test_plan(plan_id) if plan_id else None
    plan_names = {plan_id: plan.name} if plan else {}
    execution_meta = _format_execution_row(raw_dict, plan_names)

    stored_verdict = _extract_stored_req_verdict(raw_dict)
    req_verdict_out: Optional[dict[str, Any]] = None
    summary_obj = exe.summary if exe is not None else None
    if stored_verdict is not None:
        req_verdict_out = _project_requirements_verdict(stored_verdict, evaluation_source="stored")
    elif summary_obj is not None:
        try:
            stored_req = await requirements_service.get_requirements(execution_meta["project_id"] or "default")
            eval_res = requirements_service.evaluate_run(stored_req, summary_obj, exe.jmx_path if exe else None)
            req_verdict_out = _project_requirements_verdict(
                eval_res,
                evaluation_source="current_requirements_reevaluation",
            )
        except Exception as exc:
            logger.warning("Console execution detail requirements check unavailable for %s: %s", execution_id, exc)

    if req_verdict_out is not None:
        execution_meta["gate_status"] = _derive_gate_status(execution_meta["status"], req_verdict_out)

    fact = await fact_ledger.load(execution_id)
    fact_out = _serialize_fact_sheet(fact)
    hypotheses = await _load_execution_hypotheses(execution_id)

    snapshot = raw_dict.get("context_snapshot") if isinstance(raw_dict.get("context_snapshot"), dict) else {}
    git_context = _sanitize_git_context(snapshot.get("git") or snapshot.get("git_context"))

    pr_comment_md: Optional[str] = None
    fact_check: Optional[dict[str, Any]] = None
    if summary_obj is not None or raw_dict.get("summary_data"):
        try:
            pr_res = await pr_reporter.build_pr_comment(execution_id)
            pr_comment_md = pr_res.get("markdown")
            fact_check = pr_res.get("fact_check")
        except Exception as exc:
            logger.warning("Console execution detail PR comment unavailable for %s: %s", execution_id, exc)

    return {
        "execution": execution_meta,
        "summary": execution_meta["summary"],
        "requirements_verdict": req_verdict_out,
        "fact_sheet": fact_out,
        "hypotheses": hypotheses,
        "git_context": git_context,
        "pr_comment_markdown": pr_comment_md,
        "fact_check": fact_check,
    }
