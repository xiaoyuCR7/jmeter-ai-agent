"""Regression tests for policy YAML/path/ceil hardening, local_access TOCTOU, and db_store column filtering."""
from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core import local_access
from app.services import db_store, policy


@pytest.mark.parametrize("content", ["[]\n", "false\n", "0\n", '""\n'])
def test_load_policy_rejects_falsy_non_mapping_yaml(tmp_path, content):
    f = tmp_path / "policy.yaml"
    f.write_text(content, encoding="utf-8")
    ev = policy.load_policy(str(f))
    assert ev.config is None
    assert ev.load_error is not None


def test_load_policy_allows_empty_yaml_as_default_config(tmp_path):
    f = tmp_path / "empty_policy.yaml"
    f.write_text("", encoding="utf-8")
    ev = policy.load_policy(str(f))
    assert ev.config is not None
    assert ev.load_error is None


def test_resolve_jmx_path_skips_invalid_plan_paths(tmp_path, monkeypatch):
    valid_jmx = tmp_path / "plan.jmx"
    valid_jmx.write_text("<jmeterTestPlan/>", encoding="utf-8")
    bad_plan_none = SimpleNamespace(id="p-none", jmx_path=None)
    bad_plan_empty = SimpleNamespace(id="p-empty", jmx_path="   ")
    good_plan = SimpleNamespace(id="p-good", jmx_path=str(valid_jmx))
    fake_store = SimpleNamespace(
        test_plans={"p-none": bad_plan_none, "p-empty": bad_plan_empty, "p-good": good_plan}
    )
    from app.services import storage
    monkeypatch.setattr(storage, "store", fake_store)
    resolved, matched = policy.resolve_jmx_path({"jmx_path": str(valid_jmx)})
    assert resolved == str(valid_jmx.resolve())
    assert matched is good_plan


def test_extract_int_rounds_up_fractional_floats():
    assert policy._extract_int({"duration_seconds": 3600.1}, ("duration_seconds",)) == 3601
    assert policy._extract_int({"concurrency": 0.5}, ("concurrency",)) == 1
    assert policy._extract_int({"concurrency": 10}, ("concurrency",)) == 10


def test_local_access_get_token_handles_concurrent_creation(tmp_path, monkeypatch):
    token_file = tmp_path / ".local_access_token"
    monkeypatch.setattr(local_access, "token_path", lambda: str(token_file))
    monkeypatch.setattr(local_access, "_TOKEN_CACHE", None)

    real_link = os.link

    def fake_link(src, dst):
        # Simulate another process creating the token file first.
        token_file.write_text("winning-token-from-peer", encoding="utf-8")
        raise FileExistsError(dst)

    monkeypatch.setattr(os, "link", fake_link)
    tok = local_access.get_token()
    assert tok == "winning-token-from-peer"
    assert token_file.read_text(encoding="utf-8") == "winning-token-from-peer"
    # Ensure temp file was cleaned up.
    assert list(tmp_path.iterdir()) == [token_file]
    monkeypatch.setattr(os, "link", real_link)


@pytest.mark.asyncio
async def test_versioned_update_ignores_non_column_attributes():
    class FakeCol:
        pass

    class FakeModel:
        id = MagicMock()
        version = MagicMock()
        __table__ = SimpleNamespace(columns={"id": FakeCol(), "version": FakeCol(), "name": FakeCol()})

    row = SimpleNamespace(id="row-1", version=1, name="old", test_plans=[], metadata="meta")
    captured = {}

    class FakeUpdate:
        def where(self, *args, **kwargs):
            return self

        def values(self, **kwargs):
            captured.update(kwargs)
            return self

        def execution_options(self, **kwargs):
            return self

    orig_update = db_store.update
    db_store.update = lambda model: FakeUpdate()
    try:
        session = MagicMock()
        session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=1))
        session.refresh = AsyncMock()
        await db_store._versioned_update(
            session,
            FakeModel,
            row,
            {"name": "new", "test_plans": ["x"], "metadata": "bad", "id": "hijack", "version": 99},
            expected_version=1,
        )
    finally:
        db_store.update = orig_update

    assert "name" in captured and captured["name"] == "new"
    assert "test_plans" not in captured
    assert "metadata" not in captured
    assert "id" not in captured
