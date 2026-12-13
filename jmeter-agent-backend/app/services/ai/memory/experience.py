"""Lessons people confirmed: known issues, defect reviews and request standards, kept per project.

Nothing here is written by a model. A person saves a lesson from a report; later reports of the
same project see it via hybrid label + SQLite FTS5 BM25 retrieval with time-decay ranking and
stale-review penalty, until someone retires it.
"""
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from app.core.config import settings
from app.services.ai.memory.storage import memory_db_path, MIGRATED_SUFFIX

logger = logging.getLogger(__name__)

KINDS = {'known_issue': '已知问题', 'defect_retrospective': '缺陷复盘', 'module_standard': '接口标准'}
REVIEW_AFTER_DAYS = 90  # Older lessons are still shown, marked for a second look and penalized in rank.
HALF_LIFE_DAYS = 45.0
MAX_IN_PROMPT = 5
LEGACY_DIR = 'rag_lancedb'  # Where lessons lived before they moved into the app's database.

_FTS_TOKEN_RE = re.compile(r'[\w\u4e00-\u9fff]+')


@dataclass
class Lesson:
    id: str
    doc_type: str  # One of KINDS.
    module: str    # The project.
    title: str
    content: str
    keywords: list[str] = field(default_factory=list)  # The requests it is about; none means the whole project.
    source_execution_id: Optional[str] = None
    source_plan_id: Optional[str] = None
    metadata: dict = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())


_COLUMNS = ('id', 'doc_type', 'module', 'title', 'content', 'keywords', 'source_execution_id', 'source_plan_id',
            'metadata', 'created_at', 'updated_at')


def _build_fts_query(query: str) -> str:
    tokens = [tok.strip() for tok in _FTS_TOKEN_RE.findall(query or '') if tok.strip()]
    if not tokens:
        return ''
    # Quote each token to avoid FTS5 syntax errors on operators/special punctuation; OR-join for recall.
    seen: list[str] = []
    for tok in tokens[:16]:
        if tok not in seen:
            seen.append(tok)
    return ' OR '.join(f'"{tok}"' for tok in seen)


class LessonStore:
    """The lessons table + SQLite FTS5 full-text index. Calls block; async callers run them in a thread."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or memory_db_path()
        self._lock = threading.Lock()
        self._ready = False
        self._fts_enabled = False
        self._fts_tokenizer = 'trigram'
        self._adopt = db_path is None  # Only the app's own database takes over the old LanceDB lessons.

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        try:
            db.execute('PRAGMA busy_timeout=30000')
            db.execute('PRAGMA synchronous=NORMAL')
            if not self._ready:
                with self._lock:
                    if not self._ready:
                        self._create(db)
                        db.commit()
                        self._ready = True
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise
        finally:
            db.close()

    def _create(self, db):
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA foreign_keys=ON')
        db.execute("""CREATE TABLE IF NOT EXISTS lessons (
            id TEXT PRIMARY KEY, doc_type TEXT NOT NULL, module TEXT NOT NULL, title TEXT NOT NULL,
            content TEXT NOT NULL, keywords TEXT NOT NULL DEFAULT '[]', source_execution_id TEXT,
            source_plan_id TEXT, metadata TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL)""")
        db.execute('CREATE INDEX IF NOT EXISTS idx_lessons_module ON lessons(module)')
        if self._adopt:
            for lesson in _legacy_lessons():
                db.execute(f"INSERT OR IGNORE INTO lessons ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))})",
                           _row(lesson))
        try:
            # Migrate legacy unicode61 FTS5 table to trigram for CJK substring recall.
            fts_meta = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='lessons_fts'"
            ).fetchone()
            if fts_meta and fts_meta[0] and 'trigram' not in str(fts_meta[0]).lower():
                db.execute('DROP TABLE IF EXISTS lessons_fts')
            try:
                db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS lessons_fts USING fts5(
                    lesson_id UNINDEXED,
                    project_id UNINDEXED,
                    title,
                    content,
                    keywords,
                    tokenize='trigram'
                )""")
                self._fts_tokenizer = 'trigram'
            except sqlite3.OperationalError:
                db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS lessons_fts USING fts5(
                    lesson_id UNINDEXED,
                    project_id UNINDEXED,
                    title,
                    content,
                    keywords,
                    tokenize='unicode61'
                )""")
                self._fts_tokenizer = 'unicode61'
            self._fts_enabled = True
            # Backfill any existing rows missing from FTS5
            existing_ids = {row[0] for row in db.execute('SELECT lesson_id FROM lessons_fts').fetchall()}
            rows = db.execute(f"SELECT {', '.join(_COLUMNS)} FROM lessons").fetchall()
            for r in rows:
                lesson = _lesson(r)
                if lesson.id not in existing_ids:
                    self._fts_upsert(db, lesson)
        except sqlite3.OperationalError as err:
            logger.warning('SQLite FTS5 unavailable for lessons; falling back to keyword/substring search: %s', err)
            self._fts_enabled = False

    def _fts_upsert(self, db, lesson: Lesson) -> None:
        if not self._fts_enabled:
            return
        db.execute('DELETE FROM lessons_fts WHERE lesson_id = ?', (lesson.id,))
        db.execute(
            'INSERT INTO lessons_fts (lesson_id, project_id, title, content, keywords) VALUES (?, ?, ?, ?, ?)',
            (lesson.id, lesson.module, lesson.title, lesson.content, ' '.join(lesson.keywords)),
        )

    def _fts_delete(self, db, lesson_id: str) -> None:
        if not self._fts_enabled:
            return
        db.execute('DELETE FROM lessons_fts WHERE lesson_id = ?', (lesson_id,))

    def get(self, lesson_id: str) -> Optional[Lesson]:
        with self._db() as db:
            row = db.execute(f"SELECT {', '.join(_COLUMNS)} FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
        return _lesson(row) if row else None

    def add(self, lesson: Lesson) -> str:
        with self._db() as db:
            db.execute(f"INSERT INTO lessons ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))})",
                       _row(lesson))
            self._fts_upsert(db, lesson)
        return lesson.id

    def update(self, lesson_id: str, **fields) -> Optional[Lesson]:
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(f"SELECT {', '.join(_COLUMNS)} FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
            if row is None:
                return None
            lesson = _lesson(row)
            for key, value in fields.items():
                if key not in ('id', 'created_at', 'source_execution_id', 'source_plan_id') and hasattr(lesson, key):
                    setattr(lesson, key, value)
            lesson.updated_at = datetime.now().isoformat()
            cursor = db.execute(f"UPDATE lessons SET {', '.join(f'{c} = ?' for c in _COLUMNS[1:])} WHERE id = ?",
                                (*_row(lesson)[1:], lesson.id))
            if cursor.rowcount != 1:
                return None
            self._fts_upsert(db, lesson)
        return lesson

    def cite_one(self, lesson_id: str, now: str) -> Optional[Lesson]:
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(f"SELECT {', '.join(_COLUMNS)} FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
            if row is None:
                return None
            lesson = _lesson(row)
            cited_count = int(lesson.metadata.get('cited_count', 0) or 0) + 1
            lesson.metadata = {**lesson.metadata, 'cited_count': cited_count, 'last_cited_at': now}
            lesson.updated_at = now
            cursor = db.execute(f"UPDATE lessons SET {', '.join(f'{c} = ?' for c in _COLUMNS[1:])} WHERE id = ?",
                                (*_row(lesson)[1:], lesson.id))
            if cursor.rowcount != 1:
                return None
            self._fts_upsert(db, lesson)
        return lesson

    def delete(self, lesson_id: str) -> None:
        with self._db() as db:
            db.execute('DELETE FROM lessons WHERE id = ?', (lesson_id,))
            self._fts_delete(db, lesson_id)

    def delete_project(self, project_id: str, doc_types: Optional[set[str]] = None) -> int:
        with self._db() as db:
            if doc_types is not None:
                ordered = sorted(doc_types)
                if not ordered:
                    return 0
                placeholders = ', '.join('?' * len(ordered))
                rows = db.execute(
                    f"SELECT id FROM lessons WHERE module = ? AND doc_type IN ({placeholders})",
                    (project_id, *ordered),
                ).fetchall()
            else:
                rows = db.execute("SELECT id FROM lessons WHERE module = ?", (project_id,)).fetchall()
            ids = [row[0] for row in rows]
            if not ids:
                return 0
            for lid in ids:
                db.execute('DELETE FROM lessons WHERE id = ?', (lid,))
                self._fts_delete(db, lid)
            return len(ids)

    def for_project(self, project_id: str) -> list[Lesson]:
        with self._db() as db:
            rows = db.execute(f"SELECT {', '.join(_COLUMNS)} FROM lessons WHERE module = ?", (project_id,)).fetchall()
        return [_lesson(row) for row in rows]

    def project_ids(self) -> list[str]:
        with self._db() as db:
            rows = db.execute("SELECT DISTINCT module FROM lessons WHERE module != '' ORDER BY module").fetchall()
        return [str(row[0]) for row in rows if row and row[0]]

    def fts_scores(self, project_id: str, query: str, limit: int = 50) -> dict[str, float]:
        """Return {lesson_id: relevance_score} (> 0) using SQLite FTS5 BM25 + short-term substring merge."""
        q = (query or '').strip()
        if not q:
            return {}
        raw_terms = [t.strip() for t in _FTS_TOKEN_RE.findall(q) if t.strip()]
        if not raw_terms:
            return {}
        has_short_term = any(len(t) < 3 for t in raw_terms)
        scores: dict[str, float] = {}
        with self._db() as db:
            if self._fts_enabled:
                fts_terms = (
                    [t for t in raw_terms if len(t) >= 3]
                    if self._fts_tokenizer == 'trigram'
                    else raw_terms
                )
                fts_q = _build_fts_query(' '.join(fts_terms)) if fts_terms else ''
                if fts_q:
                    try:
                        rows = db.execute(
                            'SELECT lesson_id, bm25(lessons_fts) AS rank '
                            'FROM lessons_fts WHERE lessons_fts MATCH ? AND project_id = ? '
                            'ORDER BY rank LIMIT ?',
                            (fts_q, project_id, limit),
                        ).fetchall()
                        # SQLite bm25() is lower (more negative) for better matches; convert to positive score.
                        for lid, raw_bm25 in rows:
                            val = float(raw_bm25) if raw_bm25 is not None else 0.0
                            if not math.isfinite(val):
                                val = 0.0
                            val = max(-50.0, min(50.0, val))
                            scores[lid] = max(0.2, 2.0 / (1.0 + math.exp(val)))
                    except sqlite3.OperationalError:
                        pass
            # Merge substring fallback when FTS5 is unavailable, returns empty, or query has <3-char terms.
            if not scores or has_short_term:
                lower_terms = [t.lower() for t in raw_terms]
                rows = db.execute(f"SELECT {', '.join(_COLUMNS)} FROM lessons WHERE module = ?", (project_id,)).fetchall()
                for r in rows:
                    doc = _lesson(r)
                    haystack = f"{doc.title} {doc.content} {' '.join(doc.keywords)}".lower()
                    hits = sum(1 for t in lower_terms if t in haystack)
                    if hits:
                        sub_score = float(hits) / len(lower_terms)
                        if sub_score > scores.get(doc.id, 0.0):
                            scores[doc.id] = sub_score
            if len(scores) > limit:
                top_items = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]
                return dict(top_items)
            return scores


def _row(lesson: Lesson) -> tuple:
    return (lesson.id, lesson.doc_type, lesson.module, lesson.title, lesson.content,
            json.dumps(lesson.keywords, ensure_ascii=False), lesson.source_execution_id, lesson.source_plan_id,
            json.dumps(lesson.metadata, ensure_ascii=False), lesson.created_at, lesson.updated_at)


def _lesson(row) -> Lesson:
    values = dict(zip(_COLUMNS, row))
    values['keywords'], values['metadata'] = json.loads(values['keywords'] or '[]'), json.loads(values['metadata'] or '{}')
    return Lesson(**values)


def _legacy_lessons() -> list[Lesson]:
    """Lessons from the LanceDB folder of earlier versions; the folder is renamed once they are read."""
    folder = os.path.join(settings.BASE_DIR, LEGACY_DIR)
    if not os.path.isdir(folder):
        return []
    try:
        import lancedb
        rows = lancedb.connect(folder).open_table('rag_documents').to_arrow().to_pylist()
    except ImportError:
        logger.warning('Saved lessons in %s were not moved: they need lancedb to read. '
                       'Install it once (pip install lancedb) and restart to move them.', folder)
        return []
    except Exception as error:
        logger.warning('Saved lessons in %s could not be read: %s', folder, error)
        return []
    lessons = []
    for row in rows:
        if row.get('doc_type') not in KINDS:
            continue  # Report archives of older versions; reports now read history from the facts.
        try:
            lessons.append(Lesson(
                id=row['id'], doc_type=row['doc_type'], module=row['module'], title=row['title'],
                content=row['content'], keywords=json.loads(row.get('keywords') or '[]'),
                source_execution_id=row.get('source_execution_id') or None,
                source_plan_id=row.get('source_plan_id') or None, metadata=json.loads(row.get('metadata') or '{}'),
                created_at=row.get('created_at') or datetime.now().isoformat(),
                updated_at=row.get('updated_at') or datetime.now().isoformat()))
        except (KeyError, TypeError, ValueError) as error:
            logger.warning('Skipped an unreadable saved lesson: %s', error)
    try:
        os.replace(folder, folder + MIGRATED_SUFFIX)
    except OSError as error:
        logger.warning('Could not rename %s after moving its lessons: %s', folder, error)
    logger.info('Moved %d saved lessons from %s', len(lessons), folder)
    return lessons


lesson_store = LessonStore()


def _normalized(title: str) -> str:
    return ' '.join(title.lower().split())


def _active(doc: Lesson) -> bool:
    return doc.metadata.get('status', 'active') == 'active'


def _elapsed_since(raw: object, now: Optional[datetime] = None) -> Optional[timedelta]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        ref = datetime.fromisoformat(text)
    except ValueError:
        return None
    if now is None:
        current = datetime.now(ref.tzinfo) if ref.tzinfo is not None else datetime.now()
    else:
        current = now
        if (current.tzinfo is None) != (ref.tzinfo is None):
            current = current.astimezone(timezone.utc)
            ref = ref.astimezone(timezone.utc)
    return current - ref


def needs_review(doc: Lesson, now: Optional[datetime] = None) -> bool:
    # reviewed_at, not updated_at: counting a citation rewrites the row but is not a review.
    delta = _elapsed_since(doc.metadata.get('reviewed_at') or doc.created_at, now=now)
    if delta is None:
        return True
    return delta > timedelta(days=REVIEW_AFTER_DAYS)


def _age_days(doc: Lesson, now: Optional[datetime] = None) -> float:
    delta = _elapsed_since(doc.metadata.get('reviewed_at') or doc.created_at, now=now)
    if delta is None:
        return float(REVIEW_AFTER_DAYS * 2)
    return max(0.0, delta.total_seconds() / 86400.0)


def _score_lesson(
    doc: Lesson,
    labels: set[str],
    fts_score: float = 0.0,
    now: Optional[datetime] = None,
) -> float:
    """Hybrid score: label overlap + FTS5 BM25 + bounded log citations, decayed by age and stale penalty."""
    label_overlap = len(set(doc.keywords) & labels) if labels else 0
    if label_overlap:
        base = 3.0 + min(label_overlap, 3) * 0.5
    elif not doc.keywords:
        base = 1.0  # Project-wide lesson
    else:
        base = 0.2  # Matched only via FTS5 query across another label
    raw_cited = doc.metadata.get('cited_count', 0)
    if isinstance(raw_cited, bool) or raw_cited is None:
        cited = 0
    else:
        try:
            cited = max(0, int(raw_cited))
        except (TypeError, ValueError, OverflowError):
            cited = 0
    try:
        cite_boost = math.log1p(cited) * 0.35
    except OverflowError:
        cite_boost = math.log1p(10**9) * 0.35
    decay = 0.5 ** (_age_days(doc, now=now) / HALF_LIFE_DAYS)
    review_factor = 0.35 if needs_review(doc, now=now) else 1.0
    return (base + fts_score * 2.5 + cite_boost) * (0.4 + 0.6 * decay) * review_factor


def view(doc: Lesson) -> dict:
    """What the API returns for a lesson."""
    return {'id': doc.id, 'kind': doc.doc_type, 'title': doc.title, 'content': doc.content,
            'labels': doc.keywords, 'project_id': doc.module, 'source_execution_id': doc.source_execution_id,
            'status': doc.metadata.get('status', 'active'), 'cited_count': doc.metadata.get('cited_count', 0),
            'last_cited_at': doc.metadata.get('last_cited_at'), 'needs_review': needs_review(doc),
            'retired_reason': doc.metadata.get('retired_reason'), 'reviewed_at': doc.metadata.get('reviewed_at'),
            'created_at': doc.created_at, 'updated_at': doc.updated_at}


_project_locks_guard = threading.Lock()
_project_locks: dict[str, threading.RLock] = {}
_forget_generations: dict[str, int] = {}


def _project_lock(project_id: str) -> threading.RLock:
    with _project_locks_guard:
        lock = _project_locks.get(project_id)
        if lock is None:
            lock = threading.RLock()
            _project_locks[project_id] = lock
        return lock


def project_generation(project_id: str) -> int:
    with _project_locks_guard:
        return _forget_generations.get(project_id, 0)


def save(project_id: str, kind: str, title: str, content: str, labels: list[str],
         source_execution_id: Optional[str] = None, source_plan_id: Optional[str] = None,
         *, expected_generation: Optional[int] = None,
         verify_exists: Optional[Callable[[], bool]] = None) -> Lesson:
    """Save a lesson. The same title of the same kind in a project updates it instead of adding a copy."""
    if kind not in KINDS:
        raise ValueError(f'Unknown kind: {kind}')
    title, content = title.strip(), content.strip()
    if not title:
        raise ValueError('A lesson needs a title')
    doc_id = hashlib.sha256(json.dumps([project_id, kind, _normalized(title)], ensure_ascii=False).encode()).hexdigest()
    labels = sorted({label.strip() for label in labels if label and label.strip()})
    now = datetime.now().isoformat()
    gen_before = project_generation(project_id) if expected_generation is None else expected_generation
    with _project_lock(project_id):
        if project_generation(project_id) != gen_before:
            raise LookupError(f'Project {project_id} lessons were removed during save')
        if verify_exists is not None and not verify_exists():
            raise LookupError(f'Project {project_id} was removed before lesson save')
        existing = lesson_store.get(doc_id)
        if existing:
            metadata = {**existing.metadata, 'status': 'active', 'reviewed_at': now}
            metadata.pop('retired_reason', None)
            updated = lesson_store.update(doc_id, title=title, content=content, keywords=labels, metadata=metadata)
            if updated is not None:
                return updated
            if project_generation(project_id) != gen_before:
                raise LookupError(f'Project {project_id} lessons were removed during save')
        doc = Lesson(id=doc_id, doc_type=kind, module=project_id, title=title, content=content,
                     keywords=labels, source_execution_id=source_execution_id, source_plan_id=source_plan_id,
                     metadata={'status': 'active', 'cited_count': 0, 'created_by': 'user', 'reviewed_at': now})
        try:
            lesson_store.add(doc)
        except sqlite3.IntegrityError as exc:
            existing = lesson_store.get(doc_id)
            if existing is None:
                raise
            metadata = {**existing.metadata, 'status': 'active', 'reviewed_at': now}
            metadata.pop('retired_reason', None)
            updated = lesson_store.update(doc_id, title=title, content=content, keywords=labels, metadata=metadata)
            if updated is None:
                raise RuntimeError(f'Lesson {doc_id} could not be updated after insert conflict') from exc
            return updated
        return lesson_store.get(doc_id) or doc


def project_ids() -> list[str]:
    return lesson_store.project_ids()


def for_project(project_id: str, *, include_retired: bool = False, limit: int = 200) -> list[Lesson]:
    found = [doc for doc in lesson_store.for_project(project_id)
             if doc.doc_type in KINDS and (include_retired or _active(doc))]
    return sorted(found, key=lambda doc: doc.updated_at, reverse=True)[:limit]


def search(
    project_id: str,
    query: str = '',
    labels: Optional[set[str]] = None,
    *,
    include_retired: bool = False,
    limit: int = MAX_IN_PROMPT,
    now: Optional[datetime] = None,
) -> list[Lesson]:
    """Hybrid search across project lessons using label overlap + SQLite FTS5 BM25 + decay ranking."""
    label_set = set(labels or ())
    all_docs = for_project(project_id, include_retired=include_retired, limit=500)
    if not all_docs:
        return []
    fts_map = lesson_store.fts_scores(project_id, query) if query and query.strip() else {}
    candidates: list[Lesson] = []
    for doc in all_docs:
        has_label = bool(set(doc.keywords) & label_set)
        has_fts = doc.id in fts_map
        is_project_wide = not doc.keywords
        if query and query.strip():
            # When a query is specified, include FTS5 matches (even across other labels) or label hits.
            if has_fts or has_label:
                candidates.append(doc)
        else:
            if not label_set or is_project_wide or has_label:
                candidates.append(doc)
    candidates.sort(
        key=lambda doc: (_score_lesson(doc, label_set, fts_map.get(doc.id, 0.0), now=now), doc.created_at),
        reverse=True,
    )
    return candidates[:limit]


def relevant(project_id: str, labels: set[str], query: str = '', *, now: Optional[datetime] = None) -> list[Lesson]:
    """Lessons for the requests this run has, FTS5 symptom matches, and project-wide ones; decayed hybrid rank."""
    all_active = for_project(project_id, include_retired=False, limit=500)
    if not all_active:
        return []
    fts_map = lesson_store.fts_scores(project_id, query) if query and query.strip() else {}
    usable = [
        doc for doc in all_active
        if not doc.keywords or (set(doc.keywords) & labels) or (doc.id in fts_map)
    ]
    usable.sort(
        key=lambda doc: (_score_lesson(doc, labels, fts_map.get(doc.id, 0.0), now=now), doc.created_at),
        reverse=True,
    )
    return usable[:MAX_IN_PROMPT]


def cite(docs: list[Lesson]) -> None:
    """Count each time a lesson is actually referenced in a completed report or marked useful."""
    now = datetime.now().isoformat()
    for doc in docs:
        try:
            lesson_store.cite_one(doc.id, now)
        except Exception as error:
            logger.warning('Could not count a citation of %s: %s', doc.id, error)


def mark_useful(doc_id: str) -> Optional[Lesson]:
    """Record an explicit useful citation for a lesson."""
    doc = lesson_store.get(doc_id)
    if doc is None or doc.doc_type not in KINDS:
        return None
    cite([doc])
    return lesson_store.get(doc_id)


def set_status(doc_id: str, status: str, reason: str = '') -> Optional[Lesson]:
    """Retire a lesson that turned out wrong or outdated, or bring it back. Retired ones stay for the record."""
    doc = lesson_store.get(doc_id)
    if doc is None or doc.doc_type not in KINDS:
        return None
    if status not in ('active', 'retired'):
        raise ValueError(f'Unknown status: {status}')
    metadata = {**doc.metadata, 'status': status}
    if status == 'retired':
        metadata['retired_reason'] = reason.strip()
    else:
        metadata.pop('retired_reason', None)
        metadata['reviewed_at'] = datetime.now().isoformat()  # Bringing it back is a review.
    return lesson_store.update(doc_id, metadata=metadata)


def forget_project(project_id: str) -> int:
    """Lessons of a deleted project, retired ones included."""
    with _project_locks_guard:
        _forget_generations[project_id] = _forget_generations.get(project_id, 0) + 1
    with _project_lock(project_id):
        return lesson_store.delete_project(project_id, doc_types=set(KINDS))


def format_for_prompt(docs: list[Lesson]) -> str:
    if not docs:
        return ''
    lines = ['\n\n## 团队确认过的经验（人工保存，只作线索，不是本次测试的事实）']
    for doc in docs:
        scope = '、'.join(doc.keywords) if doc.keywords else '整个项目'
        review = '（超过 90 天未更新，可能已过时）' if needs_review(doc) else ''
        lines.append(f'- [{KINDS[doc.doc_type]}｜{scope}] {doc.title}{review}：{doc.content[:600]}')
    return '\n'.join(lines)
