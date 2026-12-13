import os
from types import SimpleNamespace

import pytest

from app.services import experiments, pr_reporter
from app.services.ai.adapters.base import BaseAIAdapter
from app.services.ai.agent.tools import jmeter as jmeter_tools
from app.services.ai.agent.tools import run_scope
from app.services.jmeter import junit
from app.services.jmeter.run_guard import JtlTail


def test_jtl_tail_read_respects_max_tail_read_bytes(tmp_path):
    jtl = tmp_path / "result.jtl"
    header = "timeStamp,elapsed,label,responseCode,responseMessage,threadName,dataType,success\n"
    row = "1700000000000,12,GET /ok,200,OK,t1,text,true\n"
    jtl.write_text(header + row * 10, encoding="utf-8")

    tail = JtlTail(str(jtl))
    tail.MAX_TAIL_READ_BYTES = len(header) + len(row) * 3 + 5  # splits mid-row

    first_batch = tail.read()
    assert len(first_batch) == 3

    second_batch = tail.read()
    assert len(second_batch) > 0

    total = len(first_batch) + len(second_batch)
    while batch := tail.read():
        total += len(batch)
    assert total == 10


@pytest.mark.asyncio
async def test_list_report_dir_handles_concurrent_deletion_toctou(tmp_path, monkeypatch):
    from app.core.config import settings

    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    kept = reports_dir / "exec-kept"
    kept.mkdir()
    vanished = reports_dir / "exec-vanished"
    vanished.mkdir()

    monkeypatch.setattr(type(settings), "REPORTS_DIR", property(lambda _self: str(reports_dir)))

    real_getmtime = os.path.getmtime

    def flaky_getmtime(path: str):
        if os.path.basename(path) == "exec-vanished":
            raise FileNotFoundError(path)
        return real_getmtime(path)

    monkeypatch.setattr(os.path, "getmtime", flaky_getmtime)

    result = await jmeter_tools.list_report_dir()
    assert [r["execution_id"] for r in result["reports"]] == ["exec-kept"]


def test_run_scope_rows_handles_utf8_bom_and_nul_bytes(tmp_path):
    jtl = tmp_path / "bom.jtl"
    content = (
        "\ufefftimeStamp,elapsed,label,success\n"
        "1700000001000,50,GET /a\x00,true\n"
        "1700000002000,75,GET /b,false\n"
    )
    jtl.write_text(content, encoding="utf-8")

    rows = list(run_scope._rows(str(jtl)))
    assert len(rows) == 2
    assert rows[0][1] == 1700000001000
    assert rows[0][2] == 50
    assert rows[1][1] == 1700000002000
    assert rows[1][2] == 75


def test_junit_xml_handles_huge_int_none_percentiles_and_non_finite_total():
    assert junit._finite(10**400, default=0.0) == 0.0

    summary = SimpleNamespace(
        per_label={},
        avg_response_time=12.5,
        error_rate=5.0,
        total_requests=float("nan"),
        throughput=10.0,
        percentiles=None,
    )
    xml_bytes = junit.junit_xml(summary, name="Suite")
    assert b'testsuite' in xml_bytes
    assert b'failed_requests' in xml_bytes


def test_pr_reporter_fmt_num_handles_huge_int_without_overflow():
    huge = 10**400
    assert pr_reporter._fmt_num(huge, "ms") == f"{huge}ms"
    assert pr_reporter._fmt_num(float("nan"), "ms") == "N/A"
    assert pr_reporter._fmt_num(True, "ms") == "N/A"


def test_base_adapter_rejects_non_finite_json_constants():
    text = '{"tool_call": {"name": "run_test", "arguments": {"threads": NaN, "rate": Infinity}}}'
    resp = BaseAIAdapter._parse_tool_calls_from_text(None, text)
    assert resp.tool_calls == []


def test_capacity_steps_rejects_huge_int_factor_with_value_error():
    with pytest.raises(ValueError):
        experiments.capacity_steps(1, 10, 10**400)
    with pytest.raises(ValueError):
        experiments.capacity_steps(1, 10, float("inf"))
    assert experiments.capacity_steps(1, 4, 2.0) == [1, 2, 4]
