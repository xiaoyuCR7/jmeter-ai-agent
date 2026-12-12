"""Regression tests for openapi_importer, requirement_routes, and execution_routes hardening."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api import execution_routes, requirement_routes
from app.services.openapi_importer import OpenAPIImporter, ParsedEndpoint, _response_shape


def test_response_shape_handles_mixed_int_and_str_status_codes():
    importer = OpenAPIImporter()
    ep = ParsedEndpoint(
        name='Create item',
        path='/items',
        method='POST',
        responses={
            '201': {'content': {'application/json': {'example': {'id': 2}}}},
            200: {'content': {'application/json': {'example': {'id': 1}}}},
        },
    )
    shape = _response_shape(importer, ep, spec={})
    assert shape == {'status': 200, 'json': {'id': 1}}


@pytest.mark.asyncio
async def test_requirement_routes_validates_id_and_uses_get_execution_full(monkeypatch):
    with pytest.raises(HTTPException) as exc_info:
        await requirement_routes.execution_evidence('../bad-id')
    assert exc_info.value.status_code == 400

    with pytest.raises(HTTPException) as exc_info2:
        await requirement_routes.refresh_server_metrics('../bad-id')
    assert exc_info2.value.status_code == 400

    summary = SimpleNamespace(total_requests=10)
    full_exec = SimpleNamespace(id='exec-1', summary=summary)
    mock_get_full = AsyncMock(return_value=full_exec)
    monkeypatch.setattr(
        requirement_routes,
        'store',
        SimpleNamespace(get_execution_full=mock_get_full, executions={}),
    )

    from app.services import evidence as evidence_service

    mock_evidence = AsyncMock(return_value=SimpleNamespace(model_dump=lambda: {'ok': True}))
    monkeypatch.setattr(evidence_service, 'build_evidence', mock_evidence)

    result = await requirement_routes.execution_evidence('exec-1')
    assert result == {'ok': True}
    mock_get_full.assert_awaited_once_with('exec-1')


def test_execution_routes_naive_utc_normalizes_aware_and_naive_datetimes():
    naive = datetime(2026, 1, 1, 10, 0, 0)
    aware = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    # Sorting mixed aware and naive datetimes must not raise TypeError
    ordered = sorted([naive, aware, None], key=execution_routes._naive_utc, reverse=True)
    assert ordered == [aware, naive, None]
    delta = (execution_routes._naive_utc(aware) - execution_routes._naive_utc(naive)).total_seconds()
    assert delta == 7200.0
