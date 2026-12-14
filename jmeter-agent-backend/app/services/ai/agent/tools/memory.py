"""MCP / Agent tools for white-box project memory (Facts, Hypotheses, Experiences).

Enables external AI assistants (Claude Code, OpenAI Dots, Grok Bot) in Headless
Zero-LLM-Key deployments to read deterministic facts, query/propose/settle
falsifiable hypotheses, and search/save team-confirmed experiences under the
same policy guardrails as every other MCP tool.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import Counter
from typing import Any, Optional

from app.models.schemas import Hypothesis, HypothesisCategory, HypothesisStatus
from app.services.ai import analysis_context
from app.services.ai.agent.tool_registry import Tool
from app.services.ai.memory import experience, fact_ledger, hypothesis_ledger, prediction as predictions
from app.services.ai.memory.hypothesis_ledger import HypothesisUpdateConflict, REF_LENGTH
from app.services.storage import store


def _serialize_hypothesis(hyp: Hypothesis) -> dict[str, Any]:
    expected = hyp.prediction or predictions.from_text(hyp.testable_prediction)
    return {
        "hypothesis_id": hyp.hypothesis_id,
        "short_ref": hyp.hypothesis_id[:REF_LENGTH],
        "project_id": hyp.project_id,
        "plan_id": hyp.module,
        "version": hyp.version,
        "source_execution_id": hyp.source_execution_id,
        "category": hyp.category.value,
        "statement": hyp.statement,
        "confidence": hyp.confidence,
        "status": hyp.status.value,
        "testable_prediction": hyp.testable_prediction,
        "prediction": hyp.prediction,
        "prediction_description": predictions.describe(expected) or hyp.testable_prediction,
        "checkable": predictions.checkable(expected),
        "verified_by_execution_id": hyp.verified_by_execution_id,
        "refuted_by_execution_id": hyp.refuted_by_execution_id,
        "verification_notes": hyp.verification_notes,
        "created_at": hyp.created_at.isoformat() if hasattr(hyp.created_at, "isoformat") else str(hyp.created_at),
        "updated_at": hyp.updated_at.isoformat() if hasattr(hyp.updated_at, "isoformat") else str(hyp.updated_at),
    }


def _serialize_fact_compact(fact) -> dict[str, Any]:
    sm = getattr(fact, "streaming_metrics", None)
    streaming_out = None
    if sm is not None:
        streaming_out = {
            "kind": sm.kind,
            "ttft_avg_ms": sm.ttft_avg_ms,
            "ttft_percentiles": dict(sm.ttft_percentiles or {}),
            "tpot_avg_ms": sm.tpot_avg_ms,
            "tokens_per_sec": sm.tokens_per_sec,
            "stream_interruption_rate": sm.stream_interruption_rate,
        }
    return {
        "execution_id": fact.execution_id,
        "project_id": fact.project_id,
        "plan_id": fact.module,
        "version": fact.version,
        "engine": getattr(fact, "engine", "") or "",
        "jtl_status": getattr(fact, "jtl_status", "intact") or "intact",
        "load": dict(fact.load or {}),
        "total_requests": fact.total_requests,
        "avg_response_time": fact.avg_response_time,
        "error_rate": fact.error_rate,
        "throughput": fact.throughput,
        "percentiles": dict(fact.percentiles or {}),
        "streaming_metrics": streaming_out,
        "computed_at": fact.computed_at.isoformat() if hasattr(fact.computed_at, "isoformat") else str(fact.computed_at),
    }


async def recall_project_memory(
    execution_id: Optional[str] = None,
    project_id: Optional[str] = None,
    query: Optional[str] = None,
) -> dict[str, Any]:
    clean_exec_id = (execution_id or "").strip()
    clean_proj_id = (project_id or "").strip()
    clean_query = (query or "").strip()

    if not clean_exec_id and not clean_proj_id:
        return {"error": "Either execution_id or project_id is required"}

    if clean_exec_id:
        try:
            execution = await store.get_execution_full(clean_exec_id)
        except Exception:
            execution = await asyncio.to_thread(store.get_execution, clean_exec_id)
        if execution is None:
            return {"error": f"Execution not found: {clean_exec_id}"}
        detail_loaded = bool(getattr(execution, "detail_loaded", True))
        recalled = await analysis_context.recall(execution, query=clean_query)
        proj = execution.project_id or clean_proj_id or ""
        labels = set(getattr(execution.summary, "per_label", None) or {})
        hypotheses = (
            await hypothesis_ledger.list_for_project(proj, limit=50)
            if proj else await hypothesis_ledger.list_for_module(execution.test_plan_id, limit=20)
        )
        relevant_hyps = analysis_context.relevant_hypotheses(hypotheses, execution.test_plan_id, labels, execution.id)
        lessons = (
            await asyncio.to_thread(experience.relevant, proj, labels, clean_query)
            if proj else []
        )
        result: dict[str, Any] = {
            "scope": "execution",
            "execution_id": execution.id,
            "project_id": proj,
            "counts": recalled.counts,
            "prompt_context": recalled.text.strip(),
            "hypotheses": [_serialize_hypothesis(h) for h in relevant_hyps],
            "experiences": [experience.view(doc) for doc in lessons],
        }
        if not detail_loaded:
            result["incomplete"] = True
            result["warning"] = (
                "Execution summary details were not loaded; label-matched hypotheses and experiences may be incomplete."
            )
        return result

    # Project-level recall
    facts = await fact_ledger.get_project_facts(clean_proj_id, limit=10)
    hypotheses = await hypothesis_ledger.list_for_project(clean_proj_id, limit=20)
    if clean_query:
        lessons = await asyncio.to_thread(
            experience.search, clean_proj_id, clean_query, None, include_retired=False, limit=10
        )
    else:
        lessons = await asyncio.to_thread(experience.for_project, clean_proj_id, include_retired=False, limit=10)
    return {
        "scope": "project",
        "project_id": clean_proj_id,
        "counts": {
            "facts": len(facts),
            "hypotheses": len(hypotheses),
            "experiences": len(lessons),
        },
        "recent_facts": [_serialize_fact_compact(f) for f in facts],
        "hypotheses": [_serialize_hypothesis(h) for h in hypotheses],
        "experiences": [experience.view(doc) for doc in lessons],
    }


async def list_hypotheses(
    project_id: str,
    status: Optional[str] = None,
    limit: int = 50,
) -> dict[str, Any]:
    clean_proj = (project_id or "").strip()
    if not clean_proj:
        return {"error": "project_id is required"}
    status_enum: Optional[HypothesisStatus] = None
    if status:
        try:
            status_enum = HypothesisStatus(status.strip().lower())
        except ValueError:
            return {"error": f"Invalid status '{status}'. Must be one of: untested, confirmed, refuted, deprecated"}
    bounded_limit = max(1, min(int(limit or 50), 200))
    items = await hypothesis_ledger.list_for_project(clean_proj, status=status_enum, limit=bounded_limit)
    return {
        "project_id": clean_proj,
        "status_filter": status_enum.value if status_enum else None,
        "hypotheses": [_serialize_hypothesis(h) for h in items],
        "total": len(items),
    }


async def list_experiences(
    project_id: str,
    query: Optional[str] = None,
    include_retired: bool = False,
    limit: int = 50,
) -> dict[str, Any]:
    clean_proj = (project_id or "").strip()
    if not clean_proj:
        return {"error": "project_id is required"}
    bounded_limit = max(1, min(int(limit or 50), 200))
    clean_query = (query or "").strip()
    if clean_query:
        docs = await asyncio.to_thread(
            experience.search,
            clean_proj,
            clean_query,
            None,
            include_retired=bool(include_retired),
            limit=bounded_limit,
        )
    else:
        docs = await asyncio.to_thread(
            experience.for_project,
            clean_proj,
            include_retired=bool(include_retired),
            limit=bounded_limit,
        )
    return {
        "project_id": clean_proj,
        "query": clean_query or None,
        "experiences": [experience.view(doc) for doc in docs],
        "total": len(docs),
    }


async def get_memory_overview(project_id: str) -> dict[str, Any]:
    clean_proj = (project_id or "").strip()
    if not clean_proj:
        return {"error": "project_id is required"}
    hypotheses = await hypothesis_ledger.list_for_project(clean_proj, limit=5000)
    lessons = await asyncio.to_thread(experience.for_project, clean_proj, include_retired=True, limit=1000)
    active_lessons = [doc for doc in lessons if doc.metadata.get("status", "active") == "active"]
    facts_count = await fact_ledger.count_project_facts(clean_proj)
    hyp_counts = Counter(h.status.value for h in hypotheses)
    kinds = {
        kind: {
            "active": sum(doc.doc_type == kind for doc in active_lessons),
            "retired": sum(doc.doc_type == kind for doc in lessons) - sum(doc.doc_type == kind for doc in active_lessons),
        }
        for kind in experience.KINDS
    }
    return {
        "project_id": clean_proj,
        "facts_count": facts_count,
        "hypotheses": {
            "total": len(hypotheses),
            "untested": hyp_counts.get("untested", 0),
            "confirmed": hyp_counts.get("confirmed", 0),
            "refuted": hyp_counts.get("refuted", 0),
            "deprecated": hyp_counts.get("deprecated", 0),
        },
        "experiences": {
            "total": len(lessons),
            "active": len(active_lessons),
            "retired": len(lessons) - len(active_lessons),
            "needs_review": sum(1 for doc in active_lessons if experience.needs_review(doc)),
            "by_kind": kinds,
        },
    }


async def propose_hypothesis(
    execution_id: str,
    category: str,
    statement: str,
    testable_prediction: Optional[str] = None,
    prediction: Optional[dict[str, Any]] = None,
    replaces: Optional[str] = None,
) -> dict[str, Any]:
    clean_exec = (execution_id or "").strip()
    clean_stmt = (statement or "").strip()
    if not clean_exec:
        return {"error": "execution_id is required"}
    if not clean_stmt:
        return {"error": "statement is required"}
    try:
        cat_enum = HypothesisCategory((category or "").strip().lower())
    except ValueError:
        return {"error": f"Invalid category '{category}'. Must be one of: bottleneck, root_cause, recommendation, risk"}

    try:
        execution = await store.get_execution_full(clean_exec)
    except Exception:
        execution = store.peek_execution(clean_exec)
    fact = await fact_ledger.load(clean_exec)
    if execution is None and fact is None:
        return {"error": f"Execution not found: {clean_exec}"}

    project_id = (
        (fact.project_id if fact and fact.project_id else "")
        or (execution.project_id if execution and execution.project_id else "")
        or "default"
    )
    module = (
        (fact.module if fact and fact.module else "")
        or (execution.test_plan_id if execution and execution.test_plan_id else "")
        or clean_exec
    )
    version = (fact.version if fact and fact.version else None) or "unknown"
    test_type = (fact.test_type if fact and fact.test_type else None) or ""
    labels = set(
        (fact.per_label or {}).keys()
        if fact and fact.per_label
        else ((getattr(execution.summary, "per_label", None) or {}).keys() if execution else ())
    )

    normalized_pred: Optional[dict[str, Any]] = None
    if prediction is not None:
        normalized_pred = predictions.normalize(prediction, labels)
        if normalized_pred is None:
            return {
                "error": (
                    "Invalid prediction payload. Expected metric in "
                    f"{list(predictions.METRICS)}, change in {list(predictions.CHANGES)}, non-negative value, "
                    "and (if specified) a label present in the execution."
                )
            }

    hyp_id = hashlib.sha256(json.dumps([clean_exec, clean_stmt], ensure_ascii=False).encode()).hexdigest()
    hyp = Hypothesis(
        hypothesis_id=hyp_id,
        source_execution_id=clean_exec,
        project_id=project_id,
        module=module,
        version=version,
        test_type=test_type,
        category=cat_enum,
        statement=clean_stmt,
        confidence=0.5,
        status=HypothesisStatus.UNTESTED,  # Strictly untested; only data or human decision settles it.
        testable_prediction=(testable_prediction or "").strip() or (
            predictions.describe(normalized_pred) if normalized_pred else None
        ),
        prediction=normalized_pred,
    )
    target_to_replace = None
    clean_replaces = (replaces or "").strip()
    if clean_replaces:
        open_hyps = await hypothesis_ledger.list_for_project(project_id, status=HypothesisStatus.UNTESTED, limit=200)
        exact = [old for old in open_hyps if old.hypothesis_id == clean_replaces and old.hypothesis_id != hyp_id]
        if exact:
            target_to_replace = exact[0]
        else:
            if len(clean_replaces) < REF_LENGTH:
                return {
                    "error": (
                        f"replaces reference '{clean_replaces}' is too short; "
                        f"provide at least {REF_LENGTH} characters or a full hypothesis_id."
                    )
                }
            matches = [
                old for old in open_hyps
                if old.hypothesis_id != hyp_id and old.hypothesis_id.startswith(clean_replaces)
            ]
            if len(matches) > 1:
                return {
                    "error": (
                        f"replaces reference '{clean_replaces}' is ambiguous "
                        f"({len(matches)} matching hypotheses); provide a longer prefix or full hypothesis_id."
                    )
                }
            if len(matches) == 1:
                target_to_replace = matches[0]

    stored_id = await hypothesis_ledger.add(hyp, if_absent=True)

    replaced_id: Optional[str] = None
    if target_to_replace is not None:
        try:
            await hypothesis_ledger.update_status(
                target_to_replace.hypothesis_id,
                HypothesisStatus.DEPRECATED,
                notes=f"Replaced by hypothesis {stored_id[:REF_LENGTH]} from execution {clean_exec[:8]}",
                expected_status=HypothesisStatus.UNTESTED,
            )
            replaced_id = target_to_replace.hypothesis_id
        except HypothesisUpdateConflict:
            pass

    saved = await hypothesis_ledger.get(stored_id)
    return {
        "hypothesis": _serialize_hypothesis(saved) if saved else {"hypothesis_id": stored_id},
        "replaced_hypothesis_id": replaced_id,
    }


async def decide_hypothesis(
    hypothesis_id: str,
    status: str,
    note: str = "",
) -> dict[str, Any]:
    clean_id = (hypothesis_id or "").strip()
    clean_status = (status or "").strip().lower()
    if clean_status not in ("confirmed", "refuted", "deprecated"):
        return {"error": f"Invalid status '{status}'. Must be one of: confirmed, refuted, deprecated"}
    hyp = await hypothesis_ledger.get(clean_id)
    if hyp is None:
        return {"error": f"Hypothesis not found: {clean_id}"}
    status_enum = HypothesisStatus(clean_status)
    clean_note = (note or "").strip()
    full_note = f"人工/审批判定：{clean_note}" if clean_note else "人工/审批判定"
    ok = await hypothesis_ledger.update_status(clean_id, status_enum, notes=full_note)
    if not ok:
        return {"error": f"Failed to update hypothesis status for {clean_id}"}
    updated = await hypothesis_ledger.get(clean_id)
    if updated is None:
        return {"error": f"Hypothesis not found after update: {clean_id}"}
    return {"hypothesis": _serialize_hypothesis(updated)}


async def save_experience(
    project_id: str,
    kind: str,
    title: str,
    content: str,
    labels: Optional[list[str]] = None,
    source_execution_id: Optional[str] = None,
    source_plan_id: Optional[str] = None,
) -> dict[str, Any]:
    clean_proj = (project_id or "").strip()
    clean_kind = (kind or "").strip()
    clean_title = (title or "").strip()
    clean_content = (content or "").strip()
    if not clean_proj:
        return {"error": "project_id is required"}
    if clean_kind not in experience.KINDS:
        return {"error": f"Invalid kind '{clean_kind}'. Must be one of: {', '.join(experience.KINDS)}"}
    if not clean_title:
        return {"error": "title is required"}
    if len(clean_content) < 20:
        return {"error": "content must be at least 20 characters describing symptom, root cause, or standard"}
    project_gen = experience.project_generation(clean_proj)
    project_existed = clean_proj in store.projects
    verify_exists = (lambda: clean_proj in store.projects) if project_existed else None
    try:
        doc = await asyncio.to_thread(
            experience.save,
            clean_proj,
            clean_kind,
            clean_title,
            clean_content,
            list(labels or []),
            (source_execution_id or "").strip() or None,
            (source_plan_id or "").strip() or None,
            expected_generation=project_gen,
            verify_exists=verify_exists,
        )
    except (ValueError, LookupError) as err:
        return {"error": str(err)}
    return {"experience": experience.view(doc)}


memory_tools: list[Tool] = [
    Tool(
        name="recall_project_memory",
        description=(
            "Recall deterministic historical facts, open/decided hypotheses, and team-confirmed experiences "
            "for an execution or project (supports optional symptom query for SQLite FTS5 experience search)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "execution_id": {"type": "string", "description": "Optional execution ID to recall run-scoped context"},
                "project_id": {"type": "string", "description": "Optional project ID to recall project-wide memory"},
                "query": {"type": "string", "description": "Optional error/symptom keywords for FTS5 experience search"},
            },
        },
        handler=recall_project_memory,
        risk="read",
    ),
    Tool(
        name="list_hypotheses",
        description="List hypotheses for a project with optional status filter, returning hypothesis_id for verification runs.",
        parameters={
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Project ID"},
                "status": {
                    "type": "string",
                    "enum": ["untested", "confirmed", "refuted", "deprecated"],
                    "description": "Optional status filter",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            "required": ["project_id"],
        },
        handler=list_hypotheses,
        risk="read",
    ),
    Tool(
        name="list_experiences",
        description="List or FTS5-search team-confirmed project experiences (known issues, defect retrospectives, standards).",
        parameters={
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Project ID"},
                "query": {"type": "string", "description": "Optional full-text query (error message, middleware, symptom)"},
                "include_retired": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            "required": ["project_id"],
        },
        handler=list_experiences,
        risk="read",
    ),
    Tool(
        name="get_memory_overview",
        description="Get white-box memory overview counts (facts, hypotheses by status, active/retired/stale experiences) for a project.",
        parameters={
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Project ID"},
            },
            "required": ["project_id"],
        },
        handler=get_memory_overview,
        risk="read",
    ),
    Tool(
        name="propose_hypothesis",
        description=(
            "Propose a falsifiable performance hypothesis linked to an execution. Strictly records status='untested' "
            "with optional structured prediction for automated verification on later runs."
        ),
        parameters={
            "type": "object",
            "properties": {
                "execution_id": {"type": "string", "description": "Source execution ID"},
                "category": {
                    "type": "string",
                    "enum": ["bottleneck", "root_cause", "recommendation", "risk"],
                },
                "statement": {"type": "string", "description": "Falsifiable hypothesis statement"},
                "testable_prediction": {"type": "string", "description": "Human-readable prediction summary"},
                "prediction": {
                    "type": "object",
                    "description": "Optional structured prediction evaluated automatically on comparable future runs",
                    "properties": {
                        "metric": {
                            "type": "string",
                            "enum": [
                                "p95", "p99", "avg", "error_rate", "throughput",
                                "p95_response_time", "p99_response_time", "avg_response_time",
                                "ttft_p95", "ttft_p99", "ttft_avg", "tpot_avg",
                                "ttft_p95_ms", "ttft_p99_ms", "ttft_avg_ms", "tpot_avg_ms",
                                "tokens_per_sec", "stream_interruption_rate",
                            ],
                        },
                        "change": {
                            "type": "string",
                            "enum": ["decrease", "increase", "below", "above"],
                        },
                        "value": {
                            "type": "number",
                            "minimum": 0,
                            "description": "Percentage for decrease/increase, or threshold value for below/above",
                        },
                        "label": {"type": "string", "description": "Optional sampler/endpoint label"},
                        "threads": {"type": "integer", "minimum": 1, "description": "Optional target thread load"},
                        "after": {"type": "string", "description": "Optional prerequisite change. A prediction with this field requires human settlement on the report page; start_verification_run rejects it."},
                    },
                    "required": ["metric", "change", "value"],
                    "additionalProperties": False,
                },
                "replaces": {"type": "string", "description": "Optional existing open hypothesis ID or 8-char ref to deprecate"},
            },
            "required": ["execution_id", "category", "statement"],
        },
        handler=propose_hypothesis,
        risk="write",
    ),
    Tool(
        name="decide_hypothesis",
        description="Settle a hypothesis as confirmed, refuted, or deprecated with an audit note (policy-controlled).",
        parameters={
            "type": "object",
            "properties": {
                "hypothesis_id": {"type": "string", "description": "Hypothesis ID to settle"},
                "status": {"type": "string", "enum": ["confirmed", "refuted", "deprecated"]},
                "note": {"type": "string", "default": "", "description": "Decision rationale or evidence note"},
            },
            "required": ["hypothesis_id", "status"],
        },
        handler=decide_hypothesis,
        risk="write",
    ),
    Tool(
        name="save_experience",
        description="Save a human-confirmed team experience (known issue, defect retrospective, or module standard) to project memory.",
        parameters={
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Project ID"},
                "kind": {
                    "type": "string",
                    "enum": ["known_issue", "defect_retrospective", "module_standard"],
                },
                "title": {"type": "string", "description": "Concise experience title"},
                "content": {"type": "string", "description": "Detailed symptom, root cause, or standard (>= 20 chars)"},
                "labels": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Affected sampler/request labels (empty for project-wide)",
                },
                "source_execution_id": {"type": "string"},
                "source_plan_id": {"type": "string"},
            },
            "required": ["project_id", "kind", "title", "content"],
        },
        handler=save_experience,
        risk="write",
    ),
]
