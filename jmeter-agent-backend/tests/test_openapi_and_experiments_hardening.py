import time
from unittest.mock import patch

import pytest

from app.services import experiments
from app.services.openapi_importer import OpenAPIImporter, _fields


def test_fields_nested_oneof_runs_in_linear_time():
    schema = {"type": "string"}
    for _ in range(35):
        schema = {"oneOf": [schema]}

    start = time.monotonic()
    result = _fields(schema)
    elapsed = time.monotonic() - start

    assert result == "string"
    assert elapsed < 0.5


def test_openapi_importer_coalesces_explicit_null_fields():
    spec = {
        "swagger": "2.0",
        "info": {"title": "Null Fields API", "version": "1.0"},
        "host": "api.example.com",
        "basePath": None,
        "security": None,
        "paths": {
            "/items": {
                "get": {
                    "summary": None,
                    "description": None,
                    "responses": None,
                    "security": None,
                    "tags": None,
                }
            }
        },
    }
    parsed = OpenAPIImporter()._parse_spec(spec, source_url="https://api.example.com/swagger.json")
    assert parsed.base_url == "https://api.example.com"
    assert len(parsed.endpoints) == 1
    ep = parsed.endpoints[0]
    assert ep.name == "GET /items"
    assert ep.description == ""
    assert ep.responses == {}
    assert ep.security == []
    assert ep.tags == []


def test_openapi_importer_swagger_source_url_null_basepath():
    spec = {
        "swagger": "2.0",
        "info": {"title": "No Host API", "version": "1.0"},
        "basePath": None,
        "paths": {},
    }
    parsed = OpenAPIImporter()._parse_spec(spec, source_url="https://api.example.com/swagger.json")
    assert parsed.base_url == "https://api.example.com"


def test_experiments_save_cleans_up_tmp_file_on_replace_failure(tmp_path):
    search = experiments.CapacitySearch(
        id="search1234",
        plan_id="plan1",
        project_id="proj1",
        max_error_rate=1.0,
        steps=[experiments.CapacityStep(threads=10)],
    )
    with patch.object(experiments, "_searches_dir", return_value=str(tmp_path)):
        with patch("app.services.experiments.os.replace", side_effect=OSError("disk full")):
            with pytest.raises(OSError, match="disk full"):
                experiments._save(search)
    assert not (tmp_path / "search1234.json.tmp").exists()
    assert not (tmp_path / "search1234.json").exists()
