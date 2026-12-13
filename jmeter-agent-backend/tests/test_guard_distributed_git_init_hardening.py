import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services import git_context
from app.services.jmeter import run_guard
from app.services.jmeter.distributed_executor import DistributedExecutor


def test_run_guard_checks_machine_memory_before_jtl_exists(tmp_path, monkeypatch):
    missing_jtl = str(tmp_path / "not_created_yet.jtl")
    monkeypatch.setattr(settings, "RUN_GUARD_ENABLED", True)
    monkeypatch.setattr(settings, "RUN_GUARD_MEMORY_PERCENT", 80.0)
    monkeypatch.setattr(run_guard.psutil, "virtual_memory", lambda: SimpleNamespace(percent=95.0))

    reasons: list[str] = []

    async def fake_stop(reason: str) -> None:
        reasons.append(reason)

    asyncio.run(run_guard.watch(missing_jtl, fake_stop, check_seconds=0.001))
    assert len(reasons) == 1
    assert "95%" in reasons[0]


def test_distributed_executor_rejects_bare_string_non_string_and_leading_dash(monkeypatch):
    dist = DistributedExecutor(executor=SimpleNamespace())
    monkeypatch.setattr(settings, "JMETER_DISTRIBUTED_MAX_ENGINES", 4)

    with pytest.raises(ValueError, match="list of host strings"):
        asyncio.run(dist.execute("/tmp/plan.jmx", remote_engines="10.0.0.1"))  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="must be strings"):
        asyncio.run(dist.execute("/tmp/plan.jmx", remote_engines=["10.0.0.1", 123]))  # type: ignore[list-item]

    with pytest.raises(ValueError, match="Invalid remote engine host"):
        asyncio.run(dist.execute("/tmp/plan.jmx", remote_engines=["-Jevil=1"]))

    monkeypatch.setattr(settings, "JMETER_REMOTE_ENGINES", "10.0.0.1,-Jbad=1,10.0.0.2")
    assert dist.get_engines() == ["10.0.0.1", "10.0.0.2"]


def test_git_context_inspect_passes_max_stdout_bytes_and_strips_truncation_suffix(tmp_path, monkeypatch):
    calls: list[tuple[list[str], int | None]] = []

    def fake_run(repo_path, args, *, max_stdout_bytes=None):
        calls.append((args, max_stdout_bytes))
        if args[0] == "rev-parse":
            return "main\n"
        if args[0] == "log":
            return "test commit\n"
        if "--name-only" in args:
            return "a.py\nb.py\npartial_fi" + git_context._TRUNCATION_SUFFIX
        if "--stat" in args:
            return " a.py | 2 +-\n"
        return "diff --git a/a.py b/a.py\n"

    monkeypatch.setattr(git_context, "_run_git_readonly", fake_run)
    ctx = git_context.inspect_git_changes(
        head_sha="abcdef1234567",
        base_sha="1234567abcdef",
        repo_root=str(tmp_path),
    )
    assert ctx.changed_files == ["a.py", "b.py"]
    name_call = next(c for c in calls if "--name-only" in c[0])
    stat_call = next(c for c in calls if "--stat" in c[0])
    assert name_call[1] == git_context.MAX_NAME_ONLY_BYTES
    assert stat_call[1] == git_context.MAX_DIFF_STAT_BYTES


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fchmod only")
def test_init_env_write_secret_file_closes_fd_if_fchmod_fails(tmp_path, monkeypatch):
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "init_env.py"
    spec = importlib.util.spec_from_file_location("init_env_under_test", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    closed_fds: list[int] = []
    real_close = mod.os.close

    def tracking_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    def failing_fchmod(_fd: int, _mode: int) -> None:
        raise OSError("fchmod failed")

    monkeypatch.setattr(mod.os, "name", "posix")
    monkeypatch.setattr(mod.os, "fchmod", failing_fchmod)
    monkeypatch.setattr(mod.os, "close", tracking_close)

    target = tmp_path / ".env"
    with pytest.raises(OSError, match="fchmod failed"):
        mod._write_secret_file(target, "SECRET=1\n")

    assert len(closed_fds) == 1
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []



@pytest.mark.asyncio
async def test_guard_stop_signals_task_cancel_without_awaiting_run_task():
    import asyncio
    from app.services.execution_lifecycle import ExecutionLifecycle

    lifecycle = ExecutionLifecycle()
    started = asyncio.Event()

    async def pending_run():
        started.set()
        await asyncio.sleep(60)

    task = asyncio.create_task(pending_run())
    await started.wait()
    lifecycle._tasks["exec-early"] = task
    try:
        await lifecycle._guard_stop("exec-early", "memory limit")
        assert task.cancelling() > 0 or task.cancelled()
        assert lifecycle._guard_reasons["exec-early"] == "memory limit"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
