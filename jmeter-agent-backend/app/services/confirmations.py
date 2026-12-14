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
import inspect
import hmac
import json
import os
from pathlib import Path
import secrets
import time
import uuid

from sqlalchemy import delete, select, update

from app.core.config import settings
from app.services.policy import load_policy, resolve_active_environment_fingerprint, resolve_jmx_path

# Set by the ToolRegistry running the call: 'agent' (this app's agents) or 'mcp' (an outside client).
confirmation_source = contextvars.ContextVar('confirmation_source', default='agent')
# What the user saw and approved with the current call (its preview), for the handler: a plan's
# scripts listed there are approved by that one decision, not asked about a second time.
approved_details = contextvars.ContextVar('approved_details', default=None)


class TicketNotFoundError(KeyError):
    """Raised when an approval ticket ID does not exist."""


class TicketStateError(KeyError):
    """Raised when an approval ticket is expired or already decided/consumed."""


@dataclass(frozen=True)
class ConfirmationOutcome:
    status: str  # 'approved' | 'denied' | 'unanswered' | 'approval_required'
    ticket_id: str | None = None
    reason: str | None = None
    via_ticket: bool = False
    plan_sha256: str | None = None
    allow_scripts_without_approval: bool = False
    env_fingerprint: dict | None = None
    expires_at: str | None = None


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def resolve_plan_sha256(arguments: dict, details: dict | None = None) -> str | None:
    """Compute the current on-disk SHA-256 digest of a referenced .jmx file to prevent TOCTOU tampering."""
    resolved_path, _ = resolve_jmx_path(arguments, details)
    if resolved_path and os.path.isfile(resolved_path):
        try:
            digest = hashlib.sha256()
            with open(resolved_path, 'rb') as fh:
                while chunk := fh.read(65536):
                    digest.update(chunk)
            return digest.hexdigest()
        except OSError:
            pass
    if isinstance(details, dict) and isinstance(details.get('plan_sha256'), str):
        return details['plan_sha256']
    return None


_UNSET = object()
_BUILTIN_TOOLS_CACHE: dict | None = None


def _get_builtin_tool(tool_name: str):
    global _BUILTIN_TOOLS_CACHE
    if _BUILTIN_TOOLS_CACHE is None:
        try:
            from app.services.ai.agent.tools import get_all_builtin_tools
            _BUILTIN_TOOLS_CACHE = {t.name: t for t in get_all_builtin_tools()}
        except Exception:
            return None
    return _BUILTIN_TOOLS_CACHE.get(tool_name)


def normalize_arguments_for_hash(tool_name: str, arguments: dict) -> dict:
    """Normalize tool arguments by stripping approval_ticket_id and filling signature/schema defaults."""
    if not isinstance(arguments, dict):
        return arguments
    normalized = {k: v for k, v in arguments.items() if k != 'approval_ticket_id'}
    tool = _get_builtin_tool(tool_name)
    if tool is None:
        return normalized
    numeric_fields: set[str] = set()
    try:
        sig = inspect.signature(tool.handler)
        for param_name, param in sig.parameters.items():
            if param_name == 'approval_ticket_id':
                continue
            if isinstance(param.default, (int, float)) and not isinstance(param.default, bool):
                numeric_fields.add(param_name)
            if param_name not in normalized and param.default is not inspect.Parameter.empty:
                normalized[param_name] = copy.deepcopy(param.default)
    except (TypeError, ValueError):
        pass
    props = (tool.parameters or {}).get('properties') if isinstance(tool.parameters, dict) else None
    if isinstance(props, dict):
        for prop_name, prop_schema in props.items():
            if prop_name == 'approval_ticket_id':
                continue
            if isinstance(prop_schema, dict):
                schema_type = prop_schema.get('type')
                if schema_type in ('number', 'integer') or (
                    isinstance(schema_type, list) and any(t in ('number', 'integer') for t in schema_type)
                ):
                    numeric_fields.add(prop_name)
                if prop_name not in normalized and 'default' in prop_schema:
                    normalized[prop_name] = copy.deepcopy(prop_schema['default'])
    for field_name in numeric_fields:
        val = normalized.get(field_name)
        if not isinstance(val, bool) and isinstance(val, float) and val.is_integer():
            normalized[field_name] = int(val)
    return normalized


def compute_request_hash(
    tool_name: str,
    arguments: dict,
    details: dict | None = None,
    *,
    plan_sha256: str | None = None,
    env_fingerprint: dict | None | object = _UNSET,
) -> str:
    """Canonical SHA-256 fingerprint binding an approval ticket to exact arguments, scripts, and JMX bytes."""
    normalized_args = normalize_arguments_for_hash(tool_name, arguments)
    scripts = None
    if isinstance(details, dict):
        scripts = details.get('runs_scripts_on_this_machine') or details.get('scripts')
    if plan_sha256 is None:
        plan_sha256 = resolve_plan_sha256(normalized_args, details)
    if env_fingerprint is _UNSET:
        env_fingerprint = resolve_active_environment_fingerprint(normalized_args, details, tool_name=tool_name)
    payload = {
        'tool': tool_name,
        'arguments': normalized_args,
        'scripts': scripts,
        'plan_sha256': plan_sha256,
        'environment': env_fingerprint,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'), default=str).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _project_of(arguments: dict, tool_name: str | None = None) -> str | None:
    """The project a call acts on, so the user can tell which one is being asked about."""
    from app.services.storage import store
    project_id = arguments.get('project_id')
    resolved_path, plan = resolve_jmx_path(arguments)
    if (not isinstance(project_id, str) or not project_id.strip()) and plan is not None:
        project_id = plan.project_id
    if (not isinstance(project_id, str) or not project_id.strip()) and resolved_path:
        try:
            rel = Path(resolved_path).resolve().relative_to(Path(settings.TEST_PLANS_DIR).resolve())
            if len(rel.parts) >= 2 and rel.parts[0] in store.projects:
                project_id = rel.parts[0]
        except ValueError:
            pass
    if (not isinstance(project_id, str) or not project_id.strip()) and tool_name in (
        'run_llm_benchmark',
        'run_mcp_benchmark',
        'execute_test',
        'execute_distributed',
    ):
        project_id = 'default'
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


def _redact_callback_url(url: str) -> str:
    """Keep only scheme and host[:port] so tokenized callback URLs are never persisted in tickets."""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit((url or '').strip())
    except ValueError:
        return '<redacted>'
    if not parts.scheme or not parts.hostname:
        return '<redacted>'
    host = f'[{parts.hostname}]' if ':' in parts.hostname else parts.hostname
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f'{host}:{port}' if port is not None else host
    return f'{parts.scheme}://{netloc}'


_SENSITIVE_KEY_TOKENS = (
    'api_key', 'apikey', 'token', 'secret', 'password', 'authorization', 'cookie', 'x-api-key', 'x_api_key',
)
_SAFE_KEY_NAMES = frozenset({'api_key_env', 'max_tokens'})


def _redact_url_credentials(url: str) -> str:
    """Keep scheme://host[:port]/path and strip userinfo, query string, and fragment."""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit((url or '').strip())
    except ValueError:
        return '<redacted>'
    if not parts.scheme or not parts.hostname:
        return '<redacted>'
    host = f'[{parts.hostname}]' if ':' in parts.hostname else parts.hostname
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f'{host}:{port}' if port is not None else host
    path = parts.path or '/'
    return f'{parts.scheme}://{netloc}{path}'


def _is_sensitive_key(key: str) -> bool:
    low = (key or '').strip().lower()
    if low in _SAFE_KEY_NAMES or low.endswith('_env'):
        return False
    return any(tok in low for tok in _SENSITIVE_KEY_TOKENS)


def _redact_value(value):
    if isinstance(value, dict):
        return _redact_dict(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


def _redact_dict(mapping: dict) -> dict:
    sanitized = {}
    for key, val in mapping.items():
        key_str = str(key)
        low = key_str.lower()
        if low == 'callback_url' and isinstance(val, str) and val.strip():
            sanitized[key] = _redact_callback_url(val)
        elif low in ('target_url', 'base_url', 'url') and isinstance(val, str) and val.strip():
            sanitized[key] = _redact_url_credentials(val)
        elif _is_sensitive_key(key_str):
            sanitized[key] = '<redacted>' if val not in (None, '') else val
        elif low in ('headers', 'custom_headers') and isinstance(val, dict):
            sanitized[key] = {
                h_key: ('<redacted>' if h_val not in (None, '') else h_val)
                for h_key, h_val in val.items()
            }
        else:
            sanitized[key] = _redact_value(val)
    return sanitized


def _redact_arguments_for_storage(arguments: dict) -> dict:
    """Return a copy of tool arguments with callback_url and all sensitive keys/headers redacted."""
    if not isinstance(arguments, dict):
        return arguments
    return _redact_dict(arguments)


def _header_is_sensitive(name: str) -> bool:
    """Header names that carry credentials, including hyphenated forms such as Api-Key."""
    if _is_sensitive_key(name):
        return True
    normalized = str(name).replace('-', '_')
    return normalized != str(name) and _is_sensitive_key(normalized)


def _header_value_is_credential(value) -> bool:
    if not isinstance(value, str):
        return False
    lowered = value.lstrip().lower()
    return lowered.startswith('bearer ') or lowered.startswith('basic ')


# `key` is a credential name on its own. It is not a substring match: `keyword` stays visible.
_QUERY_EXACT_CREDENTIALS = frozenset({'key'})
_PATH_TOKEN_CHARS = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._~+-')


def _query_name_is_secret(name: str) -> bool:
    stripped = str(name).strip().lower()
    return stripped in _QUERY_EXACT_CREDENTIALS or _is_sensitive_key(stripped)


def _preview_query(query: str) -> str:
    """Keep selectors. A bare name and the same name with an empty value stay different.

    ``parse_qsl`` collapses ``checkout`` and ``checkout=`` into one empty value, so this splits
    on ``&`` and keeps the ``=`` only when the original piece had one.
    """
    from urllib.parse import quote, unquote_plus
    pieces = []
    for part in query.split('&'):
        if part == '':
            pieces.append('')
            continue
        if '=' in part:
            raw_key, raw_val = part.split('=', 1)
            name = unquote_plus(raw_key)
            value = unquote_plus(raw_val)
            shown = '<redacted>' if value != '' and _query_name_is_secret(name) else quote(value, safe='')
            pieces.append(f'{quote(name, safe="")}={shown}')
        else:
            pieces.append(quote(unquote_plus(part), safe=''))
    return '&'.join(pieces)


def _path_segment_is_credential(segment: str) -> bool:
    """Long or mixed letter/digit tokens, such as a Slack webhook secret. Words like ``pager`` stay."""
    if not segment or segment in {'.', '..'}:
        return False
    if any(char not in _PATH_TOKEN_CHARS for char in segment):
        return False
    if len(segment) >= 16:
        return True
    return len(segment) >= 8 and any(char.isalpha() for char in segment) and any(char.isdigit() for char in segment)


def _preview_callback_path(path: str) -> str:
    """Keep readable path segments. Replace a credential segment with a short hash so two secrets differ."""
    from urllib.parse import unquote
    shown = []
    for segment in path.split('/'):
        decoded = unquote(segment)
        if segment and _path_segment_is_credential(decoded):
            digest = hashlib.sha256(decoded.encode('utf-8')).hexdigest()[:8]
            shown.append(f'<redacted:{digest}>')
        else:
            shown.append(segment)
    return '/'.join(shown)


def _preview_http_url(url: str, *, callback: bool) -> str:
    """scheme://host[:port] plus a path and non-secret query. Userinfo and fragments stay hidden."""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit((url or '').strip())
    except ValueError:
        return '<redacted>'
    if not parts.scheme or not parts.hostname:
        return '<redacted>'
    host = f'[{parts.hostname}]' if ':' in parts.hostname else parts.hostname
    try:
        port = parts.port
    except ValueError:
        return '<redacted>'
    netloc = f'{host}:{port}' if port is not None else host
    path = _preview_callback_path(parts.path) if callback else parts.path
    preview = f'{parts.scheme}://{netloc}{path}'
    if parts.query:
        preview = f'{preview}?{_preview_query(parts.query)}'
    return preview


def _preview_url(url: str) -> str:
    return _preview_http_url(url, callback=False)


def _preview_callback_url(url: str) -> str:
    return _preview_http_url(url, callback=True)


def _redact_for_preview(value):
    """What the local approval dialog may show.

    Persisted tickets keep ``_redact_arguments_for_storage`` (callback origin only, every header
    value, no query). The dialog still has to tell two requests apart, so non-secret selectors stay:
    URL paths and query keys, readable callback paths, and header values that are not credentials.
    A callback path segment that looks like a token is replaced by a short hash of that segment.
    """
    if isinstance(value, dict):
        return _redact_dict_for_preview(value)
    if isinstance(value, list):
        return [_redact_for_preview(item) for item in value]
    return value


def _redact_dict_for_preview(mapping: dict) -> dict:
    sanitized = {}
    for key, val in mapping.items():
        key_str = str(key)
        low = key_str.lower()
        if low == 'callback_url' and isinstance(val, str) and val.strip():
            sanitized[key] = _preview_callback_url(val)
        elif low in ('target_url', 'base_url', 'url') and isinstance(val, str) and val.strip():
            sanitized[key] = _preview_url(val)
        elif _is_sensitive_key(key_str):
            sanitized[key] = '<redacted>' if val not in (None, '') else val
        elif low in ('headers', 'custom_headers') and isinstance(val, dict):
            shown = {}
            for h_key, h_val in val.items():
                if h_val not in (None, '') and (_header_is_sensitive(str(h_key)) or _header_value_is_credential(h_val)):
                    shown[h_key] = '<redacted>'
                else:
                    shown[h_key] = h_val
            sanitized[key] = shown
        else:
            sanitized[key] = _redact_for_preview(val)
    return sanitized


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
            'id': request_id, 'tool': tool_name, 'arguments': _redact_for_preview(arguments),
            'details': _redact_for_preview(details) if details else None,
            'source': confirmation_source.get(), 'project': _project_of(arguments, tool_name),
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
            env_fp = resolve_active_environment_fingerprint(arguments, details, tool_name=tool_name)
            decision = await self.ask(tool_name, arguments, details)
            return ConfirmationOutcome(
                status=decision,
                env_fingerprint=env_fp if decision == 'approved' else None,
            )

        def _eval_policy():
            ev = load_policy(settings.POLICY_FILE)
            return ev, ev.evaluate(tool_name, arguments, details)

        evaluator, policy_decision = await asyncio.to_thread(_eval_policy)
        if policy_decision.action == 'auto_approve':
            allow_scripts = not evaluator.require_script_approval
            env_fp = resolve_active_environment_fingerprint(arguments, details, tool_name=tool_name)
            plan_sha256 = (
                await asyncio.to_thread(resolve_plan_sha256, arguments, details)
                if allow_scripts else None
            )
            return ConfirmationOutcome(
                status='approved',
                reason=policy_decision.reason,
                via_ticket=False,
                plan_sha256=plan_sha256,
                allow_scripts_without_approval=allow_scripts,
                env_fingerprint=env_fp,
            )
        if policy_decision.action == 'deny':
            return ConfirmationOutcome(status='denied', reason=policy_decision.reason)

        ticket_id, expires_at = await self._create_ticket_with_expiry(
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
            expires_at=expires_at,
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
        ticket_id, _ = await self._create_ticket_with_expiry(
            tool_name=tool_name,
            arguments=arguments,
            details=details,
            reason=reason,
            ttl_seconds=ttl_seconds,
        )
        return ticket_id

    async def _create_ticket_with_expiry(
        self,
        *,
        tool_name: str,
        arguments: dict,
        details: dict | None,
        reason: str,
        ttl_seconds: int,
    ) -> tuple[str, str | None]:
        from app.models.db import ApprovalTicketRow, get_session_factory
        now = _utc_now_naive()
        ticket_id = secrets.token_hex(16)
        redacted_details = _redact_value(details) if details is not None else None
        plan_sha256 = await asyncio.to_thread(resolve_plan_sha256, arguments, details)
        row = ApprovalTicketRow(
            ticket_id=ticket_id,
            tool_name=tool_name,
            arguments_json=json.dumps(_redact_arguments_for_storage(arguments), ensure_ascii=False, default=str),
            details_json=json.dumps(redacted_details, ensure_ascii=False, default=str) if redacted_details is not None else None,
            request_hash=compute_request_hash(tool_name, arguments, details, plan_sha256=plan_sha256),
            source=confirmation_source.get(),
            project=_project_of(arguments, tool_name),
            status='pending',
            reason=reason,
            created_at=now,
            expires_at=now + timedelta(seconds=ttl_seconds),
        )
        async with get_session_factory()() as session:
            session.add(row)
            await session.commit()
            serialized = _serialize_ticket(row)
        try:
            from app.services import notifications
            notifications.notify_approval_event('approval.required', serialized)
        except Exception:
            pass
        return ticket_id, serialized.get('expires_at')

    async def _consume_ticket(
        self,
        ticket_id: str,
        tool_name: str,
        arguments: dict,
        details: dict | None,
    ) -> ConfirmationOutcome:
        from app.models.db import ApprovalTicketRow, get_session_factory
        if settings.DEPLOY_MODE == 'headless' or bool(settings.POLICY_FILE.strip()):
            def _eval_ticket_policy():
                ev = load_policy(settings.POLICY_FILE)
                return ev.evaluate(tool_name, arguments, details)

            policy_decision = await asyncio.to_thread(_eval_ticket_policy)
            if policy_decision.action == 'deny':
                return ConfirmationOutcome(
                    status='denied',
                    ticket_id=ticket_id,
                    reason=policy_decision.reason,
                )
        now = _utc_now_naive()
        normalized_args = normalize_arguments_for_hash(tool_name, arguments)
        plan_sha256 = await asyncio.to_thread(resolve_plan_sha256, normalized_args, details)
        env_fp = resolve_active_environment_fingerprint(normalized_args, details, tool_name=tool_name)
        expected_hash = compute_request_hash(
            tool_name, arguments, details, plan_sha256=plan_sha256, env_fingerprint=env_fp
        )

        async with get_session_factory()() as session:
            # Atomic conditional UPDATE prevents concurrent double-spend/replay races.
            stmt = (
                update(ApprovalTicketRow)
                .where(
                    ApprovalTicketRow.ticket_id == ticket_id,
                    ApprovalTicketRow.status == 'approved',
                    ApprovalTicketRow.tool_name == tool_name,
                    ApprovalTicketRow.request_hash == expected_hash,
                    ApprovalTicketRow.expires_at > now,
                )
                .values(status='consumed')
            )
            result = await session.execute(stmt)
            await session.commit()
            if result.rowcount == 1:
                return ConfirmationOutcome(
                    status='approved',
                    ticket_id=ticket_id,
                    via_ticket=True,
                    plan_sha256=plan_sha256,
                    env_fingerprint=env_fp,
                )

            row = await session.get(ApprovalTicketRow, ticket_id)
            if row is None:
                return ConfirmationOutcome(status='denied', ticket_id=ticket_id, reason='Approval ticket not found')
            if row.expires_at <= now:
                if row.status in ('pending', 'approved'):
                    await session.execute(
                        update(ApprovalTicketRow)
                        .where(
                            ApprovalTicketRow.ticket_id == ticket_id,
                            ApprovalTicketRow.status.in_(('pending', 'approved')),
                        )
                        .values(status='expired')
                    )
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
                    reason='Approval ticket does not match requested tool, arguments, or JMX content',
                )
            return ConfirmationOutcome(
                status='denied',
                ticket_id=ticket_id,
                reason='Approval ticket was already consumed by a concurrent request',
            )

    async def list_tickets(
        self,
        status: str | None = 'pending',
        *,
        limit: int | None = 50,
        offset: int = 0,
    ) -> list[dict]:
        from app.models.db import ApprovalTicketRow, get_session_factory
        now = _utc_now_naive()
        safe_offset = max(0, min(int(offset or 0), 1_000_000))
        async with get_session_factory()() as session:
            # Expire stale pending AND approved tickets past expires_at before querying.
            await session.execute(
                update(ApprovalTicketRow)
                .where(
                    ApprovalTicketRow.status.in_(('pending', 'approved')),
                    ApprovalTicketRow.expires_at <= now,
                )
                .values(status='expired')
            )
            await session.commit()

            stmt = (
                select(ApprovalTicketRow)
                .order_by(ApprovalTicketRow.created_at.desc())
                .offset(safe_offset)
            )
            if limit is not None:
                stmt = stmt.limit(max(1, min(int(limit), 200)))
            if status:
                stmt = stmt.where(ApprovalTicketRow.status == status)
            rows = (await session.execute(stmt)).scalars().all()
            return [_serialize_ticket(row) for row in rows]

    async def get_ticket(self, ticket_id: str) -> dict | None:
        """Fetch a single approval ticket by ID, reconciling expiration if needed."""
        if not ticket_id or not ticket_id.strip():
            return None
        from app.models.db import ApprovalTicketRow, get_session_factory
        clean_id = ticket_id.strip()
        now = _utc_now_naive()
        async with get_session_factory()() as session:
            row = await session.get(ApprovalTicketRow, clean_id)
            if row is None:
                return None
            if row.status in ("pending", "approved") and row.expires_at <= now:
                await session.execute(
                    update(ApprovalTicketRow)
                    .where(
                        ApprovalTicketRow.ticket_id == clean_id,
                        ApprovalTicketRow.status.in_(("pending", "approved")),
                        ApprovalTicketRow.expires_at <= now,
                    )
                    .values(status="expired")
                )
                await session.commit()
                await session.refresh(row)
            return _serialize_ticket(row)

    async def cleanup_expired_tickets(self, *, older_than_days: int = 30) -> int:
        """Delete terminal/expired approval tickets older than ``older_than_days``."""
        from app.models.db import ApprovalTicketRow, get_session_factory
        now = _utc_now_naive()
        cutoff = now - timedelta(days=max(1, int(older_than_days)))
        async with get_session_factory()() as session:
            await session.execute(
                update(ApprovalTicketRow)
                .where(
                    ApprovalTicketRow.status.in_(('pending', 'approved')),
                    ApprovalTicketRow.expires_at <= now,
                )
                .values(status='expired')
            )
            res = await session.execute(
                delete(ApprovalTicketRow).where(
                    ApprovalTicketRow.status.in_(('expired', 'denied', 'consumed')),
                    ApprovalTicketRow.expires_at <= cutoff,
                )
            )
            await session.commit()
            return int(res.rowcount or 0)

    async def decide_ticket(self, ticket_id: str, approved: bool) -> dict:
        from app.models.db import ApprovalTicketRow, get_session_factory
        now = _utc_now_naive()
        new_status = 'approved' if approved else 'denied'
        async with get_session_factory()() as session:
            stmt = (
                update(ApprovalTicketRow)
                .where(
                    ApprovalTicketRow.ticket_id == ticket_id,
                    ApprovalTicketRow.status == 'pending',
                    ApprovalTicketRow.expires_at > now,
                )
                .values(status=new_status, decided_at=now)
            )
            result = await session.execute(stmt)
            await session.commit()
            if result.rowcount == 1:
                row = await session.get(ApprovalTicketRow, ticket_id)
                serialized = _serialize_ticket(row)
                try:
                    from app.services import notifications
                    notifications.notify_approval_event('approval.decided', serialized)
                except Exception:
                    pass
                return serialized

            row = await session.get(ApprovalTicketRow, ticket_id)
            if row is None:
                raise TicketNotFoundError('Approval ticket not found')
            if row.expires_at <= now:
                if row.status in ('pending', 'approved'):
                    await session.execute(
                        update(ApprovalTicketRow)
                        .where(
                            ApprovalTicketRow.ticket_id == ticket_id,
                            ApprovalTicketRow.status.in_(('pending', 'approved')),
                        )
                        .values(status='expired')
                    )
                    await session.commit()
                raise TicketStateError('Approval ticket has expired')
            raise TicketStateError(f'Approval ticket already finalized (status={row.status})')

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
