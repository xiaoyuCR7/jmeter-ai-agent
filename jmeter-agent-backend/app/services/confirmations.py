"""Short-lived UI confirmations (local mode) and SQLite-persisted policy approvals (headless/MCP).

Tools with a ``write`` or ``execute`` risk pass through here. In local mode without a policy file,
calls wait for an interactive UI decision. When a policy file or headless mode is active, calls are
evaluated deterministically via ``policy.yaml`` and non-auto-approved actions return a persisted
SQLite ``approval_tickets`` entry instead of blocking for 120 seconds.
"""
import asyncio
import contextvars
import copy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import time
import uuid

from sqlalchemy import select

from app.core.config import settings
from app.services.policy import load_policy

# Set by the ToolRegistry running the call: 'agent' (this app's agents) or 'mcp' (an outside client).
confirmation_source = contextvars.ContextVar('confirmation_source', default='agent')
# What the user saw and approved with the current call (its preview), for the handler: a plan's
# scripts listed there are approved by that one decision, not asked about a second time.
approved_details = contextvars.ContextVar('approved_details', default=None)


@dataclass(frozen=True)
class ConfirmationOutcome:
    status: str  # 'approved' | 'denied' | 'unanswered' | 'approval_required'
    ticket_id: str | None = None
    reason: str | None = None


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def compute_request_hash(tool_name: str, arguments: dict, details: dict | None = None) -> str:
    """Canonical SHA-256 fingerprint binding an approval ticket to exact arguments and scripts."""
    scripts = details.get('scripts') if isinstance(details, dict) else None
    payload = {
        'tool': tool_name,
        'arguments': arguments,
        'scripts': scripts,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'), default=str).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _project_of(arguments: dict) -> str | None:
    """The project a call acts on, so the user can tell which one is being asked about."""
    from app.services.storage import store
    project_id = arguments.get('project_id')
    jmx_path = arguments.get('jmx_path')
    if not project_id and isinstance(jmx_path, str):
        target = Path(jmx_path).resolve()
        project_id = next((plan.project_id for plan in store.test_plans.values()
                           if Path(plan.jmx_path).resolve() == target), None)
    project = store.get_project(project_id) if isinstance(project_id, str) else None
    return project.name if project else project_id


def _serialize_ticket(row) -> dict:
    return {
        'ticket_id': row.ticket_id,
        'tool_name': row.tool_name,
        'arguments': json.loads(row.arguments_json),
        'details': json.loads(row.details_json) if row.details_json else None,
        'source': row.source,
        'project': row.project,
        'status': row.status,
        'reason': row.reason,
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'expires_at': row.expires_at.isoformat() if row.expires_at else None,
        'decided_at': row.decided_at.isoformat() if row.decided_at else None,
    }


class ConfirmationManager:
    def __init__(self, timeout_seconds=120.0, max_pending=128):
        self.timeout_seconds = timeout_seconds
        self.max_pending = max_pending
        self._pending = {}

    async def request(self, tool_name: str, arguments: dict) -> bool:
        return await self.ask(tool_name, arguments) == 'approved'

    async def ask(self, tool_name: str, arguments: dict, details: dict | None = None) -> str:
        """'approved', 'denied', or 'unanswered' when no decision came in time.

        ``details`` is shown with the arguments: the values a change replaces, the scripts a plan runs.
        """
        if len(self._pending) >= self.max_pending:
            return 'unanswered'
        request_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = {
            'id': request_id, 'tool': tool_name, 'arguments': copy.deepcopy(arguments),
            'details': copy.deepcopy(details) if details else None,
            'source': confirmation_source.get(), 'project': _project_of(arguments),
            'expires_at': time.time() + self.timeout_seconds, 'future': future,
        }
        try:
            approved = await asyncio.wait_for(future, timeout=self.timeout_seconds)
            return 'approved' if approved else 'denied'
        except asyncio.TimeoutError:
            return 'unanswered'
        finally:
            self._pending.pop(request_id, None)

    async def ask_with_policy(
        self,
        tool_name: str,
        arguments: dict,
        details: dict | None = None,
        approval_ticket_id: str | None = None,
    ) -> ConfirmationOutcome:
        """Evaluate policy / persisted ticket first; fall back to local UI confirmation when in local mode."""
        if approval_ticket_id:
            return await self._consume_ticket(approval_ticket_id, tool_name, arguments, details)

        use_policy = settings.DEPLOY_MODE == 'headless' or bool(settings.POLICY_FILE.strip())
        if not use_policy:
            decision = await self.ask(tool_name, arguments, details)
            return ConfirmationOutcome(status=decision)

        evaluator = load_policy(settings.POLICY_FILE)
        policy_decision = evaluator.evaluate(tool_name, arguments, details)
        if policy_decision.action == 'auto_approve':
            return ConfirmationOutcome(status='approved', reason=policy_decision.reason)
        if policy_decision.action == 'deny':
            return ConfirmationOutcome(status='denied', reason=policy_decision.reason)

        ticket_id = await self._create_ticket(
            tool_name=tool_name,
            arguments=arguments,
            details=details,
            reason=policy_decision.reason,
            ttl_seconds=evaluator.ticket_ttl_seconds,
        )
        return ConfirmationOutcome(
            status='approval_required',
            ticket_id=ticket_id,
            reason=policy_decision.reason,
        )

    async def _create_ticket(
        self,
        *,
        tool_name: str,
        arguments: dict,
        details: dict | None,
        reason: str,
        ttl_seconds: int,
    ) -> str:
        from app.models.db import ApprovalTicketRow, get_session_factory
        now = _utc_now_naive()
        ticket_id = secrets.token_hex(16)
        row = ApprovalTicketRow(
            ticket_id=ticket_id,
            tool_name=tool_name,
            arguments_json=json.dumps(arguments, ensure_ascii=False, default=str),
            details_json=json.dumps(details, ensure_ascii=False, default=str) if details is not None else None,
            request_hash=compute_request_hash(tool_name, arguments, details),
            source=confirmation_source.get(),
            project=_project_of(arguments),
            status='pending',
            reason=reason,
            created_at=now,
            expires_at=now + timedelta(seconds=ttl_seconds),
        )
        async with get_session_factory()() as session:
            session.add(row)
            await session.commit()
        return ticket_id

    async def _consume_ticket(
        self,
        ticket_id: str,
        tool_name: str,
        arguments: dict,
        details: dict | None,
    ) -> ConfirmationOutcome:
        from app.models.db import ApprovalTicketRow, get_session_factory
        now = _utc_now_naive()
        expected_hash = compute_request_hash(tool_name, arguments, details)
        async with get_session_factory()() as session:
            row = await session.get(ApprovalTicketRow, ticket_id)
            if row is None:
                return ConfirmationOutcome(status='denied', ticket_id=ticket_id, reason='Approval ticket not found')
            if row.expires_at <= now:
                if row.status in ('pending', 'approved'):
                    row.status = 'expired'
                    await session.commit()
                return ConfirmationOutcome(status='denied', ticket_id=ticket_id, reason='Approval ticket has expired')
            if row.status != 'approved':
                return ConfirmationOutcome(
                    status='denied',
                    ticket_id=ticket_id,
                    reason=f"Approval ticket is not approved (current status: {row.status})",
                )
            if row.tool_name != tool_name or not hmac.compare_digest(row.request_hash, expected_hash):
                return ConfirmationOutcome(
                    status='denied',
                    ticket_id=ticket_id,
                    reason='Approval ticket does not match requested tool or arguments',
                )
            row.status = 'consumed'
            await session.commit()
        return ConfirmationOutcome(status='approved', ticket_id=ticket_id)

    async def list_tickets(self, status: str | None = 'pending') -> list[dict]:
        from app.models.db import ApprovalTicketRow, get_session_factory
        now = _utc_now_naive()
        async with get_session_factory()() as session:
            stmt = select(ApprovalTicketRow).order_by(ApprovalTicketRow.created_at.desc())
            if status:
                stmt = stmt.where(ApprovalTicketRow.status == status)
            rows = (await session.execute(stmt)).scalars().all()
            result = []
            for row in rows:
                if row.status == 'pending' and row.expires_at <= now:
                    row.status = 'expired'
                    continue
                result.append(_serialize_ticket(row))
            await session.commit()
            return result

    async def decide_ticket(self, ticket_id: str, approved: bool) -> dict:
        from app.models.db import ApprovalTicketRow, get_session_factory
        now = _utc_now_naive()
        async with get_session_factory()() as session:
            row = await session.get(ApprovalTicketRow, ticket_id)
            if row is None:
                raise KeyError('Approval ticket not found')
            if row.status != 'pending':
                raise KeyError(f'Approval ticket already finalized (status={row.status})')
            if row.expires_at <= now:
                row.status = 'expired'
                await session.commit()
                raise KeyError('Approval ticket has expired')
            row.status = 'approved' if approved else 'denied'
            row.decided_at = now
            await session.commit()
            return _serialize_ticket(row)

    def list_pending(self) -> list[dict]:
        return [copy.deepcopy({k: v for k, v in item.items() if k != 'future'})
                for item in self._pending.values()
                if not item['future'].done() and item['expires_at'] > time.time()]

    def decide(self, request_id: str, approved: bool) -> None:
        item = self._pending.get(request_id)
        if item is None or item['future'].done() or item['expires_at'] <= time.time():
            raise KeyError('Confirmation expired or already consumed')
        item['future'].set_result(approved)


confirmations = ConfirmationManager()
