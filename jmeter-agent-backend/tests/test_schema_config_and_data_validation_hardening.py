"""Regression tests for schema, config, experiment request, and data route hardening."""
from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api import data_routes
from app.api.experiment_routes import CapacitySearchRequest
from app.core import config as config_mod
from app.models.schemas import check_base_url


@pytest.mark.parametrize(
    "payload",
    [
        {"start_threads": 1, "max_threads": 10, "factor": float("nan")},
        {"start_threads": 1, "max_threads": 10, "factor": float("inf")},
        {"start_threads": 1, "max_threads": 10, "max_error_rate": float("nan")},
        {"start_threads": 1, "max_threads": 10, "max_ttft_p95_ms": float("inf")},
        {"start_threads": 1, "max_threads": 10, "max_ttft_p95_ms": float("nan")},
    ],
)
def test_capacity_search_request_rejects_nonfinite_floats(payload):
    with pytest.raises(ValidationError):
        CapacitySearchRequest(**payload)


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://example.com/${__groovy(1+1)}",
        "https://example.com/\r\nX-Injected: 1",
        "https://example.com/\x00evil",
        "https://example.com/\x7fbad",
    ],
)
def test_check_base_url_rejects_jmeter_functions_and_control_chars(bad_url):
    with pytest.raises(ValueError, match="JMeter 函数或控制字符"):
        check_base_url(bad_url)


def test_check_base_url_still_accepts_valid_urls():
    assert check_base_url("  https://api.example.com:8443/v1/  ") == "https://api.example.com:8443/v1"
    assert check_base_url("") == ""
    assert check_base_url(None) is None


def test_load_user_model_configs_filters_non_dict_and_non_list(monkeypatch, tmp_path):
    cfg = tmp_path / "models.json"
    monkeypatch.setattr(config_mod.settings, "AI_MODELS_CONFIG_FILE", str(cfg))

    cfg.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
    assert config_mod.load_user_model_configs() == []

    cfg.write_text(json.dumps(["bad", 123, {"id": "ok", "provider": "openai"}]), encoding="utf-8")
    assert config_mod.load_user_model_configs() == []
    assert config_mod.get_all_model_configs() == []


@pytest.mark.asyncio
async def test_list_data_files_rejects_invalid_project_id():
    with pytest.raises(HTTPException) as exc:
        await data_routes.list_data_files(project_id="../escape")
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_data_routes_handle_concurrent_deletion_toctou(monkeypatch, tmp_path):
    monkeypatch.setattr(data_routes, "TEST_DATA_DIR", str(tmp_path))
    proj_dir = tmp_path / "proj_a"
    proj_dir.mkdir()
    csv_file = proj_dir / "users.csv"
    csv_file.write_text("id,name\n1,alice\n", encoding="utf-8")

    # 1. list_data_files skips a file vanished between isfile and metadata stat
    real_stat = os.stat
    real_isfile = os.path.isfile
    csv_stat_calls = 0

    def fake_isfile(path):
        if str(path).endswith("users.csv"):
            return True
        return real_isfile(path)

    def vanishing_stat(path, *args, **kwargs):
        nonlocal csv_stat_calls
        if str(path).endswith("users.csv"):
            csv_stat_calls += 1
            raise FileNotFoundError("vanished")
        return real_stat(path, *args, **kwargs)

    with patch.object(os.path, "isfile", side_effect=fake_isfile), patch.object(os, "stat", side_effect=vanishing_stat):
        res = await data_routes.list_data_files(project_id="proj_a")
        assert res["files"] == []
        assert csv_stat_calls == 1

    # 2. preview_csv returns 404 when open hits FileNotFoundError
    with patch("builtins.open", side_effect=FileNotFoundError("vanished")):
        with pytest.raises(HTTPException) as exc:
            await data_routes.preview_csv(filepath=str(csv_file), rows=5)
        assert exc.value.status_code == 404

    # 3. delete_data_file returns 404 when os.remove hits FileNotFoundError
    with patch.object(os, "remove", side_effect=FileNotFoundError("vanished")):
        with pytest.raises(HTTPException) as exc:
            await data_routes.delete_data_file(filepath=str(csv_file))
        assert exc.value.status_code == 404
def test_invalid_only_models_file_does_not_enable_env_preset(monkeypatch, tmp_path):
    cfg = tmp_path / "models.json"
    monkeypatch.setattr(config_mod.settings, "AI_MODELS_CONFIG_FILE", str(cfg))
    monkeypatch.setattr(
        config_mod,
        "environment_model_preset",
        lambda: {"id": "env-preset", "model": "gpt-4o", "enabled": True},
    )

    # Non-empty list with only non-dict items must NOT fall back to env preset
    cfg.write_text(json.dumps([None]), encoding="utf-8")
    assert config_mod.get_all_model_configs() == []

    # Empty list and missing file still fall back to env preset
    cfg.write_text("[]", encoding="utf-8")
    assert config_mod.get_all_model_configs() == [{"id": "env-preset", "model": "gpt-4o", "enabled": True}]

    cfg.unlink()
    assert config_mod.get_all_model_configs() == [{"id": "env-preset", "model": "gpt-4o", "enabled": True}]


@pytest.mark.asyncio
async def test_model_routes_refuse_to_overwrite_malformed_models_file(monkeypatch, tmp_path):
    from app.api import model_routes
    from app.models.schemas import AIModelConfig

    cfg = tmp_path / "models.json"
    raw = json.dumps({"corrupted": True})
    cfg.write_text(raw, encoding="utf-8")
    monkeypatch.setattr(config_mod.settings, "AI_MODELS_CONFIG_FILE", str(cfg))

    model = AIModelConfig(
        id="m1",
        name="M1",
        model="gpt-4o",
        api_key="sk-test",
        adapter_type="openai_compatible",
        context_window=128000,
    )
    with pytest.raises(HTTPException) as add_exc:
        await model_routes.add_model_config(model)
    assert add_exc.value.status_code == 500
    assert cfg.read_text(encoding="utf-8") == raw

    with pytest.raises(HTTPException) as del_exc:
        await model_routes.delete_model_config("m1")
    assert del_exc.value.status_code == 500
    assert cfg.read_text(encoding="utf-8") == raw


@pytest.mark.asyncio
async def test_request_validation_handler_returns_422_for_nonfinite_float():
    from fastapi.exceptions import RequestValidationError
    from app.main import request_validation_error

    err = RequestValidationError(
        [
            {
                "type": "finite_number",
                "loc": ("body", "max_ttft_p95_ms"),
                "msg": "Input should be a finite number",
                "input": float("inf"),
            }
        ]
    )
    resp = await request_validation_error(None, err)
    assert resp.status_code == 422
    parsed = json.loads(resp.body.decode("utf-8"))
    assert parsed["detail"][0]["input"] == "inf"


@pytest.mark.asyncio
async def test_mixed_models_json_list_rejected_on_write(tmp_path, monkeypatch):
    from app.api import model_routes
    from app.models.schemas import AIModelConfig

    cfg_file = tmp_path / "models.json"
    original_content = '[{"id": "m1", "name": "M1", "provider": "openai", "adapter_type": "openai_compatible", "model": "gpt-4o", "api_key": "k1"}, null]'
    cfg_file.write_text(original_content, encoding="utf-8")
    monkeypatch.setattr(config_mod.settings, "AI_MODELS_CONFIG_FILE", str(cfg_file))

    model = AIModelConfig(
        id="new-m",
        name="New",
        provider="openai",
        adapter_type="openai_compatible",
        model="gpt-4o",
        api_key="sk-test",
        context_window=128000,
    )
    with pytest.raises(HTTPException) as add_exc:
        await model_routes.add_model_config(model)
    assert add_exc.value.status_code == 500
    assert cfg_file.read_text(encoding="utf-8") == original_content

    with pytest.raises(HTTPException) as del_exc:
        await model_routes.delete_model_config("m1")
    assert del_exc.value.status_code == 500
    assert cfg_file.read_text(encoding="utf-8") == original_content


@pytest.mark.asyncio
async def test_delete_model_config_invalidates_cache_even_when_file_corrupt(monkeypatch, tmp_path):
    from app.api import model_routes

    cfg = tmp_path / "models.json"
    cfg.write_text("{corrupt json", encoding="utf-8")
    monkeypatch.setattr(config_mod.settings, "AI_MODELS_CONFIG_FILE", str(cfg))
    invalidated = []

    async def fake_invalidate(*ids):
        invalidated.extend(ids)

    monkeypatch.setattr(model_routes.AIAdapterFactory, "invalidate", fake_invalidate)
    with pytest.raises(HTTPException) as exc:
        await model_routes.delete_model_config("m1")
    assert exc.value.status_code == 500
    assert "m1" in invalidated
