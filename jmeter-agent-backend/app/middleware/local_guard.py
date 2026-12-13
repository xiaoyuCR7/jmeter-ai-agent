"""Local-mode request guards: loopback peer, trusted Host, same-site Origin and the access token.

There is no login. These checks keep other machines, other websites open in the same
browser (cross-site requests, DNS rebinding) and local programs without the access
token, such as a test plan's HTTP samplers, from driving the local API.
"""
import posixpath
import re
from urllib.parse import urlsplit

from starlette.datastructures import MutableHeaders
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse

from app.core import local_access
from app.core.config import settings

SESSION_PATH = '/api/v1/session'
_PROTECTED = re.compile(r'/(api|ws|reports)(/|$)')
_HEADLESS_MCP_PATH = re.compile(r'^/api/v1/mcp(/|$)')
_HEADLESS_READONLY_APPROVAL_PATHS = {'/api/v1/approvals', '/api/v1/confirmations'}
_HEADLESS_APPROVAL_PATH = re.compile(r'^/api/v1/(?:approvals|confirmations)(/|$)')
_HEADLESS_READONLY_PR_COMMENT_PATH = re.compile(r'^/api/v1/executions/[^/]+/pr-comment/?$')
_HEADLESS_READONLY_GOALS_PATH = re.compile(r'^/api/v1/goals(?:/[^/]+(?:/runs)?)?/?$')
_HEADLESS_READONLY_CONSOLE_PATH = re.compile(r'^/api/v1/console/(?:overview|executions/[^/]+|experiences)/?$')
_HEADLESS_READONLY_MEMORY_PATH = re.compile(r'^/api/v1/(?:executions/[^/]+/memory|memory/overview)/?$')
# Management routes an MCP execution token must not grow into. The detail names the admin
# variable and the deploy-time model preset so a 403 is actionable.
_HEADLESS_ADMIN_MODEL_OR_ANALYSIS = re.compile(
    r'^/api/v1/(?:ai/model-configs(?:/|$)|executions/[^/]+/(?:analysis|questions)(?:/|$))'
)
_ADMIN_MODEL_OR_ANALYSIS_DETAIL = (
    'Privileged admin token required. MCP_API_TOKENS cannot add models or trigger stored-report '
    'analysis and follow-up questions. Use ADMIN_API_TOKENS for POST /api/v1/ai/model-configs, '
    'POST /api/v1/executions/{id}/analysis and POST /api/v1/executions/{id}/questions/stream. '
    'To let MCP tools such as extract_performance_requirements run without an admin token, preset '
    'a model with AI_MODEL_ID, AI_MODEL and AI_MODEL_API_KEY (or AI_MODEL_API_KEY_ENV) — see .env.example. '
    'MCP clients can still analyse a run with get_execution_evidence and verify_report_claims.'
)
_LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '::1'}
# The rendered dashboard: metrics and labels only, reached by run ID. Its sandbox gives it an opaque
# origin, so the browser leaves the same-site cookie off the page's own scripts and styles.
_REPORT_DASHBOARD = re.compile(r'/reports/[^/]+/html(/|$)')
_REPORT_FONT = re.compile(r'/html/.*\.(woff2?|ttf|eot)$')
REPORT_POLICY = 'sandbox allow-scripts allow-popups allow-downloads'


def _is_report_dashboard_path(path: str) -> bool:
    """Return True only for canonical /reports/<run_id>/html paths with no traversal segments."""
    if not path.startswith('/') or '\\' in path or '..' in path.split('/'):
        return False
    normalized = posixpath.normpath(path)
    return bool(_REPORT_DASHBOARD.match(normalized))


def _route_path(scope) -> str:
    """Return route-relative path after stripping any ASGI root_path prefix."""
    path = scope.get('path', '')
    root_path = (scope.get('root_path') or '').rstrip('/')
    if root_path and (path == root_path or path.startswith(root_path + '/')):
        return path[len(root_path):] or '/'
    return path


async def _deny(scope, receive, send, status, detail, code=None, headers=None):
    if scope['type'] == 'websocket':
        return await send({'type': 'websocket.close', 'code': 1008})
    body = {'detail': detail, **({'code': code} if code else {})}
    return await JSONResponse(body, status_code=status, headers=headers)(scope, receive, send)


class TrustedHostMiddleware:
    """Explicit hosts, including IPv6; WS denial uses a WS frame, not HTTP ASGI events."""
    def __init__(self, app, allowed_hosts):
        if not allowed_hosts or any('*' in host for host in allowed_hosts):
            raise ValueError('ALLOWED_HOSTS must list explicit trusted hostnames')
        self.app = app
        self.allowed_hosts = {host.lower() for host in allowed_hosts}

    async def __call__(self, scope, receive, send):
        if scope['type'] in ('http', 'websocket'):
            is_loopback = local_access.is_loopback_client(scope)
            if settings.DEPLOY_MODE == 'local' and not is_loopback:
                return await _deny(scope, receive, send, 403, 'Only this machine may connect')
            is_health_probe = (
                scope['type'] == 'http'
                and scope.get('method', 'GET') in ('GET', 'HEAD')
                and _route_path(scope) == '/health'
            )
            # In headless deployments behind K8s kubelet or AWS ALB, internal/private /health probes send pod/node IPs as Host.
            if is_health_probe and settings.DEPLOY_MODE == 'headless' and local_access.is_private_or_loopback_client(scope):
                return await self.app(scope, receive, send)
            raw_hosts = [v.decode('latin-1') for k, v in scope.get('headers', []) if k.lower() == b'host']
            is_loopback_health = is_health_probe and is_loopback
            allowed = (self.allowed_hosts | _LOOPBACK_HOSTS) if is_loopback_health else self.allowed_hosts
            try:
                raw_host = raw_hosts[0] if len(raw_hosts) == 1 else None
                if not raw_host or any(ch <= ' ' or ch == '\x7f' for ch in raw_host):
                    valid = False
                else:
                    parsed = urlsplit('//' + raw_host)
                    valid = parsed.hostname in allowed and not (
                        parsed.username is not None or parsed.password is not None
                        or parsed.path or parsed.query or parsed.fragment)
                    parsed.port  # Reject malformed ports as well.
            except ValueError:
                valid = False
            if not valid:
                return await _deny(scope, receive, send, 400, 'Invalid host header')
        return await self.app(scope, receive, send)


class OriginGuardMiddleware:
    """Reject state-changing requests and WebSocket handshakes from foreign origins."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] in ('http', 'websocket'):
            connection = HTTPConnection(scope)
            origin = connection.headers.get('origin')
            method = scope.get('method', 'GET')
            base_scheme = {'ws': 'http', 'wss': 'https'}.get(connection.base_url.scheme, connection.base_url.scheme)
            allowed_same_origins = {f"{base_scheme}://{connection.base_url.netloc}"} if connection.base_url.netloc else set()
            raw_xfp = (connection.headers.get('x-forwarded-proto') or '').split(',')[0].strip().lower()
            if raw_xfp in ('http', 'https') and connection.base_url.netloc:
                allowed_same_origins.add(f"{raw_xfp}://{connection.base_url.netloc}")
            check = method not in ('GET', 'HEAD', 'OPTIONS') or scope['type'] == 'websocket' \
                or _route_path(scope).startswith('/api/v1/mcp/')
            if check and origin and origin not in allowed_same_origins and origin not in settings.CORS_ORIGINS:
                return await _deny(scope, receive, send, 403, 'Origin not allowed')
        return await self.app(scope, receive, send)


class LocalAccessMiddleware:
    """Require the access token for the API, live updates and stored reports; the UI shell stays public."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] in ('http', 'websocket'):
            path = _route_path(scope)
            is_local = settings.DEPLOY_MODE == 'local'
            exempt = is_local and (path == SESSION_PATH or _is_report_dashboard_path(path))
            if _PROTECTED.match(path) and not exempt:
                if not local_access.is_authorized(scope):
                    if is_local:
                        return await _deny(scope, receive, send, 401, 'Local access token required',
                                           code='local_access_required')
                    ignored = local_access.ignored_legacy_approval_reason(scope)
                    if ignored:
                        return await _deny(
                            scope, receive, send, 401, ignored,
                            code='legacy_approval_token_ignored',
                            headers={'WWW-Authenticate': 'Bearer'},
                        )
                    return await _deny(
                        scope, receive, send, 401, 'Bearer token required',
                        code='bearer_token_required',
                        headers={'WWW-Authenticate': 'Bearer'},
                    )
                if not is_local:
                    is_mcp_route = bool(_HEADLESS_MCP_PATH.match(path))
                    is_http_get = scope.get('type') == 'http' and scope.get('method', 'GET') == 'GET'
                    is_readonly_approval_list = (
                        is_http_get and path.rstrip('/') in _HEADLESS_READONLY_APPROVAL_PATHS
                    )
                    is_readonly_pr_comment = (
                        is_http_get and bool(_HEADLESS_READONLY_PR_COMMENT_PATH.match(path))
                    )
                    is_readonly_goals = (
                        is_http_get and bool(_HEADLESS_READONLY_GOALS_PATH.match(path))
                    )
                    is_readonly_console = (
                        is_http_get and bool(_HEADLESS_READONLY_CONSOLE_PATH.match(path))
                    )
                    is_readonly_memory = (
                        is_http_get and bool(_HEADLESS_READONLY_MEMORY_PATH.match(path))
                    )
                    if is_mcp_route:
                        if not local_access.is_mcp_authorized(scope):
                            return await _deny(
                                scope, receive, send, 403,
                                'MCP token required for MCP endpoints',
                                code='privileged_token_required',
                            )
                    elif not (is_readonly_approval_list or is_readonly_pr_comment or is_readonly_goals or is_readonly_console or is_readonly_memory):
                        is_approval_route = bool(_HEADLESS_APPROVAL_PATH.match(path))
                        if is_approval_route:
                            if not local_access.is_approval_authorized(scope):
                                return await _deny(
                                    scope, receive, send, 403,
                                    'Privileged approval token required for approval endpoints',
                                    code='privileged_token_required',
                                )
                        elif not local_access.is_admin_authorized(scope):
                            detail = (
                                _ADMIN_MODEL_OR_ANALYSIS_DETAIL
                                if _HEADLESS_ADMIN_MODEL_OR_ANALYSIS.match(path)
                                else 'Privileged admin token required for management endpoints'
                            )
                            return await _deny(
                                scope, receive, send, 403,
                                detail,
                                code='privileged_token_required',
                            )
        return await self.app(scope, receive, send)


class ReportSandboxMiddleware:
    """Serve stored reports as untrusted content: they share the app's origin but hold test data."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or not _route_path(scope).startswith('/reports/'):
            return await self.app(scope, receive, send)

        async def send_sandboxed(message):
            if message['type'] == 'http.response.start':
                headers = MutableHeaders(scope=message)
                headers['Content-Security-Policy'] = REPORT_POLICY
                headers['X-Content-Type-Options'] = 'nosniff'
                if _REPORT_FONT.search(scope['path']):
                    headers['Access-Control-Allow-Origin'] = '*'  # fonts need CORS, and a sandboxed page has no origin
            await send(message)
        return await self.app(scope, receive, send_sandboxed)
