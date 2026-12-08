"""One persisted execution lifecycle shared by HTTP, agents and MCP.

A run executes a copy of the plan: byte for byte, unless the project's active environment
changes where requests go, their headers or variables (see ``jmeter.environment``); scripts are
never stripped. ``source_sha256`` is the hash of that copy. This is bookkeeping and task ownership, not a sandbox: in local mode a plan with
scripts runs only with the user's approval (``approved_sha256``); container mode
is the isolation boundary.
"""
import asyncio
import hashlib
import json
import logging
import os
import shutil
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from pathlib import Path
from app.core.errors import ServiceError
from app.core.ids import validate_id  # noqa: F401  (also imported from here by other modules)
from app.core.text import tr

from app.core.config import settings
from app.models.schemas import (
    ProjectInfo, TestConfig, TestPlanInfo, TestExecutionInfo, TestExecutionStatus,
)
from app.services.db_store import db_store
from app.services.storage import store
from app.services.jmeter.executor import get_executor, queued_slot, stop_recorded_process
from app.services.jmeter import environment as environment_for_run, jmx_lint
from app.services.jmeter.environment import ProductionRunNeedsConfirmation
from app.services.jmeter.script_risk import ScriptApprovalRequired, content_hash, scan as scan_scripts
from app.services.jmeter import live_stats, load_generator, load_variants, run_guard
from app.services.jmeter.test_scheduler import get_scheduler

logger = logging.getLogger(__name__)
ENVIRONMENT_FILE = 'environment.json'
RUN_PROVENANCE_FILE = '.jmeter_agent_run'  # Which environment a run used, next to its results.


def _policy_source_hosts(content: bytes) -> tuple[list[str], bool]:
    """Hosts named in the plan bytes that will be snapshotted, before an environment rewrite."""
    import xml.etree.ElementTree as ET
    from app.services.policy import _extract_jmx_hosts
    try:
        hosts, _unresolved = _extract_jmx_hosts(ET.fromstring(content))
    except ET.ParseError:
        return [], True
    return list(dict.fromkeys(hosts)), False


def active_environment(project):
    """(id, config) of the project's active environment; ('legacy', None) for a project from before environments."""
    envs = getattr(project, 'environments', None)
    active_id = getattr(envs, 'active_id', None) if envs else None
    if not project or not envs or not active_id:
        return 'legacy', None
    return active_id, next((env for env in envs.environments if env.id == active_id), None)


def default_environments(environment):
    """A new project's one environment, from its base URL, headers and variables.

    Runs apply only the active environment: a project without one sent none of the headers the
    document requires on every request (an AI-written project's X-Tenant-Id: every request got 400).
    """
    from app.models.schemas import EnvironmentConfig, ProjectEnvironments
    return ProjectEnvironments(environments=[EnvironmentConfig(
        id="env_default", name="默认环境", base_url=environment.base_url,
        variables=environment.variables, headers=environment.headers)], active_id="env_default")


def check_environment_thread_and_production_limits(environment, threads: int, confirm_production: bool):
    """Enforce an environment's thread cap and production confirmation gate for any engine."""
    if environment.max_threads and threads > environment.max_threads:
        raise ValueError(tr(
            f'计划共 {threads} 个线程，超过环境「{environment.name}」允许的上限 '
            f'{environment.max_threads}；降低线程数或在环境设置里调整上限',
            f'The plan has {threads} threads, more than the {environment.max_threads} that environment '
            f'"{environment.name}" allows; use fewer threads or raise the limit in the environment settings'))
    if environment.kind == 'production' and not confirm_production:
        raise ProductionRunNeedsConfirmation(environment.name, environment.base_url, threads)


def check_environment_limits(environment, content: bytes, confirm_production: bool):
    """An environment's thread cap always holds; a production one also waits for an explicit yes."""
    threads = sum(group['threads'] for group in jmx_lint.planned_load(content))
    check_environment_thread_and_production_limits(environment, threads, confirm_production)


def _directory_project(path):
    """Plans live in TEST_PLANS_DIR/<project_id>/; infer that project when it exists."""
    root = Path(settings.TEST_PLANS_DIR).resolve()
    try:
        relative = Path(path).resolve().relative_to(root)
    except ValueError:
        return None
    if len(relative.parts) < 2:
        return None
    return relative.parts[0] if relative.parts[0] in store.projects else None


TERMINAL = {TestExecutionStatus.COMPLETED, TestExecutionStatus.FAILED, TestExecutionStatus.CANCELLED}

# started: the process is launching. finished: the run reached a terminal status (completed,
# failed or cancelled), with its summary when the report parsed; sent once per run.
# analysis_completed: emitted by whoever ran the post-run AI analysis.
EVENTS = ('started', 'finished', 'analysis_completed')
FINISHED_REMEMBERED = 2000  # Far more runs than can be ending at once.


def _planned_load(jmx_path: str) -> tuple:
    """Planned duration (None when the run ends by loop count) and threads, for the live view; never fails a run."""
    try:
        content = Path(jmx_path).read_bytes()
        return load_variants.planned_seconds(content), load_variants.total_threads(content)
    except Exception as error:
        logger.warning('Planned load unknown for %s: %s', jmx_path, error)
        return None, 0


def _owns(executor, execution_id) -> bool:
    """Whether the executor still holds this run's process; an executor that cannot say holds nothing."""
    owns = getattr(executor, 'owns', None)
    return bool(owns and owns(execution_id))


def _cleanup_failed(executor, execution_id) -> bool:
    check = getattr(executor, 'cleanup_failed', None)
    return bool(check and check(execution_id))


async def persist_project(project: ProjectInfo, *, create=None):
    # Stored with the real values; responses mask the secret ones.
    data = project.model_dump(context={'reveal_secrets': True})
    data['environment_data'] = data.pop('environment')
    data['environments_data'] = data.pop('environments')
    data['base_url'] = data['environment_data'].get('base_url', '')
    data['storage_version'] = project.storage_version
    if create is True:
        persisted = await db_store.create_project(data)
    elif create is False:
        persisted = await db_store.update_project(project.id, data)
        if persisted is None:
            raise LookupError(f'Project not registered: {project.id}')
    elif await db_store.get_project(project.id):
        persisted = await db_store.update_project(project.id, data)
    else:
        # Compatibility for internal import/fixture callers. Request handlers
        # pass an explicit create/update intent so stale cache cannot resurrect.
        persisted = await db_store.create_project(data)
    project.storage_version = persisted['storage_version']
    store.set_project(project.id, project.model_copy(deep=True))


async def persist_execution(execution: TestExecutionInfo, *, create=False):
    if not execution.detail_loaded:
        # A copy from a scan of the run cache has no summary detail or AI report; saving it would erase them.
        raise RuntimeError(f'Execution {execution.id} is a headline copy; load it by ID before saving')
    data = execution.model_dump()
    data['status'] = execution.status.value
    data['ai_analysis_data'] = data.pop('ai_analysis')
    data['summary_data'] = data.pop('summary')
    data['storage_version'] = execution.storage_version
    if create:
        persisted = await db_store.create_execution(data)
    else:
        persisted = await db_store.update_execution(execution.id, data)
        if not persisted:
            raise LookupError(f'Execution not registered: {execution.id}')
    execution.storage_version = persisted['storage_version']
    store.set_execution(execution.id, execution.model_copy(deep=True), persisted=True)


_native_slots: asyncio.Semaphore | None = None


@asynccontextmanager
async def _native_queued_slot():
    global _native_slots
    cap = max(4, int(settings.RESOURCE_MAX_CONCURRENT_TESTS or 1) * 4)
    if _native_slots is None:
        _native_slots = asyncio.Semaphore(cap)
    async with _native_slots:
        yield


class ExecutionLifecycle:
    def __init__(self):
        self._tasks = {}
        self._registration_lock = asyncio.Lock()
        self._closed = False
        self._executors = {}
        self._prepared = set()
        self._listeners = {event: [] for event in EVENTS}
        self._finished = {}  # Runs whose end was announced, newest last; only the recent ones are kept.
        self._post_run = None
        self._guard_reasons = {}  # execution_id -> why the run guard stopped it
        # In-memory only runtime headers & full target URLs for native engines; never persisted.
        self._runtime_headers: dict[str, dict[str, str]] = {}
        self._runtime_target_urls: dict[str, str] = {}

    def on(self, event, handler):
        """Call ``await handler(execution)`` on ``event`` for every run, whatever started it.

        Unlike the per-call before_execute/postprocess, listeners see runs from the Web,
        agents, the scheduler and MCP alike. They get a copy, must return quickly and
        cannot fail the run.
        """
        if handler not in self._listeners[event]:
            self._listeners[event].append(handler)

    def off(self, event, handler):
        if handler in self._listeners[event]:
            self._listeners[event].remove(handler)

    def set_post_run(self, handler):
        """``await handler(execution, ai_model)`` once a run has finished, whatever started it.

        Unlike a listener it may take minutes, and what it writes on the execution is persisted.
        """
        self._post_run = handler

    async def emit(self, event, execution):
        if event == 'finished':
            if execution.status not in TERMINAL or execution.id in self._finished:
                return
            self._finished[execution.id] = True
            while len(self._finished) > FINISHED_REMEMBERED:
                del self._finished[next(iter(self._finished))]
        for handler in list(self._listeners[event]):
            try:
                await handler(execution.model_copy(deep=True))
            except Exception as error:
                logger.warning('%s listener failed for %s: %s', event, execution.id, error)

    def start(self):
        """Reopen admission only after the previous lifecycle fully drained."""
        if self._tasks or self._executors or self._prepared:
            raise RuntimeError('Cannot restart execution lifecycle while work remains')
        self._closed = False

    async def recover_abandoned(self) -> int:
        """End the runs a previous backend left unfinished; call at startup, before any run is admitted.

        A backend that was killed (stop.bat, a crash, a closed window) never recorded how its runs
        ended: they stayed "running" for ever, their project could not be deleted, and in local mode
        their JMeter could go on sending load. This stops that JMeter and records the run as failed.
        """
        recovered = 0
        for light in list(store.executions.values()):
            if light.status in TERMINAL or light.id in self._tasks:
                continue
            full = await store.get_execution_full(light.id)
            execution = (full or light).model_copy(deep=True)
            if not execution.detail_loaded:
                execution.detail_loaded = True
            stopped = (
                await asyncio.to_thread(stop_recorded_process, execution.report_dir)
                if execution.report_dir
                else False
            )
            # The run never masked the secrets its copy of the plan carried (JMeter XML only).
            if execution.jmx_path and str(execution.jmx_path).lower().endswith('.jmx'):
                await asyncio.to_thread(environment_for_run.scrub, execution.jmx_path)
            execution.status = TestExecutionStatus.FAILED
            execution.end_time = datetime.now()
            execution.error_message = tr('后端在这次运行结束前停止了，运行被中断',
                                         'The backend stopped before this run ended; the run was cut off')
            if execution.report_status in ('pending', 'running'):
                execution.report_status = 'skipped'
            try:
                await persist_execution(execution)
                recovered += 1
            except Exception as error:
                logger.warning('Could not close abandoned run %s: %s', execution.id, error)
                continue
            logger.warning('Run %s was left unfinished by a previous backend; recorded as failed%s',
                           execution.id, ' and its JMeter stopped' if stopped else '')
        return recovered

    async def _persist_owned_state(self, execution):
        """An already owned process must record cleanup even after user revocation.

        This capability cannot create a run, change ownership or publish model
        output. Only this lifecycle's current task may use it for its own ID.
        """
        if self._tasks.get(execution.id) is not asyncio.current_task():
            raise RuntimeError('Execution cleanup is not owned by this task')
        fields = ('status', 'start_time', 'end_time', 'error_message', 'report_status', 'report_error')
        updates = {name: getattr(execution, name) for name in fields}
        updates['status'] = execution.status.value
        existing = await db_store.get_execution(execution.id)
        if existing is None or existing['project_id'] != execution.project_id:
            raise RuntimeError('Owned execution registration changed')
        updates['storage_version'] = execution.storage_version
        persisted = await db_store.update_execution(execution.id, updates)
        execution.storage_version = persisted['storage_version']
        cached = store.get_execution(execution.id)
        if cached is not None:
            cached = cached.model_copy(deep=True)
            for name in fields:
                setattr(cached, name, getattr(execution, name))
            cached.storage_version = execution.storage_version
            # Only a process still owned keeps unsaved state (its progress); everything else is in the database.
            store.set_execution(execution.id, cached, persisted=True)

    async def register_plan(self, plan: TestPlanInfo):
        validate_id(plan.id)
        validate_id(plan.project_id)
        path = await self._validate_source(plan.jmx_path)
        owner = _directory_project(path)
        if owner is not None and owner != plan.project_id:
            raise ServiceError(409, 'Plan project does not match source file directory')
        plan = plan.model_copy(update={'jmx_path': str(path)}, deep=True)
        if not await db_store.get_project(plan.project_id):
            cached_project = store.get_project(plan.project_id)
            if cached_project is not None:
                raise LookupError(f'Project was deleted while registering plan: {plan.project_id}')
            await persist_project(ProjectInfo(
                id=plan.project_id, name='Default Project' if plan.project_id == 'default' else plan.project_id),
                create=True)
        data = plan.model_dump()
        data['test_type'] = plan.test_config.test_type.value
        data['storage_version'] = plan.storage_version
        if await db_store.get_test_plan(plan.id):
            persisted = await db_store.update_test_plan(plan.id, data)
        else:
            persisted = await db_store.create_test_plan(data)
        if persisted is None:
            raise LookupError(f'Test plan not registered: {plan.id}')
        plan.storage_version = persisted['storage_version']
        store.set_test_plan(plan.id, plan.model_copy(deep=True))
        return plan

    async def _validate_source(self, jmx_path):
        path = Path(jmx_path).expanduser().resolve(strict=True)
        if not path.is_file() or path.suffix.lower() != '.jmx':
            raise ValueError('Execution source must be a .jmx file')
        if path.is_relative_to(Path(settings.TEST_PLANS_DIR).resolve()):
            return path
        # Old configured roots remain usable only for the exact DB-registered
        # file, never for arbitrary siblings or the entire application BASE_DIR.
        # Paths are stored resolved, so an indexed lookup answers nearly always; rows written before that
        # (another spelling of the same file) still get the full comparison below.
        if await db_store.find_test_plan_by_path(str(path)) or await db_store.execution_source_exists(str(path)):
            return path
        plans = await db_store.list_test_plans(limit=100000)
        if any(path == Path(p['jmx_path']).resolve() for p in plans['test_plans'] if p.get('jmx_path')):
            return path
        executions = await db_store.list_executions(limit=100000)
        if any(p.get('source_sha256') and path == Path(p['jmx_path']).resolve()
               for p in executions['executions'] if p.get('jmx_path')):
            return path
        raise ValueError('JMX source is outside the test-plan root and is not registered')

    async def register_path(self, jmx_path, *, project_id='default', name=None,
                            test_config=None, endpoints_count=0):
        path = await self._validate_source(jmx_path)
        owner = _directory_project(path)
        if owner is not None:
            if project_id not in (None, 'default', owner):
                raise ServiceError(409, 'Requested project differs from source file directory')
            project_id = owner
        async with self._registration_lock:
            known = await db_store.find_test_plan_by_path(str(path))
            if known is not None:
                plan = TestPlanInfo(**known)
                store.set_test_plan(plan.id, plan)
                return plan
            plans = await db_store.list_test_plans(limit=100000)
            for data in plans['test_plans']:
                if data.get('jmx_path') and Path(data['jmx_path']).resolve() == path:
                    plan = TestPlanInfo(**data)
                    store.set_test_plan(plan.id, plan)
                    return plan
            return await self.register_plan(TestPlanInfo(
                id=uuid.uuid4().hex, project_id=project_id or 'default',
                name=name or path.stem, jmx_path=str(path), created_at=datetime.now(),
                test_config=test_config or TestConfig(test_type='custom'),
                endpoints_count=endpoints_count,
            ))

    async def prepare(self, jmx_path, execution_id='', *, test_plan_id=None,
                      project_id='default', test_config=None, approved_sha256=None, confirm_production=False,
                      threads=None, purpose=None, expected_env_fingerprint: dict | None = None,
                      callback_url: str | None = None, callback_tag: str | None = None, git_context: dict | None = None):
        """``approved_sha256`` is the user's approval to run these exact bytes on this machine.

        ``threads`` runs the plan scaled to that many users (the plan file is not changed);
        ``purpose`` records why the run was started, such as a verification or a capacity step.
        """
        if self._closed:
            raise RuntimeError('Execution lifecycle is shutting down')
        validated_callback_url: str | None = None
        if callback_url is not None and str(callback_url).strip():
            from app.services import notifications
            validated_callback_url = await asyncio.to_thread(
                notifications.validate_callback_url, str(callback_url).strip(), require_whitelist=True
            )
        sanitized_git: dict | None = None
        if git_context is not None:
            from app.services import git_context as git_context_service
            sanitized_git = git_context_service.sanitize_git_context(git_context)
        execution_id = validate_id(execution_id or uuid.uuid4().hex)
        path = await self._validate_source(jmx_path)
        # The bytes checked here are the bytes snapshotted and run.
        content = path.read_bytes()
        digest = content_hash(content)
        if settings.JMETER_EXECUTION_MODE == 'local' and approved_sha256 != digest:
            findings = scan_scripts(content, str(path.parent))
            if findings:
                raise ScriptApprovalRequired(findings, digest)
        if threads is not None:
            from app.services.jmeter.load_variants import scale_threads
            # Only thread counts change, so the approval of the plan's scripts still holds.
            content = await asyncio.to_thread(scale_threads, content, threads)
        if store.get_execution(execution_id) or await db_store.get_execution(execution_id):
            raise ValueError(f'Execution ID already exists: {execution_id}')
        if test_plan_id:
            validate_id(test_plan_id)
            plan = store.get_test_plan(test_plan_id)
            if plan is None:
                data = await db_store.get_test_plan(test_plan_id)
                if data is None:
                    raise LookupError(f'Test plan not found: {test_plan_id}')
                plan = TestPlanInfo(**data)
            if Path(plan.jmx_path).resolve() != path:
                raise ValueError('Execution source does not match the registered plan')
            plan = await self.register_plan(plan)
        else:
            plan = await self.register_path(str(path), project_id=project_id, test_config=test_config)
        root = Path(settings.REPORTS_DIR).resolve()
        root.mkdir(parents=True, exist_ok=True)
        run_dir = root / execution_id
        project = store.get_project(plan.project_id)
        environment_id, active = active_environment(project)
        if expected_env_fingerprint is not None:
            live_env_fp = (
                {'id': environment_id, 'kind': active.kind, 'base_url': active.base_url or ''}
                if active is not None
                else {'id': None, 'kind': 'none', 'base_url': ''}
            )
            if live_env_fp != expected_env_fingerprint:
                raise ValueError(
                    'Active project environment changed after approval; re-approval is required.'
                )
        if active is not None:
            fingerprint = active.fingerprint()
            others = [env.base_url for env in project.environments.environments if env.id != active.id]
            others.append(project.environment.base_url)
            run_content, applied = environment_for_run.apply(content, active.revealed(), others)
            check_environment_limits(active, run_content, confirm_production)
        else:
            environment = project.environment.model_dump() if project else {}
            fingerprint = hashlib.sha256(json.dumps(environment, sort_keys=True).encode()).hexdigest()
            run_content, applied = content, None
        # Never reuse an existing output directory, even when it has no DB row.
        run_dir.mkdir(exist_ok=False)
        (run_dir / RUN_PROVENANCE_FILE).write_text(
            json.dumps({'owner': 'jmeter-ai-agent', 'execution_id': execution_id}), encoding='utf-8'
        )
        snapshot = run_dir / 'snapshot.jmx'
        with snapshot.open('xb') as output:
            output.write(run_content)
        if active is not None:
            (run_dir / ENVIRONMENT_FILE).write_text(json.dumps({
                'id': active.id, 'name': active.name, 'kind': active.kind,
                'prometheus_url': active.prometheus_url, **applied}, ensure_ascii=False), encoding='utf-8')
        source_path = str(path)
        # Re-running a known snapshot preserves the original resource directory.
        # Only a file inside the reports folder can be a snapshot; the comparison touches no disk, so
        # thousands of earlier runs cost nothing here.
        prior_policy_hosts: list[str] | None = None
        prior_hosts_unparsed = False
        if path.is_relative_to(root):
            wanted = os.path.normcase(str(path))
            for existing in store.executions.values():
                if (existing.source_jmx_path and existing.jmx_path
                        and os.path.normcase(os.path.abspath(existing.jmx_path)) == wanted):
                    source_path = existing.source_jmx_path
                    prior = existing.context_snapshot or {}
                    if 'policy_source_hosts' in prior:
                        prior_policy_hosts = list(prior.get('policy_source_hosts') or [])
                        prior_hosts_unparsed = bool(prior.get('policy_source_hosts_unparsed'))
                    break
        context_snapshot = {
            'project_id': plan.project_id, 'test_plan_id': plan.id, 'environment_id': environment_id,
            'environment_fingerprint': fingerprint,
            'test_config': plan.test_config.model_dump(mode='json'),
        }
        # Hosts from the bytes prepared for this run, not from the plan file as it may look later.
        # A rerun of a snapshot keeps the hosts recorded for that earlier prepare.
        if prior_policy_hosts is not None:
            context_snapshot['policy_source_hosts'] = prior_policy_hosts
            if prior_hosts_unparsed:
                context_snapshot['policy_source_hosts_unparsed'] = True
        else:
            source_hosts, hosts_unparsed = _policy_source_hosts(content)
            context_snapshot['policy_source_hosts'] = source_hosts
            if hosts_unparsed:
                context_snapshot['policy_source_hosts_unparsed'] = True
        if threads is not None:
            context_snapshot['test_config']['concurrent_users'] = threads
        if purpose:
            context_snapshot['purpose'] = purpose
        if validated_callback_url:
            from app.services import notifications
            cb_entry: dict[str, str] = {'host': notifications._host(validated_callback_url)}
            if callback_tag:
                cb_entry['tag'] = str(callback_tag)
            context_snapshot['callback'] = cb_entry
        if sanitized_git:
            context_snapshot['git'] = sanitized_git
        execution = TestExecutionInfo(
            id=execution_id, project_id=plan.project_id, test_plan_id=plan.id,
            status=TestExecutionStatus.PENDING, jmx_path=str(snapshot),
            source_jmx_path=source_path, source_sha256=hashlib.sha256(run_content).hexdigest(),
            context_snapshot=context_snapshot,
            report_dir=str(run_dir), log_path=str(run_dir / 'jmeter.log'),
        )
        from app.services import notifications
        if validated_callback_url:
            notifications.register_execution_callback(
                execution.id, validated_callback_url, project_id=plan.project_id
            )
        else:
            notifications.unregister_execution_callback(execution.id)
        try:
            await persist_execution(execution, create=True)
        except Exception:
            if validated_callback_url:
                notifications.unregister_execution_callback(execution.id)
            shutil.rmtree(run_dir, ignore_errors=True)
            raise
        self._prepared.add(execution.id)
        return execution

    @staticmethod
    def _strip_sensitive_workload_keys(spec: dict) -> dict:
        """Defensively strip credential fields and URL query/userinfo before writing snapshot.workload.json."""
        from app.services.engines.async_stream_engine import sanitize_target_url
        blocked = {'api_key', 'apikey', 'token', 'secret', 'password', 'authorization', 'cookie', 'headers', 'custom_headers'}
        cleaned = {}
        for k, v in spec.items():
            low = str(k).lower()
            if low in blocked:
                continue
            if low == 'target_url' and isinstance(v, str) and v.strip():
                cleaned[k] = sanitize_target_url(v)
            else:
                cleaned[k] = v
        return cleaned

    async def prepare_native_workload(
        self,
        workload_spec: dict,
        *,
        engine: str = 'async_stream',
        execution_id: str = '',
        project_id: str = 'default',
        test_plan_id: str | None = None,
        runtime_headers: dict[str, str] | None = None,
        runtime_target_url: str | None = None,
        expected_env_fingerprint: dict | None = None,
        callback_url: str | None = None,
        callback_tag: str | None = None,
        git_context: dict | None = None,
        confirm_production: bool = False,
        purpose: dict | None = None,
    ) -> TestExecutionInfo:
        """Prepare a zero-Java native workload snapshot; runtime credentials stay strictly in memory."""
        if self._closed:
            raise RuntimeError('Execution lifecycle is shutting down')
        from app.services.engines import get_engine
        get_engine(engine)  # validate engine is registered
        validated_callback_url: str | None = None
        if callback_url is not None and str(callback_url).strip():
            from app.services import notifications
            validated_callback_url = await asyncio.to_thread(
                notifications.validate_callback_url, str(callback_url).strip(), require_whitelist=True
            )
        sanitized_git: dict | None = None
        if git_context is not None:
            from app.services import git_context as git_context_service
            sanitized_git = git_context_service.sanitize_git_context(git_context)

        execution_id = validate_id(execution_id or uuid.uuid4().hex)
        project_id = validate_id(project_id or 'default')
        if test_plan_id:
            test_plan_id = validate_id(test_plan_id)
        if store.get_execution(execution_id) or await db_store.get_execution(execution_id):
            raise ValueError(f'Execution ID already exists: {execution_id}')

        project = store.get_project(project_id)
        if project is None and not await db_store.get_project(project_id):
            await persist_project(
                ProjectInfo(id=project_id, name='Default Project' if project_id == 'default' else project_id),
                create=True,
            )
            project = store.get_project(project_id)

        environment_id, active = active_environment(project)
        if expected_env_fingerprint is not None:
            live_env_fp = (
                {'id': environment_id, 'kind': active.kind, 'base_url': active.base_url or ''}
                if active is not None
                else {'id': None, 'kind': 'none', 'base_url': ''}
            )
            if live_env_fp != expected_env_fingerprint:
                raise ValueError('Active project environment changed after approval; re-approval is required.')

        if active is not None:
            fingerprint = active.fingerprint()
        else:
            environment = project.environment.model_dump() if project else {}
            fingerprint = hashlib.sha256(json.dumps(environment, sort_keys=True).encode()).hexdigest()

        req_concurrency = max(1, int(workload_spec.get('concurrency') or 1))
        if active is not None:
            check_environment_thread_and_production_limits(active, req_concurrency, confirm_production)

        full_runtime_url = str(runtime_target_url or workload_spec.get('target_url') or '').strip()
        safe_spec = self._strip_sensitive_workload_keys(dict(workload_spec))
        normalized_bytes = json.dumps(safe_spec, sort_keys=True, ensure_ascii=False, indent=2).encode('utf-8')

        root = Path(settings.REPORTS_DIR).resolve()
        root.mkdir(parents=True, exist_ok=True)
        run_dir = root / execution_id
        run_dir.mkdir(exist_ok=False)
        (run_dir / RUN_PROVENANCE_FILE).write_text(
            json.dumps({'owner': 'jmeter-ai-agent', 'execution_id': execution_id}), encoding='utf-8'
        )
        snapshot = run_dir / 'snapshot.workload.json'
        with snapshot.open('xb') as output:
            output.write(normalized_bytes)
        if active is not None:
            (run_dir / ENVIRONMENT_FILE).write_text(json.dumps({
                'id': active.id, 'name': active.name, 'kind': active.kind,
                'prometheus_url': active.prometheus_url,
            }, ensure_ascii=False), encoding='utf-8')

        kind_slug = str(safe_spec.get('workload_kind') or 'stream')
        workload_identity = json.dumps(
            {
                'kind': kind_slug,
                'protocol': str(safe_spec.get('protocol') or ''),
                'target_url': str(safe_spec.get('target_url') or ''),
                'model': str(safe_spec.get('model') or ''),
                'api_key_env': str(safe_spec.get('api_key_env') or ''),
                'prompt': safe_spec.get('prompt'),
                'prompts': safe_spec.get('prompts'),
                'system_prompt': safe_spec.get('system_prompt'),
                'messages': safe_spec.get('messages'),
                'max_tokens': safe_spec.get('max_tokens'),
                'temperature': safe_spec.get('temperature'),
                'tool_calls': safe_spec.get('tool_calls'),
                'session_mode': safe_spec.get('session_mode'),
                'mcp_session_mode': safe_spec.get('mcp_session_mode'),
            },
            sort_keys=True,
            separators=(',', ':'),
            ensure_ascii=False,
        )
        workload_sig = hashlib.sha256(workload_identity.encode('utf-8')).hexdigest()[:12]
        plan_id = test_plan_id or (
            f"native-{kind_slug}-{workload_sig}"
            if project_id == 'default'
            else f"native-{kind_slug}-{project_id}-{workload_sig}"
        )
        context_snapshot: dict = {
            'project_id': project_id,
            'test_plan_id': plan_id,
            'environment_id': environment_id,
            'environment_fingerprint': fingerprint,
            'engine': engine,
            'workload_kind': str(safe_spec.get('workload_kind') or 'llm_sse'),
            'test_config': {
                'test_type': 'custom',
                'concurrent_users': int(safe_spec.get('concurrency') or 1),
                'duration_seconds': int(float(safe_spec.get('duration_seconds') or 0)),
                'ramp_up_seconds': int(float(safe_spec.get('ramp_up_seconds') or 0)),
            },
        }
        if validated_callback_url:
            from app.services import notifications
            cb_entry: dict[str, str] = {'host': notifications._host(validated_callback_url)}
            if callback_tag:
                cb_entry['tag'] = str(callback_tag)
            context_snapshot['callback'] = cb_entry
        if sanitized_git:
            context_snapshot['git'] = sanitized_git
        if purpose:
            context_snapshot['purpose'] = purpose

        execution = TestExecutionInfo(
            id=execution_id,
            project_id=project_id,
            test_plan_id=plan_id,
            status=TestExecutionStatus.PENDING,
            jmx_path=str(snapshot),
            source_jmx_path=str(snapshot),
            source_sha256=hashlib.sha256(normalized_bytes).hexdigest(),
            context_snapshot=context_snapshot,
            report_dir=str(run_dir),
            log_path=str(run_dir / f'{engine}.log'),
        )
        if self._closed:
            shutil.rmtree(run_dir, ignore_errors=True)
            raise RuntimeError('Execution lifecycle is shutting down')
        from app.services import notifications
        created_plan_id: str | None = None
        async with self._registration_lock:
            if not await db_store.get_test_plan(plan_id):
                native_plan = TestPlanInfo(
                    id=plan_id,
                    project_id=project_id,
                    name=f"Native {kind_slug} workload",
                    jmx_path=str(snapshot),
                    created_at=datetime.now(),
                    test_config=TestConfig(
                        test_type='custom',
                        concurrent_users=req_concurrency,
                        duration_seconds=max(1, int(float(safe_spec.get('duration_seconds') or 1))),
                        ramp_up_seconds=max(0, int(float(safe_spec.get('ramp_up_seconds') or 0))),
                    ),
                    endpoints_count=1,
                )
                plan_data = native_plan.model_dump()
                plan_data['test_type'] = native_plan.test_config.test_type.value
                plan_data['storage_version'] = native_plan.storage_version
                try:
                    persisted_plan = await db_store.create_test_plan(plan_data)
                    if persisted_plan is not None:
                        native_plan.storage_version = persisted_plan['storage_version']
                        store.set_test_plan(native_plan.id, native_plan.model_copy(deep=True))
                        created_plan_id = native_plan.id
                except Exception:
                    if not await db_store.get_test_plan(plan_id):
                        shutil.rmtree(run_dir, ignore_errors=True)
                        raise
            if validated_callback_url:
                notifications.register_execution_callback(execution.id, validated_callback_url, project_id=project_id)
            else:
                notifications.unregister_execution_callback(execution.id)
            if runtime_headers:
                self._runtime_headers[execution.id] = {str(k): str(v) for k, v in runtime_headers.items()}
            if full_runtime_url:
                self._runtime_target_urls[execution.id] = full_runtime_url
            try:
                await persist_execution(execution, create=True)
            except BaseException:
                self._runtime_headers.pop(execution.id, None)
                self._runtime_target_urls.pop(execution.id, None)
                if validated_callback_url:
                    notifications.unregister_execution_callback(execution.id)
                if created_plan_id:
                    other_refs = any(
                        getattr(ex, 'test_plan_id', None) == created_plan_id and getattr(ex, 'id', None) != execution.id
                        for ex in store.executions.values()
                    )
                    if not other_refs:
                        try:
                            await db_store.delete_test_plan(created_plan_id)
                        except Exception:
                            logger.warning('Failed to roll back native plan %s after persist error', created_plan_id)
                        else:
                            store.test_plans.pop(created_plan_id, None)
                # Only remove run_dir if no registered plan still references a file inside it.
                plan_refs_dir = any(
                    getattr(p, 'jmx_path', '') and Path(p.jmx_path).resolve().parent == run_dir.resolve()
                    for p in store.test_plans.values()
                )
                if not plan_refs_dir:
                    shutil.rmtree(run_dir, ignore_errors=True)
                raise
        if self._closed:
            self._runtime_headers.pop(execution.id, None)
            self._runtime_target_urls.pop(execution.id, None)
            if validated_callback_url:
                notifications.unregister_execution_callback(execution.id)
            execution.status = TestExecutionStatus.CANCELLED
            execution.end_time = datetime.now()
            execution.error_message = 'Execution lifecycle is shutting down'
            execution.report_status = 'skipped'
            await persist_execution(execution)
            raise RuntimeError('Execution lifecycle is shutting down')
        self._prepared.add(execution.id)
        return execution

    async def submit_native_workload(
        self,
        workload_spec: dict,
        *,
        engine: str = 'async_stream',
        execution_id: str = '',
        project_id: str = 'default',
        test_plan_id: str | None = None,
        runtime_headers: dict[str, str] | None = None,
        runtime_target_url: str | None = None,
        expected_env_fingerprint: dict | None = None,
        callback_url: str | None = None,
        callback_tag: str | None = None,
        git_context: dict | None = None,
        confirm_production: bool = False,
        purpose: dict | None = None,
        **kwargs,
    ) -> TestExecutionInfo:
        execution = await self.prepare_native_workload(
            workload_spec,
            engine=engine,
            execution_id=execution_id,
            project_id=project_id,
            test_plan_id=test_plan_id,
            runtime_headers=runtime_headers,
            runtime_target_url=runtime_target_url,
            expected_env_fingerprint=expected_env_fingerprint,
            callback_url=callback_url,
            callback_tag=callback_tag,
            git_context=git_context,
            confirm_production=confirm_production,
            purpose=purpose,
        )
        self.submit_prepared(execution, **kwargs)
        return execution

    async def run(self, execution_id, *, remote_engines=None, postprocess=None,
                  before_execute=None, progress_callback=None, executor=None, ai_model=None,
                  wait_for_resources=False):
        """``wait_for_resources`` holds an unattended run until the load generator is quiet and the
        previous run's cooldown has passed, or cancels it saying why. Every run, held or not, records
        how busy the machine was before, during and after."""
        execution = store.get_execution(execution_id)
        if execution is None:
            raise LookupError(f'Execution not found: {execution_id}')
        if execution.status in TERMINAL:
            return execution
        current = asyncio.current_task()
        if execution_id in self._tasks and self._tasks[execution_id] is not current:
            raise ValueError(f'Execution already running: {execution_id}')
        self._tasks[execution_id] = current
        execution = execution.model_copy(deep=True)
        slot = AsyncExitStack()
        try:
            if before_execute:
                await before_execute(execution)
            engine_name_pre = str(((execution.context_snapshot or {}).get('engine') or 'jmeter')).strip().lower()
            if execution.status != TestExecutionStatus.CANCELLED:
                # Native zero-Java engines use an independent slot pool so JVM JMeter runs do not block them.
                if engine_name_pre != 'jmeter':
                    await slot.enter_async_context(_native_queued_slot())
                else:
                    await slot.enter_async_context(queued_slot())
            if wait_for_resources and execution.status != TestExecutionStatus.CANCELLED:
                refused = await get_scheduler().hold_until_ready()
                if refused:
                    execution.status, execution.error_message = TestExecutionStatus.CANCELLED, refused
            if execution.status == TestExecutionStatus.CANCELLED:
                execution.end_time = datetime.now()
                await persist_execution(execution)
                await self.emit('finished', execution)
                return execution
            engine_name = str(((execution.context_snapshot or {}).get('engine') or 'jmeter')).strip().lower()
            is_native_engine = engine_name != 'jmeter'
            snapshot_bytes = Path(execution.jmx_path).read_bytes()
            if hashlib.sha256(snapshot_bytes).hexdigest() != execution.source_sha256:
                raise ValueError('Execution snapshot changed after registration')
            workload_data: dict | None = None
            if is_native_engine:
                workload_data = json.loads(snapshot_bytes.decode('utf-8'))
            if bool(settings.POLICY_FILE.strip()):
                import xml.etree.ElementTree as ET
                from app.services.policy import (
                    _extract_jmx_hosts,
                    _matches_deny_window,
                    _matches_patterns,
                    _normalize_host,
                    load_policy,
                )
                evaluator = load_policy(settings.POLICY_FILE)
                policy_denial: str | None = None
                if evaluator.config is None:
                    policy_denial = evaluator.load_error or 'Policy file could not be loaded'
                elif matched_window := _matches_deny_window(evaluator.config.deny_windows):
                    policy_denial = f'Execution blocked by policy deny_windows ({matched_window})'
                elif is_native_engine and isinstance(workload_data, dict):
                    raw_target = str(self._runtime_target_urls.get(execution_id) or workload_data.get('target_url') or '')
                    host = _normalize_host(raw_target)
                    staged_api_key_env = str(workload_data.get('api_key_env') or '').strip()
                    if not host:
                        policy_denial = 'Native workload target_url host could not be resolved'
                    elif _matches_patterns(host, evaluator.config.denied_hosts):
                        policy_denial = f"Target host '{host}' matches denied_hosts policy"
                    elif evaluator.config.allowed_hosts and not _matches_patterns(host, evaluator.config.allowed_hosts):
                        policy_denial = f"Target host '{host}' is not in allowed_hosts policy"
                    elif staged_api_key_env and staged_api_key_env not in evaluator.config.allowed_api_key_envs:
                        policy_denial = (
                            f"Environment credential '{staged_api_key_env}' is not in policy allowed_api_key_envs"
                        )
                else:
                    try:
                        snap_hosts, _ = _extract_jmx_hosts(ET.fromstring(snapshot_bytes))
                    except ET.ParseError:
                        snap_hosts = []
                    # The snapshot is the rewritten copy. Also check the hosts recorded from the
                    # plan bytes at prepare time. Do not re-read the live plan file: an edit while
                    # this run waits must not change the hosts that were approved.
                    recorded = (execution.context_snapshot or {}).get('policy_source_hosts')
                    source_hosts = [host for host in recorded if isinstance(host, str)] if isinstance(recorded, list) else []
                    if (execution.context_snapshot or {}).get('policy_source_hosts_unparsed'):
                        policy_denial = 'Source test plan could not be parsed for denied_hosts verification'
                    if policy_denial is None:
                        seen_hosts: set[str] = set()
                        for host in (*source_hosts, *snap_hosts):
                            if host in seen_hosts:
                                continue
                            seen_hosts.add(host)
                            if _matches_patterns(host, evaluator.config.denied_hosts):
                                policy_denial = f"Target host '{host}' matches denied_hosts policy"
                                break
                if policy_denial is not None:
                    if is_native_engine:
                        self._runtime_headers.pop(execution_id, None)
                        self._runtime_target_urls.pop(execution_id, None)
                    elif execution.jmx_path:
                        try:
                            await asyncio.to_thread(environment_for_run.scrub, execution.jmx_path)
                        except Exception as scrub_err:
                            logger.warning('Failed to scrub staged JMX on policy denial for %s: %s', execution_id, scrub_err)
                    raise ValueError(f'Policy denied execution: {policy_denial}')
            execution.status = TestExecutionStatus.RUNNING
            execution.start_time = datetime.now()
            await persist_execution(execution)
            await self.emit('started', execution)
            if is_native_engine and isinstance(workload_data, dict):
                planned_dur = workload_data.get('duration_seconds')
                planned_thr = int(workload_data.get('concurrency') or 0)
                live = live_stats.start(execution_id, planned_dur, planned_thr)
            else:
                live = live_stats.start(execution_id, *_planned_load(execution.jmx_path))

            def progress(pct):
                # Real elapsed time when the plan has a duration; otherwise nobody knows, so no number.
                pct = 100 if pct == 100 else live.progress()
                execution.progress = pct
                cached = store.get_execution(execution_id)
                if cached:
                    cached.progress = pct
                    store.set_execution(execution_id, cached)
                if progress_callback:
                    progress_callback(pct)
            if executor is None:
                if is_native_engine:
                    from app.services.engines import get_engine
                    executor = get_engine(engine_name)
                else:
                    executor = get_executor()
            self._executors[execution_id] = executor
            guard = asyncio.create_task(run_guard.watch(
                str(Path(execution.report_dir) / 'result.jtl'), lambda reason: self._guard_stop(execution_id, reason),
                live=live))
            sampler = load_generator.Sampler()
            execution.resource_snapshot_pre = await sampler.start() or execution.resource_snapshot_pre
            machine = None
            runtime_headers = self._runtime_headers.pop(execution_id, None) if is_native_engine else None
            runtime_target_url = self._runtime_target_urls.pop(execution_id, None) if is_native_engine else None
            try:
                if is_native_engine:
                    result = await executor.execute(
                        execution.jmx_path, execution_id, progress_callback=progress,
                        runtime_headers=runtime_headers,
                        runtime_target_url=runtime_target_url,
                    )
                else:
                    result = await executor.execute(
                        execution.jmx_path, execution_id, progress_callback=progress,
                        remote_engines=remote_engines,
                        working_directory=str(Path(execution.source_jmx_path).parent),
                    )
            finally:
                runtime_headers = None
                runtime_target_url = None
                self._runtime_headers.pop(execution_id, None)
                self._runtime_target_urls.pop(execution_id, None)
                guard.cancel()
                await asyncio.gather(guard, return_exceptions=True)
                live_stats.finish(execution_id)
                machine = await sampler.stop()
                get_scheduler().note_run_finished()
                await slot.aclose()  # The next run may start; reading this one's results does not need the slot.
            # JMeter has read the plan; its copy need not hold the environment's secrets any longer.
            if not is_native_engine:
                await asyncio.to_thread(environment_for_run.scrub, execution.jmx_path)
            for field in ('status', 'end_time', 'error_message'):
                value = getattr(result, field, None)
                if value is not None:
                    setattr(execution, field, value)
            for field in ('report_dir', 'log_path'):
                if getattr(result, field, None):
                    setattr(execution, field, getattr(result, field))
            if machine:
                execution.resource_snapshot_post = machine
            if _cleanup_failed(executor, execution_id):
                execution.status = TestExecutionStatus.RUNNING
                execution.end_time = None
                execution.error_message = 'Termination failed; process/container remains owned and requires cleanup'
                await persist_execution(execution)
                return execution
            if execution.status not in TERMINAL:
                execution.status = TestExecutionStatus.FAILED
                execution.error_message = 'Executor returned without a terminal process result'
            execution.end_time = execution.end_time or datetime.now()
            if execution.status == TestExecutionStatus.CANCELLED and execution_id in self._guard_reasons:
                execution.error_message = self._guard_reasons.pop(execution_id)
            if execution.status == TestExecutionStatus.COMPLETED:
                execution.progress = 100
            # Commit the process result before parsing, analysis or notifications.
            await persist_execution(execution)
            if execution.status == TestExecutionStatus.COMPLETED:
                execution.report_status = 'running'
                await persist_execution(execution)
                try:
                    from app.services.jmeter.report_parser import ReportParser
                    jtl_path = Path(execution.report_dir) / 'result.jtl'
                    if not jtl_path.is_file() or not jtl_path.stat().st_size:
                        raise ValueError('JTL result file is empty or missing')
                    execution.summary = await asyncio.to_thread(ReportParser().parse_jtl, str(jtl_path))
                    execution.report_status = 'completed'
                except Exception as error:
                    execution.report_status = 'failed'
                    execution.report_error = str(error)
            else:
                execution.report_status = 'skipped'
            has_postprocess = bool(postprocess or self._post_run)
            previous_report_status = execution.report_status
            if has_postprocess:
                execution.report_status = 'running'
            await persist_execution(execution)
            # Notify on the process result; postprocessing such as AI analysis can take minutes.
            await self.emit('finished', execution)
            if has_postprocess:
                # Independent steps: a failed requirement check must not cost the run its AI report.
                steps = []
                if postprocess:
                    steps.append(('postprocess', lambda: postprocess(execution)))
                if self._post_run:
                    steps.append(('post-run', lambda: self._post_run(execution, ai_model)))
                failures = []
                for step, call in steps:
                    try:
                        await call()
                    except Exception as error:
                        failures.append(str(error))
                        logger.warning('%s failed for %s: %s', step, execution_id, error)
                if failures:
                    execution.report_status, execution.report_error = 'failed', '; '.join(failures)
                elif execution.report_status == 'running':
                    execution.report_status = previous_report_status
            await persist_execution(execution)
            return execution
        except asyncio.CancelledError:
            if execution_id in self._guard_reasons:
                execution.error_message = self._guard_reasons.pop(execution_id)
            executor = self._executors.get(execution_id)
            still_owned = _owns(executor, execution_id)
            if still_owned:
                execution.status = TestExecutionStatus.RUNNING
                execution.error_message = 'Cancellation cleanup failed; process remains owned'
            elif execution.status not in TERMINAL:
                execution.status = TestExecutionStatus.CANCELLED
                execution.end_time = datetime.now()
            elif execution.report_status == 'running':
                execution.report_status = 'cancelled'
            await self._persist_owned_state(execution)
            await self.emit('finished', execution)
            raise
        except Exception as error:
            if execution.status not in TERMINAL:
                execution.status = TestExecutionStatus.FAILED
                execution.error_message = str(error)
                execution.end_time = datetime.now()
            await self._persist_owned_state(execution)
            await self.emit('finished', execution)
            raise
        finally:
            await slot.aclose()
            # Also when the run failed before or while JMeter ran.
            self._runtime_headers.pop(execution_id, None)
            self._runtime_target_urls.pop(execution_id, None)
            if execution.jmx_path and str(execution.jmx_path).lower().endswith('.jmx'):
                await asyncio.to_thread(environment_for_run.scrub, execution.jmx_path)
            self._prepared.discard(execution_id)
            if self._tasks.get(execution_id) is current:
                self._tasks.pop(execution_id, None)
            executor = self._executors.get(execution_id)
            if executor and not _owns(executor, execution_id):
                self._executors.pop(execution_id, None)

    async def _guard_stop(self, execution_id, reason):
        """The run guard's stop: a cancel that remembers why, so the run says it."""
        self._guard_reasons[execution_id] = reason
        executor = self._executors.get(execution_id)
        if _owns(executor, execution_id):
            # Ends JMeter or native engine and the task waiting for it; run() records the reason as it unwinds.
            stopper = getattr(executor, 'stop', None) or getattr(executor, 'cancel', None)
            if stopper is not None:
                await stopper(execution_id)

    async def execute(self, jmx_path, execution_id='', *, test_plan_id=None,
                      project_id='default', test_config=None, approved_sha256=None,
                      confirm_production=False, threads=None, purpose=None,
                      expected_env_fingerprint: dict | None = None,
                      callback_url: str | None = None, callback_tag: str | None = None,
                      git_context: dict | None = None, **kwargs):
        execution = await self.prepare(jmx_path, execution_id, test_plan_id=test_plan_id,
                                       project_id=project_id, test_config=test_config,
                                       approved_sha256=approved_sha256, confirm_production=confirm_production,
                                       threads=threads, purpose=purpose,
                                       expected_env_fingerprint=expected_env_fingerprint,
                                       callback_url=callback_url, callback_tag=callback_tag,
                                       git_context=git_context)
        return await self._run_prepared(execution, **kwargs)

    async def _run_prepared(self, execution, **kwargs):
        """Keep ownership across the first authorization await after admission."""
        current = asyncio.current_task()
        if self._tasks.get(execution.id) not in (None, current):
            raise RuntimeError('Execution is already owned')
        self._tasks[execution.id] = current
        try:
            return await self.run(execution.id, **kwargs)
        except BaseException as error:
            if execution.id in self._prepared and self._tasks.get(execution.id) is current:
                execution = execution.model_copy(deep=True)
                execution.status = (TestExecutionStatus.CANCELLED if isinstance(error, asyncio.CancelledError)
                                    else TestExecutionStatus.FAILED)
                execution.end_time = datetime.now()
                execution.error_message = 'Execution stopped before launch; authorization or admission failed'
                await self._persist_owned_state(execution)
                await self.emit('finished', execution)
                self._prepared.discard(execution.id)
                self._tasks.pop(execution.id, None)
            raise

    async def submit(self, jmx_path, execution_id='', *, test_plan_id=None,
                     project_id='default', test_config=None, approved_sha256=None,
                     confirm_production=False, threads=None, purpose=None,
                     expected_env_fingerprint: dict | None = None,
                     callback_url: str | None = None, callback_tag: str | None = None,
                     git_context: dict | None = None, **kwargs):
        execution = await self.prepare(jmx_path, execution_id, test_plan_id=test_plan_id,
                                       project_id=project_id, test_config=test_config,
                                       approved_sha256=approved_sha256, confirm_production=confirm_production,
                                       threads=threads, purpose=purpose,
                                       expected_env_fingerprint=expected_env_fingerprint,
                                       callback_url=callback_url, callback_tag=callback_tag,
                                       git_context=git_context)
        self.submit_prepared(execution, **kwargs)
        return execution

    def submit_prepared(self, execution, **kwargs):
        """Run a prepared execution in its own task, so cancelling the run never cancels the caller."""
        if self._closed:
            raise RuntimeError('Execution lifecycle is shutting down')
        task = asyncio.create_task(self._run_prepared(execution, **kwargs))
        self._tasks[execution.id] = task
        def finished(done):
            if self._tasks.get(execution.id) is done:
                self._tasks.pop(execution.id, None)
            if not done.cancelled() and done.exception():
                logger.error('Execution task %s failed: %s', execution.id, done.exception())
        task.add_done_callback(finished)
        return task

    async def wait(self, execution_id):
        """The run once it has ended, however it ended; for callers that started it with ``submit``."""
        task = self._tasks.get(execution_id)
        if task is not None and task is not asyncio.current_task():
            await asyncio.gather(task, return_exceptions=True)
        return store.get_execution(execution_id)

    async def cancel(self, execution_id):
        validate_id(execution_id)
        execution = store.get_execution(execution_id)
        if execution is None or execution.status in TERMINAL:
            return False
        executor = self._executors.get(execution_id)
        if executor is None and execution.status == TestExecutionStatus.RUNNING:
            eng_name = str(((execution.context_snapshot or {}).get('engine') or 'jmeter')).strip().lower()
            if eng_name != 'jmeter':
                from app.services.engines import get_engine
                try:
                    executor = get_engine(eng_name)
                except ValueError:
                    executor = None
            else:
                executor = get_executor()
        if _owns(executor, execution_id):
            stopper = getattr(executor, 'stop', None) or getattr(executor, 'cancel', None)
            if stopper is not None and not await stopper(execution_id):
                return False
        task = self._tasks.get(execution_id)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._tasks.pop(execution_id, None)
        # A task cancelled before its first instruction cannot run its finally.
        execution = store.get_execution(execution_id).model_copy(deep=True)
        if execution.status not in TERMINAL:
            execution.status = TestExecutionStatus.CANCELLED
            execution.end_time = datetime.now()
            await persist_execution(execution)
            await self.emit('finished', execution)
        self._runtime_headers.pop(execution_id, None)
        self._runtime_target_urls.pop(execution_id, None)
        self._prepared.discard(execution_id)
        return True

    async def shutdown(self):
        self._closed = True
        await self._shutdown_owned()

    async def _shutdown_owned(self):
        failed = []
        for execution_id in set(self._tasks) | set(self._executors) | self._prepared:
            execution = store.get_execution(execution_id)
            if execution and execution.status not in TERMINAL:
                if not await self.cancel(execution_id):
                    failed.append(execution_id)
            elif execution_id in self._tasks:
                task = self._tasks[execution_id]
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if failed:
            raise RuntimeError(f'Unable to stop owned JMeter processes: {failed}')


execution_lifecycle = ExecutionLifecycle()
