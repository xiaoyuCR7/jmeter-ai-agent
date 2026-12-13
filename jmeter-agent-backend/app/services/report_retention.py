"""Frees the disk space old runs hold, without losing what a run found.

Every run writes JMeter's HTML dashboard, about 3 MB of which is the same template each time, and its raw
JTL, which grows with the run. Nothing removed them until the project was deleted. Pruning removes those
two from runs older than a number of days. The run itself stays: its summary, AI report, plan snapshot,
logs and place in the history are in the database or small files. The run an active baseline was taken
from is never touched, nor a run still in flight.
"""
import asyncio
import logging
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from app.core.config import MAX_REPORTS_RETENTION_DAYS, safe_path, settings
from app.services.storage import store

logger = logging.getLogger(__name__)

CHECK_SECONDS = 24 * 3600
TERMINAL = ('completed', 'failed', 'cancelled')


def _size(path: str) -> int:
    if os.path.isfile(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    total = 0
    for folder, _, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(folder, name))
            except OSError:
                pass
    return total


def usage() -> dict:
    """How much the reports folder holds, and how much of it pruning could free."""
    root = settings.REPORTS_DIR
    total = dashboards = results = runs = 0
    try:
        names = os.listdir(root)
    except OSError:
        names = []
    for name in names:
        run_dir = os.path.join(root, name)
        if not os.path.isdir(run_dir):
            continue
        runs += 1
        total += _size(run_dir)
        dashboards += _size(os.path.join(run_dir, 'html'))
        results += _size(os.path.join(run_dir, 'result.jtl')) + _size(os.path.join(run_dir, 'stream_metrics.jsonl'))
    return {'reports_dir': root, 'runs': runs, 'total_bytes': total, 'dashboard_bytes': dashboards,
            'result_bytes': results, 'retention_days': settings.REPORTS_RETENTION_DAYS,
            'retention_scheduled': scheduled_retention_days() is not None,
            'retention_includes_results': settings.REPORTS_RETENTION_INCLUDE_JTL}


async def _protected() -> set:
    """Runs an active baseline was taken from: comparisons and re-analysis still read them."""
    from app.services.db_store import db_store
    try:
        baselines = await db_store.list_baselines()
    except Exception as error:
        logger.warning('Baselines unreadable; nothing is pruned: %s', error)
        raise
    return {item['execution_id'] for item in baselines if item.get('is_active') and item.get('execution_id')}


def _has_symlink_under_root(raw_path: str, root: str) -> bool:
    if not raw_path:
        return False
    stripped = raw_path.rstrip('/\\')
    if stripped and os.path.islink(stripped):
        return True
    raw = Path(stripped or raw_path)
    for base in (Path(os.path.abspath(root)), Path(os.path.realpath(root))):
        try:
            rel = raw.relative_to(base)
        except ValueError:
            continue
        cur = base
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                return True
        return False
    return False


def _has_prunable_jtl(execution) -> bool:
    raw_dir = execution.report_dir or ''
    if _has_symlink_under_root(raw_dir, settings.REPORTS_DIR):
        return False
    try:
        run_dir = safe_path(raw_dir, [settings.REPORTS_DIR])
    except ValueError:
        return False
    if os.path.islink(run_dir) or not os.path.isdir(run_dir) or os.path.basename(run_dir) != execution.id:
        return False
    paths = [os.path.join(run_dir, fname) for fname in ('result.jtl', 'stream_metrics.jsonl')]
    if any(os.path.islink(fpath) for fpath in paths):
        return False
    return any(os.path.isfile(fpath) for fpath in paths)


def _prune_run_detailed(execution, include_jtl: bool) -> tuple[int, bool]:
    raw_dir = execution.report_dir or ''
    if _has_symlink_under_root(raw_dir, settings.REPORTS_DIR):
        return 0, False
    try:
        run_dir = safe_path(raw_dir, [settings.REPORTS_DIR])
    except ValueError:
        return 0, False  # A legacy run outside the reports folder is left alone.
    if os.path.islink(run_dir) or not os.path.isdir(run_dir) or os.path.basename(run_dir) != execution.id:
        return 0, False
    freed = 0
    jtl_removed_ok = True
    html = os.path.join(run_dir, 'html')
    if os.path.isdir(html) and not os.path.islink(html):
        size = _size(html)
        shutil.rmtree(html, ignore_errors=True)
        freed += size - _size(html)
    if include_jtl:
        raw_paths = [os.path.join(run_dir, fname) for fname in ('result.jtl', 'stream_metrics.jsonl')]
        if any(os.path.islink(fpath) for fpath in raw_paths):
            jtl_removed_ok = False
        else:
            for fpath in raw_paths:
                if os.path.isfile(fpath):
                    size = _size(fpath)
                    try:
                        os.remove(fpath)
                        freed += size
                    except OSError as error:
                        jtl_removed_ok = False
                        logger.warning('Could not remove %s: %s', fpath, error)
    return freed, jtl_removed_ok


def _prune_run(execution, include_jtl: bool) -> int:
    freed, _ = _prune_run_detailed(execution, include_jtl)
    return freed


RUN_PROVENANCE_FILE = '.jmeter_agent_run'
# Strictly backend-unique run artifacts (never generic names like environment.json or html/index.html).
def _paths_overlap(a: str, b: str) -> bool:
    try:
        pa = os.path.realpath(a)
        pb = os.path.realpath(b)
        return os.path.commonpath([pa, pb]) in (pa, pb)
    except ValueError:
        return False


def _has_valid_provenance_marker(run_dir: str) -> bool:
    marker_path = os.path.join(run_dir, RUN_PROVENANCE_FILE)
    if os.path.islink(marker_path) or not os.path.isfile(marker_path):
        return False
    try:
        import json
        with open(marker_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict) or data.get('owner') != 'jmeter-ai-agent':
            return False
        return data.get('execution_id') == os.path.basename(os.path.normpath(run_dir))
    except Exception:
        return False


def _is_owned_report_dir(run_dir: str) -> bool:
    """Return True only when ``run_dir`` carries a validated backend provenance marker."""
    if os.path.islink(run_dir) or not os.path.isdir(run_dir):
        return False
    return _has_valid_provenance_marker(run_dir)


def _prune_orphan_dirs(known_ids: set[str], cutoff: datetime, *, include_jtl: bool = False, reports_root: Optional[str] = None) -> tuple[int, int]:
    """Prune stale owned orphan directories inside REPORTS_DIR while honoring ``include_jtl``."""
    root = reports_root if reports_root is not None else settings.REPORTS_DIR
    plans_root = getattr(settings, 'TEST_PLANS_DIR', '') or ''
    if plans_root and _paths_overlap(root, plans_root):
        logger.warning('Skipping orphan report cleanup because REPORTS_DIR overlaps TEST_PLANS_DIR')
        return 0, 0
    pruned_count = 0
    freed = 0
    try:
        names = os.listdir(root)
    except OSError:
        return 0, 0
    cutoff_ts = cutoff.replace(tzinfo=timezone.utc).timestamp() if cutoff.tzinfo is None else cutoff.timestamp()
    for name in names:
        if name in known_ids:
            continue
        run_dir = os.path.join(root, name)
        if not _is_owned_report_dir(run_dir):
            continue
        try:
            if os.path.getmtime(run_dir) > cutoff_ts:
                continue
        except OSError:
            continue
        before = _size(run_dir)
        if include_jtl:
            shutil.rmtree(run_dir, ignore_errors=True)
        else:
            html_dir = os.path.join(run_dir, 'html')
            if os.path.isdir(html_dir) and not os.path.islink(html_dir):
                shutil.rmtree(html_dir, ignore_errors=True)
        delta = max(0, before - _size(run_dir))
        if delta > 0:
            freed += delta
            pruned_count += 1
    return pruned_count, freed


def _as_naive_utc(dt: datetime) -> datetime:
    """Convert both aware and naive (local-time) datetimes to naive UTC for consistent comparisons."""
    if dt.tzinfo is None:
        # Resolve ambiguous DST fall-back local timestamps conservatively to the later instant (fold=1)
        # so eligible terminal runs are never pruned prematurely.
        dt = dt.replace(fold=1)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


MAX_RETENTION_DAYS = MAX_REPORTS_RETENTION_DAYS
# Set when an over-cap REPORTS_RETENTION_DAYS has already been logged, so the daily loop does not repeat it.
_retention_over_cap_logged = False


def scheduled_retention_days(days: Optional[int] = None) -> Optional[int]:
    """Days the scheduler will actually prune, or None when retention is off or not a runnable policy."""
    value = settings.REPORTS_RETENTION_DAYS if days is None else days
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 1 or value > MAX_RETENTION_DAYS:
        return None
    return value


def _parse_iso_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


async def _load_all_db_executions(page_size: int = 200) -> tuple[list[dict], bool]:
    """Load all persisted executions across pages so cold runs evicted from LRU are not treated as orphans."""
    from app.services.db_store import db_store
    rows: list[dict] = []
    offset = 0
    try:
        while True:
            page = await db_store.list_executions(offset=offset, limit=page_size)
            batch = page.get('executions') if isinstance(page, dict) else None
            if not isinstance(batch, list) or not batch:
                break
            for item in batch:
                if isinstance(item, dict):
                    rows.append({
                        'id': item.get('id'),
                        'status': item.get('status'),
                        'start_time': item.get('start_time'),
                        'end_time': item.get('end_time'),
                        'report_dir': item.get('report_dir'),
                    })
            total = page.get('total') if isinstance(page, dict) else None
            offset += len(batch)
            if len(batch) < page_size or (isinstance(total, int) and offset >= total):
                break
        return rows, True
    except Exception as error:
        logger.warning('Could not enumerate DB executions for retention: %s', error)
        return [], False


async def _load_all_db_test_plans(page_size: int = 200) -> tuple[list[dict], bool]:
    """Load all persisted test plans across pages so cold plan JMX paths under REPORTS_DIR stay protected."""
    from app.services.db_store import db_store
    rows: list[dict] = []
    offset = 0
    try:
        while True:
            page = await db_store.list_test_plans(offset=offset, limit=page_size)
            batch = page.get('test_plans') if isinstance(page, dict) else None
            if not isinstance(batch, list) or not batch:
                break
            for item in batch:
                if isinstance(item, dict):
                    rows.append({'jmx_path': item.get('jmx_path')})
            total = page.get('total') if isinstance(page, dict) else None
            offset += len(batch)
            if len(batch) < page_size or (isinstance(total, int) and offset >= total):
                break
        return rows, True
    except Exception as error:
        logger.warning('Could not enumerate DB test plans for retention: %s', error)
        return [], False


async def prune(days: int, include_jtl: bool = False, now: Optional[datetime] = None) -> dict:
    """Remove the dashboard (and with ``include_jtl`` the raw results) of runs that ended over ``days`` ago."""
    if isinstance(days, bool) or not isinstance(days, int) or days < 1 or days > MAX_RETENTION_DAYS:
        raise ValueError(f'days must be an integer between 1 and {MAX_RETENTION_DAYS}')
    cutoff = _as_naive_utc(now or datetime.now(timezone.utc)) - timedelta(days=days)
    protected = await _protected()
    executions_by_id: dict[str, Any] = dict(store.executions.items())
    db_execs, db_execs_ok = await _load_all_db_executions()
    for row in db_execs:
        exec_id = row.get('id')
        if not isinstance(exec_id, str) or not exec_id or exec_id in executions_by_id:
            continue
        executions_by_id[exec_id] = SimpleNamespace(
            id=exec_id,
            status=row.get('status'),
            start_time=_parse_iso_dt(row.get('start_time')),
            end_time=_parse_iso_dt(row.get('end_time')),
            report_dir=row.get('report_dir'),
        )
    pruned, freed = 0, 0
    for execution in list(executions_by_id.values()):
        status = getattr(execution.status, 'value', execution.status)
        ended = execution.end_time or execution.start_time
        if status not in TERMINAL or execution.id in protected or ended is None:
            continue
        if _as_naive_utc(ended) > cutoff:
            continue
        protected = await _protected()
        if execution.id in protected:
            continue
        effective_include_jtl = include_jtl
        marked_pruned = False
        if include_jtl:
            jtl_eligible = await asyncio.to_thread(_has_prunable_jtl, execution)
            if jtl_eligible:
                from app.services.ai.memory.fact_ledger import fact_ledger
                try:
                    marked_pruned = bool(await fact_ledger.mark_pruned(execution.id, raise_on_error=True))
                except Exception as err:
                    logger.warning('Could not mark fact %s as pruned; keeping JTL: %s', execution.id, err)
                    effective_include_jtl = False
            else:
                effective_include_jtl = False
        released, jtl_removed_ok = await asyncio.to_thread(_prune_run_detailed, execution, effective_include_jtl)
        if marked_pruned and not jtl_removed_ok:
            from app.services.ai.memory.fact_ledger import fact_ledger
            await fact_ledger.unmark_pruned(execution.id)
        if released:
            pruned, freed = pruned + 1, freed + released
    reports_root_resolved = Path(settings.REPORTS_DIR).resolve()
    plan_protected_dirs: set[str] = set()
    plan_jmx_paths: list[str] = []
    for plan in list((getattr(store, 'test_plans', None) or {}).values()):
        jmx_path = getattr(plan, 'jmx_path', None)
        if isinstance(jmx_path, str) and jmx_path:
            plan_jmx_paths.append(jmx_path)
    db_plans, db_plans_ok = await _load_all_db_test_plans()
    for row in db_plans:
        jmx_path = row.get('jmx_path')
        if isinstance(jmx_path, str) and jmx_path:
            plan_jmx_paths.append(jmx_path)
    for jmx_path in plan_jmx_paths:
        try:
            resolved_plan_path = Path(jmx_path).resolve()
            if resolved_plan_path.is_relative_to(reports_root_resolved):
                rel_parts = resolved_plan_path.relative_to(reports_root_resolved).parts
                if rel_parts:
                    plan_protected_dirs.add(rel_parts[0])
        except (OSError, ValueError):
            continue
    orphan_pruned, orphan_freed = 0, 0
    if db_execs_ok and db_plans_ok:
        orphan_pruned, orphan_freed = await asyncio.to_thread(
            _prune_orphan_dirs,
            set(executions_by_id.keys()) | set(store.executions.keys()) | protected | plan_protected_dirs,
            cutoff,
            include_jtl=include_jtl,
            reports_root=str(reports_root_resolved),
        )
    else:
        logger.warning('Skipping orphan directory pruning because DB inventory could not be read completely')
    pruned += orphan_pruned
    freed += orphan_freed
    if pruned or orphan_freed:
        logger.info('Pruned %d run(s) older than %d days, freed %.1f MB', pruned, days, freed / 1024 ** 2)
    return {'pruned_runs': pruned, 'freed_bytes': freed,
            'days': days, 'include_results': include_jtl, 'kept_for_baselines': len(protected)}


async def keep_pruned() -> None:
    """Background task: prune at startup and once a day while REPORTS_RETENTION_DAYS is a runnable policy."""
    global _retention_over_cap_logged
    while True:
        days = settings.REPORTS_RETENTION_DAYS
        runnable = scheduled_retention_days(days)
        over_cap = isinstance(days, int) and not isinstance(days, bool) and days > MAX_RETENTION_DAYS
        if over_cap:
            if not _retention_over_cap_logged:
                logger.error(
                    'REPORTS_RETENTION_DAYS=%s exceeds %s; scheduled pruning is off until the setting is in range',
                    days, MAX_RETENTION_DAYS,
                )
                _retention_over_cap_logged = True
        else:
            _retention_over_cap_logged = False
            if runnable is not None:
                try:
                    await prune(runnable, settings.REPORTS_RETENTION_INCLUDE_JTL)
                except Exception as error:
                    logger.warning('Report pruning skipped: %s', error)
        await asyncio.sleep(CHECK_SECONDS)
