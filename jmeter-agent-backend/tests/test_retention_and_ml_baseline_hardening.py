import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace


from app.core.config import settings
from app.services import report_retention
from app.services.db_store import db_store
from app.services.ml_analysis import MLAnomalyDetector


def test_report_retention_prune_preserves_cold_db_execution_and_prunes_via_normal_path(tmp_path, monkeypatch):
    reports_root = tmp_path / "reports"
    reports_root.mkdir()
    monkeypatch.setattr(settings, "REPORTS_DIR_DEFAULT", str(reports_root))
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(tmp_path / "plans"))

    cold_id = "cold-run-1"
    cold_dir = reports_root / cold_id
    cold_dir.mkdir()
    (cold_dir / report_retention.RUN_PROVENANCE_FILE).write_text(
        json.dumps({"owner": "jmeter-ai-agent", "execution_id": cold_id}),
        encoding="utf-8",
    )
    html_dir = cold_dir / "html"
    html_dir.mkdir()
    (html_dir / "index.html").write_text("<html>dashboard</html>", encoding="utf-8")
    (cold_dir / "result.jtl").write_text("timeStamp,elapsed\n1,10\n", encoding="utf-8")
    (cold_dir / "jmeter.log").write_text("keep-me-log", encoding="utf-8")

    old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).timestamp()
    os.utime(cold_dir, (old_ts, old_ts))

    # Simulate LRU eviction: execution is NOT in store.executions, only in DB
    monkeypatch.setattr(report_retention, "store", SimpleNamespace(executions={}, test_plans={}))

    async def fake_baselines():
        return []

    async def fake_list_executions(offset=0, limit=200):
        if offset > 0:
            return {"executions": [], "total": 1, "offset": offset, "limit": limit}
        return {
            "executions": [
                {
                    "id": cold_id,
                    "status": "completed",
                    "start_time": (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(),
                    "end_time": (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(),
                    "report_dir": str(cold_dir),
                }
            ],
            "total": 1,
            "offset": 0,
            "limit": limit,
        }

    async def fake_list_test_plans(offset=0, limit=200):
        return {"test_plans": [], "total": 0, "offset": offset, "limit": limit}

    marked: list[str] = []

    async def fake_mark_pruned(exec_id, raise_on_error=False):
        marked.append(exec_id)

    monkeypatch.setattr(db_store, "list_baselines", fake_baselines)
    monkeypatch.setattr(db_store, "list_executions", fake_list_executions)
    monkeypatch.setattr(db_store, "list_test_plans", fake_list_test_plans)
    from app.services.ai.memory.fact_ledger import fact_ledger
    monkeypatch.setattr(fact_ledger, "mark_pruned", fake_mark_pruned)

    res = asyncio.run(report_retention.prune(days=7, include_jtl=True))
    assert res["pruned_runs"] == 1
    assert marked == [cold_id]
    # Normal pruning removes html + jtl while preserving run_dir and jmeter.log
    assert cold_dir.exists()
    assert (cold_dir / "jmeter.log").exists()
    assert not html_dir.exists()
    assert not (cold_dir / "result.jtl").exists()


def test_report_retention_skips_orphan_cleanup_when_db_unavailable(tmp_path, monkeypatch):
    reports_root = tmp_path / "reports"
    reports_root.mkdir()
    monkeypatch.setattr(settings, "REPORTS_DIR_DEFAULT", str(reports_root))
    monkeypatch.setattr(settings, "TEST_PLANS_DIR_DEFAULT", str(tmp_path / "plans"))

    run_id = "cold-run-db-down"
    run_dir = reports_root / run_id
    run_dir.mkdir()
    (run_dir / report_retention.RUN_PROVENANCE_FILE).write_text(
        json.dumps({"owner": "jmeter-ai-agent", "execution_id": run_id}),
        encoding="utf-8",
    )
    (run_dir / "jmeter.log").write_text("must-survive", encoding="utf-8")
    old_ts = (datetime.now(timezone.utc) - timedelta(days=30)).timestamp()
    os.utime(run_dir, (old_ts, old_ts))

    monkeypatch.setattr(report_retention, "store", SimpleNamespace(executions={}, test_plans={}))

    async def fake_baselines():
        return []

    async def broken_list_executions(offset=0, limit=200):
        raise RuntimeError("sqlite busy")

    async def fake_list_test_plans(offset=0, limit=200):
        return {"test_plans": [], "total": 0, "offset": offset, "limit": limit}

    monkeypatch.setattr(db_store, "list_baselines", fake_baselines)
    monkeypatch.setattr(db_store, "list_executions", broken_list_executions)
    monkeypatch.setattr(db_store, "list_test_plans", fake_list_test_plans)

    res = asyncio.run(report_retention.prune(days=7, include_jtl=True))
    assert res["pruned_runs"] == 0
    assert run_dir.exists()
    assert (run_dir / "jmeter.log").exists()


def test_report_retention_prune_run_skips_symlinks(tmp_path, monkeypatch):
    reports_root = tmp_path / "reports"
    reports_root.mkdir()
    monkeypatch.setattr(settings, "REPORTS_DIR_DEFAULT", str(reports_root))

    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_secret = outside_dir / "secret.txt"
    outside_secret.write_text("do-not-delete", encoding="utf-8")

    run_dir = reports_root / "run-symlink"
    run_dir.mkdir()
    os.symlink(str(outside_dir), str(run_dir / "html"))
    os.symlink(str(outside_secret), str(run_dir / "result.jtl"))

    execution = SimpleNamespace(id="run-symlink", report_dir=str(run_dir))
    freed = report_retention._prune_run(execution, include_jtl=True)
    assert freed == 0
    assert outside_dir.exists()
    assert outside_secret.exists()


def test_ml_compare_to_baseline_flags_regression_from_zero_error_rate():
    detector = MLAnomalyDetector()
    report = detector.compare_to_baseline(
        current={"avg_response_time": 100.0, "error_rate": 5.0, "throughput": 100.0},
        baseline={"avg_response_time": 100.0, "error_rate": 0.0, "throughput": 100.0},
    )
    err_anomalies = [a for a in report.anomalies if a.metric == "error_rate"]
    assert len(err_anomalies) == 1
    assert err_anomalies[0].severity == "high"
    assert err_anomalies[0].expected_range == (0, 0)

    # Zero-to-zero should still count as compared with zero anomalies
    clean = detector.compare_to_baseline(
        current={"error_rate": 0.0},
        baseline={"error_rate": 0.0},
    )
    assert clean.total_anomalies == 0
    assert clean.summary == "Matches baseline — no deviations"
