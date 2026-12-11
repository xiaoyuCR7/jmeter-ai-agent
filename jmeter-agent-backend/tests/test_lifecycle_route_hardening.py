import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

import pytest

from app.api import execution_routes
from app.models.schemas import RunQuestion, TestConfig, TestExecutionStatus, TestPlanInfo
from app.services.execution_lifecycle import ExecutionLifecycle


def test_prepare_checks_closed_after_persist_and_marks_cancelled(tmp_path):
    jmx = tmp_path / "plan.jmx"
    jmx.write_text("<jmeterTestPlan/>", encoding="utf-8")
    plan = TestPlanInfo(
        id="plan-1",
        project_id="proj-1",
        name="Plan",
        jmx_path=str(jmx),
        created_at=datetime.now(),
        test_config=TestConfig(test_type="custom", concurrent_users=1, duration_seconds=5, ramp_up_seconds=0),
        endpoints_count=1,
    )
    lifecycle = ExecutionLifecycle()
    events = []
    persisted = []
    expected_snapshot = tmp_path / "reports" / "exec-shutdown-race" / "snapshot.jmx"

    async def fake_persist(execution, create=False):
        events.append(("persist", execution.status, create))
        persisted.append((execution.status, create))
        if create:
            lifecycle._closed = True

    def fake_scrub(path):
        events.append(("scrub", str(path)))

    async def fake_find_or_register(*args, **kwargs):
        return plan

    with patch("app.core.config.Settings.REPORTS_DIR", new_callable=PropertyMock, return_value=str(tmp_path / "reports")), \
         patch.object(lifecycle, "_validate_source", return_value=jmx), \
         patch.object(lifecycle, "register_path", side_effect=fake_find_or_register), \
         patch("app.services.execution_lifecycle.db_store.get_execution", return_value=None), \
         patch("app.services.execution_lifecycle.environment_for_run.scrub", side_effect=fake_scrub), \
         patch("app.services.execution_lifecycle.persist_execution", side_effect=fake_persist):
        with pytest.raises(RuntimeError, match="shutting down"):
            asyncio.run(lifecycle.prepare(str(jmx), execution_id="exec-shutdown-race"))

    assert persisted == [
        (TestExecutionStatus.PENDING, True),
        (TestExecutionStatus.CANCELLED, False),
    ]
    assert events == [
        ("persist", TestExecutionStatus.PENDING, True),
        ("scrub", str(expected_snapshot)),
        ("persist", TestExecutionStatus.CANCELLED, False),
    ]
    assert expected_snapshot.exists()
    assert "exec-shutdown-race" not in lifecycle._prepared


def test_prepare_cleans_run_dir_when_callback_registration_fails(tmp_path):
    jmx = tmp_path / "plan.jmx"
    jmx.write_text("<jmeterTestPlan/>", encoding="utf-8")
    plan = TestPlanInfo(
        id="plan-2",
        project_id="proj-1",
        name="Plan",
        jmx_path=str(jmx),
        created_at=datetime.now(),
        test_config=TestConfig(test_type="custom", concurrent_users=1, duration_seconds=5, ramp_up_seconds=0),
        endpoints_count=1,
    )
    lifecycle = ExecutionLifecycle()
    reports_dir = tmp_path / "reports"

    async def fake_find_or_register(*args, **kwargs):
        return plan

    with patch("app.core.config.Settings.REPORTS_DIR", new_callable=PropertyMock, return_value=str(reports_dir)), \
         patch.object(lifecycle, "_validate_source", return_value=jmx), \
         patch.object(lifecycle, "register_path", side_effect=fake_find_or_register), \
         patch("app.services.execution_lifecycle.db_store.get_execution", return_value=None), \
         patch("app.services.notifications.validate_callback_url", return_value="https://example.com/cb"), \
         patch("app.services.notifications.register_execution_callback", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="boom"):
            asyncio.run(
                lifecycle.prepare(
                    str(jmx),
                    execution_id="exec-clean-dir",
                    callback_url="https://example.com/cb",
                )
            )

    assert not (reports_dir / "exec-clean-dir").exists()


def test_questions_stream_emits_error_event_on_lookup_error():
    class FakeAgent:
        async def run_analysis(self, question, evidence, context=None, lang="zh-CN"):
            return SimpleNamespace(success=True, output="ok", analysis={}, error=None)

        async def stream(self, fn):
            await fn()
            if False:
                yield None

    async def fake_setup(execution_id, request):
        return {}, {}, FakeAgent()

    async def fake_save_answer(*args, **kwargs):
        raise LookupError("Execution exec-missing no longer exists")

    async def collect():
        with patch.object(execution_routes, "_question_setup", side_effect=fake_setup), \
             patch.object(execution_routes, "_save_answer", side_effect=fake_save_answer):
            resp = await execution_routes.ask_about_execution_stream(
                "exec-missing",
                RunQuestion(question="why slow?"),
                lang="en",
            )
            chunks = []
            async for chunk in resp.body_iterator:
                chunks.append(chunk if isinstance(chunk, str) else chunk.decode("utf-8"))
            return chunks

    chunks = asyncio.run(collect())
    assert len(chunks) == 1
    assert chunks[0].startswith("data: ")
    payload = json.loads(chunks[0][len("data: "):].strip())
    assert payload == {"step": "error", "message": "Execution exec-missing no longer exists"}
