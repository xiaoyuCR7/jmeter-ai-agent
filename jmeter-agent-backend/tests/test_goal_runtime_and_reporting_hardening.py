import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.models.schemas import ReportAnalysis
from app.services import post_run, pr_reporter


def test_pr_reporter_fmt_num_rejects_bool():
    assert pr_reporter._fmt_num(True, "ms") == "N/A"
    assert pr_reporter._fmt_num(False, "%") == "N/A"
    assert pr_reporter._fmt_num(0, "ms") == "0ms"
    assert pr_reporter._fmt_num(12.5, "ms") == "12.5ms"


def test_post_run_analyse_now_handles_none_fact_check_on_rewrite():
    summary = SimpleNamespace(model_dump=lambda: {"total_requests": 10})
    execution = SimpleNamespace(
        id="exec-1",
        summary=summary,
        context_snapshot={"test_config": {"test_type": "baseline"}},
        jmx_path=None,
    )

    first = ReportAnalysis(
        analysis_status="completed",
        evidence_status="mismatch",
        fact_check={"mismatches": [{"claim": "999"}]},
        overall_assessment="bad",
        conclusion="bad",
    )
    second = ReportAnalysis(
        analysis_status="completed",
        evidence_status="verified",
        fact_check=None,
        overall_assessment="good",
        conclusion="good",
    )

    class FakeAnalyzer:
        def __init__(self, model_type=None):
            pass

        async def analyze(self, **kwargs):
            return first

        async def correct_numbers(self, wrong):
            return second

    with (
        patch.object(post_run, "TestAnalyzer", FakeAnalyzer),
        patch.object(post_run, "_analysis_evidence_bundle", new=AsyncMock(return_value=("", "pass", (), []))),
        patch.object(post_run, "check_numbers", side_effect=[first, second]),
    ):
        result = asyncio.run(post_run._analyse_now(execution, ai_model=None, lang="en"))

    assert result is second
    assert result.fact_check == {"corrected_from": 1}
