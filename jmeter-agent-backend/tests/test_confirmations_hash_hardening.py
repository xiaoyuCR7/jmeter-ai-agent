"""Regression tests for approval ticket request-hash consistency when default arguments are omitted."""

import pytest

from app.models.db import init_db
from app.models.schemas import EnvironmentConfig, ProjectEnvironments, ProjectInfo
from app.services.confirmations import ConfirmationManager
from app.services.storage import store


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('tool_name', 'arguments'),
    [
        ('import_jmx', {'jmx_path': '/tmp/sample.jmx'}),
        ('generate_mcp_test_plan', {'mcp_url': 'https://staging.example.com/mcp'}),
    ],
)
async def test_consume_ticket_normalizes_default_project_id_for_env_fingerprint(tool_name, arguments):
    await init_db()
    orig_project = store.projects.get('default')
    try:
        store.projects['default'] = ProjectInfo(
            id='default',
            name='Default',
            environments=ProjectEnvironments(
                environments=[
                    EnvironmentConfig(
                        id='env-staging',
                        name='Staging',
                        kind='staging',
                        base_url='https://staging.example.com',
                    )
                ],
                active_id='env-staging',
            ),
        )
        manager = ConfirmationManager()
        ticket_id, _expires_at = await manager._create_ticket_with_expiry(
            tool_name=tool_name,
            arguments=arguments,
            details=None,
            reason='Needs approval',
            ttl_seconds=300,
        )
        decided = await manager.decide_ticket(ticket_id, approved=True)
        assert decided['status'] == 'approved'

        outcome = await manager._consume_ticket(
            ticket_id=ticket_id,
            tool_name=tool_name,
            arguments=arguments,
            details=None,
        )
        assert outcome.status == 'approved'
        assert outcome.via_ticket is True
    finally:
        if orig_project is None:
            store.projects.pop('default', None)
        else:
            store.projects['default'] = orig_project
