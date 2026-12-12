from datetime import datetime
import math
import pytest

from app.models.schemas import TestPlanInfo
from app.services import experiments, mcp_benchmark, pr_reporter
from app.services.storage import store


def test_capacity_steps_rejects_bool_and_non_finite_factor():
    with pytest.raises(ValueError):
        experiments.capacity_steps(True, 10, 2.0)
    with pytest.raises(ValueError):
        experiments.capacity_steps(1, True, 2.0)
    with pytest.raises(ValueError):
        experiments.capacity_steps(1, 10, True)
    with pytest.raises(ValueError):
        experiments.capacity_steps(1, 10, float("nan"))
    with pytest.raises(ValueError):
        experiments.capacity_steps(1, 10, float("inf"))
    assert experiments.capacity_steps(2, 8, 2.0) == [2, 4, 8]


@pytest.mark.asyncio
async def test_start_capacity_search_rejects_nan_and_out_of_range_max_error_rate(monkeypatch):
    plan = TestPlanInfo(
        id="plan-cap-1",
        project_id="default",
        name="Cap",
        description="",
        jmx_path="/tmp/cap.jmx",
        created_at=datetime.utcnow(),
        test_config={"test_type": "baseline", "threads": 1, "ramp_up": 1, "duration": 10},
        endpoints_count=0,
    )
    monkeypatch.setitem(store.test_plans, "plan-cap-1", plan)

    for bad_rate in (float("nan"), float("inf"), -1.0, 101.0, True):
        with pytest.raises(ValueError):
            await experiments.start_capacity_search(
                "plan-cap-1",
                start_threads=2,
                max_threads=8,
                factor=2.0,
                max_error_rate=bad_rate,
            )

    with pytest.raises(ValueError):
        await experiments.start_capacity_search(
            "plan-cap-1",
            start_threads=2,
            max_threads=8,
            factor=2.0,
            refine_steps=True,
        )


@pytest.mark.asyncio
async def test_discover_mcp_server_rejects_invalid_timeout_seconds():
    for bad_timeout in (True, False, 0, -5, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            await mcp_benchmark.discover_mcp_server(
                "https://example.com/mcp",
                timeout_seconds=bad_timeout,
            )


def test_pr_reporter_fmt_num_handles_non_finite_and_bool():
    assert pr_reporter._fmt_num(math.nan, "ms") == "N/A"
    assert pr_reporter._fmt_num(math.inf, "%") == "N/A"
    assert pr_reporter._fmt_num(-math.inf, "ms") == "N/A"
    assert pr_reporter._fmt_num(True, "ms") == "N/A"
    assert pr_reporter._fmt_num(12.34, "ms") == "12.34ms"
    assert pr_reporter._fmt_num(10.0, "%") == "10%"


@pytest.mark.asyncio
async def test_discover_mcp_server_rejects_overflow_int_timeout():
    from app.services.mcp_benchmark import discover_mcp_server

    with pytest.raises(ValueError, match="finite positive"):
        await discover_mcp_server("https://mcp.example.com/mcp", timeout_seconds=10**400)
