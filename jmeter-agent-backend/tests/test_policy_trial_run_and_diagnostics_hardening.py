"""Regression tests for policy duration bounds, trial_run parsing/cache, run_diagnostics, and git_context."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import pytest

from app.services import git_context, policy, run_diagnostics, trial_run


def test_policy_inspect_thread_groups_zero_scheduler_duration_is_unbounded():
    xml = """
    <jmeterTestPlan version="1.2">
      <hashTree>
        <TestPlan testname="Plan" enabled="true"/>
        <hashTree>
          <ThreadGroup testname="TG" enabled="true">
            <stringProp name="ThreadGroup.num_threads">10</stringProp>
            <boolProp name="ThreadGroup.scheduler">true</boolProp>
            <stringProp name="ThreadGroup.duration">0</stringProp>
            <stringProp name="ThreadGroup.delay">0</stringProp>
          </ThreadGroup>
        </hashTree>
      </hashTree>
    </jmeterTestPlan>
    """
    root = ET.fromstring(xml)
    threads, unresolved, max_scheduled, has_unbounded, enabled_groups = policy._inspect_thread_groups(root)
    assert threads == 10
    assert unresolved is False
    assert max_scheduled is None
    assert has_unbounded is True
    assert enabled_groups == 1


def test_policy_native_step_override_zero_does_not_clear_unbounded_duration(tmp_path, monkeypatch):
    from app.core.config import settings

    spec = tmp_path / "native_bench.json"
    spec.write_text(
        json.dumps({"target_url": "https://staging.example.com", "concurrency": 5, "duration_seconds": 0}),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(tmp_path))
    ctx = policy._inspect_plan_context(
        "start_capacity_search",
        arguments={
            "jmx_path": str(spec),
            "start_threads": 5,
            "step_threads": 5,
            "max_threads": 10,
            "step_duration_seconds": 0,
        },
        details={},
    )
    assert ctx.has_unbounded_duration is True


def test_trial_run_read_samples_captures_error_when_failure_is_false(tmp_path):
    jtl = tmp_path / "trial.xml"
    jtl.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
        <testResults version="1.2">
          <httpSample t="42" rc="200" rm="OK" lb="Login" s="false">
            <assertionResult>
              <name>JSON Assertion</name>
              <failure>false</failure>
              <error>true</error>
              <failureMessage>Invalid JSON path</failureMessage>
            </assertionResult>
            <responseData>{"ok": false}</responseData>
          </httpSample>
        </testResults>
        """,
        encoding="utf-8",
    )
    samples = trial_run.read_samples(str(jtl), [])
    assert len(samples) == 1
    assert samples[0]["failures"] == ["Invalid JSON path"]


def test_trial_run_current_handles_missing_jmx_file(tmp_path):
    missing = tmp_path / "gone.jmx"
    plan = SimpleNamespace(id="plan-missing", jmx_path=str(missing))
    trial_run._last[plan.id] = {"sha256": "abc", "samples": [], "outline": {}, "fixes": []}
    try:
        with pytest.raises(trial_run.TrialOutdated):
            trial_run._current(plan)
        assert plan.id not in trial_run._last
    finally:
        trial_run._last.pop(plan.id, None)


def test_run_diagnostics_focus_and_format_handle_non_finite_values():
    rows = [
        {
            "label": "BadMetric",
            "error_rate": float("nan"),
            "p95_response_time": float("inf"),
            "p99_response_time": float("nan"),
            "avg_response_time": -5.0,
            "steady_p95": float("inf"),
            "count": 100,
        },
        {
            "label": "SlowAPI",
            "error_rate": 0.0,
            "p95_response_time": 500.0,
            "p99_response_time": 900.0,
            "avg_response_time": 100.0,
            "steady_p95": 200.0,
            "count": 100,
        },
    ]
    focused = run_diagnostics.focus(rows, 100.0)
    assert all(item["label"] == "SlowAPI" for item in focused)
    assert {item["kind"] for item in focused} == {"slow", "slow_outside_steady", "long_tail"}

    prompt = run_diagnostics.format_for_prompt(
        {"overall_p95_response_time": float("nan"), "nested": [float("inf"), 12.5]}
    )
    assert "## 运行诊断" in prompt
    payload_line = prompt.splitlines()[1]
    parsed = json.loads(payload_line)
    assert parsed["overall_p95_response_time"] is None
    assert parsed["nested"] == [None, 12.5]


def test_git_context_resolve_repo_root_missing_path_raises_value_error(tmp_path):
    missing = tmp_path / "does-not-exist"
    with pytest.raises(ValueError, match="Git repository root not found"):
        git_context._resolve_repo_root(str(missing))


def test_git_context_resolve_repo_root_permission_error_preserves_reason(tmp_path, monkeypatch):
    from pathlib import Path

    def _deny(self, strict=False):
        raise PermissionError("Permission denied")

    monkeypatch.setattr(Path, "resolve", _deny)
    with pytest.raises(ValueError, match="Permission denied") as exc_info:
        git_context._resolve_repo_root(str(tmp_path))
    assert "not found" not in str(exc_info.value)
