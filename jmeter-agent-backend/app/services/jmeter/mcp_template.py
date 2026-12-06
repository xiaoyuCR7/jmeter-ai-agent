"""Zero-Groovy JMeter JMX template generator for MCP Streamable-HTTP (JSON-RPC 2.0) load testing."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from typing import Any, Optional
from urllib.parse import urlsplit

_SENSITIVE_HEADER_TOKENS = ("authorization", "api-key", "apikey", "token", "secret", "cookie", "password")


def _prop(parent: ET.Element, tag: str, name: str, text: str = "") -> ET.Element:
    el = ET.SubElement(parent, tag, {"name": name})
    el.text = text
    return el


def _is_sensitive_header(name: str) -> bool:
    low = (name or "").strip().lower()
    return any(tok in low for tok in _SENSITIVE_HEADER_TOKENS)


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
    _prop(ra, "boolProp", "Assertion.assume_success", "false")
    _prop(ra, "intProp", "Assertion.test_type", str(test_type))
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


def _jsonrpc_with_counter_id(method: str, params: dict[str, Any]) -> str:
    """Serialize a JSON-RPC 2.0 request whose integer id comes from JMeter's __counter function."""
    body = json.dumps(
        {"jsonrpc": "2.0", "id": "__JMETER_COUNTER_ID__", "method": method, "params": params},
        ensure_ascii=False,
    )
    return body.replace('"__JMETER_COUNTER_ID__"', "${__counter(TRUE,)}")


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
    test_name: str = "MCP Server Load Test",
) -> str:
    """Generate a zero-Groovy, jmx_lint-clean JMeter JMX plan for MCP Streamable-HTTP load testing.

    Sensitive headers (Authorization, x-api-key, Cookie, etc.) are never hardcoded into the JMX;
    instead they are parameterized via ``${__P(mcp_header_...,)}`` so no credential ever touches disk.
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
    path = parts.path or "/"
    mode = (session_mode or "reuse_session").strip().lower()
    if mode not in ("reuse_session", "new_session_per_request"):
        raise ValueError("session_mode must be 'reuse_session' or 'new_session_per_request'")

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
    ET.SubElement(udv, "collectionProp", {"name": "Arguments.arguments"})
    _prop(test_plan, "stringProp", "TestPlan.user_define_classpath", "")

    plan_tree = ET.SubElement(root_tree, "hashTree")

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

    # Header Manager (never hardcodes sensitive secrets)
    hdr_list: list[tuple[str, str]] = [
        ("Content-Type", "application/json"),
        ("Accept", "application/json, text/event-stream"),
    ]
    if isinstance(headers, dict):
        for k, v in headers.items():
            ks = str(k).strip()
            if not ks or ks.lower() in ("content-type", "accept", "mcp-session-id"):
                continue
            # Parameterize all caller-provided custom headers via JMeter property so no credential ever touches disk
            prop_key = f"mcp_header_{''.join(ch if ch.isalnum() else '_' for ch in ks.lower())}"
            hdr_list.append((ks, f"${{__P({prop_key},)}}"))
    _add_header_manager(tg_tree, hdr_list, name="MCP Default Headers")

    # Session handshake container (OnceOnlyController for reuse_session)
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
        handshake_tree = ET.SubElement(tg_tree, "hashTree")
    else:
        handshake_tree = tg_tree

    # 1. mcp:initialize
    init_body = _jsonrpc_with_counter_id(
        "initialize",
        {
            "protocolVersion": protocol_version,
            "capabilities": {},
            "clientInfo": {"name": "jmeter-ai-agent", "version": "1.0.0"},
        },
    )
    init_tree = _add_jsonrpc_sampler(handshake_tree, testname="mcp:initialize", path=path, body_json=init_body)
    _add_response_assertion(
        init_tree,
        testname="MCP Initialize HTTP 2xx",
        test_field="Assertion.response_code",
        test_type=2,  # regex match
        patterns=[r"^2\d\d$"],
        custom_message="Expected HTTP 2xx from MCP initialize",
    )
    _add_response_assertion(
        init_tree,
        testname="MCP Initialize No JSON-RPC Error",
        test_field="Assertion.response_data",
        test_type=6,  # regex (2) | NOT (4)
        patterns=[r'"error"\s*:'],
        custom_message="MCP initialize returned JSON-RPC error",
    )
    _add_regex_extractor(
        init_tree,
        testname="Extract Mcp-Session-Id",
        refname="mcp_session_id",
        regex=r"(?i)^Mcp-Session-Id:\s*([^\r\n]+)",
        use_headers="true",
        template="$1$",
        default="",
    )

    # 2. mcp:notifications/initialized
    notif_body = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, ensure_ascii=False)
    notif_tree = _add_jsonrpc_sampler(
        handshake_tree, testname="mcp:notifications/initialized", path=path, body_json=notif_body
    )
    _add_header_manager(notif_tree, [("Mcp-Session-Id", "${mcp_session_id}")], name="MCP Session Header")
    _add_response_assertion(
        notif_tree,
        testname="MCP Initialized HTTP 2xx",
        test_field="Assertion.response_code",
        test_type=2,
        patterns=[r"^2\d\d$"],
        custom_message="Expected HTTP 2xx from MCP notifications/initialized",
    )

    # 3. tools/call samplers
    for item in tool_calls:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            raise ValueError("Each tool_call entry must include a non-empty 'name'")
        tool_name = str(item["name"]).strip()
        tool_args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
        call_body = _jsonrpc_with_counter_id("tools/call", {"name": tool_name, "arguments": tool_args})
        call_tree = _add_jsonrpc_sampler(tg_tree, testname=f"mcp:{tool_name}", path=path, body_json=call_body)
        _add_header_manager(call_tree, [("Mcp-Session-Id", "${mcp_session_id}")], name="MCP Session Header")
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
            testname=f"MCP {tool_name} JSON-RPC & isError Check",
            test_field="Assertion.response_data",
            test_type=6,  # regex (2) | NOT (4)
            patterns=[r'"error"\s*:|"isError"\s*:\s*true'],
            custom_message=f"MCP tool call {tool_name} returned JSON-RPC error or isError=true",
        )

    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")
