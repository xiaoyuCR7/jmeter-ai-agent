import contextvars
import json
import os
import subprocess
import shutil
import uuid
import asyncio
import platform
import signal
import logging
import threading
import psutil
from datetime import datetime
from contextlib import asynccontextmanager
from typing import Optional, Callable

from app.core.config import settings
from app.core.ids import validate_id
from app.models.schemas import TestExecutionInfo, TestExecutionStatus

_jmeter_slots: Optional[asyncio.Semaphore] = None
_slot_held = contextvars.ContextVar('jmeter_slot_held', default=False)
PID_FILE = 'jmeter.pid'  # Next to a local run's results while its JMeter is alive.


class _NoSlot:
    """Nothing to give back: the caller's own queue already holds the slot, or the run needs none."""
    @staticmethod
    def release():
        pass


def _slots() -> asyncio.Semaphore:
    global _jmeter_slots
    if _jmeter_slots is None:
        _jmeter_slots = asyncio.Semaphore(max(1, settings.RESOURCE_MAX_CONCURRENT_TESTS))
    return _jmeter_slots


async def _acquire_jmeter_slot():
    """Concurrent JMeter runs skew each other's numbers; wait for a free slot."""
    if _slot_held.get():
        return _NoSlot
    slots = _slots()
    try:
        await asyncio.wait_for(slots.acquire(), timeout=settings.RESOURCE_MAX_WAIT_SECONDS)
    except asyncio.TimeoutError:
        raise RuntimeError(f'JMeter concurrency limit ({settings.RESOURCE_MAX_CONCURRENT_TESTS}) reached') from None
    return slots


@asynccontextmanager
async def queued_slot():
    """Wait in line for a JMeter slot, however long, and hold it for the executor to use.

    The lifecycle queues here before it marks a run as running, so a run waiting for another one
    shows as waiting, with no clock started, instead of failing after RESOURCE_MAX_WAIT_SECONDS.
    """
    slots = _slots()
    await slots.acquire()
    token = _slot_held.set(True)
    try:
        yield
    finally:
        _slot_held.reset(token)
        slots.release()


def _record_process(report_dir: str, pid: int):
    """Which process is this run's JMeter, so a backend that restarts can still stop it."""
    try:
        started = psutil.Process(pid).create_time()
        with open(os.path.join(report_dir, PID_FILE), 'w', encoding='ascii') as stream:
            json.dump({'pid': pid, 'started': started}, stream)
    except (OSError, psutil.Error) as error:
        logger.warning('Could not record the JMeter process of %s: %s', report_dir, error)


def _forget_process(report_dir: str):
    try:
        os.remove(os.path.join(report_dir, PID_FILE))
    except OSError:
        pass


def stop_recorded_process(report_dir: str) -> bool:
    """Stop the JMeter a previous backend left running for this run. True when one was stopped.

    A backend that is killed (not shut down) cannot stop its runs, and a local JMeter then keeps
    sending load with nothing able to cancel it. The start time recorded with the process ID tells
    this JMeter from an unrelated process that was later given the same ID.
    """
    path = os.path.join(report_dir or '', PID_FILE)
    try:
        with open(path, encoding='ascii') as stream:
            recorded = json.load(stream)
        process = psutil.Process(int(recorded['pid']))
        if abs(process.create_time() - float(recorded['started'])) > 1:
            return False
        for child in process.children(recursive=True):
            try:
                child.kill()
            except psutil.NoSuchProcess:
                pass
        try:
            process.kill()
        except psutil.NoSuchProcess:
            return False
        try:
            process.wait(timeout=10)
        except psutil.NoSuchProcess:
            pass
        return True
    except (OSError, ValueError, KeyError, TypeError, psutil.NoSuchProcess):
        return False
    except psutil.Error as error:
        logger.warning('Could not stop the JMeter left running in %s: %s', report_dir, error)
        return False
    finally:
        _forget_process(report_dir or '')

def jvm_environment() -> dict:
    """HEAP, GC_ALGO and JVM_ARGS for JMeter's JVM in local mode.

    A variable set in the backend's own environment wins; otherwise the JMETER_HEAP_*, JMETER_GC_OPTS
    and JMETER_EXTRA_OPTS settings apply. Nothing used to read them, so a raised heap never took effect.
    """
    env = {
        'HEAP': os.environ.get('HEAP') or (f'-Xms{settings.JMETER_HEAP_MIN} -Xmx{settings.JMETER_HEAP_MAX} '
                                           '-XX:MaxMetaspaceSize=256m'),
        'GC_ALGO': os.environ.get('GC_ALGO') or settings.JMETER_GC_OPTS,
    }
    jvm_args = ' '.join(filter(None, (settings.JMETER_EXTRA_OPTS.strip(), os.environ.get('JVM_ARGS', '').strip())))
    if jvm_args:
        env['JVM_ARGS'] = jvm_args
    return env


def run_timeout(jmx_path: str) -> int:
    """Seconds a run may take before it is stopped as hung.

    JMETER_TIMEOUT guards against a run that never ends. A plan that says how long it runs gets that long
    plus time to write its report: a two-hour stability test used to be killed at the default hour.
    """
    from app.services.jmeter import load_variants
    try:
        with open(jmx_path, 'rb') as stream:
            planned = load_variants.planned_seconds(stream.read())
    except Exception:
        planned = None
    if not planned:
        return settings.JMETER_TIMEOUT
    max_timeout = 7 * 24 * 3600
    return min(max_timeout, max(settings.JMETER_TIMEOUT, planned + max(REPORT_GRACE_SECONDS, planned // 10)))


# Windows-only Popen flags; resolved lazily so the Windows branches stay importable
# and testable on POSIX, where these constants do not exist.
_CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)

logger = logging.getLogger(__name__)

CONTAINER_LABEL = 'jmeter-agent'  # every run container carries it, so orphans can be found
DOCKER_ENVIRONMENT = {'DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_CONFIG', 'DOCKER_CERT_PATH', 'DOCKER_TLS_VERIFY'}
OUTPUT_CHECK_SECONDS = 5.0
PROGRESS_TICK_SECONDS = 5.0
REPORT_GRACE_SECONDS = 300  # After the planned duration: threads finishing, the HTML dashboard being written.


def _is_pid_running(pid: Optional[int]) -> bool:
    """Check whether a process is still alive (False when pid unknown or gone)."""
    if pid is None:
        return False
    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False
    except Exception:
        return False


def _check_process_exited_ok(pid: Optional[int]) -> Optional[bool]:
    """Check if a process has exited successfully.

    Returns:
        True  — process has exited with code 0
        False — process has exited with non-zero code
        None  — process not found or cannot determine
    """
    if pid is None:
        return None
    try:
        proc = psutil.Process(pid)
        if proc.is_running():
            return None  # still running, indeterminate
        exit_code = proc.wait(timeout=1)  # process already exited, get exit code
        return exit_code == 0
    except (psutil.NoSuchProcess, psutil.TimeoutExpired, psutil.AccessDenied):
        # Process gone: psutil can't get exit code. Assume OK if JTL exists.
        return None
    except Exception:
        return None


class JMeterExecutor:
    """JMeter测试执行器 - 支持多终端并行执行

    Use get_executor() to obtain the process-wide shared instance instead
    of constructing JMeterExecutor() directly (see notes on get_executor).
    """

    # Shared across ALL instances (routes, scheduler, agents each construct
    # their own JMeterExecutor) so cancel()/shutdown can reach any process
    # regardless of which instance started it.
    _running_processes: dict = {}
    _registry_lock = threading.Lock()

    def __init__(self):
        self.system = platform.system()
        self.jmeter_path = 'jmeter' if settings.JMETER_EXECUTION_MODE == 'container' else self._find_jmeter_executable()
    
    def _find_jmeter_executable(self) -> str:
        """查找JMeter可执行文件"""
        if self.system == "Windows":
            candidates = [
                os.path.join(settings.JMETER_HOME, "jmeter.bat"),
                os.path.join(settings.JMETER_HOME, "jmeter.cmd"),
                os.path.join(settings.JMETER_HOME, "bin", "jmeter.bat"),  # JMETER_HOME is the install root
                os.path.join(os.path.dirname(settings.JMETER_HOME), "bin", "jmeter.bat"),
            ]
        else:
            candidates = [
                os.path.join(settings.JMETER_HOME, "jmeter"),
                os.path.join(settings.JMETER_HOME, "jmeter.sh"),
                os.path.join(settings.JMETER_HOME, "bin", "jmeter"),  # JMETER_HOME is the install root
                os.path.join(os.path.dirname(settings.JMETER_HOME), "bin", "jmeter"),
            ]
        
        for candidate in candidates:
            if os.path.exists(candidate):
                return candidate
        
        # Try PATH
        jmeter_cmd = "jmeter.bat" if self.system == "Windows" else "jmeter"
        if shutil.which(jmeter_cmd):
            return jmeter_cmd
        
        raise FileNotFoundError(f"JMeter executable not found. Checked: {candidates}")
    
    # A trial run records each request and response in an XML result; the HTML dashboard needs CSV,
    # so it has none. JMeter ignores unknown names silently: these are its exact spellings.
    TRIAL_PROPERTIES = (
        "-Jjmeter.save.saveservice.output_format=xml",
        "-Jjmeter.save.saveservice.response_data=true",
        "-Jjmeter.save.saveservice.url=true",
        "-Jjmeter.save.saveservice.responseHeaders=true",
        "-Jjmeter.save.saveservice.requestHeaders=true",
        "-Jjmeter.save.saveservice.samplerData=true",  # The method and the body sent.
    )

    def _build_command(self, jmx_path: str, report_dir: str, trial: bool = False) -> tuple:
        """构建JMeter命令参数"""
        jtl_path = os.path.join(report_dir, "result.jtl")
        log_path = os.path.join(report_dir, "jmeter.log")
        html_report_dir = os.path.join(report_dir, "html")

        os.makedirs(report_dir, exist_ok=True)
        cmd = [self.jmeter_path, "-n", "-t", jmx_path, "-l", jtl_path, "-j", log_path]
        if trial:
            cmd += self.TRIAL_PROPERTIES
        else:
            os.makedirs(html_report_dir, exist_ok=True)
            cmd += ["-e", "-o", html_report_dir]
        cmd.append("-Jjmeter.save.saveservice.assertion_results_failure_message=true")
        return cmd, jtl_path, log_path, html_report_dir

    def owns(self, execution_id: str) -> bool:
        """Whether this executor still holds the run's process or container, started or being stopped."""
        return execution_id in self._running_processes

    def cleanup_failed(self, execution_id: str) -> bool:
        """Whether stopping the run was tried and failed, so its process may still be generating load."""
        with self._registry_lock:
            return bool(self._running_processes.get(execution_id, {}).get('cleanup_failed'))

    async def execute(self, jmx_path: str, execution_id: str,
                      progress_callback: Optional[Callable[[int], None]] = None, *,
                      remote_engines: Optional[list[str]] = None,
                      working_directory: Optional[str] = None, trial: bool = False) -> TestExecutionInfo:
        """Run one owned child process; queued and active work share cancellation."""
        validate_id(execution_id)
        with self._registry_lock:
            if any(entry.get('cleanup_failed') for entry in self._running_processes.values()):
                raise RuntimeError('A previous execution could not be stopped; clean it up before starting another test')
            if execution_id in self._running_processes:
                raise ValueError('Execution ID is already running')
        jmx_path = os.path.abspath(jmx_path)
        if not os.path.isfile(jmx_path):
            raise FileNotFoundError(f'JMX file not found: {jmx_path}')
        if remote_engines:
            import re
            if len(remote_engines) > settings.JMETER_DISTRIBUTED_MAX_ENGINES or any(
                    not re.fullmatch(r'[A-Za-z0-9_.:\[\]-]+', engine) for engine in remote_engines):
                raise ValueError('Invalid remote engine list')

        report_dir = os.path.join(settings.REPORTS_DIR, execution_id)
        flag_file = os.path.join(report_dir, '_done.flag')
        if os.path.exists(flag_file) or os.path.exists(os.path.join(report_dir, 'result.jtl')):
            raise ValueError('Execution output already exists; use a new execution ID')
        cmd, jtl_path, log_path, _ = self._build_command(jmx_path, report_dir, trial)
        if remote_engines:
            cmd += ['-R', ','.join(remote_engines)]
            if not settings.JMETER_REMOTE_SSL_ENABLED:
                # JMeter 5 expects an RMI keystore unless told otherwise; engines must be started the same way.
                cmd.append('-Jserver.rmi.ssl.disable=true')
        info = TestExecutionInfo(id=execution_id, test_plan_id='', status=TestExecutionStatus.PENDING,
                                 start_time=datetime.now(), jmx_path=jmx_path, report_dir=report_dir,
                                 log_path=log_path)
        entry = {'pid': None, 'task': asyncio.current_task(), 'report_dir': report_dir,
                 'flag_file': flag_file, 'working_directory': working_directory or os.path.dirname(jmx_path),
                 'cancel_requested': False}
        with self._registry_lock:
            if any(item.get('cleanup_failed') for item in self._running_processes.values()):
                raise RuntimeError('A previous execution could not be stopped; clean it up before starting another test')
            if execution_id in self._running_processes:
                raise ValueError('Execution ID is already running')
            self._running_processes[execution_id] = entry
        monitor = None
        try:
            # A trial run sends each request once: it skews nothing, and waiting behind a long run
            # would make the editor's "try it" useless while that run lasts.
            slots = _NoSlot if trial else await _acquire_jmeter_slot()
            try:
                with self._registry_lock:
                    has_failed_cleanup = any(item.get('cleanup_failed') for item in self._running_processes.values())
                if has_failed_cleanup:
                    raise RuntimeError('Previous execution cleanup is incomplete')
                info.status = TestExecutionStatus.RUNNING
                try:
                    pid = await self._launch(cmd, execution_id, flag_file)
                    entry['pid'] = pid
                    if progress_callback:
                        monitor = asyncio.create_task(self._monitor_progress(execution_id, flag_file, progress_callback))
                    entry['timeout'] = await asyncio.to_thread(run_timeout, jmx_path)
                    await self._wait_within_output_limit(flag_file, pid, jtl_path, report_dir, entry['timeout'])
                    flag = ''
                    if os.path.exists(flag_file):
                        with open(flag_file, encoding='ascii') as stream:
                            flag = stream.read().strip()
                    if entry['cancel_requested']:
                        info.status = TestExecutionStatus.CANCELLED
                    elif flag == 'FAILED' or not os.path.exists(jtl_path) or os.path.getsize(jtl_path) == 0:
                        info.status = TestExecutionStatus.FAILED
                        info.error_message = self._read_last_log_errors(log_path) or 'JTL result file is empty or missing'
                    else:
                        info.status = TestExecutionStatus.COMPLETED
                    info.progress = 100
                except asyncio.CancelledError:
                    try:
                        await asyncio.shield(asyncio.to_thread(self._kill_process, execution_id))
                    except asyncio.CancelledError:
                        entry['cleanup_failed'] = True
                        raise
                    info.status = TestExecutionStatus.CANCELLED
                    raise
                except asyncio.TimeoutError:
                    await asyncio.to_thread(self._kill_process, execution_id)
                    info.status = TestExecutionStatus.FAILED
                    info.error_message = f"Test timed out after {entry.get('timeout', settings.JMETER_TIMEOUT)}s"
                except Exception as error:
                    await asyncio.to_thread(self._kill_process, execution_id)
                    info.status = TestExecutionStatus.FAILED
                    info.error_message = str(error)
            finally:
                slots.release()
        except asyncio.CancelledError:
            info.status = TestExecutionStatus.CANCELLED
            raise
        except Exception as error:
            info.status = TestExecutionStatus.FAILED
            info.error_message = str(error)
        finally:
            info.end_time = datetime.now()
            caller_cancelled = False
            try:
                if monitor is not None:
                    monitor.cancel()
                    try:
                        await asyncio.gather(monitor, return_exceptions=True)
                    except asyncio.CancelledError:
                        caller_cancelled = True
                # Docker CLI exit alone does not prove that its daemon-owned container
                # exited (for example, the client connection may have been lost).
                with self._registry_lock:
                    still_owned = self._running_processes.get(execution_id) is entry
                if entry.get('container_name') and still_owned:
                    try:
                        await asyncio.shield(asyncio.to_thread(self._kill_process, execution_id))
                    except asyncio.CancelledError:
                        caller_cancelled = True
                        # Keep ownership in _running_processes while worker cleanup is still in flight.
                        entry['cleanup_failed'] = True
                        raise
                if caller_cancelled:
                    raise asyncio.CancelledError
            finally:
                process = entry.get('process')
                # Retain ownership when termination failed, so a later cancel can retry.
                if entry.get('cleanup_failed'):
                    info.status = TestExecutionStatus.RUNNING
                    info.end_time = None
                    info.error_message = 'Termination failed; process/container remains owned and requires cleanup'
                elif process is None or process.poll() is not None:
                    with self._registry_lock:
                        self._running_processes.pop(execution_id, None)
                    if entry.get('console'):
                        entry['console'].close()
                    _forget_process(report_dir)
        return info

    def _start_process(self, cmd: list, execution_id: str, flag_file: str) -> int:
        """Register the actual child before the first await; never find it by text matching."""
        command = list(cmd)
        entry = self._running_processes.setdefault(execution_id, {})
        if settings.JMETER_EXECUTION_MODE == 'container':
            command = self._container_command(command, entry, execution_id)
        elif self.system == 'Windows' and command[0].lower().endswith(('.bat', '.cmd')):
            script = shutil.which(command[0]) or command[0]
            jar = os.path.join(os.path.dirname(os.path.abspath(script)), 'ApacheJMeter.jar')
            java = os.path.join(os.environ.get('JAVA_HOME', ''), 'bin', 'java.exe')
            if not os.path.isfile(java):
                java = shutil.which('java')
            if not java or not os.path.isfile(jar):
                raise FileNotFoundError('Tracked Windows execution requires Java and bin/ApacheJMeter.jar')
            # Running Java directly avoids cmd.exe expansion of user-supplied paths.
            import shlex
            def options(value):
                lexer = shlex.shlex(value, posix=True)
                lexer.whitespace_split = True
                lexer.commenters = ''
                lexer.escape = ''  # Backslashes in Windows paths are data, not shell escapes.
                return list(lexer)
            defaults, jvm = [], jvm_environment()
            if not os.environ.get('JMETER_COMPLETE_ARGS'):
                defaults = ['-XX:+HeapDumpOnOutOfMemoryError', '-Djava.security.egd=file:/dev/urandom']
                defaults += options(jvm['HEAP'])
                defaults += options(jvm['GC_ALGO'])
                for variable in ('JAVA9_OPTS', 'VERBOSE_GC', 'DDRAW', 'JMETER_LANGUAGE', 'RUN_IN_DOCKER'):
                    defaults += options(os.environ.get(variable, ''))
            jvm_args = defaults + options(os.environ.get('JMETER_OPTS', '')) + options(jvm.get('JVM_ARGS', ''))
            command = [java, *jvm_args, '-jar', jar, *command[1:]]
        console_path = os.path.join(os.path.dirname(flag_file), 'console.log')
        console = open(console_path, 'ab')
        options = dict(shell=False, stdin=subprocess.DEVNULL, stdout=console, stderr=subprocess.STDOUT,
                       cwd=entry.get('working_directory'), env=self._process_environment())
        if self.system == 'Windows':
            options['creationflags'] = _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW
        else:
            options['start_new_session'] = True
        try:
            process = subprocess.Popen(command, **options)
        except BaseException:
            console.close()
            raise
        entry.update(process=process, pid=process.pid, flag_file=flag_file, console=console,
                     owned_process_group=self.system != 'Windows')
        if not entry.get('container_name'):  # Containers left behind are found by their label instead.
            _record_process(os.path.dirname(flag_file), process.pid)
        return process.pid

    @staticmethod
    def _process_environment():
        # Child scripts must not inherit backend model keys, JWT secrets or DB credentials.
        allowed = {'PATH', 'JAVA_HOME', 'JRE_HOME', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT',
                   'TEMP', 'TMP', 'HOME', 'USERPROFILE', 'LANG', 'LC_ALL', 'TZ',
                   'JVM_ARGS', 'JMETER_OPTS', 'HEAP', 'GC_ALGO', 'JMETER_COMPLETE_ARGS'}
        if settings.JMETER_EXECUTION_MODE == 'container':
            # Only the Docker CLI needs these; a local JMeter would hand scripts the daemon.
            allowed |= DOCKER_ENVIRONMENT
        environment = {key: value for key, value in os.environ.items() if key.upper() in allowed}
        if settings.JMETER_EXECUTION_MODE != 'container':
            # bin/jmeter reads these on POSIX; the Windows launch builds the same Java arguments itself.
            environment.update(jvm_environment())
        return environment

    def _container_command(self, command, entry, execution_id=''):
        import re
        import math
        from pathlib import Path
        docker = shutil.which('docker')
        if '-R' in command:
            raise ValueError('Container mode does not configure remote RMI callbacks; use separately isolated remote engines')
        if not docker:
            raise FileNotFoundError('Container mode requires an available Docker CLI and daemon')
        image = settings.JMETER_CONTAINER_IMAGE
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./:-]*@sha256:[0-9a-f]{64}', image):
            raise ValueError('Container mode requires a locally available image pinned by sha256 digest')
        if not re.fullmatch(r'[1-9][0-9]*(?::[1-9][0-9]*)?', settings.JMETER_CONTAINER_USER):
            raise ValueError('Container user and group must be non-root numeric IDs')
        if settings.JMETER_CONTAINER_MEMORY_MB < 128 or not math.isfinite(settings.JMETER_CONTAINER_CPUS) or settings.JMETER_CONTAINER_CPUS <= 0:
            raise ValueError('Container memory and CPU limits must be positive')
        network = settings.JMETER_CONTAINER_NETWORK
        if network and (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', network)
                        or network == 'host' or network.startswith('container')):
            raise ValueError("JMETER_CONTAINER_NETWORK must name a Docker network; 'host' and container:* share namespaces")
        source = Path(entry['working_directory']).resolve(strict=True)
        root = Path(settings.TEST_PLANS_DIR).resolve()
        if not source.is_relative_to(root):
            raise ValueError('Container resources must be inside TEST_PLANS_DIR; use relative CSV/script paths')
        if source == root:
            # A plan at the root would expose every project's files; it gets an empty /work.
            source = Path(command[command.index('-l') + 1]).parent / 'work'
            source.mkdir(exist_ok=True)
        name = 'jmeter-agent-' + uuid.uuid4().hex
        argv = [docker, 'run', '--rm', '--pull=never', '--name', name,
                '--label', f'{CONTAINER_LABEL}=true', '--label', f'{CONTAINER_LABEL}.execution={execution_id}',
                '--init', '--ipc=none',
                '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
                '--pids-limit=256', '--memory', f'{settings.JMETER_CONTAINER_MEMORY_MB}m',
                '--memory-swap', f'{settings.JMETER_CONTAINER_MEMORY_MB}m',
                '--cpus', str(settings.JMETER_CONTAINER_CPUS), '--user', settings.JMETER_CONTAINER_USER,
                '--tmpfs', '/tmp:rw,nosuid,nodev,size=256m', '--workdir', '/work']
        if network:
            argv += ['--network', network]
        def mount(path, target, readonly=False):
            path = str(Path(path).resolve(strict=True))
            if ',' in path:
                raise ValueError('Container bind paths cannot contain commas')
            argv.extend(['--mount', f'type=bind,source={path},target={target}' + (',readonly' if readonly else '')])
        mount(source, '/work', readonly=True)
        remapped = list(command[1:])
        for option, target in [('-t', '/input/test.jmx'), ('-l', '/output/result.jtl'),
                               ('-j', '/output/jmeter.log'), ('-o', '/output/html')]:
            if option == '-o' and option not in remapped:
                continue
            index = remapped.index(option) + 1
            original = remapped[index]
            if option in ('-l', '-j'):
                with open(original, 'xb'):
                    pass
            mount(original, target, readonly=option == '-t')
            remapped[index] = target
        # Do not mount the whole report directory: it contains the immutable snapshot.
        entry.update(container_name=name, docker_path=docker)
        return [*argv, '--entrypoint', 'jmeter', image, *remapped]

    async def _launch(self, cmd: list, execution_id: str, flag_file: str) -> int:
        """Start the process; the one seam tests replace to run without JMeter."""
        return self._start_process(cmd, execution_id, flag_file)

    async def _wait_within_output_limit(self, flag_file, pid, jtl_path, report_dir, timeout=None):
        """Wait for JMeter, stopping it if its output could fill the disk.

        Results, logs and reports are written straight to the host in both modes.
        """
        waiting = asyncio.ensure_future(
            self._wait_for_completion(flag_file, timeout or settings.JMETER_TIMEOUT, pid=pid, jtl_path=jtl_path))
        limit_mb = settings.JMETER_MAX_OUTPUT_MB
        try:
            while limit_mb > 0:
                done, _ = await asyncio.wait({waiting}, timeout=OUTPUT_CHECK_SECONDS)
                if done:
                    break
                if await asyncio.to_thread(_directory_size, report_dir) > limit_mb * 1024 * 1024:
                    raise RuntimeError(f'Run stopped: its output exceeded JMETER_MAX_OUTPUT_MB ({limit_mb} MB)')
            return await waiting
        finally:
            if not waiting.done():
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)

    async def _wait_for_completion(self, flag_file: str, timeout: int,
                                    pid: Optional[int] = None,
                                    jtl_path: Optional[str] = None) -> None:
        """Wait for JMeter to finish by polling JTL file stability.

        Uses JTL file size stability as the primary detection mechanism:
        - JMeter writes results incrementally to JTL during the test
        - When JMeter exits, the JTL stops growing
        - We detect "done" when JTL size is stable for 3 consecutive checks

        Falls back to PID polling if JTL path is not available.
        Writes _done.flag from Python once completion is detected.
        """
        with self._registry_lock:
            entries = list(self._running_processes.values())
        tracked = next((entry.get('process') for entry in entries
                        if entry.get('flag_file') == flag_file and entry.get('process') is not None), None)
        if tracked is not None:
            exit_code = await asyncio.wait_for(asyncio.to_thread(tracked.wait), timeout=timeout)
            self._write_flag_from_python(flag_file, jtl_path, exit_code == 0)
            return
        # Compatibility for imported/legacy executions lacking a child handle.
        waited = 0
        last_jtl_size = -1
        stable_count = 0

        while waited < timeout:
            # Primary: check if flag was already written
            if os.path.exists(flag_file):
                return

            # JTL-based detection: wait for file to exist and stabilize
            if jtl_path and os.path.exists(jtl_path):
                current_size = os.path.getsize(jtl_path)
                if current_size > 0 and current_size == last_jtl_size:
                    stable_count += 1
                    if stable_count >= 3:  # 6 seconds of stability
                        if pid is not None and _is_pid_running(pid):
                            # JMeter still alive — after the test it keeps
                            # running to generate the HTML report. Declaring
                            # done now would orphan the process and truncate
                            # the report. Reset and keep waiting.
                            stable_count = 0
                        else:
                            success = _check_process_exited_ok(pid)
                            self._write_flag_from_python(flag_file, jtl_path, success)
                            return
                else:
                    stable_count = 0
                    last_jtl_size = current_size
            else:
                # JTL not yet created — keep waiting
                stable_count = 0

            await asyncio.sleep(2)
            waited += 2

        raise asyncio.TimeoutError()

    @staticmethod
    def _write_flag_from_python(flag_file: str, jtl_path: Optional[str] = None,
                                 process_ok: Optional[bool] = None):
        """Write _done.flag from Python (avoids cmd.exe Unicode path issues).

        Determines COMPLETED vs FAILED based on:
        1. JTL file existence and size (primary)
        2. JMeter process exit status, if available (secondary)
        """
        try:
            has_jtl = jtl_path and os.path.exists(jtl_path) and os.path.getsize(jtl_path) > 0
            # Process check: if we know the process failed, mark FAILED even if JTL exists
            if process_ok is False:
                with open(flag_file, "w", encoding="ascii") as f:
                    f.write("FAILED")
            elif has_jtl:
                with open(flag_file, "w", encoding="ascii") as f:
                    f.write("COMPLETED")
            else:
                with open(flag_file, "w", encoding="ascii") as f:
                    f.write("FAILED")
        except Exception:
            pass  # flag file is best-effort; caller handles JTL checks independently
    
    async def _monitor_progress(self, execution_id: str, flag_file: str,
                                callback: Callable[[Optional[int]], None]):
        """Tick every few seconds while JMeter runs; the caller turns elapsed time into a percentage.

        The executor cannot know how far a run has got. It used to add 5% a tick and stop calling once
        that guess reached 95, which also froze the caller's real, clock-based progress after 95 s.
        """
        while not os.path.exists(flag_file):
            await asyncio.sleep(PROGRESS_TICK_SECONDS)
            try:
                callback(None)
            except Exception:
                logger.debug("Progress callback failed for %s", execution_id, exc_info=True)
        try:
            callback(100)
        except Exception:
            logger.debug("Final progress callback failed for %s", execution_id, exc_info=True)

    def _kill_process(self, execution_id: str) -> bool:
        """Terminate the complete owned tree before dropping its registry entry."""
        with self._registry_lock:
            entry = self._running_processes.get(execution_id)
        if entry is None:
            return False
        pid = entry.get('pid')
        process = entry.get('process')
        try:
            if entry.get('container_name'):
                options = dict(capture_output=True, timeout=15)
                if self.system == 'Windows':
                    options['creationflags'] = _CREATE_NO_WINDOW
                removed = subprocess.run([entry['docker_path'], 'rm', '-f', entry['container_name']], **options)
                if removed.returncode != 0:
                    # --rm may have removed it already. Require a successful daemon
                    # query; neither an error string nor a dead CLI proves absence.
                    remaining = subprocess.run([entry['docker_path'], 'container', 'ls', '--all',
                        '--filter', 'name=^/' + entry['container_name'] + '$', '--format', '{{.Names}}'], **options)
                    if remaining.returncode != 0 or remaining.stdout.strip():
                        entry['cleanup_failed'] = True
                        return False
                entry['cleanup_failed'] = False
            if pid and (process is None or process.poll() is None):
                if self.system == 'Windows':
                    result = subprocess.run(['taskkill', '/F', '/T', '/PID', str(pid)],
                                            capture_output=True, timeout=10,
                                            creationflags=_CREATE_NO_WINDOW)
                    if result.returncode != 0 and _is_pid_running(pid):
                        entry['cleanup_failed'] = True
                        return False
                elif entry.get('owned_process_group'):
                    os.killpg(pid, signal.SIGKILL)
                else:
                    parent = psutil.Process(pid)
                    for child in parent.children(recursive=True):
                        try:
                            child.kill()
                        except psutil.NoSuchProcess:
                            pass
                    try:
                        parent.kill()
                    except psutil.NoSuchProcess:
                        pass
                if process is not None:
                    process.wait(timeout=10)
            with self._registry_lock:
                self._running_processes.pop(execution_id, None)
            if entry.get('console'):
                entry['console'].close()
            if entry.get('report_dir'):
                _forget_process(entry['report_dir'])
            return True
        except (ProcessLookupError, psutil.NoSuchProcess):
            if process is not None:
                try:
                    process.poll()
                except Exception:
                    pass
            with self._registry_lock:
                self._running_processes.pop(execution_id, None)
            if entry.get('console'):
                entry['console'].close()
            if entry.get('report_dir'):
                _forget_process(entry['report_dir'])
            return True
        except Exception:
            entry['cleanup_failed'] = True
            logging.getLogger(__name__).exception('Unable to terminate owned execution %s', execution_id)
            return False

    async def cancel(self, execution_id: str) -> bool:
        entry = self._running_processes.get(execution_id)
        if entry is None:
            return False
        entry['cancel_requested'] = True
        if not await asyncio.to_thread(self._kill_process, execution_id):
            return False
        task = entry.get('task')
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return True

    def _read_last_log_errors(self, log_path: str) -> Optional[str]:
        """读取日志文件中的最后几条错误信息"""
        if not os.path.exists(log_path):
            return None
        try:
            with open(log_path, 'rb') as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 65536))
                lines = f.read(65536).decode('utf-8', errors='replace').splitlines()
                # 找最后包含 ERROR 或 Exception 的行
                error_lines = [l.strip() for l in lines if "ERROR" in l or "Exception" in l or "FATAL" in l]
                if error_lines:
                    return " | ".join(error_lines[-5:])[:500]
                return "Unknown error (check logs)"
        except Exception:
            return "Failed to read log file"


def _directory_size(path: str) -> int:
    total = 0
    for folder, _, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(folder, name))
            except OSError:
                pass  # removed while walking
    return total


def remove_orphan_containers() -> int:
    """Remove run containers left by a backend that exited without cleaning up.

    Called at startup, when this backend owns no runs yet; ``--rm`` only removes
    a container after it exits, so an orphan would keep generating load.
    """
    if settings.JMETER_EXECUTION_MODE != 'container':
        return 0
    docker = shutil.which('docker')
    if not docker:
        return 0
    options = dict(capture_output=True, text=True, timeout=30, env=JMeterExecutor._process_environment())
    if platform.system() == 'Windows':
        options['creationflags'] = _CREATE_NO_WINDOW
    try:
        listed = subprocess.run([docker, 'ps', '--all', '--quiet', '--filter', f'label={CONTAINER_LABEL}=true'],
                                **options)
        names = listed.stdout.split() if listed.returncode == 0 else []
        if names:
            subprocess.run([docker, 'rm', '--force', *names], **options)
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning('Could not check for leftover JMeter containers: %s', error)
        return 0
    if names:
        logger.warning('Removed %d JMeter container(s) left running by a previous backend', len(names))
    return len(names)


_executor_instance: Optional[JMeterExecutor] = None


def get_executor() -> JMeterExecutor:
    """Process-wide lazily-initialized JMeterExecutor singleton.

    Lazy so that importing routes/tools never probes the filesystem for
    the JMeter binary — a missing JMeter only fails actual test execution,
    not application startup. Construction is side-effect-free (read-only
    probing), so a benign double-construct under a race is harmless.
    """
    global _executor_instance
    if _executor_instance is None:
        _executor_instance = JMeterExecutor()
    return _executor_instance
