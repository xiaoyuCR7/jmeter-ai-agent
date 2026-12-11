import asyncio
import json
import psutil
import pytest

from app.models.schemas import check_base_url
from app.services.jmeter import environment, load_variants, run_guard
from app.services.jmeter.executor import JMeterExecutor, PID_FILE, stop_recorded_process
from app.services.jmeter.report_parser import ReportParser
from app.services.jmeter.resource_monitor import ResourceMonitor, ResourceSnapshot
from app.services.jmeter.test_scheduler import TestScheduler


def test_stop_recorded_process_kills_parent_when_child_exits_early(tmp_path, monkeypatch):
    pid_file = tmp_path / PID_FILE
    pid_file.write_text(json.dumps({"pid": 12345, "started": 100.0}), encoding="ascii")

    killed_parent = False

    class FakeChild:
        def kill(self):
            raise psutil.NoSuchProcess(99999)

    class FakeParent:
        def create_time(self):
            return 100.0

        def children(self, recursive=True):
            return [FakeChild()]

        def kill(self):
            nonlocal killed_parent
            killed_parent = True

        def wait(self, timeout=10):
            return 0

    monkeypatch.setattr(psutil, "Process", lambda pid: FakeParent())
    assert stop_recorded_process(str(tmp_path)) is True
    assert killed_parent is True
    assert not pid_file.exists()


def test_executor_kill_process_survives_vanished_child_and_clears_pid_file(tmp_path, monkeypatch):
    pid_file = tmp_path / PID_FILE
    pid_file.write_text("{}", encoding="ascii")
    ex = JMeterExecutor.__new__(JMeterExecutor)
    ex.system = "Linux"

    killed_parent = False

    class FakeChild:
        def kill(self):
            raise psutil.NoSuchProcess(88888)

    class FakeParent:
        def children(self, recursive=True):
            return [FakeChild()]

        def kill(self):
            nonlocal killed_parent
            killed_parent = True

    monkeypatch.setattr(psutil, "Process", lambda pid: FakeParent())
    JMeterExecutor._running_processes["exec-child-race"] = {
        "pid": 54321,
        "process": None,
        "report_dir": str(tmp_path),
        "owned_process_group": False,
    }
    try:
        assert ex._kill_process("exec-child-race") is True
        assert killed_parent is True
        assert "exec-child-race" not in JMeterExecutor._running_processes
        assert not pid_file.exists()
    finally:
        JMeterExecutor._running_processes.pop("exec-child-race", None)


def test_jtl_tail_handles_bom_blank_line_split_utf8_and_nul(tmp_path):
    jtl = tmp_path / "result.jtl"
    header = "\n\ufefftimeStamp,elapsed,label,success\n".encode("utf-8")
    row1 = "1700000000000,42,接口A\x00,true\n".encode("utf-8")
    # Split a multi-byte UTF-8 character across two flushes
    row2 = "1700000001000,55,测试接口,false\n".encode("utf-8")
    split_at = row2.index("测试".encode("utf-8")) + 1

    jtl.write_bytes(header + row1 + row2[:split_at])
    tail = run_guard.JtlTail(str(jtl))
    first_batch = tail.read()
    assert len(first_batch) == 1
    assert first_batch[0]["label"] == "接口A"
    assert first_batch[0]["success"] == "true"

    with open(jtl, "ab") as f:
        f.write(row2[split_at:])

    second_batch = tail.read()
    assert len(second_batch) == 1
    assert second_batch[0]["label"] == "测试接口"
    assert second_batch[0]["success"] == "false"


def test_report_parser_handles_bom_non_utf8_nul_and_truncated_xml(tmp_path):
    csv_jtl = tmp_path / "bom.jtl"
    csv_jtl.write_bytes(
        b"\xef\xbb\xbftimeStamp,elapsed,label,responseCode,responseMessage,success,failureMessage,bytes,sentBytes,allThreads,Latency,Connect\n"
        b"1700000000000,120,/ok,200,OK\x00,true,,512,64,2,100,10\n"
        b"1700000001000,250,/bad,500,\xff\xfe,false,err,128,64,2,200,10\n"
    )
    parser = ReportParser()
    summary = parser.parse_jtl(str(csv_jtl))
    assert summary.total_requests == 2
    assert summary.error_rate == 50.0
    assert set(summary.per_label.keys()) == {"/ok", "/bad"}

    xml_jtl = tmp_path / "truncated.jtl"
    xml_jtl.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<testResults version="1.2">\n'
        '<httpSample t="80" lt="50" ct="5" ts="1700000000000" s="true" lb="/a" rc="200" rm="OK" by="100" sb="20" na="1"/>\n'
        '<httpSample t="90" lb="/truncated"',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Truncated or malformed XML JTL"):
        parser.parse_jtl(str(xml_jtl))


def test_resource_monitor_zero_history_and_scheduler_zero_thresholds():
    mon = ResourceMonitor(cpu_threshold=80.0, memory_threshold=85.0)
    snap = ResourceSnapshot(cpu_percent=10.0, memory_percent=20.0, memory_used_gb=1.0, memory_total_gb=8.0, disk_percent=30.0)
    mon._history.append(snap)
    assert mon.get_history(0) == []
    assert mon.get_history(-5) == []

    sched = TestScheduler(monitor=mon, cpu_threshold=0.0, memory_threshold=0.0)
    assert sched.cpu_threshold == 0.0
    assert sched.memory_threshold == 0.0


def test_environment_invalid_port_scrub_malformed_xml_and_scale_threads_bool(tmp_path):
    assert environment._origin("https://api.example.com:${PORT}/v1") is None
    assert environment._origin("https://api.example.com:99999/v1") is None

    bad_jmx = tmp_path / "bad.jmx"
    bad_jmx.write_text(f"<broken>{environment.SECRET_MARK}", encoding="utf-8")
    with pytest.raises(ValueError, match="Failed to scrub secrets"):
        environment.scrub(bad_jmx)

    with pytest.raises(ValueError):
        load_variants.scale_threads(b"<jmeterTestPlan/>", True)


def test_check_base_url_and_environment_apply_reject_invalid_port():
    with pytest.raises(ValueError, match="端口不合法"):
        check_base_url("https://api.example.com:99999/v1")

    valid_jmx = (
        b'<jmeterTestPlan><hashTree><TestPlan/><hashTree>'
        b'<HTTPSamplerProxy><stringProp name="HTTPSampler.domain">orig.example.com</stringProp></HTTPSamplerProxy>'
        b'<hashTree/></hashTree></hashTree></jmeterTestPlan>'
    )
    with pytest.raises(ValueError):
        environment.apply(
            valid_jmx,
            {
                "base_url": "https://api.example.com:99999/v1",
                "headers": {"Authorization": "Bearer secret-token"},
                "secret_keys": ["Authorization"],
            },
            [],
        )


def test_run_guard_window_trim_removes_out_of_order_expired_samples():
    win = run_guard.Window(seconds=10)
    win.add(stamp=20_000, success=True, elapsed=50)
    win.add(stamp=1_000, success=False, elapsed=100)
    win.add(stamp=15_000, success=True, elapsed=60)
    win.trim(now_ms=20_000)
    assert [s[0] for s in win.samples] == [20_000, 15_000]
    assert win.error_rate() == 0.0


def test_scheduler_hold_until_ready_uses_scheduler_thresholds():
    mon = ResourceMonitor(cpu_threshold=80.0, memory_threshold=85.0)
    snap = ResourceSnapshot(
        cpu_percent=10.0,
        memory_percent=20.0,
        memory_used_gb=1.0,
        memory_total_gb=8.0,
        disk_percent=30.0,
    )
    mon.snapshot = lambda: snap  # type: ignore[method-assign]
    sched = TestScheduler(
        monitor=mon,
        cpu_threshold=0.0,
        memory_threshold=0.0,
        max_wait_seconds=0.05,
    )
    reason = asyncio.run(sched.hold_until_ready())
    assert reason is not None
    assert "Timed out waiting for resources" in reason
    assert mon.cpu_threshold == 80.0
    assert mon.memory_threshold == 85.0


def test_environment_rejects_whitespace_and_invalid_sibling_base_url():
    with pytest.raises(ValueError):
        check_base_url("   ")

    valid_jmx = (
        b'<jmeterTestPlan><hashTree><TestPlan/><hashTree>'
        b'<HTTPSamplerProxy><stringProp name="HTTPSampler.domain">orig.example.com</stringProp></HTTPSamplerProxy>'
        b'<hashTree/></hashTree></hashTree></jmeterTestPlan>'
    )
    with pytest.raises(ValueError):
        environment.apply(
            valid_jmx,
            {"base_url": "   ", "headers": {"Authorization": "Bearer s"}, "secret_keys": ["Authorization"]},
            [],
        )
    with pytest.raises(ValueError):
        environment.apply(
            valid_jmx,
            {"base_url": "https://staging.example.com", "headers": {"Authorization": "Bearer s"}, "secret_keys": ["Authorization"]},
            ["https://legacy.example.com:99999"],
        )


def test_report_parser_rejects_corrupt_numeric_utf8(tmp_path):
    csv_jtl = tmp_path / "corrupt_num.jtl"
    csv_jtl.write_bytes(
        b"timeStamp,elapsed,label,responseCode,responseMessage,success,failureMessage,bytes,sentBytes,allThreads,Latency,Connect\n"
        b"1700000000000,\xff,ok,200,OK,true,,512,64,2,100,10\n"
    )
    with pytest.raises(ValueError, match="Corrupt numeric field"):
        ReportParser().parse_jtl(str(csv_jtl))


def test_run_guard_window_rebase_preserves_samples_after_clock_rollback():
    win = run_guard.Window(seconds=30)
    win.add(stamp=100_000, success=True, elapsed=50)
    win.rebase(-60_000)
    win.add(stamp=41_000, success=False, elapsed=80)
    win.trim(now_ms=41_000)
    assert len(win.samples) == 2
    assert win.first_ms == 40_000


def test_report_parser_rejects_corrupt_csv_header_utf8(tmp_path):
    csv_jtl = tmp_path / "corrupt_header.jtl"
    csv_jtl.write_bytes(
        b"timeStamp,elapsed,label,responseCode,responseMessage,succ\xffss,failureMessage,bytes,sentBytes,allThreads,Latency,Connect\n"
        b"1700000000000,120,fail_req,500,ERR,false,boom,512,64,2,100,10\n"
    )
    with pytest.raises(ValueError, match="Corrupt CSV header"):
        ReportParser().parse_jtl(str(csv_jtl))


def test_scheduler_hold_until_ready_enforces_critical_cpu_after_polling():
    mon = ResourceMonitor(cpu_threshold=80.0, memory_threshold=85.0)
    samples = iter([
        ResourceSnapshot(cpu_percent=80.0, memory_percent=60.0, memory_used_gb=1.0, memory_total_gb=8.0, disk_percent=30.0),
        ResourceSnapshot(cpu_percent=90.0, memory_percent=40.0, memory_used_gb=1.0, memory_total_gb=8.0, disk_percent=30.0),
        ResourceSnapshot(cpu_percent=96.0, memory_percent=40.0, memory_used_gb=1.0, memory_total_gb=8.0, disk_percent=30.0),
    ])
    last = ResourceSnapshot(cpu_percent=96.0, memory_percent=40.0, memory_used_gb=1.0, memory_total_gb=8.0, disk_percent=30.0)
    mon.snapshot = lambda: next(samples, last)  # type: ignore[method-assign]
    sched = TestScheduler(
        monitor=mon,
        cpu_threshold=99.0,
        memory_threshold=50.0,
        max_wait_seconds=0.5,
    )
    reason = asyncio.run(sched.hold_until_ready())
    assert reason is not None
    assert "System overloaded" in reason


def test_scheduler_hold_until_ready_refuses_wait_on_post_poll_recheck():
    mon = ResourceMonitor(cpu_threshold=80.0, memory_threshold=85.0)
    samples = iter([
        ResourceSnapshot(cpu_percent=80.0, memory_percent=60.0, memory_used_gb=1.0, memory_total_gb=8.0, disk_percent=30.0),
        ResourceSnapshot(cpu_percent=70.0, memory_percent=40.0, memory_used_gb=1.0, memory_total_gb=8.0, disk_percent=30.0),
        ResourceSnapshot(cpu_percent=70.0, memory_percent=60.0, memory_used_gb=1.0, memory_total_gb=8.0, disk_percent=30.0),
    ])
    last = ResourceSnapshot(cpu_percent=70.0, memory_percent=60.0, memory_used_gb=1.0, memory_total_gb=8.0, disk_percent=30.0)
    mon.snapshot = lambda: next(samples, last)  # type: ignore[method-assign]
    sched = TestScheduler(
        monitor=mon,
        cpu_threshold=90.0,
        memory_threshold=50.0,
        max_wait_seconds=0.5,
    )
    reason = asyncio.run(sched.hold_until_ready())
    assert reason is not None
    assert "Timed out waiting for resources" in reason


def test_scheduler_hold_until_ready_continues_waiting_on_transient_recheck_wait():
    mon = ResourceMonitor(cpu_threshold=80.0, memory_threshold=85.0)
    calls = {"n": 0}
    busy = ResourceSnapshot(cpu_percent=92.0, memory_percent=20.0, memory_used_gb=1.0, memory_total_gb=8.0, disk_percent=30.0)
    ok = ResourceSnapshot(cpu_percent=15.0, memory_percent=20.0, memory_used_gb=1.0, memory_total_gb=8.0, disk_percent=30.0)

    def scripted_snapshot():
        calls["n"] += 1
        # 1st check_readiness -> WAIT; 2nd check_readiness (recheck) -> WAIT; 3rd -> PROCEED
        return busy if calls["n"] <= 2 else ok

    async def fast_safe(**_kwargs):
        return True

    mon.snapshot = scripted_snapshot  # type: ignore[method-assign]
    mon.wait_until_safe = fast_safe  # type: ignore[method-assign]
    sched = TestScheduler(monitor=mon, cpu_threshold=80.0, memory_threshold=85.0, max_wait_seconds=1.0)
    assert asyncio.run(sched.hold_until_ready()) is None
    assert calls["n"] >= 3


def test_report_parser_rejects_corrupt_label_and_success_utf8(tmp_path):
    csv_label = tmp_path / "corrupt_label.jtl"
    csv_label.write_bytes(
        b"timeStamp,elapsed,label,responseCode,responseMessage,success,failureMessage,bytes,sentBytes,allThreads,Latency,Connect\n"
        b"1700000000000,100,/api/\xff,200,OK,true,,512,64,2,80,10\n"
    )
    with pytest.raises(ValueError, match="Corrupt label field"):
        ReportParser().parse_jtl(str(csv_label))

    csv_success = tmp_path / "corrupt_success.jtl"
    csv_success.write_bytes(
        b"timeStamp,elapsed,label,responseCode,responseMessage,success,failureMessage,bytes,sentBytes,allThreads,Latency,Connect\n"
        b"1700000000000,100,/api/ok,200,OK,tru\xff,,512,64,2,80,10\n"
    )
    with pytest.raises(ValueError, match="Corrupt success field"):
        ReportParser().parse_jtl(str(csv_success))

    xml_label = tmp_path / "corrupt_xml_label.jtl"
    xml_label.write_bytes(
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<testResults version="1.2">'
        b'<httpSample t="80" lt="50" ct="5" ts="1700000000000" s="true" lb="/bad/\xff" rc="200" rm="OK" by="100" sb="20" na="1"/>'
        b'</testResults>'
    )
    with pytest.raises(ValueError, match="Corrupt label field"):
        ReportParser().parse_jtl(str(xml_label))
