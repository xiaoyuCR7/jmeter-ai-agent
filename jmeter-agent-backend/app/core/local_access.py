"""The local access token: proof a caller is the user, not just something on this machine.

Loopback binding and the Origin check stop other hosts and other websites, but anything
that speaks HTTP locally has no Origin, and that includes a test plan's own HTTP samplers.
The browser gets the token once through a link and keeps it as an HttpOnly cookie;
other clients (MCP, scripts) send it as a Bearer token.

Run ``python -m app.core.local_access`` to print the link.
"""
import hmac
import ipaddress
import os
import secrets
import tempfile

from starlette.requests import HTTPConnection

from app.core.config import settings

COOKIE_NAME = 'jmeter_agent_access'
COOKIE_MAX_AGE = 400 * 24 * 3600  # the longest browsers keep a cookie
FRONTEND_DEV_URL = 'http://localhost:3000'


def token_path() -> str:
    return os.path.join(settings.BASE_DIR, '.local_access_token')


def get_token() -> str:
    path = token_path()
    try:
        with open(path, encoding='utf-8') as file:
            token = file.read().strip()
        if token:
            return token
    except FileNotFoundError:
        pass
    token = secrets.token_urlsafe(32)
    # Replaced atomically so a concurrent reader never sees a partial token.
    descriptor, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.local_access_')
    with os.fdopen(descriptor, 'w', encoding='utf-8') as file:
        file.write(token)
    os.replace(temporary, path)
    return token


def token_matches(candidate: str | None) -> bool:
    return bool(candidate) and hmac.compare_digest(candidate.encode(), get_token().encode())


def access_url(base: str = FRONTEND_DEV_URL) -> str:
    return f'{base}/#token={get_token()}'


def is_loopback_client(scope) -> bool:
    """The connection itself, unlike the bind setting or a Host header, cannot be misconfigured or forged."""
    client = scope.get('client')
    if not client:
        return True  # a Unix socket has no peer address
    try:
        address = ipaddress.ip_address(client[0])
    except ValueError:
        return False
    return (getattr(address, 'ipv4_mapped', None) or address).is_loopback


def _extract_bearer(connection: HTTPConnection) -> str | None:
    scheme, _, credentials = connection.headers.get('authorization', '').partition(' ')
    if scheme.lower() != 'bearer':
        return None
    token = credentials.strip()
    return token or None


def _matches_any(candidate: str | None, tokens: list[str]) -> bool:
    if not candidate:
        return False
    candidate_bytes = candidate.encode()
    return any(
        hmac.compare_digest(candidate_bytes, token.strip().encode())
        for token in tokens
        if isinstance(token, str) and token.strip()
    )


def _normalized_token_list(attr: str) -> list[str]:
    return [t.strip() for t in getattr(settings, attr, []) if isinstance(t, str) and t.strip()]


def _effective_approval_tokens() -> list[str]:
    explicit_approval = _normalized_token_list('APPROVAL_API_TOKENS')
    explicit_admin = _normalized_token_list('ADMIN_API_TOKENS')
    if explicit_approval or explicit_admin:
        # Legacy single-token fallback is disabled once either split token list is configured.
        return explicit_approval
    legacy = (getattr(settings, 'APPROVAL_API_TOKEN', '') or '').strip()
    return [legacy] if legacy else []


def _effective_admin_tokens() -> list[str]:
    explicit_admin = _normalized_token_list('ADMIN_API_TOKENS')
    if explicit_admin:
        return explicit_admin
    explicit_approval = _normalized_token_list('APPROVAL_API_TOKENS')
    if explicit_approval:
        # Explicit APPROVAL_API_TOKENS isolates approval from admin routes.
        return []
    legacy = (getattr(settings, 'APPROVAL_API_TOKEN', '') or '').strip()
    return [legacy] if legacy else []


def is_authorized(scope) -> bool:
    connection = HTTPConnection(scope)
    bearer = _extract_bearer(connection)
    if settings.DEPLOY_MODE == 'headless':
        allowed = list(settings.MCP_API_TOKENS) + _effective_approval_tokens() + _effective_admin_tokens()
        return _matches_any(bearer, allowed)
    return token_matches(connection.cookies.get(COOKIE_NAME)) or token_matches(bearer)


def is_mcp_authorized(scope) -> bool:
    """MCP execution check: approval-only tokens cannot invoke MCP tools."""
    connection = HTTPConnection(scope)
    bearer = _extract_bearer(connection)
    if settings.DEPLOY_MODE == 'headless':
        allowed = list(settings.MCP_API_TOKENS) + _effective_admin_tokens()
        return _matches_any(bearer, allowed)
    return token_matches(connection.cookies.get(COOKIE_NAME)) or token_matches(bearer)


def is_approval_authorized(scope) -> bool:
    """Privileged check for deciding approval tickets: regular MCP_API_TOKENS cannot self-approve."""
    connection = HTTPConnection(scope)
    bearer = _extract_bearer(connection)
    privileged = _effective_approval_tokens() + _effective_admin_tokens()
    if settings.DEPLOY_MODE == 'headless':
        return _matches_any(bearer, privileged)
    return (
        token_matches(connection.cookies.get(COOKIE_NAME))
        or token_matches(bearer)
        or _matches_any(bearer, privileged)
    )


def is_admin_authorized(scope) -> bool:
    """Admin check for non-MCP, non-approval privileged management routes in headless mode."""
    connection = HTTPConnection(scope)
    bearer = _extract_bearer(connection)
    admins = _effective_admin_tokens()
    if settings.DEPLOY_MODE == 'headless':
        return _matches_any(bearer, admins)
    return (
        token_matches(connection.cookies.get(COOKIE_NAME))
        or token_matches(bearer)
        or _matches_any(bearer, admins)
    )


if __name__ == '__main__':
    print(access_url())
