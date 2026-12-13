import xml.etree.ElementTree as ET

import pytest
from fastapi import HTTPException

from app.api import data_routes
from app.services import http_safety
from app.services.mcp_server import MCPError, MCPServer
from app.services.policy import PolicyConfig, PolicyEvaluator, _inspect_thread_groups


def test_policy_inspect_thread_groups_handles_over_4300_digit_strings():
    huge_digits = "9" * 5000
    xml = f"""
    <jmeterTestPlan>
      <hashTree>
        <ThreadGroup enabled="true">
          <stringProp name="ThreadGroup.num_threads">{huge_digits}</stringProp>
          <boolProp name="ThreadGroup.scheduler">true</boolProp>
          <stringProp name="ThreadGroup.duration">{huge_digits}</stringProp>
          <stringProp name="ThreadGroup.delay">{huge_digits}</stringProp>
        </ThreadGroup>
      </hashTree>
    </jmeterTestPlan>
    """
    root = ET.fromstring(xml)
    total_threads, unresolved_threads, max_sched, unbounded_dur, enabled = _inspect_thread_groups(root)
    assert total_threads == 0
    assert unresolved_threads is True
    assert max_sched is None
    assert unbounded_dur is True
    assert enabled == 1


def test_policy_evaluate_start_capacity_search_handles_huge_int_overflow():
    evaluator = PolicyEvaluator(PolicyConfig(allowed_hosts=["example.com"]))
    decision = evaluator.evaluate(
        "start_capacity_search",
        {
            "target_url": "https://example.com",
            "start_threads": 10**308,
            "max_threads": 10**309,
            "factor": 1.5,
        },
    )
    assert decision.action in ("deny", "require_approval")


def test_resolve_validated_env_proxy_honors_unbracketed_ipv6_no_proxy(monkeypatch):
    monkeypatch.setenv("BENCH_USE_ENV_PROXY", "1")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1")
    assert http_safety.resolve_validated_env_proxy("http://[::1]:8080/health") is None


def test_mcp_server_paginate_rejects_over_4300_digit_cursor():
    server = MCPServer()
    with pytest.raises(MCPError) as exc_info:
        server._paginate(["a", "b"], {"cursor": "9" * 5000})
    assert exc_info.value.code == -32602


@pytest.mark.asyncio
async def test_upload_csv_rejects_overlong_filename_with_400():
    class _DummyUpload:
        filename = "a" * 210 + ".csv"

        async def read(self, _size: int = -1) -> bytes:
            return b"col\n1\n"

    with pytest.raises(HTTPException) as exc_info:
        await data_routes.upload_csv(_DummyUpload(), project_id="default")
    assert exc_info.value.status_code == 400
