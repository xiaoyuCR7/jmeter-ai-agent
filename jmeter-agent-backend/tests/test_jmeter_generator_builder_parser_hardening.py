"""Regression tests for JMeter generator, builder, environment retargeting, and XML JTL parser."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import pytest

from app.models.schemas import APIEndpoint, TestConfig
from app.services.jmeter import environment as env_service
from app.services.jmeter.jmx_builder import build_jmx
from app.services.jmeter.jmx_generator import JMXGenerator
from app.services.jmeter.report_parser import ReportParser


def test_weighted_once_per_user_does_not_leak_once_only_controller_to_next_iteration():
    endpoints = [
        APIEndpoint(name="login", method="POST", path="/login", phase="once_per_user", weight=50),
        APIEndpoint(name="list", method="GET", path="/items", phase="iteration", weight=50),
    ]
    cfg = TestConfig(
        test_type="baseline",
        threads=5,
        ramp_up=1,
        duration=10,
    )
    jmx_xml = JMXGenerator().generate_basic_jmx(endpoints, cfg, "https://api.example.com")
    root = ET.fromstring(jmx_xml)

    # Locate OnceOnlyController and its sibling hashTree
    once_samplers: list[str] = []
    for parent in root.iter():
        children = list(parent)
        for idx, child in enumerate(children):
            if child.tag == "OnceOnlyController" and idx + 1 < len(children):
                subtree = children[idx + 1]
                once_samplers.extend(
                    s.get("testname", "") for s in subtree.iter("HTTPSamplerProxy")
                )
    assert once_samplers == ["login"]


def test_csv_path_writes_atomically_via_replace(monkeypatch, tmp_path):
    from app.core.config import settings

    monkeypatch.setattr(settings, "BASE_DIR", str(tmp_path))
    replace_calls: list[tuple[str, str]] = []
    real_replace = __import__("os").replace

    def _spy_replace(src, dst):
        replace_calls.append((src, dst))
        return real_replace(src, dst)

    monkeypatch.setattr("app.services.jmeter.jmx_generator.os.replace", _spy_replace)
    csv_file = SimpleNamespace(filename="users.csv", delimiter=",", rows=[["alice"], ["bob"]])
    path = JMXGenerator._csv_path(csv_file)

    assert len(replace_calls) == 1
    assert replace_calls[0][1] == path
    assert open(path, encoding="utf-8").read() == "alice\nbob\n"


def test_finalize_jmx_wraps_expat_error_as_value_error():
    gen = JMXGenerator()
    root = ET.Element("jmeterTestPlan")
    test_plan_hash = ET.SubElement(root, "hashTree")
    bad = ET.SubElement(test_plan_hash, "stringProp")
    bad.text = "illegal\x0bcontrol"

    with pytest.raises(ValueError, match="Generated JMX is not valid XML"):
        gen._finalize_jmx(root, test_plan_hash)


def test_build_jmx_wraps_malformed_properties_as_value_error():
    bad_tree = {
        "testclass": "TestPlan",
        "testname": "Plan",
        "enabled": True,
        "properties": {},
        "children": [
            {
                "testclass": "HTTPSamplerProxy",
                "testname": "BadSampler",
                "enabled": True,
                "properties": {"__http_params": ["not-a-dict"]},
                "children": [],
            }
        ],
    }
    with pytest.raises(ValueError, match="Invalid JMX tree"):
        build_jmx(bad_tree)


def test_environment_apply_retargets_mcp_plan_with_schemeless_base_url(monkeypatch):
    mcp_jmx = b"""<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">
  <hashTree>
    <TestPlan guiclass="TestPlanGui" testclass="TestPlan" testname="MCP Plan" enabled="true"/>
    <hashTree>
      <DNSCacheManager guiclass="DNSCachePanel" testclass="DNSCacheManager" testname="DNS" enabled="true">
        <boolProp name="DNSCacheManager.isCustomResolver">true</boolProp>
        <collectionProp name="DNSCacheManager.hosts">
          <elementProp name="old.example.com" elementType="StaticHost">
            <stringProp name="StaticHost.Name">old.example.com</stringProp>
            <stringProp name="StaticHost.Address">1.2.3.4</stringProp>
          </elementProp>
        </collectionProp>
      </DNSCacheManager>
      <hashTree/>
      <HTTPSamplerProxy guiclass="HttpTestSampleGui" testclass="HTTPSamplerProxy" testname="MCP call" enabled="true">
        <stringProp name="HTTPSampler.protocol">https</stringProp>
        <stringProp name="HTTPSampler.domain">old.example.com</stringProp>
        <stringProp name="HTTPSampler.port"></stringProp>
        <stringProp name="HTTPSampler.path">/mcp</stringProp>
      </HTTPSamplerProxy>
      <hashTree/>
    </hashTree>
  </hashTree>
</jmeterTestPlan>"""

    seen_urls: list[str] = []

    def _fake_resolve(url: str):
        seen_urls.append(url)
        return url, ["93.184.216.34"]

    monkeypatch.setattr(
        "app.services.engines.async_stream_engine.resolve_and_validate_stream_target_url",
        _fake_resolve,
    )

    out_bytes, applied = env_service.apply(
        mcp_jmx,
        {"base_url": "staging.example.com", "headers": {}, "variables": {}},
        ["https://old.example.com"],
    )

    assert seen_urls == ["https://staging.example.com"]
    assert "old.example.com" in applied["hosts_replaced"]
    assert b"93.184.216.34" in out_bytes


def test_xml_rows_clears_root_children_during_streaming():
    xml_data = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<testResults version=\"1.2\">"
        '<httpSample t="12" lt="5" ct="1" ts="1700000000000" s="true" lb="GET /a" rc="200" rm="OK" by="100" sb="20" na="1"/>'
        '<httpSample t="15" lt="6" ct="1" ts="1700000001000" s="true" lb="GET /b" rc="200" rm="OK" by="120" sb="20" na="1"/>'
        "</testResults>"
    )
    parser = ReportParser()
    rows = list(parser._xml_rows(io.BytesIO(xml_data.encode("utf-8"))))
    assert [r["label"] for r in rows] == ["GET /a", "GET /b"]
    assert [r["elapsed"] for r in rows] == [12, 15]


def test_environment_apply_adds_enabled_dns_pin_when_only_disabled_dns_manager_exists(monkeypatch):
    mcp_jmx = b"""<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">
  <hashTree>
    <TestPlan guiclass="TestPlanGui" testclass="TestPlan" testname="MCP Plan" enabled="true"/>
    <hashTree>
      <DNSCacheManager guiclass="DNSCachePanel" testclass="DNSCacheManager" testname="Disabled DNS" enabled="false">
        <boolProp name="DNSCacheManager.isCustomResolver">true</boolProp>
        <collectionProp name="DNSCacheManager.hosts">
          <elementProp name="old.example.com" elementType="StaticHost">
            <stringProp name="StaticHost.Name">old.example.com</stringProp>
            <stringProp name="StaticHost.Address">1.2.3.4</stringProp>
          </elementProp>
        </collectionProp>
      </DNSCacheManager>
      <hashTree/>
      <HTTPSamplerProxy guiclass="HttpTestSampleGui" testclass="HTTPSamplerProxy" testname="MCP call" enabled="true">
        <stringProp name="HTTPSampler.protocol">https</stringProp>
        <stringProp name="HTTPSampler.domain">old.example.com</stringProp>
        <stringProp name="HTTPSampler.port"></stringProp>
        <stringProp name="HTTPSampler.path">/mcp</stringProp>
      </HTTPSamplerProxy>
      <hashTree/>
    </hashTree>
  </hashTree>
</jmeterTestPlan>"""

    monkeypatch.setattr(
        "app.services.engines.async_stream_engine.resolve_and_validate_stream_target_url",
        lambda url: (url, ["93.184.216.34"]),
    )

    out_bytes, _ = env_service.apply(
        mcp_jmx,
        {"base_url": "staging.example.com", "headers": {}, "variables": {}},
        ["https://old.example.com"],
    )
    root = ET.fromstring(out_bytes)
    enabled_dns = [d for d in root.iter("DNSCacheManager") if d.get("enabled") != "false"]
    assert len(enabled_dns) == 1
    addrs = [p.text for p in enabled_dns[0].iter("stringProp") if p.get("name") == "StaticHost.Address"]
    assert "93.184.216.34" in addrs
