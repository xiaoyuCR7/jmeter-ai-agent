"""Runs started to answer a question: does a hypothesis hold, how much load does the system take,
and did this run pass its gate.

Code decides every step. A verification run reruns the hypothesis' plan at the load its prediction
names; the hypothesis ledger then judges it as it judges any later run. A capacity search raises the
load step by step and stops at the first step that fails a requirement, errors too much or stops
gaining throughput; it runs that step again before believing it, then tries the loads in between. The gate turns a run's evidence into pass, fail or error for a CI job.
"""
import asyncio
import hashlib
import json
import logging
import math
import os
import threading
import uuid
import weakref
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field

from app.core.config import settings
from app.core.text import tr
from app.services.execution_lifecycle import TERMINAL, execution_lifecycle, validate_id
from app.services.storage import store

logger = logging.getLogger(__name__)


def _is_native_plan(plan) -> bool:
    jmx_path = getattr(plan, 'jmx_path', None) or ''
    return str(jmx_path).lower().endswith('.json')


def _prepare_native_spec_and_headers(
    plan,
    threads: Optional[int] = None,
    *,
    duration_seconds: Optional[float] = None,
    approved_by_ticket: bool = False,
    expected_sha256: Optional[str] = None,
) -> tuple[dict, dict[str, str]]:
    """Load a native workload JSON spec, validate concurrency & credential/destination policy, and re-inject api_key_env."""
    from app.services.ai.agent.tools.benchmark import _API_KEY_ENV_PREFIX
    from app.services.engines.async_stream_engine import MAX_WORKLOAD_CONCURRENCY
    from app.services.policy import _matches_patterns, _normalize_host, load_policy

    with open(plan.jmx_path, 'rb') as f:
        raw_bytes = f.read()
    actual_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    if expected_sha256 and actual_sha256 != expected_sha256:
        raise ValueError(
            'Native workload specification changed after approval; re-approval is required.'
        )
    spec = json.loads(raw_bytes.decode('utf-8'))
    if not isinstance(spec, dict):
        raise ValueError('Native workload specification must be a JSON object')
    if threads is not None and threads >= 1:
        if isinstance(threads, bool):
            raise ValueError('Requested concurrency must be a positive integer')
        effective_concurrency = int(threads)
    else:
        raw_concurrency = spec.get('concurrency', 1)
        if raw_concurrency is None:
            raw_concurrency = 1
        if isinstance(raw_concurrency, bool):
            raise ValueError('Native workload concurrency must be a positive integer')
        try:
            effective_concurrency = int(raw_concurrency)
        except (TypeError, ValueError) as exc:
            raise ValueError('Native workload concurrency must be a positive integer') from exc
        if effective_concurrency < 1:
            raise ValueError('Native workload concurrency must be >= 1')
    if effective_concurrency > MAX_WORKLOAD_CONCURRENCY:
        raise ValueError(
            f'Requested concurrency ({effective_concurrency}) exceeds native engine limit ({MAX_WORKLOAD_CONCURRENCY})'
        )
    if threads is not None and threads >= 1:
        spec['concurrency'] = effective_concurrency
    if duration_seconds is not None and duration_seconds > 0:
        spec['duration_seconds'] = float(duration_seconds)
    runtime_headers: dict[str, str] = {}
    api_key_env = str(spec.get('api_key_env') or '').strip()
    if api_key_env:
        if not api_key_env.startswith(_API_KEY_ENV_PREFIX) or not api_key_env.replace('_', '').isalnum():
            raise ValueError(
                f"api_key_env must start with '{_API_KEY_ENV_PREFIX}' and contain only alphanumeric/underscore characters"
            )
    policy_active = settings.DEPLOY_MODE == 'headless' or bool((settings.POLICY_FILE or '').strip())
    if policy_active:
        evaluator = load_policy(settings.POLICY_FILE)
        if evaluator.config is None:
            raise ValueError(
                evaluator.load_error or 'Policy unavailable; refusing to prepare native workload replay'
            )
        target_host = _normalize_host(str(spec.get('target_url') or ''))
        if not target_host:
            raise ValueError('Native workload target_url host could not be verified against policy')
        if _matches_patterns(target_host, evaluator.config.denied_hosts):
            raise ValueError(f"Target host '{target_host}' matches policy denied_hosts")
        if not approved_by_ticket:
            if evaluator.config.allowed_hosts and not _matches_patterns(target_host, evaluator.config.allowed_hosts):
                raise ValueError(f"Target host '{target_host}' is not in policy allowed_hosts")
            if api_key_env and api_key_env not in evaluator.config.allowed_api_key_envs:
                raise ValueError(
                    f"Environment credential '{api_key_env}' is not in policy allowed_api_key_envs"
                )
    if api_key_env:
        token_val = os.environ.get(api_key_env, '').strip()
        if not token_val:
            raise ValueError(
                f"Environment variable '{api_key_env}' required by native workload is not set or empty"
            )
        protocol = str(spec.get('protocol') or 'openai_sse').strip().lower()
        if protocol == 'anthropic_sse':
            runtime_headers['x-api-key'] = token_val
        else:
            runtime_headers['Authorization'] = f'Bearer {token_val}'
    return spec, runtime_headers


# ── Verification runs ─────────────────────────────────────

async def start_verification(
    hypothesis_id: str,
    *,
    approved_sha256=None,
    confirm_production=False,
    expected_env_fingerprint: Optional[dict] = None,
    approved_threads: Optional[int] = None,
    via_ticket: bool = False,
):
    """Run the hypothesis' plan at the load its prediction is about; returns the new run."""
    from app.services.ai.memory import fact_ledger, hypothesis_ledger, prediction
    from app.models.schemas import HypothesisStatus
    hyp = await hypothesis_ledger.get(hypothesis_id)
    if hyp is None:
        raise LookupError('Hypothesis not found')
    if hyp.status != HypothesisStatus.UNTESTED:
        raise ValueError(tr('这条假设已经有结论，不需要再验证',
                            'This hypothesis is already settled; there is nothing left to verify'))
    expected = hyp.prediction or prediction.from_text(hyp.testable_prediction)
    if not prediction.checkable(expected):
        raise ValueError(tr(
            '这条假设没有程序能检查的预测，或者要先做一项改动再验证；请改完后手动运行，再在报告里判定',
            'This hypothesis has no prediction a program can check, or needs a change made first; make the '
            'change, run the plan yourself, then settle it on the report page'))
    plan = store.get_test_plan(hyp.module)
    if plan is None:
        raise LookupError('The plan this hypothesis came from no longer exists')
    threads = approved_threads if approved_threads is not None else expected.get('threads')
    if threads is None:
        source = await fact_ledger.load(hyp.source_execution_id)
        threads = (source.load or {}).get('threads') if source else None
        has_active_env = isinstance(expected_env_fingerprint, dict) and expected_env_fingerprint.get('kind') != 'none'
        if threads is None and has_active_env:
            raise ValueError('Could not determine verification thread load from prediction or source execution')
    purpose = {'kind': 'verification', 'hypothesis_id': hypothesis_id, 'prediction': prediction.describe(expected)}
    if _is_native_plan(plan):
        spec, runtime_headers = await asyncio.to_thread(
            _prepare_native_spec_and_headers,
            plan,
            int(threads) if threads else None,
            approved_by_ticket=bool(via_ticket),
            expected_sha256=approved_sha256,
        )
        return await execution_lifecycle.submit_native_workload(
            spec,
            engine='async_stream',
            project_id=plan.project_id,
            test_plan_id=plan.id,
            runtime_headers=runtime_headers or None,
            expected_env_fingerprint=expected_env_fingerprint,
            confirm_production=confirm_production,
            purpose=purpose,
            approved_by_ticket=bool(via_ticket),
            wait_for_resources=True,
        )
    return await execution_lifecycle.submit(
        plan.jmx_path, test_plan_id=plan.id, approved_sha256=approved_sha256, confirm_production=confirm_production,
        threads=int(threads) if threads else None, purpose=purpose, wait_for_resources=True,
        expected_env_fingerprint=expected_env_fingerprint)


# ── Capacity search ───────────────────────────────────────

MAX_STEPS = 12
MAX_REFINE_STEPS = 4
REFINE_MIN_GAP = 0.1  # Of the last passing load: a closer pair than this is answer enough.
# A step that turned less than this share of its added users into throughput has saturated something.
PLATEAU_SHARE = 0.2


class CapacityStep(BaseModel):
    threads: int
    execution_id: Optional[str] = None
    # pending, running, passed, stopped, failed, skipped (never run: the search ended first),
    # retried (stopped once, then passed when run again: noise, not the limit)
    status: str = 'pending'
    phase: str = 'ramp'  # ramp: the planned steps. confirm: a stopping step run again. refine: between pass and stop.
    throughput: Optional[float] = None
    p95: Optional[float] = None
    error_rate: Optional[float] = None
    ttft_p95: Optional[float] = None
    tpot_avg: Optional[float] = None
    tokens_per_sec: Optional[float] = None
    stream_interruption_rate: Optional[float] = None
    requirements: Optional[str] = None  # pass, fail, incomplete, none
    generator_saturated: bool = False  # The machine running JMeter was at its limit: the numbers are its own.
    note: str = ''


class CapacitySearch(BaseModel):
    id: str
    plan_id: str
    project_id: str
    status: str = 'running'  # running, finished, failed, cancelled
    max_error_rate: float
    step_duration_seconds: Optional[int] = None
    max_ttft_p95_ms: Optional[float] = None
    confirm_stop: bool = True
    refine_steps: int = 2
    steps: list[CapacityStep]
    capacity_threads: Optional[int] = None  # The highest load that passed every check.
    capacity_throughput: Optional[float] = None
    stop_reason: str = ''
    report_execution_id: Optional[str] = None  # The one step whose AI report covers the whole search.
    callback_tag: Optional[str] = None
    created_at: datetime = Field(default_factory=datetime.now)
    finished_at: Optional[datetime] = None


def _parse_finite_float(value) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) else None


def capacity_steps(start: int, maximum: int, factor: float) -> list[int]:
    """Loads to try: from ``start`` multiplied by ``factor`` up to ``maximum``, which is always the last."""
    if isinstance(start, bool) or isinstance(maximum, bool) or start < 1 or maximum < start:
        raise ValueError(tr('起始线程数至少为 1，且不大于最大线程数',
                            'Start with at least 1 thread and no more than the maximum'))
    parsed_factor = _parse_finite_float(factor)
    if parsed_factor is None or not 1.1 <= parsed_factor <= 4:
        raise ValueError(tr('每步倍数需要在 1.1 到 4 之间', 'The step factor must be between 1.1 and 4'))
    factor = parsed_factor
    steps, current = [start], start
    while current < maximum and len(steps) < MAX_STEPS:
        current = min(maximum, max(current + 1, math.ceil(current * factor)))
        steps.append(current)
    if steps[-1] != maximum:
        raise ValueError(tr(f'最多 {MAX_STEPS} 步；请调大倍数或调小最大线程数',
                            f'At most {MAX_STEPS} steps; use a larger factor or a lower maximum'))
    return steps


def saturated_reason() -> str:
    return tr('压测机饱和（运行期间 CPU 或内存长时间达到上限），这一步的结果不可信；请降低单机负载或改用分布式执行',
              'The load generator was saturated (CPU or memory at its limit for much of the run), so this step '
              'cannot be trusted; put less load on one machine or run distributed')


def judge_step(
    step: CapacityStep,
    previous: Optional[CapacityStep],
    max_error_rate: float,
    max_ttft_p95_ms: Optional[float] = None,
) -> Optional[str]:
    """Why the search stops at this step, or None when the system took this load."""
    if step.generator_saturated:
        return saturated_reason()  # First: every other number of this step is the load generator's, not the target's.
    if step.requirements == 'fail':
        return tr('性能需求不达标', 'Performance requirements not met')
    if step.error_rate is not None and step.error_rate > max_error_rate:
        return tr(f'错误率 {step.error_rate:g}% 超过 {max_error_rate:g}%',
                  f'Error rate {step.error_rate:g}% is above {max_error_rate:g}%')
    if step.stream_interruption_rate is not None and step.stream_interruption_rate > max_error_rate:
        return tr(f'流式断流率 {step.stream_interruption_rate:g}% 超过 {max_error_rate:g}%',
                  f'Stream interruption rate {step.stream_interruption_rate:g}% is above {max_error_rate:g}%')
    if max_ttft_p95_ms is not None:
        if step.ttft_p95 is None:
            return tr(
                f'样本不足：缺少首字延迟 TTFT P95 指标，无法验证 {max_ttft_p95_ms:g} ms 上限',
                f'Insufficient evidence: TTFT P95 metric is missing and cannot be verified against {max_ttft_p95_ms:g} ms ceiling',
            )
        if step.ttft_p95 > max_ttft_p95_ms:
            return tr(f'首字延迟 TTFT P95 {step.ttft_p95:g} ms 超过 {max_ttft_p95_ms:g} ms',
                      f'TTFT P95 {step.ttft_p95:g} ms is above {max_ttft_p95_ms:g} ms')
    if previous is not None and previous.tokens_per_sec and step.tokens_per_sec is not None:
        added = (step.threads - previous.threads) / previous.threads
        gained_tok = (step.tokens_per_sec - previous.tokens_per_sec) / previous.tokens_per_sec
        if added > 0 and gained_tok < PLATEAU_SHARE * added:
            return tr(f'Token 吞吐不再随并发增长（并发 +{added * 100:.0f}%，Tokens/s {gained_tok * 100:+.1f}%）',
                      f'Token throughput no longer grows with concurrency (concurrency +{added * 100:.0f}%, '
                      f'tokens/s {gained_tok * 100:+.1f}%)')
    elif previous is not None and previous.throughput and step.throughput is not None:
        added = (step.threads - previous.threads) / previous.threads
        gained = (step.throughput - previous.throughput) / previous.throughput
        if added > 0 and gained < PLATEAU_SHARE * added:
            return tr(f'吞吐量不再随负载增长（线程 +{added * 100:.0f}%，吞吐量 {gained * 100:+.1f}%）',
                      f'Throughput no longer grows with load (threads +{added * 100:.0f}%, '
                      f'throughput {gained * 100:+.1f}%)')
    return None


def refine_load(passed: int, stopped: int) -> Optional[int]:
    """The load halfway between the last that passed and the first that did not; None once they are close."""
    if stopped - passed <= max(1, math.ceil(passed * REFINE_MIN_GAP)):
        return None
    return (passed + stopped) // 2


_search_file_lock = threading.RLock()


def _searches_dir() -> str:
    return os.path.join(settings.BASE_DIR, 'capacity_searches')


def _save(search: CapacitySearch) -> None:
    os.makedirs(_searches_dir(), exist_ok=True)
    path = os.path.join(_searches_dir(), f'{search.id}.json')
    tmp = path + '.tmp'
    with _search_file_lock:
        try:
            with open(tmp, 'w', encoding='utf-8') as stream:
                stream.write(search.model_dump_json(indent=2))
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def load_search(search_id: str) -> Optional[CapacitySearch]:
    validate_id(search_id)
    path = os.path.join(_searches_dir(), f'{search_id}.json')
    try:
        with _search_file_lock:
            with open(path, encoding='utf-8') as stream:
                raw = stream.read()
        search = CapacitySearch.model_validate_json(raw)
    except (OSError, ValueError):
        return None
    if search.status != 'running':
        _mark_unrun(search)  # Searches saved before "skipped" existed still read "waiting".
    return search


def _mark_unrun(search: CapacitySearch) -> None:
    """An ended search leaves its higher loads unrun: "waiting" read as if they still would."""
    for step in search.steps:
        if step.status == 'pending' and not step.execution_id:
            step.status = 'skipped'


def list_searches(plan_id: str) -> list[CapacitySearch]:
    try:
        names = sorted(os.listdir(_searches_dir()), reverse=True)
    except OSError:
        return []
    found = []
    for name in names:
        if name.endswith('.json'):
            try:
                search = load_search(name[:-5])
            except ValueError:
                continue
            if search is not None and search.plan_id == plan_id:
                found.append(search)
    return sorted(found, key=lambda search: search.created_at, reverse=True)


_running: dict[str, asyncio.Task] = {}
_capacity_start_locks: 'weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]' = weakref.WeakKeyDictionary()


def _get_capacity_start_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _capacity_start_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _capacity_start_locks[loop] = lock
    return lock


async def requirement_verdict(execution) -> Optional[str]:
    from app.services import requirements as requirement_service
    try:
        stored = await requirement_service.get_requirements(execution.project_id)
        return (await asyncio.to_thread(
            requirement_service.evaluate_run, stored, execution.summary, execution.jmx_path
        )).verdict
    except Exception as error:
        logger.warning('Requirements not evaluated for %s: %s', execution.id, error)
        return None


def _check_step_policy(
    plan,
    step_threads: int,
    *,
    via_ticket: bool = False,
    approved_max_threads: Optional[int] = None,
    schedule_start: Optional[int] = None,
    schedule_max: Optional[int] = None,
    schedule_factor: Optional[float] = None,
    confirm_stop: bool = True,
    refine_steps: int = 2,
    executed_runs: int = 0,
    step_duration_seconds: Optional[int] = None,
) -> Optional[str]:
    """Re-evaluate policy.yaml before every capacity step when headless or policy mode is active."""
    if not (settings.DEPLOY_MODE == 'headless' or bool(settings.POLICY_FILE.strip())):
        return None
    from app.services.policy import load_policy
    evaluator = load_policy(settings.POLICY_FILE)
    eval_args = {
        'plan_id': plan.id,
        'start_threads': schedule_start if schedule_start is not None else step_threads,
        'max_threads': max(step_threads, schedule_max) if schedule_max is not None else step_threads,
        'threads': step_threads,
        'confirm_stop': bool(confirm_stop),
        'refine_steps': int(refine_steps),
        'executed_runs': max(0, int(executed_runs)),
    }
    if schedule_factor is not None:
        eval_args['factor'] = schedule_factor
    if step_duration_seconds is not None and _is_native_plan(plan):
        eval_args['step_duration_seconds'] = int(step_duration_seconds)
    decision = evaluator.evaluate('start_capacity_search', eval_args)
    if decision.action == 'deny' or (
        bool(settings.POLICY_FILE.strip()) and decision.matched_rule == 'policy_unavailable'
    ):
        return f'Policy denied step ({step_threads} threads): {decision.reason}'
    if via_ticket:
        if approved_max_threads is not None and step_threads > approved_max_threads:
            return (
                f'Step threads ({step_threads}) exceeds ticket-approved '
                f'max_threads ({approved_max_threads})'
            )
        return None
    if decision.action != 'auto_approve':
        return f'Policy blocked step ({step_threads} threads): {decision.reason}'
    return None


def validate_capacity_search_preflight(
    plan_id: str,
    *,
    start_threads: int,
    max_threads: int,
    factor: float = 1.5,
    step_duration_seconds: Optional[int] = None,
) -> None:
    """Validate plan existence, active search conflict, and schedule bounds before consuming an approval ticket."""
    plan = store.get_test_plan(plan_id)
    if plan is None:
        raise LookupError('Test plan not found')
    if any(not task.done() for task in _running.values()):
        raise RuntimeError(tr('已有一个容量探索在运行，等它结束或取消后再开始',
                              'A capacity search is already running; wait for it to end or cancel it first'))
    if step_duration_seconds is not None and not _is_native_plan(plan):
        raise ValueError('step_duration_seconds is only supported for native streaming/MCP plans')
    if _is_native_plan(plan):
        from app.services.engines.async_stream_engine import MAX_WORKLOAD_CONCURRENCY
        if (
            isinstance(start_threads, bool)
            or isinstance(max_threads, bool)
            or max_threads > MAX_WORKLOAD_CONCURRENCY
            or start_threads > MAX_WORKLOAD_CONCURRENCY
        ):
            raise ValueError(
                f'Native capacity search load ({max(start_threads, max_threads)}) exceeds '
                f'engine limit ({MAX_WORKLOAD_CONCURRENCY})'
            )
    capacity_steps(start_threads, max_threads, factor)


async def start_capacity_search(plan_id: str, *, start_threads: int, max_threads: int, factor: float = 1.5,
                                max_error_rate: float = 1.0, confirm_stop: bool = True, refine_steps: int = 2,
                                step_duration_seconds: Optional[int] = None,
                                max_ttft_p95_ms: Optional[float] = None,
                                approved_sha256=None, confirm_production=False,
                                expected_env_fingerprint: Optional[dict] = None,
                                via_ticket: bool = False, approved_max_threads: Optional[int] = None,
                                callback_url: Optional[str] = None, callback_tag: Optional[str] = None):
    """Prepare the first step now, so an approval or production prompt reaches the caller; run the rest after.

    ``confirm_stop`` runs a stopping load once more before believing it: one run is one sample. ``refine_steps``
    then tries that many loads between the last that passed and the first that did not.
    """
    plan = store.get_test_plan(plan_id)
    if plan is None:
        raise LookupError('Test plan not found')
    async with _get_capacity_start_lock():
        if any(not task.done() for task in _running.values()):
            raise RuntimeError(tr('已有一个容量探索在运行，等它结束或取消后再开始',
                                  'A capacity search is already running; wait for it to end or cancel it first'))
        if isinstance(refine_steps, bool) or not 0 <= refine_steps <= MAX_REFINE_STEPS:
            raise ValueError(tr(f'细化步数需要在 0 到 {MAX_REFINE_STEPS} 之间',
                                f'Refinement steps must be between 0 and {MAX_REFINE_STEPS}'))
        parsed_err = _parse_finite_float(max_error_rate) if isinstance(max_error_rate, (int, float)) else None
        if parsed_err is None or not 0.0 <= parsed_err <= 100.0:
            raise ValueError('max_error_rate must be a finite number between 0 and 100')
        if step_duration_seconds is not None:
            if not _is_native_plan(plan):
                raise ValueError('step_duration_seconds is only supported for native streaming/MCP plans')
            if isinstance(step_duration_seconds, bool):
                raise ValueError('step_duration_seconds must be between 1 and 3600')
            try:
                parsed_dur_float = float(step_duration_seconds)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError('step_duration_seconds must be between 1 and 3600') from exc
            if not math.isfinite(parsed_dur_float) or not parsed_dur_float.is_integer():
                raise ValueError('step_duration_seconds must be between 1 and 3600')
            parsed_dur = int(parsed_dur_float)
            if parsed_dur < 1 or parsed_dur > 3600:
                raise ValueError('step_duration_seconds must be between 1 and 3600')
        if max_ttft_p95_ms is not None:
            parsed_ttft = _parse_finite_float(max_ttft_p95_ms)
            if parsed_ttft is None or parsed_ttft <= 0:
                raise ValueError('max_ttft_p95_ms must be > 0')
        validated_callback_url: Optional[str] = None
        if callback_url is not None and str(callback_url).strip():
            from app.services import notifications
            validated_callback_url = await asyncio.to_thread(
                notifications.validate_callback_url, str(callback_url).strip(), require_whitelist=True
            )
        if _is_native_plan(plan):
            from app.services.engines.async_stream_engine import MAX_WORKLOAD_CONCURRENCY
            if (
                isinstance(start_threads, bool)
                or isinstance(max_threads, bool)
                or max_threads > MAX_WORKLOAD_CONCURRENCY
                or start_threads > MAX_WORKLOAD_CONCURRENCY
            ):
                raise ValueError(
                    f'Native capacity search load ({max(start_threads, max_threads)}) exceeds '
                    f'engine limit ({MAX_WORKLOAD_CONCURRENCY})'
                )
        steps = capacity_steps(start_threads, max_threads, factor)
        step0_violation = _check_step_policy(
            plan,
            steps[0],
            via_ticket=via_ticket,
            approved_max_threads=approved_max_threads,
            schedule_start=start_threads,
            schedule_max=max_threads,
            schedule_factor=factor,
            confirm_stop=confirm_stop,
            refine_steps=refine_steps,
            executed_runs=0,
            step_duration_seconds=int(step_duration_seconds) if step_duration_seconds is not None else None,
        )
        if step0_violation:
            raise ValueError(step0_violation)
        search = CapacitySearch(id=uuid.uuid4().hex, plan_id=plan_id, project_id=plan.project_id,
                                max_error_rate=max_error_rate,
                                step_duration_seconds=int(step_duration_seconds) if step_duration_seconds is not None else None,
                                max_ttft_p95_ms=float(max_ttft_p95_ms) if max_ttft_p95_ms is not None else None,
                                confirm_stop=confirm_stop, refine_steps=refine_steps,
                                callback_tag=str(callback_tag) if callback_tag else None,
                                steps=[CapacityStep(threads=n) for n in steps])
        if _is_native_plan(plan):
            if via_ticket and not approved_sha256:
                def _hash_plan_file(path_str: str) -> str:
                    with open(path_str, 'rb') as _f:
                        return hashlib.sha256(_f.read()).hexdigest()

                approved_sha256 = await asyncio.to_thread(_hash_plan_file, plan.jmx_path)
            spec0, hdrs0 = await asyncio.to_thread(
                _prepare_native_spec_and_headers,
                plan,
                steps[0],
                duration_seconds=search.step_duration_seconds,
                approved_by_ticket=bool(via_ticket),
                expected_sha256=approved_sha256,
            )
            first = await execution_lifecycle.prepare_native_workload(
                spec0,
                engine='async_stream',
                project_id=plan.project_id,
                test_plan_id=plan_id,
                runtime_headers=hdrs0 or None,
                expected_env_fingerprint=expected_env_fingerprint,
                confirm_production=confirm_production,
                purpose={'kind': 'capacity', 'search_id': search.id, 'step': 0},
                approved_by_ticket=bool(via_ticket),
            )
        else:
            first = await execution_lifecycle.prepare(
                plan.jmx_path, test_plan_id=plan_id, approved_sha256=approved_sha256, confirm_production=confirm_production,
                threads=steps[0], purpose={'kind': 'capacity', 'search_id': search.id, 'step': 0},
                expected_env_fingerprint=expected_env_fingerprint)
        search.steps[0].execution_id = first.id
        try:
            await asyncio.to_thread(_save, search)
        except Exception:
            try:
                await execution_lifecycle.cancel(first.id)
            except Exception:
                logger.debug('Cleanup cancel failed for prepared execution %s', first.id, exc_info=True)
            raise
        _running[search.id] = asyncio.create_task(_search(
            search, plan, first, approved_sha256, confirm_production,
            expected_env_fingerprint=expected_env_fingerprint,
            via_ticket=via_ticket,
            approved_max_threads=approved_max_threads,
            callback_url=validated_callback_url,
            schedule_start=start_threads,
            schedule_max=max_threads,
            schedule_factor=factor,
        ))
        return search


async def _run_step(search: CapacitySearch, plan, step: CapacityStep, approvals: dict, prepared=None,
                    *, policy_ctx: Optional[dict] = None) -> bool:
    """Run one load and fill the step with what it measured; False when stopped by policy or failed."""
    from app.services.evidence import load_generator_saturated
    pctx = policy_ctx or {}
    executed_so_far = sum(1 for s in search.steps if s is not step and s.execution_id)
    policy_violation = await asyncio.to_thread(
        _check_step_policy,
        plan,
        step.threads,
        via_ticket=bool(pctx.get('via_ticket')),
        approved_max_threads=pctx.get('approved_max_threads'),
        schedule_start=pctx.get('schedule_start'),
        schedule_max=pctx.get('schedule_max'),
        schedule_factor=pctx.get('schedule_factor'),
        confirm_stop=search.confirm_stop,
        refine_steps=search.refine_steps,
        executed_runs=executed_so_far,
        step_duration_seconds=search.step_duration_seconds,
    )
    if policy_violation:
        if prepared is not None:
            try:
                if prepared.jmx_path:
                    from app.services.jmeter import environment as environment_for_run
                    await asyncio.to_thread(environment_for_run.scrub, prepared.jmx_path)
            except Exception as exc:
                logger.warning('Failed to scrub staged JMX for cancelled step %s: %s', prepared.id, exc)
            finally:
                await execution_lifecycle.cancel(prepared.id)
        step.status = 'stopped'
        step.note = policy_violation
        await asyncio.to_thread(_save, search)
        return False
    if prepared is None:
        step_purpose = {'kind': 'capacity', 'search_id': search.id, 'step': search.steps.index(step)}
        if _is_native_plan(plan):
            step_via_ticket = bool(pctx.get('via_ticket'))
            spec_n, hdrs_n = await asyncio.to_thread(
                _prepare_native_spec_and_headers,
                plan,
                step.threads,
                duration_seconds=search.step_duration_seconds,
                approved_by_ticket=step_via_ticket,
                expected_sha256=approvals.get('approved_sha256'),
            )
            prepared = await execution_lifecycle.prepare_native_workload(
                spec_n,
                engine='async_stream',
                project_id=plan.project_id,
                test_plan_id=plan.id,
                runtime_headers=hdrs_n or None,
                expected_env_fingerprint=approvals.get('expected_env_fingerprint'),
                confirm_production=bool(approvals.get('confirm_production')),
                purpose=step_purpose,
                approved_by_ticket=step_via_ticket,
            )
        else:
            prepared = await execution_lifecycle.prepare(
                plan.jmx_path, test_plan_id=plan.id, threads=step.threads, **approvals,
                purpose=step_purpose)
    step.execution_id, step.status = prepared.id, 'running'
    await asyncio.to_thread(_save, search)
    # Its own task: a guard stop or a cancel of the run must not cancel the search with it. Held until
    # the machine has settled: the previous step's load would otherwise leak into this one.
    execution_lifecycle.submit_prepared(prepared, wait_for_resources=True)
    execution = await execution_lifecycle.wait(prepared.id)
    if execution is None or execution.status.value != 'completed' or not execution.summary:
        err_msg = (execution.error_message if execution else '') or tr('运行没有完成', 'The run did not complete')
        step.status = 'stopped' if err_msg.startswith('Policy denied execution:') else 'failed'
        step.note = err_msg
        return False
    summary = execution.summary
    per_label = getattr(summary, 'per_label', None) or {}
    if isinstance(per_label, dict) and per_label:
        workload_total = sum(
            int(stats.get('count') or 0)
            for lbl, stats in per_label.items()
            if isinstance(lbl, str) and not lbl.startswith('mcp-lifecycle:') and isinstance(stats, dict)
        )
    else:
        workload_total = int(getattr(summary, 'total_requests', 0) or 0)
    if workload_total <= 0:
        step.status = 'failed'
        step.note = tr(
            '样本不足：该阶梯完成了 0 个业务请求（仅含 MCP 握手样本或 step_duration_seconds 过短导致截断），请增大步进持续时间后重试',
            'Insufficient evidence: 0 workload requests completed in this step (only MCP lifecycle samples or step_duration_seconds too short); increase duration and retry',
        )
        return False
    effective_error_rate = summary.error_rate
    # Include MCP lifecycle initialization failures (e.g. mcp-lifecycle:initialize)
    # in capacity admission error-rate even when tool samples exist, while keeping
    # handshake latency out of tool-call latency metrics.
    init_total = 0
    init_errors = 0.0
    if isinstance(per_label, dict):
        for lbl, stats in per_label.items():
            if not isinstance(lbl, str) or not lbl.startswith('mcp-lifecycle:') or not isinstance(stats, dict):
                continue
            lbl_count = int(stats.get('count') or 0)
            if lbl_count <= 0:
                continue
            lbl_err_rate = float(stats.get('error_rate') or 0.0)
            init_total += lbl_count
            init_errors += lbl_count * (lbl_err_rate / 100.0)
    if init_errors > 0 and init_total > 0:
        base_total = int(getattr(summary, 'total_requests', 0) or 0)
        base_errors = base_total * (float(summary.error_rate or 0.0) / 100.0)
        combined_total = base_total + init_total
        if combined_total > 0:
            effective_error_rate = max(
                float(effective_error_rate or 0.0),
                round(((base_errors + init_errors) / combined_total) * 100.0, 2),
            )
    step.throughput, step.error_rate = summary.throughput, effective_error_rate
    step.p95 = (summary.percentiles or {}).get('p95')
    sm = getattr(summary, 'streaming_metrics', None)
    if sm is not None:
        step.ttft_p95 = (sm.ttft_percentiles or {}).get('p95')
        step.tpot_avg = sm.tpot_avg_ms
        step.tokens_per_sec = sm.tokens_per_sec
        step.stream_interruption_rate = sm.stream_interruption_rate
    step.requirements = await requirement_verdict(execution)
    step.generator_saturated = load_generator_saturated(execution)
    return True


async def _search(
    search: CapacitySearch,
    plan,
    first,
    approved_sha256,
    confirm_production,
    *,
    expected_env_fingerprint: Optional[dict] = None,
    via_ticket: bool = False,
    approved_max_threads: Optional[int] = None,
    callback_url: Optional[str] = None,
    schedule_start: Optional[int] = None,
    schedule_max: Optional[int] = None,
    schedule_factor: Optional[float] = None,
) -> None:
    approvals = {
        'approved_sha256': approved_sha256,
        'confirm_production': confirm_production,
        'expected_env_fingerprint': expected_env_fingerprint,
    }
    policy_ctx = {
        'via_ticket': via_ticket,
        'approved_max_threads': approved_max_threads,
        'schedule_start': schedule_start,
        'schedule_max': schedule_max,
        'schedule_factor': schedule_factor,
    }
    previous: Optional[CapacityStep] = None  # The highest load that passed.
    stopped: Optional[CapacityStep] = None   # The lowest load that did not.
    reason = ''

    def passed(step: CapacityStep) -> None:
        nonlocal previous
        step.status = 'passed'
        search.capacity_threads, search.capacity_throughput = step.threads, step.throughput
        previous = step

    try:
        for index, step in enumerate(list(search.steps)):
            if not await _run_step(search, plan, step, approvals, first if index == 0 else None, policy_ctx=policy_ctx):
                if step.status == 'stopped' and step.note:
                    search.status, search.stop_reason = 'finished', step.note
                else:
                    search.status, search.stop_reason = 'failed', tr(
                        f'{step.threads} 线程的运行没有完成', f'The run at {step.threads} threads did not complete')
                return
            reason = judge_step(step, previous, search.max_error_rate, search.max_ttft_p95_ms)
            if not reason:
                passed(step)
                await asyncio.to_thread(_save, search)
                continue
            step.status, step.note = 'stopped', reason
            if search.confirm_stop and not step.generator_saturated:
                # One run is one sample; a second at the same load tells a limit from a bad minute.
                repeat = CapacityStep(threads=step.threads, phase='confirm')
                search.steps.append(repeat)
                if not await _run_step(search, plan, repeat, approvals, policy_ctx=policy_ctx):
                    if repeat.status == 'stopped' and repeat.note:
                        search.status, search.stop_reason = 'finished', repeat.note
                    else:
                        search.status, search.stop_reason = 'failed', tr(
                            f'{repeat.threads} 线程的复测没有完成',
                            f'The repeat run at {repeat.threads} threads did not complete')
                    return
                again = judge_step(repeat, previous, search.max_error_rate, search.max_ttft_p95_ms)
                if not again:
                    step.status, step.note = 'retried', tr(
                        f'{reason}；复测通过，按波动处理', f'{reason}; the repeat run passed, so this was noise')
                    passed(repeat)
                    await asyncio.to_thread(_save, search)
                    continue
                repeat.status, repeat.note, reason = 'stopped', again, again
                step = repeat
            stopped = step
            break
        else:
            search.stop_reason = tr(f'最大负载 {previous.threads} 线程仍然通过',
                                    f'The highest load, {previous.threads} threads, still passed')
        if stopped is not None:
            search.stop_reason = tr(f'{stopped.threads} 线程：{reason}', f'{stopped.threads} threads: {reason}')
            if previous is not None and not stopped.generator_saturated:
                await _refine(search, plan, approvals, previous, stopped, passed, policy_ctx=policy_ctx)
        search.status = 'finished'
        await _report(search)
    except asyncio.CancelledError:
        search.status, search.stop_reason = 'cancelled', tr('已取消', 'Cancelled')
        for step in search.steps:
            if step.status in ('pending', 'running') and step.execution_id:
                # Also a prepared first step that never started, so it does not wait forever.
                try:
                    await execution_lifecycle.cancel(step.execution_id)
                except Exception:
                    logger.debug('Cleanup cancel failed for execution %s', step.execution_id, exc_info=True)
                step.status = 'failed'
        raise
    except Exception as error:
        logger.exception('Capacity search %s failed', search.id)
        search.status, search.stop_reason = 'failed', str(error)
        for step in search.steps:
            if step.status in ('pending', 'running') and step.execution_id:
                try:
                    await execution_lifecycle.cancel(step.execution_id)
                except Exception:
                    logger.debug('Cleanup cancel failed for execution %s', step.execution_id, exc_info=True)
                step.status = 'failed'
    finally:
        _mark_unrun(search)
        search.finished_at = datetime.now()
        await asyncio.to_thread(_save, search)
        _running.pop(search.id, None)
        try:
            from app.services import notifications
            notifications.notify_capacity_finished(search, callback_url=callback_url)
        except Exception as notify_err:
            logger.warning('Failed to schedule capacity callback for %s: %s', search.id, notify_err)


async def _refine(search: CapacitySearch, plan, approvals: dict, previous: CapacityStep, stopped: CapacityStep,
                  passed, *, policy_ctx: Optional[dict] = None) -> None:
    """Narrow the gap the ramp left: with a factor of 2 the limit is anywhere in a twofold range."""
    low, high, tried = previous, stopped, 0
    while tried < search.refine_steps:
        threads = refine_load(low.threads, high.threads)
        if threads is None:
            break
        tried += 1
        step = CapacityStep(threads=threads, phase='refine')
        search.steps.append(step)
        if not await _run_step(search, plan, step, approvals, policy_ctx=policy_ctx):
            if step.status == 'stopped' and step.note:
                search.stop_reason = f'{search.stop_reason}; {step.note}' if search.stop_reason else step.note
            break  # The ramp's answer stands; the step says what happened to it.
        reason = judge_step(step, low, search.max_error_rate, search.max_ttft_p95_ms)
        if reason:
            step.status, step.note, high = 'stopped', reason, step
            if step.generator_saturated:
                break
        else:
            passed(step)
            low = step
        await asyncio.to_thread(_save, search)
    if tried:
        search.stop_reason += tr(f'；细化后 {low.threads} 线程通过，{high.threads} 线程不通过',
                                 f'; after refining, {low.threads} threads passed and {high.threads} did not')


def report_step(search: CapacitySearch) -> Optional[CapacityStep]:
    """The step that decided the search: the lowest load that did not pass, or the highest that did."""
    ran = [step for step in search.steps if step.execution_id]
    stopped = [step for step in ran if step.status == 'stopped']
    if stopped:
        return min(stopped, key=lambda step: step.threads)
    return max((step for step in ran if step.status == 'passed'), key=lambda step: step.threads, default=None)


async def _report(search: CapacitySearch) -> None:
    """One AI report per search instead of one per step; it recalls the earlier steps as runs at other loads."""
    step = report_step(search)
    if step is None or not settings.AUTO_ANALYSIS_ENABLED:
        return
    from app.services import post_run
    try:
        await post_run.start_reanalysis(
            step.execution_id,
            expected_project_id=search.project_id,
            expected_test_plan_id=search.plan_id,
        )
        search.report_execution_id = step.execution_id
    except Exception as error:
        logger.warning('No report for capacity search %s: %s', search.id, error)


async def cancel_search(search_id: str) -> bool:
    task = _running.get(search_id)
    if task is None:
        return False
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return True


async def stop_searches() -> None:
    for task in list(_running.values()):
        task.cancel()
    await asyncio.gather(*_running.values(), return_exceptions=True)


def recover_searches() -> None:
    """A restart ends a search in flight; say so instead of showing it running forever."""
    try:
        names = os.listdir(_searches_dir())
    except OSError:
        return
    for name in names:
        if not name.endswith('.json'):
            continue
        try:
            search = load_search(name[:-5])
        except ValueError:
            continue
        if search is not None and search.status == 'running':
            search.status, search.finished_at = 'failed', datetime.now()
            reason_msg = tr('后端重启，探索中断', 'The backend restarted and the search was cut off')
            search.stop_reason = reason_msg
            for step in search.steps:
                if step.status == 'running':
                    step.status = 'failed'
                    if not step.note:
                        step.note = reason_msg
            _mark_unrun(search)
            _save(search)


# ── CI gate ───────────────────────────────────────────────

async def gate(execution_id: str, strict: bool = True) -> dict:
    """pass, fail or error for one run: requirements first, then regressions against the baseline.

    ``pending`` while the run or its report is still being written, so a CI job polls until it changes.
    A pass has to mean something was checked on numbers that can be trusted, so by default:
    a run whose load generator was saturated is an error (its numbers are that machine's, not the
    target's), a run with neither requirements nor a baseline is an error (nothing was checked), and
    a requirement that could not be evaluated fails. ``strict=False`` turns the last two into warnings.
    """
    from app.services import baseline_compare
    exec_id = validate_id(execution_id)
    execution = await store.get_execution_full(exec_id)
    if execution is None:
        raise LookupError('Execution not found')
    result = {'execution_id': execution.id, 'status': execution.status.value, 'reasons': []}
    if execution.status not in TERMINAL or (not execution.summary and execution.report_status == 'running'):
        return {**result, 'gate': 'pending'}  # The process has ended but its results are still being read.
    if execution.status.value != 'completed' or not execution.summary:
        return {**result, 'gate': 'error',
                'reasons': [execution.error_message or f'Run {execution.status.value}']}
    from app.services.evidence import load_generator_saturated
    if load_generator_saturated(execution):
        return {**result, 'gate': 'error', 'reasons': [
            'The load generator was saturated (CPU or memory at its limit for much of the run), so the numbers '
            'measure that machine, not the target. Run with less load per generator, or on a larger one.']}
    verdict = await requirement_verdict(execution)
    result['requirements'] = verdict
    history = None
    try:
        history = await baseline_compare.evidence_for(execution, execution.summary)
    except Exception as error:
        logger.warning('Baseline comparison unavailable for gate of %s: %s', execution.id, error)
    baseline = (history or {}).get('baseline') or {}
    result['baseline'] = baseline.get('verdict')
    result['metrics'] = {'total_requests': execution.summary.total_requests,
                         'error_rate': execution.summary.error_rate, 'throughput': execution.summary.throughput,
                         'p95': (execution.summary.percentiles or {}).get('p95')}
    result['warnings'] = []
    if verdict == 'fail':
        result['reasons'].append('Performance requirements failed')
    elif verdict == 'incomplete':
        unknown = ('Some requirements could not be evaluated (for example, one names a request this run '
                   'did not send)')
        result['reasons' if strict else 'warnings'].append(unknown)
    elif verdict in (None, 'none'):
        if not baseline.get('verdict'):
            nothing = ('Nothing was checked: the project has no performance requirements and no baseline to '
                       'compare with. Set either one, or pass strict=false to accept this run unchecked.')
            if strict:
                return {**result, 'gate': 'error', 'reasons': [nothing]}
            result['warnings'].append(nothing)
        else:
            result['warnings'].append('No performance requirements are set; only the baseline was checked')
    if baseline.get('verdict') in ('regression', 'mixed'):
        result['reasons'].append(f"Regression against baseline {baseline.get('name')}: {baseline.get('summary')}")
    result['gate'] = 'fail' if result['reasons'] else 'pass'
    return result
