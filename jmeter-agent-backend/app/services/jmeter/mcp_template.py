"""Zero-Groovy JMeter JMX template generator for MCP Streamable-HTTP (JSON-RPC 2.0) load testing."""

from __future__ import annotations

import ipaddress
import json
import math
import xml.etree.ElementTree as ET
from typing import Any, Optional, Sequence
from urllib.parse import urlsplit

_CREDENTIAL_HEADER_TOKENS = (
    "authorization",
    "cookie",
    "token",
    "secret",
    "api-key",
    "apikey",
    "api_key",
    "password",
    "credential",
    "auth",
    "key",
)


def _is_credential_header(name: str) -> bool:
    low = (name or "").strip().lower()
    return any(tok in low for tok in _CREDENTIAL_HEADER_TOKENS)


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def _is_loopback_target(domain: str, pinned_ips: Optional[Sequence[str]] = None) -> bool:
    if pinned_ips:
        return all(ipaddress.ip_address(ip).is_loopback for ip in pinned_ips)
    if _is_ip_literal(domain):
        return ipaddress.ip_address(domain.strip("[]")).is_loopback
    return domain.strip().lower().rstrip(".") == "localhost"


def _prop(parent: ET.Element, tag: str, name: str, text: str = "") -> ET.Element:
    el = ET.SubElement(parent, tag, {"name": name})
    el.text = text
    return el


def _add_header_manager(parent_tree: ET.Element, headers: list[tuple[str, str]], name: str = "MCP Headers") -> None:
    hm = ET.SubElement(
        parent_tree,
        "HeaderManager",
        {
            "guiclass": "HeaderPanel",
            "testclass": "HeaderManager",
            "testname": name,
            "enabled": "true",
        },
    )
    coll = ET.SubElement(hm, "collectionProp", {"name": "HeaderManager.headers"})
    for key, value in headers:
        ep = ET.SubElement(coll, "elementProp", {"name": "", "elementType": "Header"})
        _prop(ep, "stringProp", "Header.name", key)
        _prop(ep, "stringProp", "Header.value", value)
    ET.SubElement(parent_tree, "hashTree")


def _add_response_assertion(
    sampler_tree: ET.Element,
    *,
    testname: str,
    test_field: str,
    test_type: int,
    patterns: list[str],
    custom_message: str = "",
    assume_success: bool = False,
) -> None:
    ra = ET.SubElement(
        sampler_tree,
        "ResponseAssertion",
        {
            "guiclass": "AssertionGui",
            "testclass": "ResponseAssertion",
            "testname": testname,
            "enabled": "true",
        },
    )
    # JMeter's exact property name contains the historic typo "Asserion.test_strings".
    coll = ET.SubElement(ra, "collectionProp", {"name": "Asserion.test_strings"})
    for idx, pat in enumerate(patterns):
        _prop(coll, "stringProp", str(idx + 1), pat)
    _prop(ra, "stringProp", "Assertion.custom_message", custom_message)
    _prop(ra, "stringProp", "Assertion.test_field", test_field)
    _prop(ra, "boolProp", "Assertion.assume_success", "true" if assume_success else "false")
    _prop(ra, "intProp", "Assertion.test_type", str(test_type))
    ET.SubElement(sampler_tree, "hashTree")


def _add_json_post_processor(
    sampler_tree: ET.Element,
    *,
    testname: str,
    refname: str,
    json_path: str,
    default: str = "",
) -> None:
    jp = ET.SubElement(
        sampler_tree,
        "JSONPostProcessor",
        {
            "guiclass": "JSONPostProcessorGui",
            "testclass": "JSONPostProcessor",
            "testname": testname,
            "enabled": "true",
        },
    )
    _prop(jp, "stringProp", "JSONPostProcessor.referenceNames", refname)
    _prop(jp, "stringProp", "JSONPostProcessor.jsonPathExprs", json_path)
    _prop(jp, "stringProp", "JSONPostProcessor.match_numbers", "1")
    _prop(jp, "stringProp", "JSONPostProcessor.defaultValues", default)
    ET.SubElement(sampler_tree, "hashTree")


def _add_regex_extractor(
    sampler_tree: ET.Element,
    *,
    testname: str,
    refname: str,
    regex: str,
    use_headers: str = "true",
    template: str = "$1$",
    default: str = "",
) -> None:
    re_el = ET.SubElement(
        sampler_tree,
        "RegexExtractor",
        {
            "guiclass": "RegexExtractorGui",
            "testclass": "RegexExtractor",
            "testname": testname,
            "enabled": "true",
        },
    )
    _prop(re_el, "stringProp", "RegexExtractor.useHeaders", use_headers)
    _prop(re_el, "stringProp", "RegexExtractor.refname", refname)
    _prop(re_el, "stringProp", "RegexExtractor.regex", regex)
    _prop(re_el, "stringProp", "RegexExtractor.template", template)
    _prop(re_el, "stringProp", "RegexExtractor.default", default)
    _prop(re_el, "stringProp", "RegexExtractor.match_number", "1")
    ET.SubElement(sampler_tree, "hashTree")


def _add_jsonrpc_sampler(
    parent_tree: ET.Element,
    *,
    testname: str,
    path: str,
    body_json: str,
    follow_redirects: bool = False,
) -> ET.Element:
    sampler = ET.SubElement(
        parent_tree,
        "HTTPSamplerProxy",
        {
            "guiclass": "HttpTestSampleGui",
            "testclass": "HTTPSamplerProxy",
            "testname": testname,
            "enabled": "true",
        },
    )
    _prop(sampler, "boolProp", "HTTPSampler.postBodyRaw", "true")
    args_el = ET.SubElement(
        sampler,
        "elementProp",
        {
            "name": "HTTPsampler.Arguments",
            "elementType": "Arguments",
        },
    )
    coll = ET.SubElement(args_el, "collectionProp", {"name": "Arguments.arguments"})
    arg = ET.SubElement(coll, "elementProp", {"name": "", "elementType": "HTTPArgument"})
    _prop(arg, "boolProp", "HTTPArgument.always_encode", "false")
    _prop(arg, "stringProp", "Argument.value", body_json)
    _prop(arg, "stringProp", "Argument.metadata", "=")

    _prop(sampler, "stringProp", "HTTPSampler.domain", "")
    _prop(sampler, "stringProp", "HTTPSampler.port", "")
    _prop(sampler, "stringProp", "HTTPSampler.protocol", "")
    _prop(sampler, "stringProp", "HTTPSampler.contentEncoding", "UTF-8")
    _prop(sampler, "stringProp", "HTTPSampler.path", path)
    _prop(sampler, "stringProp", "HTTPSampler.method", "POST")
    _prop(sampler, "boolProp", "HTTPSampler.follow_redirects", "true" if follow_redirects else "false")
    _prop(sampler, "boolProp", "HTTPSampler.auto_redirects", "false")
    _prop(sampler, "boolProp", "HTTPSampler.use_keepalive", "true")
    _prop(sampler, "boolProp", "HTTPSampler.DO_MULTIPART_POST", "false")
    return ET.SubElement(parent_tree, "hashTree")


def _add_delete_sampler(
    parent_tree: ET.Element,
    *,
    testname: str,
    path: str,
    connect_timeout_ms: int = 2000,
    response_timeout_ms: int = 2000,
) -> ET.Element:
    sampler = ET.SubElement(
        parent_tree,
        "HTTPSamplerProxy",
        {
            "guiclass": "HttpTestSampleGui",
            "testclass": "HTTPSamplerProxy",
            "testname": testname,
            "enabled": "true",
        },
    )
    args_el = ET.SubElement(
        sampler,
        "elementProp",
        {
            "name": "HTTPsampler.Arguments",
            "elementType": "Arguments",
        },
    )
    ET.SubElement(args_el, "collectionProp", {"name": "Arguments.arguments"})
    _prop(sampler, "stringProp", "HTTPSampler.domain", "")
    _prop(sampler, "stringProp", "HTTPSampler.port", "")
    _prop(sampler, "stringProp", "HTTPSampler.protocol", "")
    _prop(sampler, "stringProp", "HTTPSampler.contentEncoding", "UTF-8")
    _prop(sampler, "stringProp", "HTTPSampler.path", path)
    _prop(sampler, "stringProp", "HTTPSampler.method", "DELETE")
    _prop(sampler, "boolProp", "HTTPSampler.follow_redirects", "false")
    _prop(sampler, "boolProp", "HTTPSampler.auto_redirects", "false")
    _prop(sampler, "boolProp", "HTTPSampler.use_keepalive", "true")
    _prop(sampler, "boolProp", "HTTPSampler.DO_MULTIPART_POST", "false")
    _prop(sampler, "stringProp", "HTTPSampler.connect_timeout", str(max(200, int(connect_timeout_ms))))
    _prop(sampler, "stringProp", "HTTPSampler.response_timeout", str(max(200, int(response_timeout_ms))))
    return ET.SubElement(parent_tree, "hashTree")


def _jsonrpc_with_unique_id(method: str, params: dict[str, Any], *, sampler_index: int) -> tuple[str, str]:
    """Serialize a JSON-RPC 2.0 request with a unique per-thread, per-sampler request ID.

    In JMeter 5.6.3 each ``__counter(TRUE,...)`` expression maintains its own per-thread counter.
    Embedding ``sampler_index`` and ``${__threadNum()}`` alongside the per-sampler counter guarantees
    strictly unique JSON-RPC request IDs across all samplers in a session and saves the counter value
    into ``mcp_req_seq_<sampler_index>`` so ``JSONPathAssertion`` can verify the exact response ID.
    Returns ``(body_json, expected_id_regex)``.
    """
    seq_var = f"mcp_req_seq_{sampler_index}"
    req_id_expr = f"mcp-${{__threadNum()}}-{sampler_index}-${{__counter(TRUE,{seq_var})}}"
    body = json.dumps(
        {"jsonrpc": "2.0", "id": req_id_expr, "method": method, "params": params},
        ensure_ascii=False,
    )
    expected_regex = f"^mcp-${{__threadNum()}}-{sampler_index}-${{{seq_var}}}$"
    return body, expected_regex


def _add_jsonpath_assertion(
    sampler_tree: ET.Element,
    *,
    testname: str,
    json_path: str,
    expected_value: str = "",
    json_validation: bool = False,
    expect_null: bool = False,
    invert: bool = False,
    is_regex: bool = False,
) -> None:
    ja = ET.SubElement(
        sampler_tree,
        "JSONPathAssertion",
        {
            "guiclass": "JSONPathAssertionGui",
            "testclass": "JSONPathAssertion",
            "testname": testname,
            "enabled": "true",
        },
    )
    _prop(ja, "stringProp", "JSON_PATH", json_path)
    _prop(ja, "stringProp", "EXPECTED_VALUE", expected_value)
    _prop(ja, "boolProp", "JSONVALIDATION", "true" if json_validation else "false")
    _prop(ja, "boolProp", "EXPECT_NULL", "true" if expect_null else "false")
    _prop(ja, "boolProp", "INVERT", "true" if invert else "false")
    _prop(ja, "boolProp", "ISREGEX", "true" if is_regex else "false")
    ET.SubElement(sampler_tree, "hashTree")


def _add_if_controller(parent_tree: ET.Element, *, testname: str, condition: str) -> ET.Element:
    ctrl = ET.SubElement(
        parent_tree,
        "IfController",
        {
            "guiclass": "IfControllerPanel",
            "testclass": "IfController",
            "testname": testname,
            "enabled": "true",
        },
    )
    _prop(ctrl, "stringProp", "IfController.condition", condition)
    _prop(ctrl, "boolProp", "IfController.evaluateAll", "false")
    _prop(ctrl, "boolProp", "IfController.useExpression", "true")
    return ET.SubElement(parent_tree, "hashTree")


def _add_loop_controller(parent_tree: ET.Element, *, testname: str, loops: int) -> ET.Element:
    ctrl = ET.SubElement(
        parent_tree,
        "LoopController",
        {
            "guiclass": "LoopControlPanel",
            "testclass": "LoopController",
            "testname": testname,
            "enabled": "true",
        },
    )
    _prop(ctrl, "boolProp", "LoopController.continue_forever", "false")
    _prop(ctrl, "stringProp", "LoopController.loops", str(max(1, int(loops))))
    return ET.SubElement(parent_tree, "hashTree")


def _add_dns_cache_manager(parent_tree: ET.Element, domain: str, pinned_ip: str) -> None:
    """Bind a hostname to a pre-validated IP address while preserving Host header & TLS SNI."""
    dns = ET.SubElement(
        parent_tree,
        "DNSCacheManager",
        {
            "guiclass": "DNSCachePanel",
            "testclass": "DNSCacheManager",
            "testname": "MCP Pinned DNS Resolver",
            "enabled": "true",
        },
    )
    ET.SubElement(dns, "collectionProp", {"name": "DNSCacheManager.servers"})
    hosts = ET.SubElement(dns, "collectionProp", {"name": "DNSCacheManager.hosts"})
    entry = ET.SubElement(hosts, "elementProp", {"name": domain, "elementType": "StaticHost"})
    _prop(entry, "stringProp", "StaticHost.Name", domain)
    _prop(entry, "stringProp", "StaticHost.Address", pinned_ip)
    _prop(dns, "boolProp", "DNSCacheManager.clearEachIteration", "false")
    _prop(dns, "boolProp", "DNSCacheManager.isCustomResolver", "true")
    ET.SubElement(parent_tree, "hashTree")


def _add_mcp_handshake(
    parent_tree: ET.Element,
    *,
    path: str,
    protocol_version: str,
    sampler_index: int,
    set_ready_var: bool,
) -> ET.Element:
    """Emit initialize -> If(last_sample_ok) -> notifications/initialized.

    Returns the hashTree of the IfController wrapping notifications/initialized so per-request
    callers can chain a nested IfController(${JMeterThread.last_sample_ok}) for tools/call.
    """
    init_body, init_id_regex = _jsonrpc_with_unique_id(
        "initialize",
        {
            "protocolVersion": protocol_version,
            "capabilities": {},
            "clientInfo": {"name": "jmeter-ai-agent", "version": "1.0.0"},
        },
        sampler_index=sampler_index,
    )
    init_tree = _add_jsonrpc_sampler(parent_tree, testname="mcp-lifecycle:initialize", path=path, body_json=init_body)
    _add_response_assertion(
        init_tree,
        testname="MCP Initialize HTTP 2xx",
        test_field="Assertion.response_code",
        test_type=2,
        patterns=[r"^2\d\d$"],
        custom_message="Expected HTTP 2xx from MCP initialize",
    )
    _add_response_assertion(
        init_tree,
        testname="MCP Initialize JSON Content-Type",
        test_field="Assertion.response_headers",
        test_type=2,
        patterns=[r"(?im)^Content-Type:\s*application/json\b"],
        custom_message=(
            "JMeter zero-Groovy MCP template validates application/json responses; "
            "use engine='async_stream' for SSE-streaming MCP responses"
        ),
    )
    _add_jsonpath_assertion(
        init_tree,
        testname="MCP Initialize JSON-RPC 2.0 Envelope",
        json_path="$.jsonrpc",
        expected_value=r"^2\.0$",
        json_validation=True,
        is_regex=True,
    )
    _add_jsonpath_assertion(
        init_tree,
        testname="MCP Initialize Matching Request ID",
        json_path="$.id",
        expected_value=init_id_regex,
        json_validation=True,
        is_regex=True,
    )
    _add_jsonpath_assertion(
        init_tree,
        testname="MCP Initialize Has Result",
        json_path="$.result",
    )
    _add_jsonpath_assertion(
        init_tree,
        testname="MCP Initialize No Top-Level Error",
        json_path="$.error",
        invert=True,
    )
    _add_regex_extractor(
        init_tree,
        testname="Extract Mcp-Session-Id",
        refname="mcp_session_id",
        regex=r"(?im)^Mcp-Session-Id:\s*([^\r\n]+)",
        use_headers="true",
        template="$1$",
        default="",
    )
    _add_regex_extractor(
        init_tree,
        testname="Detect Assigned MCP Session",
        refname="mcp_has_session",
        regex=r"(?im)^Mcp-Session-Id:\s*\S+",
        use_headers="true",
        template="true",
        default="false",
    )
    _add_json_post_processor(
        init_tree,
        testname="Extract Negotiated MCP Protocol Version",
        refname="mcp_protocol_version",
        json_path="$.result.protocolVersion",
        default=protocol_version,
    )

    if_init_ok_tree = _add_if_controller(
        parent_tree,
        testname="If MCP Initialize Succeeded",
        condition="${JMeterThread.last_sample_ok}",
    )
    notif_body = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, ensure_ascii=False)
    notif_tree = _add_jsonrpc_sampler(
        if_init_ok_tree, testname="mcp-lifecycle:notifications/initialized", path=path, body_json=notif_body
    )
    _add_header_manager(
        notif_tree,
        [
            ("Mcp-Session-Id", "${mcp_session_id}"),
            ("MCP-Protocol-Version", "${mcp_protocol_version}"),
        ],
        name="MCP Session Header",
    )
    _add_response_assertion(
        notif_tree,
        testname="MCP Initialized HTTP 2xx",
        test_field="Assertion.response_code",
        test_type=2,
        patterns=[r"^2\d\d$"],
        custom_message="Expected HTTP 2xx from MCP notifications/initialized",
    )
    if set_ready_var:
        _add_regex_extractor(
            notif_tree,
            testname="Mark MCP Session Ready",
            refname="mcp_session_ready",
            regex=r"^(2\d\d)$",
            use_headers="code",
            template="true",
            default="false",
        )
    return if_init_ok_tree


def _add_mcp_session_cleanup(parent_tree: ET.Element, *, path: str) -> None:
    """Best-effort bounded DELETE of an assigned Mcp-Session-Id; never fails the run on 405/404."""
    cleanup_if_tree = _add_if_controller(
        parent_tree,
        testname="If MCP Session Assigned (Cleanup)",
        condition="${mcp_has_session}",
    )
    del_tree = _add_delete_sampler(
        cleanup_if_tree,
        testname="mcp-lifecycle:session_cleanup",
        path=path,
        connect_timeout_ms=2000,
        response_timeout_ms=2000,
    )
    _add_header_manager(
        del_tree,
        [
            ("Mcp-Session-Id", "${mcp_session_id}"),
            ("MCP-Protocol-Version", "${mcp_protocol_version}"),
        ],
        name="MCP Cleanup Session Header",
    )
    _add_response_assertion(
        del_tree,
        testname="MCP Cleanup Best-Effort",
        test_field="Assertion.response_code",
        test_type=2,
        patterns=[r".*"],
        custom_message="Best-effort MCP session cleanup",
        assume_success=True,
    )


def _add_mcp_tool_sampler(
    parent_tree: ET.Element,
    *,
    path: str,
    tool_name: str,
    tool_args: dict[str, Any],
    sampler_index: int,
) -> None:
    call_body, call_id_regex = _jsonrpc_with_unique_id(
        "tools/call",
        {"name": tool_name, "arguments": tool_args},
        sampler_index=sampler_index,
    )
    call_tree = _add_jsonrpc_sampler(parent_tree, testname=f"mcp:{tool_name}", path=path, body_json=call_body)
    _add_header_manager(
        call_tree,
        [
            ("Mcp-Session-Id", "${mcp_session_id}"),
            ("MCP-Protocol-Version", "${mcp_protocol_version}"),
        ],
        name="MCP Session Header",
    )
    _add_response_assertion(
        call_tree,
        testname=f"MCP {tool_name} HTTP 2xx",
        test_field="Assertion.response_code",
        test_type=2,
        patterns=[r"^2\d\d$"],
        custom_message=f"Expected HTTP 2xx for mcp:{tool_name}",
    )
    _add_response_assertion(
        call_tree,
        testname=f"MCP {tool_name} JSON Content-Type",
        test_field="Assertion.response_headers",
        test_type=2,
        patterns=[r"(?im)^Content-Type:\s*application/json\b"],
        custom_message=(
            "JMeter zero-Groovy MCP template validates application/json responses; "
            "use engine='async_stream' for SSE-streaming MCP responses"
        ),
    )
    _add_jsonpath_assertion(
        call_tree,
        testname=f"MCP {tool_name} JSON-RPC 2.0 Envelope",
        json_path="$.jsonrpc",
        expected_value=r"^2\.0$",
        json_validation=True,
        is_regex=True,
    )
    _add_jsonpath_assertion(
        call_tree,
        testname=f"MCP {tool_name} Matching Request ID",
        json_path="$.id",
        expected_value=call_id_regex,
        json_validation=True,
        is_regex=True,
    )
    _add_jsonpath_assertion(
        call_tree,
        testname=f"MCP {tool_name} Has Result",
        json_path="$.result",
    )
    _add_jsonpath_assertion(
        call_tree,
        testname=f"MCP {tool_name} No Top-Level Error",
        json_path="$.error",
        invert=True,
    )
    _add_jsonpath_assertion(
        call_tree,
        testname=f"MCP {tool_name} Not isError",
        json_path="$.result.isError",
        expected_value=r"^true$",
        json_validation=True,
        invert=True,
        is_regex=True,
    )


def generate_mcp_jmx(
    target_url: str,
    tool_calls: list[dict[str, Any]],
    *,
    concurrency: int = 5,
    duration_seconds: int = 30,
    ramp_up_seconds: int = 5,
    iterations: Optional[int] = None,
    session_mode: str = "reuse_session",
    protocol_version: str = "2025-03-26",
    timeout_ms: int = 15000,
    connect_timeout_ms: int = 5000,
    headers: Optional[dict[str, str]] = None,
    pinned_ips: Optional[Sequence[str]] = None,
    test_name: str = "MCP Server Load Test",
) -> str:
    """Generate a zero-Groovy, jmx_lint-clean JMeter JMX plan for MCP Streamable-HTTP load testing.

    All caller-provided custom headers are parameterized via ``${__P(mcp_header_...,)}`` so no
    credential ever touches disk. Credential-capable headers are only permitted for loopback targets
    because JMeter 5.6.3's default HttpClient4 uses NoopHostnameVerifier on TLS and HTTP is cleartext;
    authenticated remote MCP benchmarks must use the native ``async_stream`` engine.
    """
    if not isinstance(tool_calls, list) or not tool_calls:
        raise ValueError("tool_calls must be a non-empty list")
    parts = urlsplit((target_url or "").strip())
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("target_url must be a valid http(s) URL")
    if parts.username or parts.password:
        raise ValueError("target_url must not contain embedded credentials")

    domain = parts.hostname
    port = str(parts.port) if parts.port is not None else ""
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    mode = (session_mode or "reuse_session").strip().lower()
    if mode not in ("reuse_session", "new_session_per_request"):
        raise ValueError("session_mode must be 'reuse_session' or 'new_session_per_request'")

    # Resolve & pin non-IP hostnames via DNSCacheManager so JMeter connects only to pre-validated IPs
    # while keeping the original hostname for the Host header and TLS SNI.
    from app.services.notifications import _ip_is_blocked

    validated_ips: list[str] = []
    if pinned_ips is not None:
        for ip in pinned_ips:
            ip_obj = ipaddress.ip_address(str(ip).strip())
            if _ip_is_blocked(ip_obj, allow_private=True):
                raise ValueError(f"Pinned IP '{ip_obj}' is a blocked cloud metadata address")
            validated_ips.append(str(ip_obj))
        if not _is_ip_literal(domain) and not validated_ips:
            raise ValueError("Non-IP hostname requires at least one validated pinned IP")
    elif not _is_ip_literal(domain):
        from app.services.engines.async_stream_engine import resolve_and_validate_stream_target_url

        _, resolved = resolve_and_validate_stream_target_url(target_url)
        validated_ips = list(resolved)
    else:
        ip_obj = ipaddress.ip_address(domain.strip("[]"))
        if _ip_is_blocked(ip_obj, allow_private=True):
            raise ValueError(f"Target IP '{ip_obj}' is a blocked cloud metadata address")

    is_loopback = _is_loopback_target(domain, validated_ips or None)

    # Validate tool_calls and compute GCD-reduced weights so JMeter honors the requested mix.
    normalized_calls: list[tuple[str, dict[str, Any], int]] = []
    for item in tool_calls:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            raise ValueError("Each tool_call entry must include a non-empty 'name'")
        t_name = str(item["name"]).strip()
        t_args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
        raw_w = item.get("weight", 1)
        if isinstance(raw_w, bool) or not isinstance(raw_w, (int, float)) or not math.isfinite(raw_w) or int(raw_w) < 1:
            raise ValueError(f"Tool '{t_name}' weight must be an integer >= 1")
        normalized_calls.append((t_name, t_args, min(20, int(raw_w))))
    weight_gcd = math.gcd(*(w for _, _, w in normalized_calls))
    weighted_calls = [(n, a, w // weight_gcd) for n, a, w in normalized_calls]

    # Advertise standard Streamable-HTTP Accept header so compliant servers do not reject POST with 406.
    # Each sampler explicitly asserts Content-Type: application/json + JSONPath envelope checks;
    # SSE-streaming MCP responses should use engine='async_stream'.
    hdr_list: list[tuple[str, str]] = [
        ("Content-Type", "application/json"),
        ("Accept", "application/json, text/event-stream"),
    ]
    if isinstance(headers, dict):
        for k, _v in headers.items():
            ks = str(k).strip()
            if not ks or "\n" in ks or "\r" in ks:
                raise ValueError(f"Invalid header name: {ks!r}")
            low = ks.lower()
            if low == "host":
                raise ValueError("Custom Host header is not allowed")
            if low in ("content-type", "accept", "mcp-session-id", "mcp-protocol-version"):
                continue
            if _is_credential_header(ks) and not is_loopback:
                raise ValueError(
                    f"Refusing to emit credential-bearing header '{ks}' in a JMeter plan for non-loopback "
                    "target (JMeter's default HttpClient4 does not verify TLS peer hostnames and HTTP is "
                    "cleartext); use engine='async_stream' for authenticated remote MCP benchmarks"
                )
            prop_key = f"mcp_header_{''.join(ch if ch.isalnum() else '_' for ch in low)}"
            hdr_list.append((ks, f"${{__P({prop_key},)}}"))

    root = ET.Element("jmeterTestPlan", {"version": "1.2", "properties": "5.0", "jmeter": "5.6.3"})
    root_tree = ET.SubElement(root, "hashTree")

    test_plan = ET.SubElement(
        root_tree,
        "TestPlan",
        {
            "guiclass": "TestPlanGui",
            "testclass": "TestPlan",
            "testname": test_name,
            "enabled": "true",
        },
    )
    _prop(test_plan, "stringProp", "TestPlan.comments", "Auto-generated zero-Groovy MCP Streamable-HTTP load test")
    _prop(test_plan, "boolProp", "TestPlan.functional_mode", "false")
    _prop(test_plan, "boolProp", "TestPlan.tearDown_on_shutdown", "true")
    _prop(test_plan, "boolProp", "TestPlan.serialize_threadgroups", "false")
    udv = ET.SubElement(
        test_plan,
        "elementProp",
        {
            "name": "TestPlan.user_defined_variables",
            "elementType": "Arguments",
            "guiclass": "ArgumentsPanel",
            "testclass": "Arguments",
            "testname": "User Defined Variables",
            "enabled": "true",
        },
    )
    udv_coll = ET.SubElement(udv, "collectionProp", {"name": "Arguments.arguments"})
    for var_name, var_val in (
        ("mcp_session_id", ""),
        ("mcp_has_session", "false"),
        ("mcp_session_ready", "false"),
        ("mcp_protocol_version", protocol_version),
    ):
        arg_el = ET.SubElement(udv_coll, "elementProp", {"name": var_name, "elementType": "Argument"})
        _prop(arg_el, "stringProp", "Argument.name", var_name)
        _prop(arg_el, "stringProp", "Argument.value", var_val)
        _prop(arg_el, "stringProp", "Argument.metadata", "=")
    _prop(test_plan, "stringProp", "TestPlan.user_define_classpath", "")

    plan_tree = ET.SubElement(root_tree, "hashTree")

    # Pin hostname -> validated IP in DNSCacheManager when targeting a non-IP hostname
    if not _is_ip_literal(domain) and validated_ips:
        ipv4_candidates = [ip for ip in validated_ips if ipaddress.ip_address(ip).version == 4]
        chosen_ip = ipv4_candidates[0] if ipv4_candidates else validated_ips[0]
        _add_dns_cache_manager(plan_tree, domain, chosen_ip)

    # HTTP Request Defaults (sets host, port, protocol, and timeouts for jmx_lint compliance)
    http_defaults = ET.SubElement(
        plan_tree,
        "ConfigTestElement",
        {
            "guiclass": "HttpDefaultsGui",
            "testclass": "ConfigTestElement",
            "testname": "MCP HTTP Defaults",
            "enabled": "true",
        },
    )
    defaults_args = ET.SubElement(
        http_defaults,
        "elementProp",
        {
            "name": "HTTPsampler.Arguments",
            "elementType": "Arguments",
            "guiclass": "HTTPArgumentsPanel",
            "testclass": "Arguments",
            "testname": "User Defined Variables",
            "enabled": "true",
        },
    )
    ET.SubElement(defaults_args, "collectionProp", {"name": "Arguments.arguments"})
    _prop(http_defaults, "stringProp", "HTTPSampler.domain", domain)
    _prop(http_defaults, "stringProp", "HTTPSampler.port", port)
    _prop(http_defaults, "stringProp", "HTTPSampler.protocol", scheme)
    _prop(http_defaults, "stringProp", "HTTPSampler.contentEncoding", "UTF-8")
    _prop(http_defaults, "stringProp", "HTTPSampler.path", "")
    _prop(http_defaults, "stringProp", "HTTPSampler.connect_timeout", str(max(100, int(connect_timeout_ms))))
    _prop(http_defaults, "stringProp", "HTTPSampler.response_timeout", str(max(500, int(timeout_ms))))
    ET.SubElement(plan_tree, "hashTree")

    # Thread Group
    tg = ET.SubElement(
        plan_tree,
        "ThreadGroup",
        {
            "guiclass": "ThreadGroupGui",
            "testclass": "ThreadGroup",
            "testname": "MCP Virtual Users",
            "enabled": "true",
        },
    )
    _prop(tg, "stringProp", "ThreadGroup.on_sample_error", "continue")
    loop_ctrl = ET.SubElement(
        tg,
        "elementProp",
        {
            "name": "ThreadGroup.main_controller",
            "elementType": "LoopController",
            "guiclass": "LoopControlPanel",
            "testclass": "LoopController",
            "testname": "Loop Controller",
            "enabled": "true",
        },
    )
    use_iterations = iterations is not None and int(iterations) > 0 and int(duration_seconds or 0) <= 0
    _prop(loop_ctrl, "boolProp", "LoopController.continue_forever", "false" if use_iterations else "true")
    _prop(loop_ctrl, "stringProp", "LoopController.loops", str(int(iterations)) if use_iterations else "-1")
    _prop(tg, "stringProp", "ThreadGroup.num_threads", str(max(1, int(concurrency))))
    _prop(tg, "stringProp", "ThreadGroup.ramp_time", str(max(0, int(ramp_up_seconds))))
    _prop(tg, "boolProp", "ThreadGroup.scheduler", "false" if use_iterations else "true")
    _prop(tg, "stringProp", "ThreadGroup.duration", "" if use_iterations else str(max(1, int(duration_seconds))))
    _prop(tg, "stringProp", "ThreadGroup.delay", "0")
    _prop(tg, "boolProp", "ThreadGroup.same_user_on_next_iteration", "true")

    tg_tree = ET.SubElement(plan_tree, "hashTree")
    _add_header_manager(tg_tree, hdr_list, name="MCP Default Headers")

    sampler_seq = 0
    if mode == "reuse_session":
        ET.SubElement(
            tg_tree,
            "OnceOnlyController",
            {
                "guiclass": "OnceOnlyControllerGui",
                "testclass": "OnceOnlyController",
                "testname": "MCP Session Handshake (Once Per VU)",
                "enabled": "true",
            },
        )
        once_tree = ET.SubElement(tg_tree, "hashTree")
        sampler_seq += 1
        _add_mcp_handshake(
            once_tree,
            path=path,
            protocol_version=protocol_version,
            sampler_index=sampler_seq,
            set_ready_var=True,
        )

        tools_parent = _add_if_controller(
            tg_tree,
            testname="If MCP Session Ready",
            condition="${mcp_session_ready}",
        )
        for tool_name, tool_args, weight in weighted_calls:
            sampler_seq += 1
            target_tree = (
                _add_loop_controller(tools_parent, testname=f"Weight x{weight} ({tool_name})", loops=weight)
                if weight > 1
                else tools_parent
            )
            _add_mcp_tool_sampler(
                target_tree,
                path=path,
                tool_name=tool_name,
                tool_args=tool_args,
                sampler_index=sampler_seq,
            )
    else:
        for tool_name, tool_args, weight in weighted_calls:
            call_scope = (
                _add_loop_controller(tg_tree, testname=f"Weight x{weight} ({tool_name})", loops=weight)
                if weight > 1
                else tg_tree
            )
            sampler_seq += 1
            after_init_tree = _add_mcp_handshake(
                call_scope,
                path=path,
                protocol_version=protocol_version,
                sampler_index=sampler_seq,
                set_ready_var=False,
            )
            after_notif_tree = _add_if_controller(
                after_init_tree,
                testname=f"If Handshake Ready for {tool_name}",
                condition="${JMeterThread.last_sample_ok}",
            )
            sampler_seq += 1
            _add_mcp_tool_sampler(
                after_notif_tree,
                path=path,
                tool_name=tool_name,
                tool_args=tool_args,
                sampler_index=sampler_seq,
            )
            _add_mcp_session_cleanup(call_scope, path=path)

    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")
