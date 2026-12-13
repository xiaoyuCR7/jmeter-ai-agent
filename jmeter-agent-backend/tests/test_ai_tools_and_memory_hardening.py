"""Regression tests for AI tools, watchdog regression collection, and experience scoring hardening."""
from __future__ import annotations

import math
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.services.ai.agent.tools import jmx as jmx_tools
from app.services.ai.agent.tools import memory as memory_tools
from app.services.ai.agent.tools import operations as ops_tools
from app.services.ai.agents.watchdog_agent import _collect_regressions
from app.services.ai.memory import experience
from app.services.ai.memory.experience import Lesson


@pytest.mark.asyncio
async def test_get_jmx_content_rejects_directory_and_paginates_streamed(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(tmp_path))
    sub = tmp_path / "subdir"
    sub.mkdir()
    res_dir = await jmx_tools.get_jmx_content(str(sub))
    assert "error" in res_dir

    jmx_file = tmp_path / "plan.jmx"
    payload = "0123456789" * 20
    jmx_file.write_text(payload, encoding="utf-8")
    res = await jmx_tools.get_jmx_content(str(jmx_file), offset=10, limit=15)
    assert res["content"] == payload[10:25]
    assert res["total_chars"] == len(payload)
    assert res["size_bytes"] == len(payload.encode("utf-8"))
    assert res["truncated"] is True


def test_watchdog_collect_regressions_skips_non_dict_entries():
    ev = SimpleNamespace(
        baseline={
            "baseline": {
                "deltas": [None, "bad", {"is_regression": True, "metric": "p95", "baseline": 10, "target": 20, "delta_pct": 100}],
                "transactions": [123, {"is_regression": True, "label": "/pay", "metric": "p95"}],
            }
        },
        requirements=None,
    )
    findings = _collect_regressions(ev)  # type: ignore[arg-type]
    assert len(findings) == 2
    assert findings[0]["kind"] == "baseline_overall_regression"
    assert findings[1]["kind"] == "baseline_transaction_regression"


@pytest.mark.asyncio
async def test_list_capacity_searches_skips_concurrently_deleted_files(tmp_path, monkeypatch):
    (tmp_path / "gone.json").write_text("{}", encoding="utf-8")
    (tmp_path / "ok.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(ops_tools.experiments, "_searches_dir", lambda: str(tmp_path))

    valid_search = SimpleNamespace(
        id="ok",
        plan_id="plan-1",
        project_id="proj-1",
        status="completed",
        created_at="2026-01-01T00:00:00",
        steps=[],
        best_threads=None,
        max_passing_threads=None,
    )

    def fake_load(sid: str):
        if sid == "gone":
            raise FileNotFoundError("deleted concurrently")
        return valid_search

    monkeypatch.setattr(ops_tools.experiments, "load_search", fake_load)
    out = await ops_tools.list_capacity_searches()
    assert out["total"] == 1
    assert out["searches"][0]["id"] == "ok"


@pytest.mark.asyncio
async def test_recall_project_memory_falls_back_to_sync_store_on_hydration_error(monkeypatch):
    exec_stub = SimpleNamespace(
        id="exec-1",
        project_id="proj-1",
        test_plan_id="plan-1",
        detail_loaded=False,
        summary=SimpleNamespace(per_label={"/login": {}}),
    )
    monkeypatch.setattr(memory_tools.store, "get_execution_full", AsyncMock(side_effect=RuntimeError("db locked")))
    monkeypatch.setattr(memory_tools.store, "get_execution", lambda _eid: exec_stub)
    monkeypatch.setattr(memory_tools.analysis_context, "recall", AsyncMock(return_value=SimpleNamespace(counts={}, text="ctx")))
    monkeypatch.setattr(memory_tools.hypothesis_ledger, "list_for_project", AsyncMock(return_value=[]))
    monkeypatch.setattr(memory_tools.analysis_context, "relevant_hypotheses", lambda *a, **kw: [])
    monkeypatch.setattr(memory_tools.experience, "relevant", lambda *a, **kw: [])

    res = await memory_tools.recall_project_memory(execution_id="exec-1")
    assert res["scope"] == "execution"
    assert res["execution_id"] == "exec-1"
    assert res["incomplete"] is True
    assert "warning" in res


def test_experience_score_lesson_handles_malformed_and_bool_cited_count():
    base_doc = Lesson(
        id="l-0",
        doc_type="lesson",
        title="t",
        content="c",
        keywords=["/api"],
        module="proj-1",
        metadata={"cited_count": 0},
    )
    expected = experience._score_lesson(base_doc, {"/api"})
    for bad in ("high", [], {}, None, True, False, float("inf"), float("-inf"), float("nan")):
        doc = Lesson(
            id="l-bad",
            doc_type="lesson",
            title="t",
            content="c",
            keywords=["/api"],
            module="proj-1",
            metadata={"cited_count": bad},
        )
        score = experience._score_lesson(doc, {"/api"})
        assert math.isfinite(score)
        assert score == pytest.approx(expected)
