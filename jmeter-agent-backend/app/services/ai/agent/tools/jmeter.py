"""Agent tools for JMeter test execution and report analysis."""

import os
import stat
import threading
import asyncio
import logging
from typing import Optional

from app.core.config import settings
from app.services.execution_lifecycle import execution_lifecycle
from app.services.jmeter.environment import ProductionRunNeedsConfirmation
from app.services.jmeter.script_risk import ScriptApprovalRequired
from app.services.jmeter.report_parser import ReportParser
from app.services.ai.agent.tool_registry import Tool

logger = logging.getLogger(__name__)

# Executor is obtained lazily via get_executor() at call sites so importing
# this module never probes the filesystem for the JMeter binary.
_report_parser = ReportParser()


async def _with_script_approval(run, tool_name: str, jmx_path: str, *args, **kwargs):
    """Start a run; a plan with scripts or outside file access needs a second, explicit user approval.

    Approving the tool call alone does not show what the plan does, so the user is asked
    again with the list. The approval covers exactly the bytes that were listed; the model
    can never grant it itself. In headless/policy mode, unapproved script or production runs
    fail fast instead of blocking on a 120-second local UI confirmation dialog.
    """
    from app.services.confirmations import approved_details, confirmations
    headless_or_policy = settings.DEPLOY_MODE == 'headless' or bool(settings.POLICY_FILE.strip())
    initial_shown = approved_details.get() or {}
    if 'expected_env_fingerprint' not in kwargs and initial_shown.get('env_fingerprint') is not None:
        kwargs['expected_env_fingerprint'] = initial_shown['env_fingerprint']
    for _ in range(3):  # Scripts, then a production environment: each asked once.
        try:
            return await run(jmx_path, *args, **kwargs)
        except ScriptApprovalRequired as error:
            shown = approved_details.get() or {}
            # The call's own confirmation listed these scripts for these exact bytes: that was the approval.
            if shown.get('plan_sha256') != error.sha256:
                if headless_or_policy:
                    raise ValueError(f'{error} Explicit approval ticket is required in headless/policy mode.') from error
                decision = await confirmations.ask(tool_name, {'jmx_path': jmx_path},
                                                   {'runs_scripts_on_this_machine': error.findings})
                if decision != 'approved':
                    raise ValueError(f'{error} {_UNAPPROVED[decision]}') from error
            kwargs['approved_sha256'] = error.sha256
        except ProductionRunNeedsConfirmation as error:
            shown = approved_details.get() or {}
            if shown.get('production_approved') is not True:
                if headless_or_policy:
                    raise ValueError(f'{error} Explicit approval ticket is required in headless/policy mode.') from error
                decision = await confirmations.ask(tool_name, {'jmx_path': jmx_path}, {
                    'production_environment': error.environment, 'base_url': error.base_url, 'threads': error.threads})
                if decision != 'approved':
                    raise ValueError(f'{error} {_UNAPPROVED[decision]}') from error
            kwargs['confirm_production'] = True
    return await run(jmx_path, *args, **kwargs)


_UNAPPROVED = {
    'denied': 'The user denied it; do not retry automatically.',
    'unanswered': 'Nobody answered in the JMeter Agent window in time; ask the user to open it, then try again.',
}


async def run_preview(args: dict) -> Optional[dict]:
    """The scripts a plan would run on this machine, listed in the run's own confirmation.

    Approving the call then approves those exact bytes, instead of a second dialog the user did not expect.
    """
    from app.core.config import safe_path, settings
    from app.services.jmeter.script_risk import content_hash, scan
    if settings.JMETER_EXECUTION_MODE != 'local':
        return None
    raw_jmx = str(args.get('jmx_path') or '').strip()
    if not raw_jmx and args.get('plan_id'):
        from app.services.policy import resolve_jmx_path
        resolved, _ = resolve_jmx_path(args)
        raw_jmx = resolved or ''
    if not raw_jmx:
        return None
    def _scan_jmx_file(raw_path: str):
        try:
            path = safe_path(raw_path, allowed_dirs=[settings.TEST_PLANS_DIR])
            with open(path, 'rb') as stream:
                content = stream.read()
        except (OSError, ValueError):
            return None
        findings = scan(content, os.path.dirname(path))
        return {'runs_scripts_on_this_machine': findings, 'plan_sha256': content_hash(content)} if findings else None

    return await asyncio.to_thread(_scan_jmx_file, raw_jmx)


async def _start(tool_name: str, jmx_path: str, execution_id: str, **kwargs) -> dict:
    """Hand a run to the lifecycle and return; it outlives the request that started it."""
    try:
        execution = await _with_script_approval(execution_lifecycle.submit, tool_name, jmx_path, execution_id, **kwargs)
    except (ValueError, FileNotFoundError, FileExistsError) as error:
        return {"error": str(error), "execution_id": execution_id}
    return {"execution_id": execution.id, "test_plan_id": execution.test_plan_id, "status": execution.status.value,
            "next": "The run continues in the background. Call get_execution_status with this execution_id."}


async def plan_run_preview(args: dict) -> Optional[dict]:
    """Preview scripts for a plan_id-based run (such as trial_run_plan) for confirmation & policy checks."""
    from app.services.policy import resolve_jmx_path
    resolved_path, _ = resolve_jmx_path(args)
    if not resolved_path:
        return None
    return await run_preview({'jmx_path': resolved_path})


async def trial_run_plan(plan_id: str) -> dict:
    """Run a single-user, single-iteration trial of a test plan without leaving run history or changing the plan."""
    from app.services import trial_run
    from app.services.execution_lifecycle import validate_id
    from app.services.storage import store

    try:
        validate_id(plan_id)
    except ValueError as error:
        return {"error": str(error), "plan_id": plan_id}

    plan = store.get_test_plan(plan_id)
    if plan is None:
        return {"error": f"Test plan not found: {plan_id}", "plan_id": plan_id}

    async def _run_trial(_jmx_path: str, **kw):
        return await trial_run.run(plan, **kw)

    try:
        result = await _with_script_approval(_run_trial, 'trial_run_plan', plan.jmx_path)
    except (ValueError, FileNotFoundError, FileExistsError) as error:
        return {"error": str(error), "plan_id": plan_id}
    return {"plan_id": plan_id, **result}


async def start_test(
    jmx_path: str = "",
    plan_id: str = "",
    execution_id: str = "",
    skip_resource_check: bool = False,
    callback_url: Optional[str] = None,
    callback_tag: Optional[str] = None,
    git_context: Optional[dict] = None,
) -> dict:
    """Start a JMeter test plan in the background, after a check of the machine's load."""
    resolved_jmx = (jmx_path or "").strip()
    resolved_plan_id = (plan_id or "").strip() or None
    if not resolved_jmx and resolved_plan_id:
        from app.services.storage import store
        plan = store.get_test_plan(resolved_plan_id)
        if plan is None:
            return {"error": f"Test plan not found: {resolved_plan_id}", "plan_id": resolved_plan_id}
        resolved_jmx = plan.jmx_path
    if not resolved_jmx:
        return {"error": "Either jmx_path or plan_id is required"}
    extra_kw = {"test_plan_id": resolved_plan_id} if resolved_plan_id else {}
    return await _start(
        'execute_test',
        resolved_jmx,
        execution_id,
        wait_for_resources=not skip_resource_check,
        callback_url=callback_url,
        callback_tag=callback_tag,
        git_context=git_context,
        **extra_kw,
    )


async def get_execution_status(execution_id: str, include_details: bool = False) -> dict:
    """Current state of one run; terminal once status is completed, failed or cancelled.

    Args:
        execution_id: The execution ID returned when the run started.
        include_details: Include full time_series and uncapped endpoints/error_samples (default False).
    """
    from app.services.evidence import _load_generator
    from app.services.storage import store
    try:
        execution = await store.get_execution_full(execution_id)
    except Exception:
        peek = getattr(store, "peek_execution", None)
        execution = peek(execution_id) if callable(peek) else store.get_execution(execution_id)
    if execution is None:
        return {"error": f"Execution not found: {execution_id}", "execution_id": execution_id}
    summary_dict = execution.summary.model_dump() if execution.summary else None
    if isinstance(summary_dict, dict) and not include_details:
        if summary_dict.get("timeline_segments"):
            summary_dict["timeline_segments_count"] = len(summary_dict["timeline_segments"])
            summary_dict.pop("timeline_segments", None)
            summary_dict["timeline_segments_omitted"] = True
        if summary_dict.get("response_time_distribution"):
            summary_dict.pop("response_time_distribution", None)
            summary_dict["response_time_distribution_omitted"] = True
        per_label = summary_dict.get("per_label")
        if isinstance(per_label, dict) and len(per_label) > 20:
            summary_dict["per_label_total"] = len(per_label)
            summary_dict["per_label"] = dict(list(per_label.items())[:20])
            summary_dict["per_label_truncated"] = True
        err_details = summary_dict.get("error_details")
        if isinstance(err_details, list) and len(err_details) > 10:
            summary_dict["error_details_total"] = len(err_details)
            summary_dict["error_details"] = err_details[:10]
            summary_dict["error_details_truncated"] = True
    return {
        "execution_id": execution.id,
        "test_plan_id": execution.test_plan_id,
        "status": execution.status.value,
        "progress": execution.progress,
        "start_time": execution.start_time.isoformat() if execution.start_time else None,
        "end_time": execution.end_time.isoformat() if execution.end_time else None,
        "report_dir": execution.report_dir, "log_path": execution.log_path,
        "error_message": execution.error_message, "report_status": execution.report_status,
        "report_error": execution.report_error,
        # saturated: the machine running JMeter was at its limit, so the numbers below are not the target's.
        "load_generator": _load_generator(execution.resource_snapshot_pre, execution.resource_snapshot_post),
        "summary": summary_dict,
    }


async def parse_jtl_report(jtl_path: str) -> dict:
    """Parse a JMeter JTL result file and return detailed test summary.

    Args:
        jtl_path: Path to the .jtl file (e.g., reports/<execution_id>/result.jtl).
    """
    try:
        from app.core.config import safe_path
        jtl_path = safe_path(jtl_path)
    except ValueError as e:
        return {"error": str(e)}

    if not os.path.exists(jtl_path):
        return {"error": f"JTL file not found: {jtl_path}"}

    try:
        summary = await asyncio.to_thread(_report_parser.parse_jtl, jtl_path)
        return summary.model_dump()
    except Exception as e:
        return {"error": str(e)}


_ALLOWED_LOG_EXTENSIONS = (".log", ".txt", ".out", ".err")


def _open_readonly_log_fd(path: str) -> int:
    """Open a log file read-only; on Windows include FILE_SHARE_DELETE so cleanup is never blocked."""
    if os.name == "nt":
        import ctypes
        import msvcrt

        GENERIC_READ = 0x80000000
        FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
        OPEN_EXISTING = 3
        FILE_ATTRIBUTE_NORMAL = 0x00000080
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateFileW.restype = ctypes.c_void_p
        handle = kernel32.CreateFileW(
            path,
            GENERIC_READ,
            FILE_SHARE_ALL,
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if handle == INVALID_HANDLE_VALUE:
            raise ctypes.WinError()
        try:
            return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except Exception:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
            raise
    open_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    return os.open(path, open_flags)


async def read_test_log(log_path: str, lines: int = 100) -> dict:
    """Read the tail of a JMeter test log file.

    Args:
        log_path: Path to the log file.
        lines: Number of lines to read from the end.
    """
    try:
        _report_parser._validate_tail_lines(lines)
        from app.core.config import safe_path
        log_path = safe_path(log_path)
    except ValueError as e:
        return {"error": str(e), "log": ""}

    if os.path.splitext(log_path)[1].lower() not in _ALLOWED_LOG_EXTENSIONS:
        return {"error": f"Not a supported log file: {log_path}", "log": ""}

    try:
        fd = _open_readonly_log_fd(log_path)
    except OSError as e:
        return {"error": str(e), "log": ""}

    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return {"error": f"Log file not found: {log_path}", "log": ""}
        stream = os.fdopen(fd, "rb")
    except OSError as e:
        try:
            os.close(fd)
        except OSError:
            pass
        return {"error": str(e), "log": ""}

    close_lock = threading.Lock()
    worker_claimed = False

    def _read_and_close() -> str:
        nonlocal worker_claimed
        with close_lock:
            if worker_claimed:
                return ""
            worker_claimed = True
        try:
            return _report_parser._read_log_stream(stream, lines)
        finally:
            stream.close()

    def _close_if_unclaimed() -> None:
        nonlocal worker_claimed
        should_close = False
        with close_lock:
            if not worker_claimed:
                worker_claimed = True
                should_close = True
        if should_close:
            stream.close()

    try:
        content = await asyncio.to_thread(_read_and_close)
    except (ValueError, OSError) as e:
        _close_if_unclaimed()
        return {"error": str(e), "log": ""}
    except BaseException:
        _close_if_unclaimed()
        raise
    return {"log": content, "line_count": len(content.splitlines())}


async def cancel_execution(execution_id: str) -> dict:
    """Cancel a running JMeter test execution.

    Args:
        execution_id: The execution ID to cancel.
    """
    success = await execution_lifecycle.cancel(execution_id)
    return {"cancelled": success, "execution_id": execution_id}


async def list_report_dir() -> dict:
    """List all test execution reports."""
    def _scan_reports_dir(reports_dir: str) -> list[dict]:
        if not os.path.exists(reports_dir):
            return []
        try:
            entries = os.listdir(reports_dir)
        except OSError:
            return []
        reports = []
        for item in entries:
            item_path = os.path.join(reports_dir, item)
            try:
                if not os.path.isdir(item_path):
                    continue
                jtl_path = os.path.join(item_path, "result.jtl")
                has_jtl = os.path.exists(jtl_path)
                modified = os.path.getmtime(item_path)
            except OSError:
                continue
            reports.append({
                "execution_id": item,
                "has_jtl": has_jtl,
                "modified": modified,
            })
        return sorted(reports, key=lambda r: r["modified"], reverse=True)

    return {"reports": await asyncio.to_thread(_scan_reports_dir, settings.REPORTS_DIR)}



def _distributed_engines(remote_engines: str):
    """The engines to use, or the error to return when there are none."""
    from app.services.jmeter.distributed_executor import dist_executor
    engines = [e.strip() for e in remote_engines.split(",") if e.strip()] if remote_engines else None
    engine_status = dist_executor.get_engine_status()
    if not engines and not engine_status["has_engines"]:
        return None, {
            "error": "No remote engines configured for distributed testing. "
                     "Set JMETER_REMOTE_ENGINES in settings or pass remote_engines.",
            "engine_status": engine_status,
        }
    return engines or dist_executor.get_engines(), None


async def start_distributed(jmx_path: str, execution_id: str = "", remote_engines: str = "") -> dict:
    """Start a run across the remote engines in the background."""
    engines, error = _distributed_engines(remote_engines)
    return error or await _start('execute_distributed', jmx_path, execution_id, remote_engines=engines,
                                 wait_for_resources=True)


async def get_remote_engines() -> dict:
    """Get the list of configured remote JMeter engines."""
    from app.services.jmeter.distributed_executor import dist_executor
    return dist_executor.get_engine_status()

# A tool call is bounded far below a load test's length, so a run is started and then polled.
_BACKGROUND_NOTE = (" Returns as soon as the run has started; it continues in the background. "
                    "Poll get_execution_status with the returned execution_id.")

jmeter_tools = [
    Tool(
        name="trial_run_plan",
        description=(
            "Run a 1-user, 1-iteration trial of a saved test plan under the project's active environment "
            "(timers and schedules disabled) and return masked request/response samples and assertion outcomes. "
            "Does not modify the .jmx file or pollute run history/baselines. Use this to verify extractors, "
            "auth, and assertions before launching sustained load."
        ),
        parameters={
            "type": "object",
            "properties": {
                "plan_id": {"type": "string", "description": "ID of the saved test plan to trial-run"},
            },
            "required": ["plan_id"],
        },
        handler=trial_run_plan,
        risk='execute',
        preview=plan_run_preview,
    ),
    Tool(
        name="execute_test",
        description="Start a JMeter test plan by .jmx path or saved plan_id." + _BACKGROUND_NOTE,
        parameters={
            "type": "object",
            "properties": {
                "jmx_path": {"type": "string", "description": "Absolute path to the .jmx file (required if plan_id is omitted)"},
                "plan_id": {"type": "string", "description": "Saved test_plan_id (alternative to jmx_path)"},
                "execution_id": {"type": "string", "description": "Optional execution ID"},
                "skip_resource_check": {"type": "boolean", "default": False, "description": "Skip waiting for host CPU/memory headroom before starting"},
                "callback_url": {
                    "type": "string",
                    "description": "Optional HTTPS webhook URL (must match WEBHOOK_ALLOWED_HOSTS) for completion callback",
                },
                "callback_tag": {
                    "type": "string",
                    "description": "Optional caller correlation tag echoed back in the webhook payload",
                },
                "git_context": {
                    "type": "object",
                    "description": "Optional Git metadata for regression attribution",
                    "properties": {
                        "repo_slug": {"type": "string"},
                        "branch": {"type": "string"},
                        "git_sha": {"type": "string"},
                        "base_sha": {"type": "string"},
                        "pr_number": {"type": "integer"},
                        "commit_message": {"type": "string"},
                        "changed_files": {"type": "array", "items": {"type": "string"}},
                        "diff_stat": {"type": "string"},
                        "diff_excerpt": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            },
        },
        handler=start_test,
        risk='execute',
        preview=run_preview,
    ),
    Tool(
        name="get_execution_status",
        description="Get one test run's status, progress and, once finished, its summary and report paths.",
        parameters={
            "type": "object",
            "properties": {
                "execution_id": {"type": "string", "description": "The execution ID"},
                "include_details": {"type": "boolean", "default": False, "description": "Include full time_series and uncapped endpoints/error_samples"},
            },
            "required": ["execution_id"],
        },
        handler=get_execution_status,
    ),
    Tool(
        name="parse_jtl_report",
        description="Parse a JMeter JTL result file and get detailed performance summary including response times, throughput, error rate, percentiles, and timeline analysis.",
        parameters={
            "type": "object",
            "properties": {
                "jtl_path": {"type": "string", "description": "Path to the .jtl file, e.g. reports/<execution_id>/result.jtl"},
            },
            "required": ["jtl_path"],
        },
        handler=parse_jtl_report,
    ),
    Tool(
        name="read_test_log",
        description="Read the last N lines of a JMeter test log file to check for errors.",
        parameters={
            "type": "object",
            "properties": {
                "log_path": {"type": "string", "description": "Path to the jmeter.log file"},
                "lines": {"type": "integer", "description": "Number of lines to read (default 100)"},
            },
            "required": ["log_path"],
        },
        handler=read_test_log,
    ),
    Tool(
        name="cancel_execution",
        description="Cancel a running JMeter test.",
        parameters={
            "type": "object",
            "properties": {
                "execution_id": {"type": "string", "description": "The execution ID to cancel"},
            },
            "required": ["execution_id"],
        },
        handler=cancel_execution,
        risk='write',
    ),
    Tool(
        name="execute_distributed",
        description="Start a JMeter test across multiple remote engines for high-scale distributed load testing "
                    "(JMeter's -R master and workers)." + _BACKGROUND_NOTE,
        parameters={
            "type": "object",
            "properties": {
                "jmx_path": {"type": "string", "description": "Path to the .jmx file"},
                "execution_id": {"type": "string", "description": "Optional execution ID"},
                "remote_engines": {"type": "string", "description": "Comma-separated host:port list, e.g. 'slave1:1099,slave2:1099'. Uses config if empty."},
            },
            "required": ["jmx_path"],
        },
        handler=start_distributed,
        risk='execute',
        preview=run_preview,
    ),
    Tool(
        name="get_remote_engines",
        description="List configured remote JMeter engines available for distributed testing.",
        parameters={
            "type": "object",
            "properties": {},
        },
        handler=get_remote_engines,
    ),
]
