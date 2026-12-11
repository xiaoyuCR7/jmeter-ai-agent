import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException

from app.api import system_routes
from app.core import config as config_mod
from app.services.ai.memory import experience
from app.services.confirmations import ConfirmationManager


def test_save_paths_config_writes_atomically_and_invalidates_cache(tmp_path, monkeypatch):
    cfg_file = tmp_path / "paths_config.json"
    monkeypatch.setattr(config_mod, "PATHS_CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(config_mod, "_paths_cache", None)

    config_mod.save_paths_config({"test_plans_dir": "/tmp/a", "reports_dir": "/tmp/b"})
    assert config_mod.load_paths_config() == {"test_plans_dir": "/tmp/a", "reports_dir": "/tmp/b"}
    assert [p.name for p in tmp_path.iterdir()] == ["paths_config.json"]

    config_mod.save_paths_config({"test_plans_dir": "/tmp/c", "reports_dir": "/tmp/d"})
    assert json.loads(cfg_file.read_text(encoding="utf-8")) == {
        "test_plans_dir": "/tmp/c",
        "reports_dir": "/tmp/d",
    }
    assert [p.name for p in tmp_path.iterdir()] == ["paths_config.json"]


def test_update_paths_config_strips_whitespace_and_rejects_overlap(tmp_path, monkeypatch):
    cfg_file = tmp_path / "paths_config.json"
    monkeypatch.setattr(config_mod, "PATHS_CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(config_mod, "_paths_cache", None)

    plans_dir = tmp_path / "plans"
    reports_dir = tmp_path / "reports"
    res = asyncio.run(
        system_routes.update_paths_config(
            {
                "test_plans_dir": f"  {plans_dir}  ",
                "reports_dir": f"  {reports_dir}  ",
            }
        )
    )
    assert res["success"] is True
    assert config_mod.load_paths_config() == {
        "test_plans_dir": str(plans_dir),
        "reports_dir": str(reports_dir),
    }

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            system_routes.update_paths_config(
                {
                    "test_plans_dir": str(plans_dir),
                    "reports_dir": str(plans_dir / "nested"),
                }
            )
        )
    assert exc_info.value.status_code == 400


def test_experience_concurrent_cite_and_save_integrity_fallback(tmp_path, monkeypatch):
    store = experience.LessonStore(db_path=str(tmp_path / "lessons.db"))
    monkeypatch.setattr(experience, "lesson_store", store)

    saved = experience.save("proj-1", "known_issue", "DB Pool", "Initial content", ["checkout"])
    assert saved is not None

    def do_cite(_):
        experience.cite([saved])

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(do_cite, range(8)))

    refreshed = store.get(saved.id)
    assert refreshed is not None
    assert refreshed.metadata["cited_count"] == 8

    original_add = store.add
    monkeypatch.setattr(
        store,
        "get",
        lambda _id, _orig=store.get, _calls=[]: None if (not _calls and not _calls.append(1)) else _orig(_id),
    )

    def raising_add(lesson):
        raise sqlite3.IntegrityError("UNIQUE constraint failed: lessons.id")

    monkeypatch.setattr(store, "add", raising_add)
    updated = experience.save("proj-1", "known_issue", "DB Pool", "Updated content", ["checkout"])
    assert updated is not None
    assert updated.content == "Updated content"
    monkeypatch.setattr(store, "add", original_add)


def test_experience_fts_scores_clamps_extreme_bm25(tmp_path, monkeypatch):
    store = experience.LessonStore(db_path=str(tmp_path / "lessons_fts.db"))
    monkeypatch.setattr(experience, "lesson_store", store)
    experience.save("proj-1", "known_issue", "Timeout", "Upstream timeout error", ["api"])

    class FakeCursor:
        def fetchall(self):
            return [("lesson-1", 10000.0), ("lesson-2", -10000.0), ("lesson-3", float("nan"))]

    class FakeDB:
        def execute(self, sql, params=()):
            if "lessons_fts MATCH" in sql:
                return FakeCursor()
            return type("Empty", (), {"fetchall": lambda self: []})()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    store._ready = True
    store._fts_enabled = True
    store._fts_tokenizer = "unicode61"
    monkeypatch.setattr(store, "_db", lambda: FakeDB())

    scores = store.fts_scores("proj-1", "timeout")
    assert set(scores.keys()) == {"lesson-1", "lesson-2", "lesson-3"}
    assert all(0.2 <= v <= 2.0 for v in scores.values())


def test_confirmation_get_ticket_uses_conditional_expiration_update(monkeypatch):
    from app.models import db as db_mod

    executed_stmts = []

    class FakeRow:
        def __init__(self):
            self.ticket_id = "ticket-1"
            self.tool_name = "run_test"
            self.arguments_json = "{}"
            self.details_json = "{}"
            self.request_hash = "abc"
            self.source = "mcp"
            self.project = "proj-1"
            self.status = "pending"
            self.reason = "policy"
            self.created_at = datetime.utcnow() - timedelta(minutes=20)
            self.expires_at = datetime.utcnow() - timedelta(minutes=1)
            self.decided_at = None

    row = FakeRow()

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, model, pk):
            return row

        async def execute(self, stmt):
            executed_stmts.append(stmt)
            # Simulate concurrent consume winning before this conditional UPDATE runs
            row.status = "consumed"

        async def commit(self):
            pass

        async def refresh(self, obj):
            pass

    monkeypatch.setattr(db_mod, "get_session_factory", lambda: (lambda: FakeSession()))
    result = asyncio.run(ConfirmationManager().get_ticket("ticket-1"))
    assert len(executed_stmts) == 1
    assert result is not None
    assert result["status"] == "consumed"
