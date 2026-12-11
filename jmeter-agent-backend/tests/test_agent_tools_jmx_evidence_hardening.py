import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services.ai.agent.tools import evidence, jmx, run_scope
from app.services.ai.memory import hypothesis_ledger


@pytest.mark.asyncio
async def test_jmx_previews_and_set_json_extractor_handle_malformed_xml(tmp_path, monkeypatch):
    monkeypatch.setattr(jmx.settings, "BASE_DIR", str(tmp_path))
    plans_dir = Path(jmx.settings.TEST_PLANS_DIR)
    plans_dir.mkdir(parents=True, exist_ok=True)
    bad = plans_dir / "broken.jmx"
    bad.write_text("<jmeterTestPlan><unclosed>", encoding="utf-8")

    assert await jmx.update_preview({"jmx_path": str(bad), "concurrent_users": 10}) is None
    assert await jmx.extractor_preview({"jmx_path": str(bad), "sampler": "s1", "variable": "v1"}) is None
    res = await jmx.set_json_extractor(str(bad), "s1", "v1", "$.token")
    assert "error" in res
    assert res.get("error_category") == "input_error"


@pytest.mark.asyncio
async def test_jmx_update_preview_ignores_non_finite_timer_delay(tmp_path, monkeypatch):
    monkeypatch.setattr(jmx.settings, "BASE_DIR", str(tmp_path))
    plans_dir = Path(jmx.settings.TEST_PLANS_DIR)
    plans_dir.mkdir(parents=True, exist_ok=True)
    plan = plans_dir / "inf_timer.jmx"
    plan.write_text(
        """<jmeterTestPlan>
          <hashTree>
            <ThreadGroup enabled="true">
              <stringProp name="ThreadGroup.num_threads">5</stringProp>
            </ThreadGroup>
            <ConstantTimer enabled="true">
              <stringProp name="ConstantTimer.delay">inf</stringProp>
            </ConstantTimer>
          </hashTree>
        </jmeterTestPlan>""",
        encoding="utf-8",
    )
    preview = await jmx.update_preview({"jmx_path": str(plan), "concurrent_users": 10, "think_time_ms": 500})
    assert preview == {"current": {"concurrent_users": 5, "think_time_ms": None}}


@pytest.mark.asyncio
async def test_get_jmx_content_handles_non_utf8_file(tmp_path, monkeypatch):
    monkeypatch.setattr(jmx.settings, "BASE_DIR", str(tmp_path))
    plans_dir = Path(jmx.settings.TEST_PLANS_DIR)
    plans_dir.mkdir(parents=True, exist_ok=True)
    bad_utf8 = plans_dir / "binary.jmx"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x80")

    res = await jmx.get_jmx_content(str(bad_utf8))
    assert "error" in res


def test_run_scope_samples_ignores_non_finite_or_bool_bucket_seconds(tmp_path):
    jtl = tmp_path / "result.jtl"
    jtl.write_text(
        "timeStamp,elapsed,label,responseCode,responseMessage,threadName,dataType,success,failureMessage,bytes,sentBytes,grpThreads,allThreads,URL,Latency,IdleTime,Connect\n"
        "1000,50,GET /a,200,OK,t1,text,true,,10,5,1,1,http://x/a,10,0,5\n",
        encoding="utf-8",
    )
    for bad_bucket in (float("nan"), float("inf"), float("-inf"), True, -5.0, 0.0):
        res = run_scope._samples(str(jtl), None, False, None, None, None, 10, bucket_seconds=bad_bucket)
        assert "samples" in res
        assert "buckets" not in res
        assert res["matched"] == 1


@pytest.mark.asyncio
async def test_evidence_is_finite_number_and_verification_preview_rejects_inf(tmp_path, monkeypatch):
    assert evidence._is_finite_number(42) is True
    assert evidence._is_finite_number(3.14) is True
    assert evidence._is_finite_number(True) is False
    assert evidence._is_finite_number(False) is False
    assert evidence._is_finite_number(math.nan) is False
    assert evidence._is_finite_number(math.inf) is False

    plan_file = tmp_path / "p.jmx"
    plan_file.write_text("<jmeterTestPlan/>", encoding="utf-8")
    fake_hyp = SimpleNamespace(
        module="p1",
        prediction={"threads": float("inf")},
        testable_prediction="",
        source_execution_id=None,
    )
    fake_plan = SimpleNamespace(id="p1", project_id="proj1", jmx_path=str(plan_file))

    monkeypatch.setattr(hypothesis_ledger, "get", AsyncMock(return_value=fake_hyp))
    with (
        patch("app.services.storage.store.get_test_plan", return_value=fake_plan),
        patch("app.services.ai.agent.tools.jmeter.run_preview", new=AsyncMock(return_value={})),
    ):
        preview = await evidence.verification_run_preview({"hypothesis_id": "h1"})
    assert preview is not None
    assert "threads" not in preview
