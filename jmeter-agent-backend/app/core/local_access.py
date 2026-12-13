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


_TOKEN_CACHE: tuple[str, int, int, str] | None = None


def clear_token_cache() -> None:
    global _TOKEN_CACHE
    _TOKEN_CACHE = None


def get_token() -> str:
    global _TOKEN_CACHE
    path = token_path()
    missing = False
    try:
        st = os.stat(path)
        cached = _TOKEN_CACHE
        if cached is not None and cached[0] == path and cached[1] == st.st_mtime_ns and cached[2] == st.st_size:
            return cached[3]
        with open(path, encoding='utf-8') as file:
            token = file.read().strip()
        if token:
            _TOKEN_CACHE = (path, st.st_mtime_ns, st.st_size, token)
            return token
    except FileNotFoundError:
        _TOKEN_CACHE = None
        missing = True
    token = secrets.token_urlsafe(32)
    # Write to a private temp file first so a concurrent reader never sees a partial token.
    descriptor, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.local_access_')
    replaced = False
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as file:
            file.write(token)
        if missing:
            try:
                os.link(temporary, path)
            except FileExistsError:
                try:
                    with open(path, encoding='utf-8') as existing_file:
                        existing = existing_file.read().strip()
                    if existing:
                        _TOKEN_CACHE = None
                        return existing
                except FileNotFoundError:
                    pass
                os.replace(temporary, path)
                replaced = True
            except OSError:
                os.replace(temporary, path)
                replaced = True
        else:
            os.replace(temporary, path)
            replaced = True
    finally:
        if not replaced:
            try:
                os.remove(temporary)
            except OSError:
                pass
    # Leave generation branch uncached so a concurrent writer's file metadata is never paired with our token.
    _TOKEN_CACHE = None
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


_INTERNAL_PROBE_NETS = (
    ipaddress.ip_network('10.0.0.0/8'),
    ipaddress.ip_network('172.16.0.0/12'),
    ipaddress.ip_network('192.168.0.0/16'),
    ipaddress.ip_network('100.64.0.0/10'),
    ipaddress.ip_network('169.254.0.0/16'),
    ipaddress.ip_network('fc00::/7'),
    ipaddress.ip_network('fe80::/10'),
)


def is_private_or_loopback_client(scope) -> bool:
    """Return True for loopback, RFC1918/CGNAT/ULA, or link-local peers (e.g., K8s kubelet / AWS ALB)."""
    client = scope.get('client')
    if not client:
        return True
    try:
        address = ipaddress.ip_address(client[0])
    except ValueError:
        return False
    addr = getattr(address, 'ipv4_mapped', None) or address
    if addr.is_loopback:
        return True
    return any(addr in net for net in _INTERNAL_PROBE_NETS)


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


def _legacy_approval_token() -> str:
    return (getattr(settings, 'APPROVAL_API_TOKEN', '') or '').strip()


def _effective_approval_tokens() -> list[str]:
    """Tokens that may decide an approval ticket.

    ``APPROVAL_API_TOKENS`` replaces the legacy single value. Setting ``ADMIN_API_TOKENS``
    does not drop that single value: ``.env.example`` recommends ``APPROVAL_API_TOKEN``
    for decisions and treats the admin list as a separate optional tier. The legacy value
    never becomes an admin token once either explicit list is set (see ``_effective_admin_tokens``).
    """
    explicit_approval = _normalized_token_list('APPROVAL_API_TOKENS')
    if explicit_approval:
        return explicit_approval
    legacy = _legacy_approval_token()
    return [legacy] if legacy else []


def _effective_admin_tokens() -> list[str]:
    explicit_admin = _normalized_token_list('ADMIN_API_TOKENS')
    if explicit_admin:
        return explicit_admin
    explicit_approval = _normalized_token_list('APPROVAL_API_TOKENS')
    if explicit_approval:
        # Explicit APPROVAL_API_TOKENS isolates approval from admin routes.
        return []
    legacy = _legacy_approval_token()
    return [legacy] if legacy else []


def ignored_legacy_approval_reason(scope) -> str | None:
    """Why a presented legacy approval token cannot authenticate, or None.

    The single ``APPROVAL_API_TOKEN`` is ignored only after ``APPROVAL_API_TOKENS`` is non-empty.
    Callers that still send the old value otherwise see a generic 401 and cannot tell which
    variable to fix.
    """
    if not _normalized_token_list('APPROVAL_API_TOKENS'):
        return None
    legacy = _legacy_approval_token()
    bearer = _extract_bearer(HTTPConnection(scope))
    if not legacy or not bearer or not hmac.compare_digest(bearer.encode(), legacy.encode()):
        return None
    return (
        'APPROVAL_API_TOKEN is ignored because APPROVAL_API_TOKENS is set. '
        'Decide approvals with a bearer token from APPROVAL_API_TOKENS. '
        'ADMIN_API_TOKENS can also decide approvals; MCP_API_TOKENS cannot.'
    )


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
