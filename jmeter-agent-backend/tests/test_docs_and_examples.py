"""Regression checks for READMEs, assistant guides, fenced code examples, MCP tool tables, and secret hygiene."""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from app.services.ai.agent.tool_registry import ToolRegistry
from app.services.ai.agent.tools import get_all_builtin_tools
from app.services.policy import PolicyConfig

REPO_ROOT = Path(__file__).resolve().parents[2]

DOC_FILES = [
    REPO_ROOT / "README.md",
    REPO_ROOT / "README.zh-CN.md",
    REPO_ROOT / "SKILL.md",
    REPO_ROOT / "docs" / "guides" / "claude-code-mcp.md",
    REPO_ROOT / "docs" / "guides" / "openai-dots-and-grok-bot.md",
    REPO_ROOT / "docs" / "guides" / "team-im-and-pr-gate.md",
]

_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)")
_IMG_SRC_RE = re.compile(r'<img\s+[^>]*src="([^"]+)"')
_FENCED_BLOCK_RE = re.compile(r"```(json|ya?ml)\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_MCP_TABLE_ROW_RE = re.compile(r"^\|\s*`([a-z0-9_]+)`\s*\|\s*`(read|draft|write|execute)`\s*\|", re.MULTILINE)

# Patterns that indicate accidentally committed real secrets (never allowed in docs or .env.example)
_FORBIDDEN_SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
]


def test_all_doc_files_exist():
    for doc in DOC_FILES:
        assert doc.is_file(), f"Missing required documentation file: {doc.relative_to(REPO_ROOT)}"


def test_all_relative_markdown_links_and_images_resolve():
    for doc in DOC_FILES:
        text = doc.read_text(encoding="utf-8")
        targets = _MD_LINK_RE.findall(text) + _IMG_SRC_RE.findall(text)
        for raw_target in targets:
            if raw_target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            rel_path = raw_target.split("#", 1)[0].split("?", 1)[0]
            if not rel_path:
                continue
            resolved = (doc.parent / rel_path).resolve()
            assert resolved.exists(), f"Broken relative link '{raw_target}' in {doc.relative_to(REPO_ROOT)}"


def test_all_fenced_json_and_yaml_examples_parse_and_validate_schemas():
    registry = ToolRegistry()
    for tool in get_all_builtin_tools():
        registry.register(tool)

    parsed_count = 0
    policy_blocks_checked = 0
    tool_calls_checked = 0
    valid_policy_fields = set(PolicyConfig.model_fields.keys())
    for doc in DOC_FILES:
        text = doc.read_text(encoding="utf-8")
        for lang, body in _FENCED_BLOCK_RE.findall(text):
            lang_lower = lang.lower()
            if lang_lower == "json":
                obj = json.loads(body)
                assert obj is not None, f"Empty JSON example in {doc.relative_to(REPO_ROOT)}"
                if isinstance(obj, dict):
                    call = obj.get("params") if isinstance(obj.get("params"), dict) and "name" in obj["params"] else obj
                    name = call.get("name") if isinstance(call, dict) else None
                    args = call.get("arguments") if isinstance(call, dict) else None
                    if isinstance(name, str) and isinstance(args, dict) and registry.get(name) is not None:
                        err = registry.validate_arguments(name, args)
                        assert err is None, f"Invalid MCP tool arguments for '{name}' in {doc.relative_to(REPO_ROOT)}: {err}"
                        tool_calls_checked += 1
            else:
                obj = yaml.safe_load(body)
                assert obj is not None, f"Empty YAML example in {doc.relative_to(REPO_ROOT)}"
                if isinstance(obj, dict) and "auto_approve_tools" in obj:
                    unknown = set(obj.keys()) - valid_policy_fields
                    assert not unknown, f"Unknown PolicyConfig keys {unknown} in {doc.relative_to(REPO_ROOT)}"
                    PolicyConfig.model_validate(obj)
                    policy_blocks_checked += 1
            parsed_count += 1
    assert parsed_count >= 10, f"Expected at least 10 JSON/YAML examples across docs, found {parsed_count}"
    assert policy_blocks_checked >= 2, "Expected at least 2 PolicyConfig YAML examples validated against PolicyConfig"
    assert tool_calls_checked >= 7, f"Expected at least 7 MCP tool-call JSON examples validated, found {tool_calls_checked}"


def test_documented_mcp_tool_tables_match_builtin_registry_and_risk_levels():
    builtin_risks = {tool.name: tool.risk for tool in get_all_builtin_tools()}
    assert builtin_risks, "Builtin tool registry must not be empty"

    for readme in (REPO_ROOT / "README.md", REPO_ROOT / "README.zh-CN.md"):
        text = readme.read_text(encoding="utf-8")
        rows = _MCP_TABLE_ROW_RE.findall(text)
        assert len(rows) >= 20, f"Expected full MCP tools table in {readme.name}, found only {len(rows)} rows"
        for tool_name, doc_risk in rows:
            assert tool_name in builtin_risks, f"Unknown MCP tool '{tool_name}' documented in {readme.name}"
            assert builtin_risks[tool_name] == doc_risk, (
                f"Risk mismatch for '{tool_name}' in {readme.name}: "
                f"documented '{doc_risk}' vs registry '{builtin_risks[tool_name]}'"
            )


def test_docs_and_env_example_contain_zero_real_secret_patterns():
    files_to_scan = list(DOC_FILES) + [REPO_ROOT / ".env.example"]
    for path in files_to_scan:
        content = path.read_text(encoding="utf-8")
        for pattern in _FORBIDDEN_SECRET_PATTERNS:
            assert not pattern.search(content), f"Potential real secret pattern matched in {path.relative_to(REPO_ROOT)}"
