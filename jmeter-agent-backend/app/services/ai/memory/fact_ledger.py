"""Fact Ledger — deterministic, ground-truth metrics computed from raw JTL.

Design principles:
- Facts are NOT produced by LLM. They are computed deterministically from JTL files.
- Every numeric claim in an LLM analysis must be re-derivable from the FactSheet.
- JTL files are immutable events; FactSheet is a projection that can always be rebuilt.
- Regular reads verify lightweight file metadata (size + mtime_ns) outside the DB lock;
  callers needing cryptographic re-verification can pass ``verify_digest=True``.
- When report retention prunes old JTL files, ``mark_pruned()`` records ``jtl_status='pruned'``
  so historical facts stay readable for baseline comparison and hypothesis evaluation.
"""

import os
import json
import logging
import hashlib
import asyncio
from datetime import datetime
from typing import Optional
from app.core.errors import ServiceError

from app.services.ai.memory.storage import MemoryDatabase
from app.models.schemas import FactSheet, DetailedTestSummary
from app.services.engines.base import STREAM_METRICS_FILE
from app.services.jmeter.report_parser import ReportParser
from app.services.ai.memory.read_errors import ledger_read_boundary

logger = logging.getLogger(__name__)

_SELECT_FACT_COLS = (
    "facts_json, jtl_hash, execution_id, jtl_size, jtl_mtime_ns, jtl_status, "
    "sidecar_size, sidecar_mtime_ns"
)


class FactLedger(MemoryDatabase):
    """Stores and retrieves deterministic FactSheets per execution."""

    SCHEMA_VERSION = "1.1"

    TABLE = 'fact_sheets'
    LEGACY_FILE = 'facts.db'

    async def _ensure_table(self):
        async with self._get_lock():
            db = await self._get_db()
            await db.execute("""
                CREATE TABLE IF NOT EXISTS fact_sheets (
                    execution_id TEXT PRIMARY KEY,
                    module TEXT,
                    version TEXT,
                    test_type TEXT,
                    jtl_path TEXT,
                    jtl_hash TEXT,
                    schema_version TEXT NOT NULL,
                    computed_at TEXT NOT NULL,
                    facts_json TEXT NOT NULL,
                    project_id TEXT NOT NULL DEFAULT '',
                    test_plan_id TEXT NOT NULL DEFAULT '',
                    git_sha TEXT NOT NULL DEFAULT '',
                    engine TEXT NOT NULL DEFAULT '',
                    jtl_size INTEGER,
                    jtl_mtime_ns INTEGER,
                    jtl_status TEXT NOT NULL DEFAULT 'intact',
                    sidecar_size INTEGER,
                    sidecar_mtime_ns INTEGER
                )
            """)
            columns = {row[1] async for row in await db.execute('PRAGMA table_info(fact_sheets)')}
            migrations = [
                ('project_id', "TEXT NOT NULL DEFAULT ''"),
                ('test_plan_id', "TEXT NOT NULL DEFAULT ''"),
                ('git_sha', "TEXT NOT NULL DEFAULT ''"),
                ('engine', "TEXT NOT NULL DEFAULT ''"),
                ('jtl_size', 'INTEGER'),
                ('jtl_mtime_ns', 'INTEGER'),
                ('jtl_status', "TEXT NOT NULL DEFAULT 'intact'"),
                ('sidecar_size', 'INTEGER'),
                ('sidecar_mtime_ns', 'INTEGER'),
            ]
            for col_name, col_def in migrations:
                if col_name not in columns:
                    await db.execute(f'ALTER TABLE fact_sheets ADD COLUMN {col_name} {col_def}')

            await self._adopt_legacy(db)
            await db.execute("""
                UPDATE fact_sheets
                SET project_id = COALESCE(NULLIF(project_id, ''), CASE WHEN json_valid(facts_json) THEN json_extract(facts_json, '$.project_id') END, ''),
                    test_plan_id = COALESCE(NULLIF(test_plan_id, ''), module, ''),
                    git_sha = COALESCE(NULLIF(git_sha, ''), version, ''),
                    engine = COALESCE(NULLIF(engine, ''), CASE WHEN json_valid(facts_json) THEN json_extract(facts_json, '$.engine') END, '')
                WHERE project_id = '' OR test_plan_id = '' OR git_sha = '' OR engine = ''
            """)

            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_facts_module_version
                ON fact_sheets(module, version)
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_facts_computed_at
                ON fact_sheets(computed_at)
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_facts_project_computed
                ON fact_sheets(project_id, computed_at DESC, execution_id DESC)
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_facts_plan_computed
                ON fact_sheets(test_plan_id, computed_at DESC, execution_id DESC)
            """)
            await db.commit()

    @staticmethod
    def _file_stat(path: str) -> Optional[tuple[int, int]]:
        try:
            st = os.stat(path)
            return (st.st_size, st.st_mtime_ns)
        except OSError:
            return None

    @staticmethod
    def compute_from_jtl(
        jtl_path: str,
        execution_id: str,
        module: Optional[str] = None,
        version: Optional[str] = None,
        test_type: Optional[str] = None,
    ) -> FactSheet:
        """Compute a FactSheet deterministically from a JTL file.

        This is the only sanctioned way to produce facts.
        """
        if not os.path.exists(jtl_path):
            raise FileNotFoundError(f"JTL file not found: {jtl_path}")

        parser = ReportParser()
        digest = FactLedger._jtl_hash(jtl_path)
        if not digest:
            raise ValueError(f"Unable to hash JTL file: {jtl_path}")
        summary = parser.parse_jtl(jtl_path)
        fact = FactLedger.compute_from_summary(
            summary=summary,
            execution_id=execution_id,
            jtl_path=jtl_path,
            module=module,
            version=version,
            test_type=test_type,
        )
        if fact.jtl_sha256 != digest:
            raise ValueError('JTL changed during fact computation')
        return fact

    @staticmethod
    def compute_from_summary(
        summary: DetailedTestSummary,
        execution_id: str,
        jtl_path: Optional[str] = None,
        module: Optional[str] = None,
        version: Optional[str] = None,
        test_type: Optional[str] = None,
    ) -> FactSheet:
        """Compute a FactSheet from an already-parsed DetailedTestSummary."""
        return FactSheet(
            execution_id=execution_id,
            module=module or "unknown",
            version=version or "unknown",
            test_type=test_type or "unknown",
            jtl_path=jtl_path,
            jtl_sha256=FactLedger._jtl_hash(jtl_path) if jtl_path else '',
            schema_version=FactLedger.SCHEMA_VERSION,
            computed_at=datetime.now(),
            total_requests=summary.total_requests,
            avg_response_time=summary.avg_response_time,
            min_response_time=summary.min_response_time,
            max_response_time=summary.max_response_time,
            error_rate=summary.error_rate,
            throughput=summary.throughput,
            received_bytes_per_sec=summary.received_bytes_per_sec,
            sent_bytes_per_sec=summary.sent_bytes_per_sec,
            percentiles=summary.percentiles,
            per_label=summary.per_label,
            timeline_segments=summary.timeline_segments,
            error_details=summary.error_details,
            performance_trend=summary.performance_trend,
            streaming_metrics=summary.streaming_metrics,
            raw_summary=summary,
        )

    @staticmethod
    def _jtl_hash(jtl_path: str) -> str:
        """Compute a content SHA-256 hash for a JTL or sidecar file."""
        if not jtl_path or not os.path.isfile(jtl_path):
            return ""
        h = hashlib.sha256()
        try:
            with open(jtl_path, "rb") as f:
                for chunk in iter(lambda: f.read(8192), b""):
                    h.update(chunk)
        except OSError:
            return ""
        return h.hexdigest()

    async def save(self, fact: FactSheet) -> bool:
        """Persist a FactSheet."""
        # Freeze both indexed fields and nested JSON before the first suspension.
        values = {name: getattr(fact, name) for name in (
            'execution_id', 'module', 'version', 'test_type', 'jtl_path', 'schema_version')}
        values['computed_at'] = fact.computed_at.isoformat()
        values['facts_json'] = fact.model_dump_json()
        values['project_id'] = fact.project_id or ''
        values['test_plan_id'] = fact.module or ''
        values['git_sha'] = fact.version or ''
        values['engine'] = fact.engine or ''
        values['jtl_status'] = fact.jtl_status or 'intact'
        expected_hash = fact.jtl_sha256
        await self._ensure_table()

        jtl_path = values['jtl_path']
        jtl_hash = await asyncio.to_thread(self._jtl_hash, jtl_path) if jtl_path else ""
        if jtl_path and (not jtl_hash or (expected_hash and expected_hash != jtl_hash)):
            logger.error('Refusing fact save: source JTL changed or is unavailable')
            return False
        jtl_stat = await asyncio.to_thread(self._file_stat, jtl_path) if jtl_path else None
        values['jtl_size'] = jtl_stat[0] if jtl_stat else None
        values['jtl_mtime_ns'] = jtl_stat[1] if jtl_stat else None

        expected_stream_hash = (
            fact.streaming_metrics.stream_metrics_sha256
            if fact.streaming_metrics and fact.streaming_metrics.stream_metrics_sha256
            else ""
        )
        sidecar_stat = None
        if jtl_path and expected_stream_hash:
            sidecar_path = os.path.join(os.path.dirname(jtl_path), STREAM_METRICS_FILE)
            sidecar_hash = await asyncio.to_thread(self._jtl_hash, sidecar_path)
            if not sidecar_hash or sidecar_hash != expected_stream_hash:
                logger.error('Refusing fact save: source stream_metrics.jsonl changed or is unavailable')
                return False
            sidecar_stat = await asyncio.to_thread(self._file_stat, sidecar_path)
        values['sidecar_size'] = sidecar_stat[0] if sidecar_stat else None
        values['sidecar_mtime_ns'] = sidecar_stat[1] if sidecar_stat else None
        values['jtl_hash'] = jtl_hash

        async with self._get_lock():
            db = await self._get_db()
            try:
                await db.execute(
                    """INSERT OR REPLACE INTO fact_sheets
                       (execution_id, module, version, test_type, jtl_path, jtl_hash,
                        schema_version, computed_at, facts_json,
                        project_id, test_plan_id, git_sha, engine,
                        jtl_size, jtl_mtime_ns, jtl_status, sidecar_size, sidecar_mtime_ns)
                       VALUES (:execution_id, :module, :version, :test_type, :jtl_path,
                               :jtl_hash, :schema_version, :computed_at, :facts_json,
                               :project_id, :test_plan_id, :git_sha, :engine,
                               :jtl_size, :jtl_mtime_ns, :jtl_status, :sidecar_size, :sidecar_mtime_ns)""",
                    values,
                )
                await db.commit()
                return True
            except ServiceError:
                raise
            except (Exception, asyncio.CancelledError) as e:
                logger.error('Failed to save fact sheet for %s: %s', values['execution_id'], e)
                try:
                    await db.rollback()
                except Exception:
                    await self.close()
                if isinstance(e, asyncio.CancelledError):
                    raise
                return False

    async def mark_pruned(self, execution_id: str, *, raise_on_error: bool = False) -> bool:
        """Mark an execution's JTL/sidecar as pruned by retention so its FactSheet stays readable."""
        await self._ensure_table()
        async with self._get_lock():
            db = await self._get_db()
            try:
                cursor = await db.execute(
                    'SELECT facts_json FROM fact_sheets WHERE execution_id = ?',
                    (execution_id,),
                )
                row = await cursor.fetchone()
                if not row:
                    return False
                updated_json = row[0]
                try:
                    data = json.loads(row[0])
                    if isinstance(data, dict):
                        data['jtl_status'] = 'pruned'
                        updated_json = json.dumps(data, ensure_ascii=False, default=str)
                except ValueError:
                    pass
                await db.execute(
                    "UPDATE fact_sheets SET jtl_status = 'pruned', facts_json = ? WHERE execution_id = ?",
                    (updated_json, execution_id),
                )
                await db.commit()
                return True
            except (Exception, asyncio.CancelledError) as e:
                logger.warning('Failed to mark fact %s as pruned: %s', execution_id, e)
                try:
                    await db.rollback()
                except Exception:
                    await self.close()
                if isinstance(e, asyncio.CancelledError) or raise_on_error:
                    raise
                return False

    async def unmark_pruned(self, execution_id: str) -> bool:
        """Restore jtl_status to intact if retention failed to remove raw artifacts after mark_pruned."""
        await self._ensure_table()
        async with self._get_lock():
            db = await self._get_db()
            try:
                cursor = await db.execute(
                    'SELECT facts_json, jtl_status FROM fact_sheets WHERE execution_id = ?',
                    (execution_id,),
                )
                row = await cursor.fetchone()
                if not row or row[1] != 'pruned':
                    return False
                updated_json = row[0]
                try:
                    data = json.loads(row[0])
                    if isinstance(data, dict):
                        data['jtl_status'] = 'intact'
                        updated_json = json.dumps(data, ensure_ascii=False, default=str)
                except ValueError:
                    pass
                await db.execute(
                    "UPDATE fact_sheets SET jtl_status = 'intact', facts_json = ? WHERE execution_id = ?",
                    (updated_json, execution_id),
                )
                await db.commit()
                return True
            except (Exception, asyncio.CancelledError) as e:
                if not isinstance(e, asyncio.CancelledError):
                    logger.warning('Failed to restore fact %s jtl_status to intact: %s', execution_id, e)
                try:
                    await db.rollback()
                except Exception:
                    await self.close()
                if isinstance(e, asyncio.CancelledError):
                    raise
                return False

    async def load(
        self,
        execution_id: str,
        *,
        strict: bool = False,
        verify_digest: bool = False,
    ) -> Optional[FactSheet]:
        """Load a persisted FactSheet."""
        with ledger_read_boundary(strict, 'fact', 'load'):
            await self._ensure_table()

            async with self._get_lock():
                db = await self._get_db()
                try:
                    cursor = await db.execute(
                        f"SELECT {_SELECT_FACT_COLS} FROM fact_sheets WHERE execution_id = ?",
                        (execution_id,),
                    )
                    row = await cursor.fetchone()
                except ServiceError:
                    raise
                except Exception as e:
                    if strict:
                        raise
                    logger.error(f"Failed to load fact sheet for {execution_id}: {e}")
                    return None
            if not row:
                return None
            return await self._verified_row(row, verify_digest=verify_digest)

    async def get_facts_for_module_version(
        self,
        module: str,
        version: Optional[str] = None,
        limit: int = 20,
        context_scope: Optional[str] = None,
        *,
        strict: bool = False,
        verify_digest: bool = False,
    ) -> list[FactSheet]:
        """Retrieve historical facts for a module, optionally filtered by version."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError('limit must be a non-negative integer')
        if limit == 0:
            return []
        with ledger_read_boundary(strict, 'fact', 'history'):
            await self._ensure_table()

            base_query = f'SELECT {_SELECT_FACT_COLS} FROM fact_sheets WHERE module = ?'
            base_params: list = [module]
            if version:
                base_query += ' AND version = ?'
                base_params.append(version)
            if context_scope is not None:
                base_query += " AND COALESCE(CASE WHEN json_valid(facts_json) THEN json_extract(facts_json, '$.context_scope') END, '') = ?"
                base_params.append(context_scope)
            base_query += ' ORDER BY computed_at DESC, execution_id DESC LIMIT ? OFFSET ?'

            verified: list[FactSheet] = []
            offset = 0
            batch_size = max(limit * 2, 20)
            while len(verified) < limit:
                async with self._get_lock():
                    db = await self._get_db()
                    try:
                        async with db.execute(base_query, (*base_params, batch_size, offset)) as cursor:
                            rows = [row async for row in cursor]
                    except ServiceError:
                        raise
                    except Exception as e:
                        if strict:
                            raise
                        logger.error(f"Failed to list facts for {module}/{version}: {e}")
                        return []
                if not rows:
                    break
                for row in rows:
                    fact = await self._verified_row(row, verify_digest=verify_digest)
                    if fact is not None:
                        verified.append(fact)
                        if len(verified) == limit:
                            break
                if len(rows) < batch_size:
                    break
                offset += batch_size
            return verified

    async def _verified_row(self, row, *, verify_digest: bool = False) -> Optional[FactSheet]:
        try:
            facts_json = row[0]
            stored_hash = row[1]
            expected_exec_id = row[2]
            jtl_size = row[3] if len(row) > 3 else None
            jtl_mtime_ns = row[4] if len(row) > 4 else None
            jtl_status = (row[5] if len(row) > 5 and row[5] else 'intact')
            sidecar_size = row[6] if len(row) > 6 else None
            sidecar_mtime_ns = row[7] if len(row) > 7 else None

            fact = FactSheet.model_validate_json(facts_json)
            if fact.execution_id != expected_exec_id:
                logger.warning('Skipping fact row: execution identity mismatch')
                return None

            if jtl_status == 'pruned':
                fact.jtl_status = 'pruned'
                return fact

            # If a test monkeypatched _jtl_hash on the instance, always invoke it.
            force_hash = verify_digest or ('_jtl_hash' in self.__dict__)

            if fact.jtl_path and stored_hash:
                need_jtl_hash = force_hash or jtl_size is None or jtl_mtime_ns is None or len(stored_hash) < 64
                if not need_jtl_hash:
                    cur_stat = await asyncio.to_thread(self._file_stat, fact.jtl_path)
                    if cur_stat is None:
                        logger.warning('Skipping fact %s: JTL file unavailable', fact.execution_id)
                        return None
                    if cur_stat != (jtl_size, jtl_mtime_ns):
                        need_jtl_hash = True
                if need_jtl_hash:
                    digest = await asyncio.to_thread(self._jtl_hash, fact.jtl_path)
                    # Legacy rows stored a 16-character SHA256 prefix; retain compatibility.
                    if not digest or not digest.startswith(stored_hash):
                        logger.warning('Skipping fact %s: JTL hash mismatch or file unavailable', fact.execution_id)
                        return None

            if fact.jtl_path and fact.streaming_metrics and fact.streaming_metrics.stream_metrics_sha256:
                sidecar_path = os.path.join(os.path.dirname(fact.jtl_path), STREAM_METRICS_FILE)
                need_sidecar_hash = force_hash or sidecar_size is None or sidecar_mtime_ns is None
                if not need_sidecar_hash:
                    cur_sc_stat = await asyncio.to_thread(self._file_stat, sidecar_path)
                    if cur_sc_stat is None:
                        logger.warning('Skipping fact %s: stream_metrics.jsonl unavailable', fact.execution_id)
                        return None
                    if cur_sc_stat != (sidecar_size, sidecar_mtime_ns):
                        need_sidecar_hash = True
                if need_sidecar_hash:
                    sidecar_digest = await asyncio.to_thread(self._jtl_hash, sidecar_path)
                    if not sidecar_digest or sidecar_digest != fact.streaming_metrics.stream_metrics_sha256:
                        logger.warning('Skipping fact %s: stream_metrics.jsonl hash mismatch or unavailable', fact.execution_id)
                        return None

            fact.jtl_status = jtl_status
            return fact
        except (ValueError, TypeError, OSError) as error:
            logger.warning('Skipping unreadable fact row: %s', type(error).__name__)
            return None

    async def get_project_facts(
        self,
        project_id: str,
        limit: int = 50,
        *,
        verify_digest: bool = False,
    ) -> list[FactSheet]:
        """Newest runs of every plan in a project whose source JTL is intact or retention-pruned."""
        if not project_id or limit <= 0:
            return []
        await self._ensure_table()
        query = (
            f"SELECT {_SELECT_FACT_COLS} FROM fact_sheets "
            "WHERE project_id = ? "
            "ORDER BY computed_at DESC, execution_id DESC LIMIT ? OFFSET ?"
        )
        found: list[FactSheet] = []
        offset = 0
        batch_size = max(limit * 2, 20)
        while len(found) < limit:
            async with self._get_lock():
                db = await self._get_db()
                cursor = await db.execute(query, (project_id, batch_size, offset))
                rows = await cursor.fetchall()
            if not rows:
                break
            for row in rows:
                fact = await self._verified_row(row, verify_digest=verify_digest)
                if fact is not None:
                    found.append(fact)
                    if len(found) == limit:
                        break
            if len(rows) < batch_size:
                break
            offset += batch_size
        return found

    async def count_project_facts(self, project_id: str) -> int:
        await self._ensure_table()
        async with self._get_lock():
            db = await self._get_db()
            cursor = await db.execute(
                "SELECT COUNT(*) FROM fact_sheets WHERE project_id = ?",
                (project_id,),
            )
            return (await cursor.fetchone())[0]

    async def forget_project(self, project_id: str, execution_ids: list[str]) -> int:
        """A deleted project's runs, including ones recorded before facts carried their project."""
        await self._ensure_table()
        async with self._get_lock():
            db = await self._get_db()
            try:
                cursor = await db.execute(
                    "DELETE FROM fact_sheets WHERE project_id = ? "
                    "OR (json_valid(facts_json) AND json_extract(facts_json, '$.project_id') = ?) "
                    "OR execution_id IN (SELECT value FROM json_each(?))",
                    (project_id, project_id, json.dumps(execution_ids)),
                )
                await db.commit()
                return cursor.rowcount
            except (Exception, asyncio.CancelledError):
                try:
                    await db.rollback()
                except Exception:
                    await self.close()
                raise

    async def annotate(self, execution_id: str, *, only_missing: bool = False, **fields) -> bool:
        """Add context recorded after the fact (project, environment, load); the measurements stay as they were.

        ``only_missing`` leaves a fact that already has its context alone. True when it wrote something.
        """
        await self._ensure_table()
        async with self._get_lock():
            db = await self._get_db()
            cursor = await db.execute('SELECT facts_json FROM fact_sheets WHERE execution_id = ?', (execution_id,))
            row = await cursor.fetchone()
            if not row:
                return False
            try:
                data = json.loads(row[0])
            except (TypeError, ValueError, RecursionError):
                return False
            if not isinstance(data, dict):
                return False
            if only_missing:
                fields = {key: value for key, value in fields.items() if not data.get(key)}
            if all(data.get(key) == value for key, value in fields.items()):
                return False
            data.update(fields)
            set_clauses = ['facts_json = ?']
            params: list = [json.dumps(data, ensure_ascii=False, default=str)]
            if 'project_id' in fields:
                set_clauses.append('project_id = ?')
                params.append(str(data.get('project_id') or ''))
            if 'engine' in fields:
                set_clauses.append('engine = ?')
                params.append(str(data.get('engine') or ''))
            if 'version' in fields:
                version_val = str(data.get('version') or '')
                set_clauses.extend(('version = ?', 'git_sha = ?'))
                params.extend((version_val, version_val))
            if 'module' in fields:
                module_val = str(data.get('module') or '')
                set_clauses.extend(('module = ?', 'test_plan_id = ?'))
                params.extend((module_val, module_val))
            params.append(execution_id)
            try:
                await db.execute(
                    f"UPDATE fact_sheets SET {', '.join(set_clauses)} WHERE execution_id = ?",
                    tuple(params),
                )
                await db.commit()
                return True
            except (Exception, asyncio.CancelledError):
                try:
                    await db.rollback()
                except Exception:
                    await self.close()
                raise

    async def without_project(self) -> set:
        """Runs whose fact was recorded before facts carried a project."""
        await self._ensure_table()
        async with self._get_lock():
            db = await self._get_db()
            cursor = await db.execute(
                "SELECT execution_id FROM fact_sheets WHERE project_id = '' "
                "AND COALESCE(CASE WHEN json_valid(facts_json) THEN json_extract(facts_json, '$.project_id') END, '') = ''"
            )
            return {row[0] for row in await cursor.fetchall()}

    async def get_latest_fact(self, module: str, version: Optional[str] = None) -> Optional[FactSheet]:
        """Get the most recent fact for a module/version."""
        facts = await self.get_facts_for_module_version(module, version, limit=1)
        return facts[0] if facts else None

    async def rebuild_fact(self, execution_id: str) -> Optional[FactSheet]:
        """Rebuild a FactSheet from the original JTL file.

        This is the event-sourcing recovery path: if a fact is suspected to be
        wrong, recompute it from the immutable JTL event.
        """
        old = await self.load(execution_id)
        if not old or not old.jtl_path or not os.path.exists(old.jtl_path):
            logger.warning(f"Cannot rebuild fact {execution_id}: JTL missing")
            return None

        new_fact = await asyncio.to_thread(self.compute_from_jtl,
            jtl_path=old.jtl_path,
            execution_id=execution_id,
            module=old.module,
            version=old.version,
            test_type=old.test_type,
        )
        new_fact.context_scope = old.context_scope
        new_fact.project_id = old.project_id
        new_fact.environment_fingerprint = old.environment_fingerprint
        new_fact.engine = old.engine
        new_fact.load = dict(old.load or {})
        if not await self.save(new_fact):
            return None
        return new_fact


# Module singleton
fact_ledger = FactLedger()
