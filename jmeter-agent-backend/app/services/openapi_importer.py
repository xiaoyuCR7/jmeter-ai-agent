"""OpenAPI/Swagger auto-import — parse spec → create project + test plans.

Supports local references, scalar parameters and JSON or form object examples/defaults.
YAML dates and other scalars with a JSON form are converted. A missing example becomes a
placeholder for a simple scalar, or that endpoint is skipped; credentials are never invented.
Authentication credentials and unsupported serialization require manual setup.
"""

import base64
import copy
import ipaddress
import json
import logging
import re
import asyncio
import math
import os
import socket
import zlib
from datetime import date, datetime, time
from typing import Optional
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urljoin, quote

import httpx
from app.core.config import settings
from app.core.text import tr
from app.services.http_safety import (
    _build_pinned_transport,
    _ip_is_blocked,
    resolve_validated_env_proxy,
)

logger = logging.getLogger(__name__)
MAX_SPEC_BYTES = 5 * 1024 * 1024
SPEC_FETCH_TIMEOUT_SECONDS = 30
MAX_SPEC_REDIRECTS = 5
MAX_SPEC_NODES = 50000
MAX_SPEC_DEPTH = 64
MAX_SPEC_GZIP_MEMBERS = 64
MAX_SYNTHESIZED_STRING_LEN = 1024
MAX_SYNTHESIZED_ARRAY_ITEMS = 16
MAX_SYNTHESIZED_ENDPOINT_BYTES = 65536
MAX_SYNTHESIZED_IMPORT_BYTES = 512 * 1024
_KEEP = object()
_MISSING = object()
# Whole words only, so "tokenizer" is not treated as a secret and "accessToken" is.
_SECRET_WORDS = {
    'password', 'passwd', 'secret', 'token', 'apikey', 'authorization',
    'credential', 'credentials', 'privatekey', 'accesstoken', 'refreshtoken',
    'idtoken', 'clientsecret',
}


@dataclass
class ParsedEndpoint:
    name: str
    method: str
    path: str
    description: str = ""
    parameters: list = field(default_factory=list)
    request_body: Optional[dict] = None
    responses: dict = field(default_factory=dict)
    security: list = field(default_factory=list)
    tags: list = field(default_factory=list)


@dataclass
class ParsedSpec:
    title: str
    version: str = ""
    description: str = ""
    base_url: str = ""
    endpoints: list[ParsedEndpoint] = field(default_factory=list)
    security_schemes: dict = field(default_factory=dict)
    auth_type: str = ""  # "bearer" | "basic" | "apikey" | "oauth2" | "none"


@dataclass
class ImportResult:
    success: bool
    project_id: str = ""
    project_name: str = ""
    endpoints_found: int = 0
    endpoints_built: int = 0
    auth_detected: str = ""
    jmx_paths: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: Optional[str] = None

    def model_dump(self) -> dict:
        return {
            "success": self.success,
            "project_id": self.project_id,
            "project_name": self.project_name,
            "endpoints_found": self.endpoints_found,
            "endpoints_built": self.endpoints_built,
            "auth_detected": self.auth_detected,
            "jmx_paths": self.jmx_paths,
            "warnings": self.warnings,
            "error": self.error,
        }


class OpenAPIImporter:
    """Parse OpenAPI/Swagger specs and auto-generate project + test plans."""

    @staticmethod
    def _jsonify(value):
        """A JSON value for a YAML scalar that is not already JSON, or ``_KEEP``.

        ``safe_load`` turns an unquoted timestamp into ``datetime`` and a ``!!binary`` into
        ``bytes``. Those have a direct JSON form; arbitrary objects do not.
        """
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, time):
            return value.isoformat()
        if isinstance(value, (bytes, bytearray, memoryview)):
            return base64.b64encode(bytes(value)).decode('ascii')
        if isinstance(value, (set, frozenset, tuple)):
            return list(value)
        return _KEEP

    @staticmethod
    def _check_document_budget(document):
        """Bound traversal of JSON/YAML trees, including cyclic/shared aliases.

        YAML scalars with a JSON form are replaced in the tree. Cycles, size and values
        with no JSON form still fail the spec.
        """
        pending = [(document, 0, False, None, None)]
        active = set()
        nodes = size = 0
        while pending:
            value, depth, leaving, parent, slot = pending.pop()
            if leaving:
                active.remove(id(value))
                continue
            replacement = OpenAPIImporter._jsonify(value)
            if replacement is not _KEEP:
                if parent is None:
                    raise ValueError('Spec contains unsupported non-JSON values')
                parent[slot] = replacement
                value = replacement
            nodes += 1
            if nodes > MAX_SPEC_NODES or depth > MAX_SPEC_DEPTH:
                raise ValueError('Spec structure exceeds node/depth budget')
            if isinstance(value, (dict, list)):
                if id(value) in active:
                    raise ValueError('Spec contains cyclic aliases')
                if len(value) > MAX_SPEC_NODES:
                    raise ValueError('Spec structure exceeds node budget')
                if isinstance(value, dict):
                    for key in list(value):
                        renamed = OpenAPIImporter._jsonify(key)
                        if renamed is _KEEP:
                            continue
                        if not isinstance(renamed, str) or (renamed in value and renamed != key):
                            raise ValueError('Spec contains unsupported non-JSON values')
                        value[renamed] = value.pop(key)
                active.add(id(value))
                pending.append((value, depth, True, None, None))
                if isinstance(value, dict):
                    pending.extend((child, depth + 1, False, value, key) for key, child in value.items())
                    pending.extend((key, depth + 1, False, None, None) for key in value)
                else:
                    pending.extend((child, depth + 1, False, value, index) for index, child in enumerate(value))
            elif isinstance(value, str):
                if len(value) > MAX_SPEC_BYTES:
                    raise ValueError('Spec exceeds text size limit')
                size += len(value.encode('utf-8'))
                if size > MAX_SPEC_BYTES:
                    raise ValueError('Spec exceeds text size limit')
            elif value is not None and not isinstance(value, (bool, int, float)):
                raise ValueError('Spec contains unsupported non-JSON values')
            elif isinstance(value, float) and not math.isfinite(value):
                raise ValueError('Spec contains non-finite numbers')

    @staticmethod
    def _object(value, label):
        if not isinstance(value, dict):
            raise ValueError(f'{label} must be an object')
        return value

    @staticmethod
    def _spec_url(url: str) -> httpx.URL:
        parsed = httpx.URL(url)
        if parsed.scheme not in ('http', 'https') or not parsed.host or parsed.userinfo:
            raise ValueError('Spec URL must use HTTP(S), a host, and no embedded credentials')
        host = parsed.host.strip().lower().rstrip('.')
        try:
            literal_ip = ipaddress.ip_address(host)
        except ValueError:
            literal_ip = None
        if literal_ip is not None and _ip_is_blocked(literal_ip, allow_private=True):
            raise ValueError('Spec URL targets a blocked cloud metadata IP address')
        return parsed

    @staticmethod
    def _ascii_host(parsed: httpx.URL) -> str:
        raw = (parsed.raw_host or b'').decode('ascii', errors='strict').strip().lower()
        return raw or parsed.host.strip().lower()

    @staticmethod
    def _resolve_spec_ips(parsed: httpx.URL, *, allow_proxy_resolution: bool = False) -> tuple[str, ...]:
        host = OpenAPIImporter._ascii_host(parsed)
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        try:
            addrinfos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as error:
            if allow_proxy_resolution and resolve_validated_env_proxy(str(parsed)) is not None:
                return ()
            raise ValueError('Spec host could not be resolved') from error
        if not addrinfos:
            if allow_proxy_resolution and resolve_validated_env_proxy(str(parsed)) is not None:
                return ()
            raise ValueError('Spec host resolved to no addresses')
        pinned: list[str] = []
        seen: set[str] = set()
        for _fam, _st, _proto, _canon, sockaddr in addrinfos:
            ip_str = sockaddr[0]
            try:
                ip_obj = ipaddress.ip_address(ip_str)
            except ValueError as error:
                raise ValueError('Spec host resolved to an invalid IP address') from error
            if _ip_is_blocked(ip_obj, allow_private=True):
                raise ValueError('Spec host resolved to a blocked cloud metadata IP address')
            if ip_str not in seen:
                seen.add(ip_str)
                pinned.append(ip_str)
        return tuple(pinned)

    @staticmethod
    def _decode_spec_body(raw: bytes, encoding: str) -> bytes:
        """Decode bounded wire data without an unbounded HTTP content decoder."""
        if encoding in ('', 'identity'):
            return raw
        result = bytearray()
        members = 0
        while True:
            members += 1
            if members > MAX_SPEC_GZIP_MEMBERS:
                raise ValueError('Spec exceeds compressed member limit')
            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS if encoding == 'gzip' else zlib.MAX_WBITS)
            allowance = MAX_SPEC_BYTES - len(result) + 1  # Never pass zero (unlimited) to zlib.
            try:
                try:
                    decoded = decoder.decompress(raw, allowance)
                except zlib.error:
                    if encoding != 'deflate':
                        raise
                    # Preserve HTTP servers that emit raw rather than zlib-wrapped deflate.
                    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                    decoded = decoder.decompress(raw, allowance)
            except zlib.error as error:
                raise ValueError('Invalid compressed spec body') from error
            if len(result) + len(decoded) > MAX_SPEC_BYTES:
                raise ValueError('Spec exceeds decoded size limit')
            result.extend(decoded)
            if not decoder.eof:
                raise ValueError('Truncated compressed spec body')
            raw = decoder.unused_data
            if encoding == 'gzip':
                raw = raw.lstrip(b'\x00')  # Gzip allows padding between/after members.
            if not raw:
                return bytes(result)
            if encoding != 'gzip':
                raise ValueError('Unexpected data after compressed spec body')

    async def _fetch_spec(self, url: str) -> tuple[str, str]:
        current = self._spec_url(url)
        origin = (current.scheme, current.host, current.port)
        proxy = await asyncio.to_thread(resolve_validated_env_proxy, str(current))
        pinned_ips = await asyncio.to_thread(
            self._resolve_spec_ips,
            current,
            allow_proxy_resolution=proxy is not None,
        )
        transport = _build_pinned_transport(
            self._ascii_host(current),
            pinned_ips,
            fail_closed=True,
            proxy=proxy,
        )
        async with httpx.AsyncClient(
            timeout=SPEC_FETCH_TIMEOUT_SECONDS,
            follow_redirects=False,
            transport=transport,
            trust_env=False,
        ) as client:
            for redirects in range(MAX_SPEC_REDIRECTS + 1):
                async with client.stream('GET', current, headers={'Accept-Encoding': 'gzip, deflate, identity'}) as response:
                    if response.is_redirect:
                        if redirects == MAX_SPEC_REDIRECTS or not response.headers.get('location'):
                            raise ValueError('Spec redirect limit reached or Location missing')
                        target = self._spec_url(str(current.join(response.headers['location'])))
                        if (target.scheme, target.host, target.port) != origin:
                            raise ValueError('Cross-origin spec redirect blocked; review and supply the final URL explicitly')
                        current = target
                        continue
                    response.raise_for_status()
                    length = response.headers.get('content-length')
                    if length is not None:
                        try:
                            declared_length = int(length.strip())
                        except ValueError:
                            declared_length = None
                        if declared_length is not None and declared_length > MAX_SPEC_BYTES:
                            raise ValueError('Spec exceeds download size limit')
                    encoding = response.headers.get('content-encoding', '').strip().lower()
                    if encoding not in ('', 'identity', 'gzip', 'deflate'):
                        raise ValueError('Unsupported spec Content-Encoding; use identity, gzip or deflate')
                    body = bytearray()
                    async for chunk in response.aiter_raw(chunk_size=65536):
                        if len(body) + len(chunk) > MAX_SPEC_BYTES:
                            raise ValueError('Spec exceeds download size limit')
                        body.extend(chunk)
                    decoded = await asyncio.to_thread(self._decode_spec_body, bytes(body), encoding)
                    charset = response.charset_encoding or 'utf-8'
                    try:
                        text = decoded.decode(charset)
                    except LookupError as error:
                        raise ValueError(f'Unsupported spec character encoding: {charset}') from error
                    except UnicodeDecodeError as error:
                        raise ValueError(f'Spec body could not be decoded as {charset}') from error
                    return text, str(current)
        raise ValueError('Spec redirect limit reached')

    async def import_from_url(self, url: str) -> ImportResult:
        """Fetch an OpenAPI spec from a URL and import it."""
        try:
            body, final_url = await asyncio.wait_for(self._fetch_spec(url), timeout=SPEC_FETCH_TIMEOUT_SECONDS)
        except ValueError as e:
            return ImportResult(success=False, error=f"Failed to fetch spec: {e}")
        except Exception as e:
            # HTTP errors include full URLs, which can contain query credentials.
            return ImportResult(success=False, error=f"Failed to fetch spec: {type(e).__name__}")

        # Parse YAML if needed
        if url.endswith(".yaml") or url.endswith(".yml") or not body.strip().startswith("{"):
            try:
                import yaml
                spec = await asyncio.to_thread(yaml.safe_load, body)
            except Exception:
                # Try JSON anyway
                try:
                    spec = await asyncio.to_thread(json.loads, body)
                except Exception:
                    return ImportResult(success=False, error="Cannot parse spec as JSON or YAML. Install pyyaml for YAML support.")
        else:
            try:
                spec = await asyncio.to_thread(json.loads, body)
            except (ValueError, RecursionError):
                return ImportResult(success=False, error="Invalid JSON in spec")

        return await self.import_from_dict(spec, final_url)

    async def import_from_dict(self, spec: dict, source_url: str = "") -> ImportResult:
        """Parse an OpenAPI spec dict and create a project with a checked baseline plan.

        Nothing runs: the caller starts a run when it wants one, through the usual approvals.
        """
        try:
            parsed = await asyncio.to_thread(self._parse_spec, spec, source_url)
        except (ValueError, TypeError, KeyError) as exc:
            return ImportResult(success=False, error=f"Cannot import spec: {exc}")

        if not parsed.endpoints:
            return ImportResult(
                success=False, error="No endpoints found in the spec",
            )

        # Create project
        import uuid
        project_id = str(uuid.uuid4())[:8]

        from app.services.storage import store
        from app.models.schemas import ProjectInfo, ProjectEnvironment
        from datetime import datetime

        from app.services.execution_lifecycle import default_environments
        environment = ProjectEnvironment(base_url=parsed.base_url)
        project = ProjectInfo(
            id=project_id,
            name=parsed.title,
            description=parsed.description or f"Imported from {source_url}",
            environment=environment,
            environments=default_environments(environment),
            created_at=datetime.now(),
        )

        # Generate test plans
        from app.services.jmeter.jmx_generator import JMXGenerator
        from app.models.schemas import TestConfig

        generator = JMXGenerator()
        jmx_paths = []
        warnings = []
        project_created = False
        plan_id = None

        # Generate baseline JMX. One endpoint that cannot be built does not discard the rest.
        try:
            eps = []
            import_budget = [0]
            from pydantic import ValidationError
            for ep in parsed.endpoints:
                try:
                    eps.append(self._api_endpoint(ep, parsed, warnings, import_budget=import_budget))
                except ValidationError:
                    warnings.append(tr(
                        f"已跳过 {ep.method} {ep.path}：生成的请求未通过校验",
                        f"Skipped {ep.method} {ep.path}: generated request failed validation"))
                except (ValueError, TypeError, KeyError, AttributeError) as error:
                    warnings.append(tr(
                        f"已跳过 {ep.method} {ep.path}：{error}",
                        f"Skipped {ep.method} {ep.path}: {error}"))
            if not eps:
                raise ValueError('no endpoint could be built; ' + '; '.join(warnings))
            # A first import is a connectivity pass: one user, one loop. A timed open loop
            # against a public API trips rate limits before it proves the requests work.
            config = TestConfig(test_type="baseline", concurrent_users=1, ramp_up_seconds=0,
                                duration_seconds=0, iterations=1, think_time_ms=0)
            jmx = generator.generate_basic_jmx(eps, config, parsed.base_url, f"{parsed.title} Baseline")
            # The same checks a plan written by the model passes, before anything is created.
            from app.services.jmeter import jmx_lint
            # An auth token is left for the user to supply (a warning says so); anything else must be right.
            failures, issues = await asyncio.to_thread(jmx_lint.check, jmx, ('undefined_variable',))
            if failures:
                raise ValueError("the generated plan did not pass its checks: " + jmx_lint.describe(failures))
            warnings.extend(issue['message'] for issue in issues if issue['severity'] == 'warning')
            from app.services.db_store import db_store
            from app.services.execution_lifecycle import execution_lifecycle
            await db_store.create_project({
                "id": project_id, "name": project.name, "description": project.description,
                "base_url": parsed.base_url, "environment_data": project.environment.model_dump(),
                "environments_data": project.environments.model_dump(context={'reveal_secrets': True}),
                "created_at": project.created_at})
            project_created = True
            plan_id = uuid.uuid4().hex
            store.set_project(project_id, project)
            jmx_path = generator.save_jmx(jmx, name=f"{parsed.title} Baseline", project_id=project_id,
                                          plan_id=plan_id)
            await execution_lifecycle.register_path(jmx_path, project_id=project_id,
                name=f"{parsed.title} Baseline", test_config=config, endpoints_count=len(eps))
            jmx_paths.append(jmx_path)
        except Exception as e:
            cleanup_errors = []
            if project_created:
                expected_path = (os.path.join(settings.TEST_PLANS_DIR, project_id, f'{plan_id}.jmx')
                                 if plan_id else None)
                if expected_path:
                    try:
                        if os.path.isfile(expected_path):
                            os.remove(expected_path)
                        project_dir = os.path.dirname(expected_path)
                        if os.path.isdir(project_dir) and not os.listdir(project_dir):
                            os.rmdir(project_dir)
                    except OSError:
                        cleanup_errors.append('generated JMX file')
                try:
                    if plan_id:
                        store.delete_test_plan(plan_id)
                    store.delete_project(project_id)
                    await db_store.delete_project(project_id)
                except Exception:
                    cleanup_errors.append('project registration')
            if cleanup_errors:
                warnings.append('Import rollback incomplete: ' + ', '.join(cleanup_errors))
            return ImportResult(success=False, project_id=project_id, project_name=parsed.title,
                endpoints_found=len(parsed.endpoints), auth_detected=parsed.auth_type,
                warnings=warnings, error=f"Baseline import failed: {e}")

        return ImportResult(
            success=True,
            project_id=project_id,
            project_name=parsed.title,
            endpoints_found=len(parsed.endpoints),
            endpoints_built=len(eps),
            auth_detected=parsed.auth_type,
            jmx_paths=jmx_paths,
            warnings=warnings,
        )

    def _parse_spec(self, spec: dict, source_url: str) -> ParsedSpec:
        """Parse an OpenAPI 3.x or Swagger 2.x spec into a ParsedSpec."""
        self._check_document_budget(spec)
        ref_budget = [MAX_SPEC_NODES]
        if not isinstance(spec, dict) or not (str(spec.get("openapi", "")).startswith("3.") or spec.get("swagger") == "2.0"):
            raise ValueError("Expected an OpenAPI 3.x or Swagger 2.0 object")
        # OpenAPI 3.x
        info = self._object(spec.get("info", {}), 'info')
        raw_title = info.get("title")
        title = str(raw_title).strip() if raw_title is not None and str(raw_title).strip() else "Imported API"
        raw_version = info.get("version")
        version = str(raw_version) if raw_version is not None else ""
        raw_description = info.get("description")
        description = str(raw_description) if raw_description is not None else ""

        # Determine base URL
        base_url = ""
        servers = spec.get("servers", [])
        if not isinstance(servers, list):
            raise ValueError('servers must be an array')
        for server in servers:
            self._object(server, 'server')
        if servers and servers[0].get("url"):
            raw_server_url = servers[0]["url"]
            if not isinstance(raw_server_url, str):
                raise ValueError('server url must be a string')
            base_url = raw_server_url
            for name, definition in self._object(servers[0].get("variables", {}), 'server variables').items():
                self._object(definition, 'server variable')
                if "default" not in definition:
                    raise ValueError(f"Server variable {name} needs a default")
                base_url = base_url.replace("{" + name + "}", str(definition["default"]))
            base_url = urljoin(source_url, base_url)

        if spec.get("swagger") == "2.0" and spec.get("host"):
            scheme = (spec.get("schemes") or [urlsplit(source_url).scheme or "https"])[0]
            base_url = f"{scheme}://{spec['host']}{spec.get('basePath') or ''}"

        if source_url and not base_url:
            # Extract from source URL
            from urllib.parse import urlparse
            parsed_url = urlparse(source_url)
            base_url = f"{parsed_url.scheme}://{parsed_url.netloc}"
            if spec.get("swagger") == "2.0":
                base_url += spec.get("basePath") or ""

        # Security schemes
        security_schemes = {}
        components = self._object(spec.get("components", {}), 'components')
        sec_schemes = components.get("securitySchemes", {})
        # Also Swagger 2.x
        if not sec_schemes:
            sec_schemes = spec.get("securityDefinitions", {})

        auth_type = "none"
        for name, scheme in self._object(sec_schemes, 'securitySchemes').items():
            scheme = self._object(self._resolve_refs(scheme, spec, budget=ref_budget), 'security scheme')
            stype = scheme.get("type", "")
            if not isinstance(stype, str):
                raise ValueError('Security scheme type must be a string')
            stype = stype.lower()
            if stype == "http":
                stype = scheme.get("scheme", "")
                if not isinstance(stype, str):
                    raise ValueError('HTTP security scheme must be a string')
                stype = stype.lower()
            if "bearer" in stype or "jwt" in stype:
                auth_type = "bearer"
            elif "basic" in stype:
                auth_type = "basic"
            elif "apikey" in stype:
                auth_type = "apikey"
            elif "oauth" in stype:
                auth_type = "oauth2"
            security_schemes[name] = scheme

        # Parse paths
        endpoints = []
        paths = self._object(spec.get("paths", {}), 'paths')

        for path, methods in paths.items():
            if isinstance(path, str) and path.startswith("x-"):
                continue
            if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
                raise ValueError(f"OpenAPI path must start with a single '/': {path!r}")
            methods = self._resolve_refs(methods, spec, budget=ref_budget)
            if not isinstance(methods, dict):
                continue
            for method in ("get", "post", "put", "delete", "patch", "options", "head"):
                operation = methods.get(method)
                if operation is None:
                    continue
                self._object(operation, 'operation')
                if operation.get("servers") or methods.get("servers"):
                    raise ValueError(f"{method.upper()} {path}: per-operation/path server overrides are unsupported")
                parameters = {}
                for owner in (methods, operation):
                    declarations = owner.get('parameters', [])
                    if not isinstance(declarations, list):
                        raise ValueError('parameters must be an array')
                    for parameter in declarations:
                        self._object(parameter, 'parameter')
                        parameters[(parameter.get('in'), parameter.get('name'))] = parameter
                request_body = operation.get("requestBody")
                body_parameters = [p for p in parameters.values() if p.get("in") == "body"]
                if body_parameters:
                    media = (operation.get("consumes") or spec.get("consumes") or ["application/json"])[0]
                    request_body = {"content": {media: {"schema": body_parameters[0].get("schema", {})}}}
                op_security = operation.get("security")
                ep = ParsedEndpoint(
                    name=operation.get("summary") or f"{method.upper()} {path}",
                    method=method.upper(),
                    path=path,
                    description=operation.get("description") or "",
                    parameters=list(parameters.values()),
                    request_body=request_body,
                    responses=operation.get("responses") or {},
                    security=op_security if op_security is not None else (spec.get("security") or []),
                    tags=operation.get("tags") or [],
                )
                endpoints.append(ep)

        return ParsedSpec(
            title=title,
            version=version,
            description=description,
            base_url=base_url,
            endpoints=endpoints,
            security_schemes=security_schemes,
            auth_type=auth_type,
        )

    def _resolve_refs(self, node, document, stack=(), *, budget=None, depth=0):
        if budget is None:
            budget = [MAX_SPEC_NODES]
        budget[0] -= 1
        if budget[0] < 0 or depth > MAX_SPEC_DEPTH:
            raise ValueError('Expanded $ref exceeds node/depth budget')
        if len(stack) > 32:
            raise ValueError("$ref nesting exceeds 32 levels")
        if isinstance(node, list):
            return [self._resolve_refs(value, document, stack, budget=budget, depth=depth + 1) for value in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            reference = node["$ref"]
            if not isinstance(reference, str) or not reference.startswith("#/"):
                raise ValueError(f"External $ref is not supported; inline it first: {reference}")
            if reference in stack:
                raise ValueError(f"Cyclic $ref needs an explicit finite example: {reference}")
            target = document
            try:
                for component in reference[2:].split("/"):
                    target = target[component.replace("~1", "/").replace("~0", "~")]
            except (KeyError, TypeError) as exc:
                raise ValueError(f"Unresolved $ref: {reference}") from exc
            return self._resolve_refs(target, document, stack + (reference,), budget=budget, depth=depth + 1)
        return {key: self._resolve_refs(value, document, stack, budget=budget, depth=depth + 1)
                for key, value in node.items()}

    @staticmethod
    def _secret_name(name):
        if not isinstance(name, str) or not name:
            return False
        spaced = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', name)
        words = re.findall(r'[a-z0-9]+', spaced.lower())
        compact = ''.join(words)
        if compact in _SECRET_WORDS or any(word in _SECRET_WORDS for word in words):
            return True
        return 'api' in words and 'key' in words

    @staticmethod
    def _consume_synthesis_budget(budget, amount: int):
        if budget is None:
            return
        endpoint_used, import_used = budget
        next_endpoint_used = endpoint_used[0] + amount
        if next_endpoint_used > MAX_SYNTHESIZED_ENDPOINT_BYTES:
            raise ValueError('synthesized placeholder data exceeds endpoint size budget')
        if import_used is not None and import_used[0] + next_endpoint_used > MAX_SYNTHESIZED_IMPORT_BYTES:
            raise ValueError('synthesized placeholder data exceeds import size budget')
        endpoint_used[0] = next_endpoint_used

    @staticmethod
    def _bounded_number(schema, *, integer):
        def is_finite_number(val):
            if isinstance(val, bool):
                return False
            if isinstance(val, int):
                return True
            if isinstance(val, float):
                return math.isfinite(val)
            return False

        def numeric(key):
            value = schema.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            if not is_finite_number(value):
                raise ValueError(f'{key} must be finite')
            return value

        minimum, maximum = numeric('minimum'), numeric('maximum')
        ex_min, ex_max = schema.get('exclusiveMinimum'), schema.get('exclusiveMaximum')

        low, low_exclusive = minimum, False
        if ex_min is True and minimum is not None:
            low_exclusive = True
        elif not isinstance(ex_min, bool) and isinstance(ex_min, (int, float)):
            if not is_finite_number(ex_min):
                raise ValueError('exclusiveMinimum must be finite')
            if low is None or ex_min > low or (ex_min == low and not low_exclusive):
                low, low_exclusive = ex_min, True

        high, high_exclusive = maximum, False
        if ex_max is True and maximum is not None:
            high_exclusive = True
        elif not isinstance(ex_max, bool) and isinstance(ex_max, (int, float)):
            if not is_finite_number(ex_max):
                raise ValueError('exclusiveMaximum must be finite')
            if high is None or ex_max < high or (ex_max == high and not high_exclusive):
                high, high_exclusive = ex_max, True

        try:
            if integer:
                if low is None:
                    lo_int = None
                elif isinstance(low, int):
                    lo_int = low + 1 if low_exclusive else low
                else:
                    lo_int = math.floor(low) + 1 if low_exclusive else math.ceil(low)
                if high is None:
                    hi_int = None
                elif isinstance(high, int):
                    hi_int = high - 1 if high_exclusive else high
                else:
                    hi_int = math.ceil(high) - 1 if high_exclusive else math.floor(high)
                if lo_int is not None and hi_int is not None and lo_int > hi_int:
                    raise ValueError('numeric bounds cannot be satisfied')
                if lo_int is not None:
                    value = lo_int
                elif hi_int is not None:
                    value = min(1, hi_int)
                else:
                    value = 1
            else:
                if low is not None and high is not None:
                    if low > high or (low == high and (low_exclusive or high_exclusive)):
                        raise ValueError('numeric bounds cannot be satisfied')
                    value = (low + high) / 2.0 if (low_exclusive or high_exclusive) else float(low)
                elif low is not None:
                    value = float(low) + 1.0 if low_exclusive else float(low)
                elif high is not None:
                    if high_exclusive:
                        value = 1.0 if 1.0 < high else float(high) - 1.0
                    else:
                        value = 1.0 if 1.0 <= high else float(high)
                else:
                    value = 1.0
        except (OverflowError, TypeError) as exc:
            raise ValueError('numeric bounds cannot be satisfied') from exc

        if not is_finite_number(value):
            raise ValueError('numeric bounds cannot be satisfied')
        if low is not None and (value <= low if low_exclusive else value < low):
            raise ValueError('numeric bounds cannot be satisfied')
        if high is not None and (value >= high if high_exclusive else value > high):
            raise ValueError('numeric bounds cannot be satisfied')
        return int(value) if integer else value

    def _scalar_placeholder(self, schema, name, *, budget=None):
        """A stand-in for a scalar the spec does not exemplify. Secrets stay unresolved."""
        if not isinstance(schema, dict):
            raise ValueError('Provide an example/default for the parameter or request body')
        if schema.get('format') == 'password' or self._secret_name(name):
            label = name or 'value'
            raise ValueError(tr(
                f'{label} 没有 example 或 default，未编造凭据',
                f'{label} has no example/default; a credential was not invented'))
        kind = schema.get('type')
        if isinstance(kind, list):
            kind = next((item for item in kind if item != 'null'), None)
        fmt = schema.get('format') if isinstance(schema.get('format'), str) else ''
        if kind == 'boolean':
            self._consume_synthesis_budget(budget, 8)
            return False
        if kind == 'integer':
            self._consume_synthesis_budget(budget, 16)
            return self._bounded_number(schema, integer=True)
        if kind == 'number':
            self._consume_synthesis_budget(budget, 16)
            return self._bounded_number(schema, integer=False)
        if kind != 'string' and not (kind is None and fmt):
            raise ValueError('Provide an example/default for the parameter or request body')
        samples = {
            'date': '2020-01-01', 'date-time': '2020-01-01T00:00:00Z',
            'email': 'user@example.com', 'uuid': '00000000-0000-4000-8000-000000000001',
            'uri': 'https://example.com', 'url': 'https://example.com',
            'uri-reference': 'https://example.com', 'hostname': 'example.com',
            'ipv4': '192.0.2.1', 'ipv6': '2001:db8::1', 'byte': 'c2FtcGxl',
        }
        if fmt == 'binary':
            raise ValueError('Provide an example/default for the parameter or request body')
        value = samples.get(fmt, 'sample')
        raw_min = schema.get('minLength')
        raw_max = schema.get('maxLength')
        minimum = raw_min if isinstance(raw_min, int) and not isinstance(raw_min, bool) else 0
        maximum = raw_max if isinstance(raw_max, int) and not isinstance(raw_max, bool) else None
        if minimum < 0 or (maximum is not None and maximum < 0):
            raise ValueError('invalid string length bounds')
        if maximum is not None and minimum > maximum:
            raise ValueError('string length bounds cannot be satisfied')
        if minimum > MAX_SYNTHESIZED_STRING_LEN:
            raise ValueError(f'minLength {minimum} exceeds placeholder size budget ({MAX_SYNTHESIZED_STRING_LEN})')
        target_len = max(len(value), minimum)
        if maximum is not None and target_len > maximum:
            target_len = maximum
        # Account for the target size before allocating any repeated string.
        self._consume_synthesis_budget(budget, max(1, target_len))
        if minimum and len(value) < minimum:
            base = value or 'sample'
            reps = (minimum + len(base) - 1) // len(base)
            value = (base * reps)[:minimum]
        if maximum is not None and len(value) > maximum:
            value = value[:maximum]
        return value

    @staticmethod
    def _closed_object_rejects(base, incoming) -> bool:
        """True when base forbids extra properties that incoming would add."""
        if not isinstance(base, dict) or base.get('additionalProperties') is not False:
            return False
        declared = base.get('properties') or {}
        incoming_props = incoming.get('properties') or {} if isinstance(incoming, dict) else {}
        return any(name not in declared for name in incoming_props)

    @staticmethod
    def _shared_keyword(left, right, key):
        """A keyword both sides agree on, ``_MISSING`` when neither sets it."""
        missing = _MISSING
        left_value = left[key] if isinstance(left, dict) and key in left else missing
        right_value = right[key] if isinstance(right, dict) and key in right else missing
        if left_value is missing and right_value is missing:
            return missing
        if left_value is not missing and right_value is not missing and left_value != right_value:
            raise ValueError(tr(
                f'allOf 两侧的 {key} 不一致，无法安全合并',
                f'allOf branches disagree on {key}'))
        return left_value if left_value is not missing else right_value

    @staticmethod
    def _value_matches_type(value, expected_type) -> bool:
        if expected_type is None:
            return True
        if isinstance(expected_type, list):
            return any(OpenAPIImporter._value_matches_type(value, item) for item in expected_type)
        if expected_type == 'null':
            return value is None
        if expected_type == 'boolean':
            return isinstance(value, bool)
        if expected_type == 'integer':
            # JSON Schema integers include 1.0. YAML loads that as a float. Booleans are not integers.
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return False
            if isinstance(value, float) and not (math.isfinite(value) and value.is_integer()):
                return False
            return True
        if expected_type == 'number':
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        if expected_type == 'string':
            return isinstance(value, str)
        if expected_type == 'array':
            return isinstance(value, list)
        if expected_type == 'object':
            return isinstance(value, dict)
        return True

    @classmethod
    def _matches_merged_object(cls, candidate, branches, nested_props, nested_req, *, check_branch_enum=True) -> bool:
        if not isinstance(candidate, dict):
            return False
        if any(item not in candidate for item in nested_req):
            return False
        for branch in branches:
            if not isinstance(branch, dict):
                continue
            if branch.get('additionalProperties') is False:
                declared = branch.get('properties') or {}
                if any(key not in declared for key in candidate):
                    return False
            if 'const' in branch and candidate != branch['const']:
                return False
            # Candidates already taken from these enums do not need another linear scan of the same list.
            if check_branch_enum and isinstance(branch.get('enum'), list) and candidate not in branch['enum']:
                return False
        for key, value in candidate.items():
            prop_schema = nested_props.get(key)
            if not isinstance(prop_schema, dict):
                continue
            if not cls._value_matches_type(value, prop_schema.get('type')):
                return False
            if 'const' in prop_schema and value != prop_schema['const']:
                return False
            if isinstance(prop_schema.get('enum'), list) and value not in prop_schema['enum']:
                return False
        return True

    def _merge_all_of(self, node, depth=0):
        if depth > 32:
            raise ValueError('Provide an example/default for the parameter or request body')
        properties = dict(node.get('properties') or {})
        required = list(node.get('required') or [])
        for part in node.get('allOf') or []:
            if not isinstance(part, dict):
                raise ValueError('Provide an example/default for the parameter or request body')
            if any(k in part for k in ('oneOf', 'anyOf', 'not')):
                raise ValueError('Provide an example/default for the parameter or request body')
            part_type = part.get('type')
            if part_type is not None and part_type != 'object':
                raise ValueError('Provide an example/default for the parameter or request body')
            if isinstance(part.get('allOf'), list) and part['allOf']:
                part_props, part_req = self._merge_all_of(part, depth=depth + 1)
            else:
                if 'properties' not in part and 'required' not in part:
                    raise ValueError('Provide an example/default for the parameter or request body')
                part_props = part.get('properties') or {}
                part_req = part.get('required') or []
            for prop_name, prop_schema in part_props.items():
                if prop_name in properties:
                    existing_prop = properties[prop_name]
                    if not isinstance(existing_prop, dict) or not isinstance(prop_schema, dict):
                        raise ValueError('Provide an example/default for the parameter or request body')
                    existing_is_obj = (
                        existing_prop.get('type') == 'object'
                        or 'properties' in existing_prop
                        or 'required' in existing_prop
                        or 'allOf' in existing_prop
                    )
                    incoming_is_obj = (
                        prop_schema.get('type') == 'object'
                        or 'properties' in prop_schema
                        or 'required' in prop_schema
                        or 'allOf' in prop_schema
                    )
                    if existing_is_obj and incoming_is_obj:
                        if self._closed_object_rejects(existing_prop, prop_schema) or self._closed_object_rejects(prop_schema, existing_prop):
                            raise ValueError(tr(
                                'allOf 里重叠的对象无法在保留 additionalProperties: false 的同时合并',
                                'overlapping allOf objects cannot keep additionalProperties: false'))
                        nested_props, nested_req = self._merge_all_of(
                            {'allOf': [existing_prop, prop_schema]}, depth=depth + 1
                        )
                        merged_prop = {'type': 'object', 'properties': nested_props, 'required': nested_req}
                        if existing_prop.get('format') == 'password' or prop_schema.get('format') == 'password':
                            merged_prop['format'] = 'password'
                        if 'enum' in existing_prop or 'enum' in prop_schema:
                            left_enum = existing_prop.get('enum', _MISSING)
                            right_enum = prop_schema.get('enum', _MISSING)
                            if left_enum is not _MISSING and right_enum is not _MISSING:
                                if not isinstance(left_enum, list) or not isinstance(right_enum, list):
                                    raise ValueError(tr(
                                        'allOf 两侧的 enum 无效，无法安全合并',
                                        'allOf branches have an invalid enum'))
                                candidates = [item for item in left_enum if item in right_enum]
                            else:
                                raw_enum = left_enum if left_enum is not _MISSING else right_enum
                                if not isinstance(raw_enum, list):
                                    raise ValueError(tr(
                                        'allOf 合并后的 enum 无效',
                                        'merged allOf enum is invalid'))
                                candidates = raw_enum
                            valid_candidates = [
                                item for item in candidates
                                if self._matches_merged_object(
                                    item, (existing_prop, prop_schema), nested_props, nested_req,
                                    check_branch_enum=False)
                            ]
                            if not valid_candidates:
                                raise ValueError(tr(
                                    'allOf 合并后的 enum 没有满足全部约束的候选值',
                                    'no merged allOf enum candidate satisfies every branch'))
                            merged_prop['enum'] = valid_candidates
                        for key in ('example', 'default', 'const', 'additionalProperties'):
                            chosen = self._shared_keyword(existing_prop, prop_schema, key)
                            if chosen is _MISSING:
                                continue
                            if key in ('example', 'default', 'const') and isinstance(chosen, dict):
                                if not self._matches_merged_object(chosen, (existing_prop, prop_schema), nested_props, nested_req):
                                    raise ValueError(tr(
                                        'allOf 合并后的示例没有满足全部约束',
                                        'the merged allOf example does not satisfy every branch'))
                            merged_prop[key] = chosen
                        properties[prop_name] = merged_prop
                    elif existing_prop == prop_schema:
                        properties[prop_name] = existing_prop
                    else:
                        raise ValueError('Provide an example/default for the parameter or request body')
                else:
                    properties[prop_name] = prop_schema
            required.extend(part_req)
        return properties, required

    def _example(self, node, *, synthesize=False, name=None, gaps=None, depth=0, budget=None):
        if depth > 32:
            raise ValueError('Provide an example/default for the parameter or request body')
        if not isinstance(node, dict):
            raise ValueError('Provide an example/default for the parameter or request body')
        for key in ('example', 'default', 'const'):
            if key in node:
                return node[key]
        if node.get('examples'):
            examples = node['examples']
            if isinstance(examples, dict) and examples:
                value = next(iter(examples.values()))
                return value.get('value', value) if isinstance(value, dict) else value
            if isinstance(examples, list) and examples:
                value = examples[0]
                return value.get('value', value) if isinstance(value, dict) else value
        if isinstance(node.get('schema'), dict):
            return self._example(node['schema'], synthesize=synthesize, name=name or node.get('name'),
                                 gaps=gaps, depth=depth + 1, budget=budget)
        if isinstance(node.get('enum'), list) and node['enum']:
            return node['enum'][0]
        if isinstance(node.get('allOf'), list) and node['allOf'] and synthesize:
            properties, required = self._merge_all_of(node, depth=depth + 1)
            if properties or required:
                return self._example({'type': 'object', 'properties': properties, 'required': required},
                                     synthesize=True, name=name, gaps=gaps, depth=depth + 1, budget=budget)
            raise ValueError('Provide an example/default for the parameter or request body')
        for key in ('oneOf', 'anyOf'):
            options = node.get(key)
            if synthesize and isinstance(options, list) and options:
                last = None
                # format: password on the parent must survive a plain string branch.
                parent_secret = node.get('format') == 'password' or self._secret_name(name)
                for option in options:
                    child = option
                    if parent_secret and isinstance(option, dict) and option.get('format') != 'password':
                        child = {**option, 'format': 'password'}
                    try:
                        return self._example(child, synthesize=True, name=name, gaps=gaps,
                                             depth=depth + 1, budget=budget)
                    except ValueError as error:
                        last = error
                raise last or ValueError('Provide an example/default for the parameter or request body')
        if node.get('type') == 'object' or 'properties' in node:
            raw_required = node.get('required')
            required = set(raw_required) if isinstance(raw_required, (list, set, tuple)) else set()
            raw_props = node.get('properties')
            props = raw_props if isinstance(raw_props, dict) else {}
            built = {}
            for prop_name, prop_schema in props.items():
                try:
                    built[prop_name] = self._example(prop_schema, synthesize=synthesize, name=prop_name,
                                                     gaps=gaps, depth=depth + 1, budget=budget)
                except ValueError:
                    if not synthesize or prop_name in required:
                        raise
            if synthesize and not required.issubset(built):
                missing = sorted(required - set(built))
                raise ValueError(f"required field(s) {', '.join(missing)} have no schema/example")
            return built
        if (node.get('type') == 'array' or 'items' in node) and synthesize:
            raw_min = node.get('minItems', 0)
            raw_max = node.get('maxItems')
            if isinstance(raw_min, bool) or not isinstance(raw_min, int) or raw_min < 0:
                raise ValueError('invalid array minItems')
            if raw_max is not None and (isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 0):
                raise ValueError('invalid array maxItems')
            if raw_max is not None and raw_min > raw_max:
                raise ValueError('array minItems exceeds maxItems')
            if raw_min > MAX_SYNTHESIZED_ARRAY_ITEMS:
                raise ValueError(f'array minItems {raw_min} exceeds placeholder budget ({MAX_SYNTHESIZED_ARRAY_ITEMS})')
            if raw_max == 0:
                return []
            target = max(1, raw_min)
            if node.get('uniqueItems') and target > 1:
                raise ValueError('array with uniqueItems and minItems > 1 requires an explicit example')
            items = node.get('items')
            if not isinstance(items, dict):
                if raw_min > 0:
                    raise ValueError('Provide an example/default for the parameter or request body')
                return []
            try:
                sample = self._example(items, synthesize=True, name=name, gaps=gaps, depth=depth + 1, budget=budget)
            except ValueError:
                if raw_min > 0:
                    raise
                return []
            if target > 1:
                item_size = len(json.dumps(sample, default=str).encode('utf-8'))
                self._consume_synthesis_budget(budget, item_size * (target - 1))
                return [copy.deepcopy(sample) for _ in range(target)]
            return [sample]
        if synthesize:
            placeholder = self._scalar_placeholder(node, name, budget=budget)
            if gaps is not None:
                gaps.append(name or node.get('format') or node.get('type') or 'value')
            return placeholder
        raise ValueError('Provide an example/default for the parameter or request body')

    def _api_endpoint(self, ep, parsed, warnings, templated_path=False, *, import_budget=None):
        """The request a plan sends. With templated_path, a path parameter without an example stays
        {name} for the plan to bind (an id the flow creates), and the rest of the request is kept.

        Warnings are published only when the endpoint is returned. A later failure must not claim
        that a placeholder was written into the plan.
        """
        from app.models.schemas import APIEndpoint
        published, warnings = warnings, []
        synth_budget = ([0], import_budget)
        path, headers, query = ep.path, {}, {}
        for parameter in ep.parameters:
            location, name = parameter.get("in"), parameter.get("name")
            if location == "body":
                continue
            if location not in {"path", "query", "header"}:
                raise ValueError(f"{ep.path}: unsupported parameter location {location}; edit the plan manually")
            synthesized = False
            try:
                value = self._example(parameter)
            except ValueError:
                if location == "path" and templated_path:
                    warnings.append(f"{ep.path}: path parameter {name} has no example; bind it to a value the flow extracts")
                    continue
                if templated_path or not (parameter.get("required") or location == "path"):
                    if parameter.get("required") or location == "path":
                        raise ValueError(f"{ep.path}: required parameter {name} needs an example/default") from None
                    warnings.append(tr(
                        f"{ep.path}：可选参数 {name} 已省略，没有 example 或 default",
                        f"{ep.path}: optional parameter {name} omitted; no example/default"))
                    continue
                try:
                    value = self._example(parameter, synthesize=True, name=name, budget=synth_budget)
                except ValueError as error:
                    raise ValueError(f"{ep.path}: required parameter {name} needs an example/default ({error})") from None
                synthesized = True
            if isinstance(value, (dict, list)):
                raise ValueError(f"{ep.path}: parameter {name} requires unsupported structured serialization")
            if synthesized:
                warnings.append(tr(
                    f"{ep.method} {ep.path}：参数 {name} 没有 example 或 default，已使用占位值 {value!r}",
                    f"{ep.method} {ep.path}: parameter {name} has no example/default; using placeholder {value!r}"))
            if location == "path":
                path = path.replace("{" + name + "}", quote(str(value), safe=""))
            elif location == "query":
                query[name] = value
            else:
                headers[name] = str(value)
        if re.search(r"\{[^{}]+\}", path) and not templated_path:
            raise ValueError(f"Unresolved path parameter in {path}")
        body, content_type = None, "application/json"
        if ep.request_body and isinstance(ep.request_body, dict):
            raw_content = ep.request_body.get("content")
            content = raw_content if isinstance(raw_content, dict) else {}
            json_types = [key for key in content if key == "application/json" or key.endswith("+json")]
            # A login form: sending it as JSON was refused (415) before any request got a token.
            form_types = [key for key in content if key == "application/x-www-form-urlencoded"]
            if not json_types and not form_types:
                raise ValueError(f"{ep.path}: only JSON and form (application/x-www-form-urlencoded) bodies are supported")
            content_type = (json_types or form_types)[0]
            gaps = []
            synthesized_body = False
            try:
                body = self._example(content[content_type])
            except ValueError:
                if templated_path:
                    raise
                try:
                    body = self._example(content[content_type], synthesize=True, gaps=gaps, budget=synth_budget)
                except ValueError as error:
                    raise ValueError(f"{ep.path}: {error}") from None
                synthesized_body = True
            if not isinstance(body, dict):
                raise ValueError(f"{ep.path}: the request body must be an object in this importer")
            if synthesized_body and gaps:
                gaps_text = ', '.join(map(str, gaps))
                warnings.append(tr(
                    f"{ep.method} {ep.path}：请求体没有这些字段的 example 或 default：{gaps_text}，已使用占位值",
                    f"{ep.method} {ep.path}: request body has no example/default for {gaps_text}; using placeholders"))
            elif synthesized_body:
                warnings.append(tr(
                    f"{ep.method} {ep.path}：请求体没有完整的 example 或 default，没有示例的可选字段已省略",
                    f"{ep.method} {ep.path}: request body has no complete example/default; "
                    "optional fields without one were omitted"))
        if ep.security and not any(not requirement for requirement in ep.security):
            # Select the first documented OR alternative; schemes within it are AND.
            for name in ep.security[0]:
                scheme = parsed.security_schemes.get(name, {})
                kind = scheme.get("scheme", scheme.get("type", "")).lower()
                if kind == "bearer":
                    headers["Authorization"] = "Bearer ${auth_token}"
                    warnings.append(tr(
                        f"{ep.path}：请提供 auth_token，不会推断如何获取令牌",
                        f"{ep.path}: supply auth_token; token acquisition is not inferred"))
                else:
                    raise ValueError(f"{ep.path}: security scheme {name} ({kind}) requires manual configuration")
        success_codes = sorted(int(code) for code in ep.responses if str(code).isascii() and str(code).isdigit() and 200 <= int(code) < 300)
        # Build the model before charging the budget or publishing notes. A validation failure
        # must not consume the import budget or claim that a placeholder was saved.
        endpoint = APIEndpoint(name=ep.name, method=ep.method, path=path, description=ep.description,
            headers=headers, query_params=query, body=body, content_type=content_type,
            expected_status=success_codes[0] if success_codes else 200)
        if import_budget is not None:
            import_budget[0] += synth_budget[0][0]
        published.extend(warnings)
        return endpoint


RESPONSE_FIELDS = 20  # properties listed per object of a documented response
RESPONSE_DEPTH = 3


def _fields(schema, depth=0):
    """A documented JSON shape, small: {"token": "string", "items": [{"id": "integer"}]}."""
    if not isinstance(schema, dict):
        return 'any'
    if 'example' in schema and depth == 0:
        return schema['example']
    for key in ('allOf', 'oneOf', 'anyOf'):
        if isinstance(schema.get(key), list) and schema[key]:
            merged = {}
            first_shape = None
            for idx, part in enumerate(schema[key]):
                shape = _fields(part, depth)
                if idx == 0:
                    first_shape = shape
                if isinstance(shape, dict):
                    merged.update(shape)
            return merged or first_shape
    if schema.get('type') == 'array' or 'items' in schema:
        return [_fields(schema.get('items'), depth + 1)] if depth < RESPONSE_DEPTH else ['...']
    if schema.get('type') == 'object' or 'properties' in schema:
        if depth >= RESPONSE_DEPTH:
            return 'object'
        raw_props = schema.get('properties')
        if not isinstance(raw_props, dict):
            return 'object'
        names = list(raw_props)[:RESPONSE_FIELDS]
        return {name: _fields(raw_props[name], depth + 1) for name in names}
    raw_type = schema.get('type')
    if isinstance(raw_type, list):
        kind = ' | '.join(str(t) for t in raw_type if t is not None) or 'any'
    elif raw_type:
        kind = str(raw_type)
    else:
        kind = 'any'
    # "code: integer" alone hid that 0 is success, so checks only tested that the field exists.
    if isinstance(schema.get('enum'), list) and schema['enum']:
        kind += ' (one of ' + ', '.join(map(str, schema['enum'][:10])) + ')'
    if schema.get('description'):
        kind += ' — ' + str(schema['description'])[:120]
    return kind


def _response_shape(importer: 'OpenAPIImporter', ep: ParsedEndpoint, spec: dict) -> Optional[dict]:
    """What the success response of an endpoint carries, so plans extract and check real fields.

    Without it the model guessed: a boundary extractor of 'token":"' missed '{"token": "..."}'
    and every request needing the token failed.
    """
    if not isinstance(ep.responses, dict):
        return None
    codes = sorted((code for code in ep.responses if str(code).isascii() and str(code).isdigit() and 200 <= int(code) < 300), key=int)
    if not codes:
        return None
    try:
        response = importer._resolve_refs(ep.responses[codes[0]], spec)
    except ValueError:
        return None
    if not isinstance(response, dict):
        return None
    content = response.get('content')
    if content is None and 'schema' in response:  # Swagger 2
        sw_examples = response.get('examples')
        content = {'application/json': {'schema': response['schema'], 'example': sw_examples.get('application/json') if isinstance(sw_examples, dict) else None}}
    if not isinstance(content, dict):
        return None
    media = next((key for key in content if key == 'application/json' or key.endswith('+json')), None)
    if media is None or not isinstance(content[media], dict):
        return None
    body = content[media]
    example = body.get('example')
    if example is None and isinstance(body.get('examples'), dict) and body['examples']:
        first = next(iter(body['examples'].values()))
        example = first.get('value') if isinstance(first, dict) else None
    shape = {'status': int(codes[0]), 'json': example if example is not None else _fields(body.get('schema'))}
    return shape if shape['json'] not in (None, 'any', {}) else None


def endpoints_from_document(text: str) -> Optional[dict]:
    """The endpoints of an OpenAPI/Swagger document, parsed by code; None for any other text.

    A model that reads a spec can skip or invent endpoints; the parsed list cannot.
    """
    stripped = (text or '').strip()
    if not stripped or len(stripped.encode('utf-8')) > MAX_SPEC_BYTES:
        return None
    # JSON is cheap to try; YAML only when a top-level openapi/swagger key says it is a spec.
    if not stripped.startswith('{') and not re.search(r'''^["']?(openapi|swagger)["']?\s*:''', stripped, re.MULTILINE):
        return None
    try:
        if stripped.startswith('{'):
            spec = json.loads(stripped)
        else:
            import yaml
            spec = yaml.safe_load(stripped)
        importer = OpenAPIImporter()
        parsed = importer._parse_spec(spec, '')
    except Exception:
        return None
    if not parsed.endpoints:
        return None
    endpoints, notes = [], []
    for ep in parsed.endpoints:
        item = {'name': ep.name, 'method': ep.method, 'path': ep.path}
        try:
            own: list[str] = []
            api = importer._api_endpoint(ep, parsed, own, templated_path=True)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            # Still listed: the model fills in what the spec leaves out, from the parameters.
            item['parameters'] = [{key: parameter[key] for key in ('name', 'in', 'required') if key in parameter}
                                  for parameter in ep.parameters]
            item['note'] = str(error)
        else:
            unbound = [note for note in own if ': path parameter ' in note]
            notes.extend(note for note in own if note not in unbound)
            if unbound:
                # On the endpoint, where the model writes its binding.
                item['parameters'] = [{key: parameter[key] for key in ('name', 'in', 'required') if key in parameter}
                                      for parameter in ep.parameters if parameter.get('in') == 'path']
                item['note'] = '; '.join(unbound)
            if api.path != ep.path:
                item.update(path=api.path, documented_path=ep.path)
            item.update({key: value for key, value in (
                ('headers', api.headers), ('query_params', api.query_params), ('body', api.body),
                ('content_type', api.content_type if api.body is not None else None),
                ('expected_status', api.expected_status)) if value})
        response = _response_shape(importer, ep, spec)
        if response:
            item['response'] = response
        if ep.description:
            item['description'] = str(ep.description)[:200]
        if ep.tags:
            item['tags'] = ep.tags
        endpoints.append(item)
    return {'title': parsed.title, 'version': parsed.version, 'base_url': parsed.base_url,
            # Conventions every endpoint shares (business codes, required headers) live here.
            **({'description': str(parsed.description)[:2000]} if parsed.description else {}),
            'auth': parsed.auth_type, 'endpoints': endpoints, 'notes': list(dict.fromkeys(notes))}
