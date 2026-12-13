"""Agent tools for JMX test plan file management."""

import asyncio
import math
import os
import tempfile
from typing import Optional

from app.core.config import settings
from app.services.ai.agent.tool_registry import Tool
from app.services.jmeter import jmx_lint
from app.services.jmeter.jmx_generator import JMXGenerator, normalize_scenario
from app.services.jmeter.jmx_parser import parse_jmx, strip_source
from app.services.jmeter.jmx_builder import build_jmx
from app.models.schemas import (
    APIEndpoint, CsvDataFile, ResponseCheck, TestConfig, ExtractionRule, VariableBinding
)

# A closed loop with no pause measures how fast the threads spin, not how users behave.
# Load-limit tests want exactly that spin; the rest default to a user's pace.
DEFAULT_THINK_TIME_MS = {'baseline': 1000, 'ramp_up': 1000, 'stability': 1000, 'custom': 1000}
_MAX_IMPORT_JMX_BYTES = 10 * 1024 * 1024


async def create_jmx(
    test_name: str,
    endpoints: list[dict],
    base_url: str,
    test_type: str = "baseline",
    concurrent_users: int = 10,
    duration_seconds: int = 300,
    ramp_up_seconds: int = 30,
    iterations: Optional[int] = None,
    project_id: Optional[str] = None,
    think_time_ms: Optional[int] = None,
    target_rps: Optional[int] = None,
    step_users: Optional[int] = None,
    step_duration: Optional[int] = None,
    stability_hours: Optional[float] = None,
    csv_data_files: Optional[list[dict]] = None,
) -> dict:
    """Generate a JMeter .jmx test plan from endpoint definitions.

    Args:
        test_name: Name for the test plan.
        endpoints: List of endpoint dicts with keys: name, method, path, headers (optional), body (optional), query_params (optional).
        base_url: Base URL of the target system (e.g. https://httpbin.org).
        test_type: Test type: baseline, concurrency, ramp_up, stress, stability, spike, custom.
        concurrent_users: Number of concurrent users.
        duration_seconds: Test duration in seconds. Use 0 when iterations stops the run.
        ramp_up_seconds: Ramp-up time in seconds.
        iterations: Loop count. With duration_seconds 0 the run stops after this many loops instead of an open loop.
        project_id: Optional project ID for organizing files.
        think_time_ms: Pause between requests; defaults to a user's pace except for load-limit tests.
        target_rps: Cap the total request rate.
        step_users: Users added per step of a ramp_up test.
        step_duration: Seconds per step of a ramp_up test.
        stability_hours: Length of a stability test.
        csv_data_files: Per-user data, as [{"variables": [...], "rows": [[...]]}].
    """
    # Build APIEndpoint objects
    from app.services.execution_lifecycle import validate_id
    project_id = project_id or 'default'
    validate_id(project_id)
    eps = []
    for ep_data in endpoints:
        # Parse extraction rules
        extractions = []
        for ext in ep_data.get("extractions", []) or []:
            extractions.append(ExtractionRule(
                ref_name=ext.get("ref_name", ""),
                extract_type=ext.get("extract_type", "json_path"),
                expression=ext.get("expression", ""),
                default_value=ext.get("default_value", "NOT_FOUND"),
                match_number=ext.get("match_number", 1),
                template=ext.get("template"),
                target_field=ext.get("target_field"),
            ))

        # Parse variable bindings
        bindings = []
        for b in ep_data.get("bindings", []) or []:
            bindings.append(VariableBinding(
                variable_name=b.get("variable_name", ""),
                target_location=b.get("target_location", "header"),
                target_key=b.get("target_key", ""),
                template=b.get("template"),
            ))

        eps.append(APIEndpoint(
            name=ep_data.get("name", "Unnamed"),
            method=ep_data.get("method", "GET"),
            path=ep_data.get("path", "/"),
            description=ep_data.get("description"),
            headers=ep_data.get("headers", {}),
            query_params=ep_data.get("query_params", {}),
            body=ep_data.get("body"),
            content_type=ep_data.get("content_type", "application/json"),
            expected_status=ep_data.get("expected_status", 200),
            response_checks=[ResponseCheck(**check) for check in ep_data.get("response_checks") or []],
            phase=ep_data.get("phase", "iteration"),
            weight=ep_data.get("weight"),
            extractions=extractions,
            bindings=bindings,
            depends_on=ep_data.get("depends_on", []),
            order_hint=ep_data.get("order_hint"),
        ))

    config = TestConfig(
        test_type=test_type,
        concurrent_users=concurrent_users,
        # 300 is this function's default, so an iterations-only call must not also schedule a 300s open loop.
        duration_seconds=0 if iterations and iterations > 0 and duration_seconds == 300 else duration_seconds,
        ramp_up_seconds=ramp_up_seconds,
        iterations=int(iterations) if iterations and int(iterations) > 0 else None,
        think_time_ms=DEFAULT_THINK_TIME_MS.get(test_type, 0) if think_time_ms is None else think_time_ms,
        target_rps=target_rps,
        stability_hours=stability_hours,
        csv_data_files=[CsvDataFile(**item) for item in csv_data_files or []] or None,
        **{key: value for key, value in (('step_users', step_users), ('step_duration', step_duration))
           if value is not None},
    )

    generator = JMXGenerator()
    eps = normalize_scenario(eps)
    jmx_content = generator.generate_basic_jmx(
        endpoints=eps,
        test_config=config,
        base_url=base_url,
        test_name=test_name,
    )
    failures, issues = await asyncio.to_thread(jmx_lint.check, jmx_content)
    if failures:
        # Nothing is saved: an agent fixes its arguments and calls again.
        return {"error": "The plan was not created: " + jmx_lint.describe(failures), "issues": failures}

    import uuid
    plan_id = uuid.uuid4().hex
    jmx_path = await asyncio.to_thread(
        generator.save_jmx, jmx_content, name=test_name, project_id=project_id, plan_id=plan_id
    )
    from app.services.execution_lifecycle import execution_lifecycle
    plan = await execution_lifecycle.register_path(
        jmx_path, project_id=project_id or 'default', name=test_name,
        test_config=config, endpoints_count=len(eps))

    return {
        "jmx_path": jmx_path,
        "test_plan_id": plan.id,
        "test_name": test_name,
        "endpoints_count": len(eps),
        "requests": [endpoint.name for endpoint in eps],  # The labels reports will use.
        "test_type": test_type,
        "concurrent_users": concurrent_users,
        "duration_seconds": config.duration_seconds,
        "iterations": config.iterations,
        "base_url": base_url,
        "validated": True,  # Lint and the JMeter load check ran above.
        "warnings": [issue['message'] for issue in issues],
        "message": f"JMX test plan created at {jmx_path}",
    }


def _prune_jmx_tree(node, *, max_depth: int, max_nodes: int) -> tuple[dict | list, int, bool]:
    state = {"count": 0, "truncated": False}

    def _walk(item, depth: int):
        if isinstance(item, list):
            out = []
            for child in item:
                if state["count"] >= max_nodes:
                    state["truncated"] = True
                    break
                out.append(_walk(child, depth))
            return out
        if isinstance(item, dict):
            state["count"] += 1
            copied = {k: v for k, v in item.items() if k != "children"}
            children = item.get("children")
            if isinstance(children, list):
                if depth >= max_depth:
                    if children:
                        state["truncated"] = True
                        copied["children_omitted"] = len(children)
                    copied["children"] = []
                else:
                    pruned_children = []
                    for child in children:
                        if state["count"] >= max_nodes:
                            state["truncated"] = True
                            break
                        pruned_children.append(_walk(child, depth + 1))
                    copied["children"] = pruned_children
            return copied
        return item

    pruned = _walk(node, 0)
    return pruned, state["count"], state["truncated"]


async def parse_jmx_tree(jmx_path: str, max_depth: int = 6, max_nodes: int = 200) -> dict:
    """Parse a JMX file and return its tree structure (bounded by max_depth and max_nodes).

    Args:
        jmx_path: Path to the .jmx file.
        max_depth: Maximum tree depth to return (default 6).
        max_nodes: Maximum total nodes to return (default 200).
    """
    if not isinstance(jmx_path, str) or not jmx_path.strip():
        return {"error": "Invalid JMX path"}
    try:
        from app.core.config import safe_path
        jmx_path = safe_path(jmx_path)
    except (ValueError, TypeError) as e:
        return {"error": str(e)}

    if not await asyncio.to_thread(os.path.exists, jmx_path):
        return {"error": f"JMX file not found: {jmx_path}"}

    try:
        raw_tree = strip_source(await asyncio.to_thread(parse_jmx, jmx_path))
        depth_cap = max(1, min(int(max_depth or 6), 32))
        nodes_cap = max(1, min(int(max_nodes or 200), 2000))
        tree, node_count, truncated = _prune_jmx_tree(raw_tree, max_depth=depth_cap, max_nodes=nodes_cap)
        return {"tree": tree, "node_count": node_count, "truncated": truncated}
    except Exception as e:
        return {"error": str(e)}


async def get_jmx_content(jmx_path: str, offset: int = 0, limit: int = 20000) -> dict:
    """Read the raw XML content of a JMX file (with pagination to protect LLM context).

    Args:
        jmx_path: Path to the .jmx file.
        offset: Character offset to start reading from (default 0).
        limit: Maximum characters to return (default 20000, max 100000).
    """
    if not isinstance(jmx_path, str) or not jmx_path.strip():
        return {"error": "Invalid JMX path"}
    try:
        from app.core.config import safe_path
        jmx_path = safe_path(jmx_path)
    except (ValueError, TypeError) as e:
        return {"error": str(e)}

    if not os.path.isfile(jmx_path):
        return {"error": f"JMX file not found: {jmx_path}"}

    max_read_bytes = 20 * 1024 * 1024
    start = max(0, int(offset or 0))
    cap = max(1, min(int(limit or 20000), 100000))

    def _read_paginated() -> tuple[str, int, int]:
        parts: list[str] = []
        total_chars = 0
        end = start + cap
        with open(jmx_path, "r", encoding="utf-8") as f:
            size_bytes = os.fstat(f.fileno()).st_size
            if size_bytes > max_read_bytes:
                raise ValueError(f"JMX file exceeds size limit ({size_bytes} > {max_read_bytes} bytes)")
            while True:
                block = f.read(65536)
                if not block:
                    break
                block_start = total_chars
                block_end = block_start + len(block)
                if block_end > start and block_start < end:
                    slice_from = max(0, start - block_start)
                    slice_to = min(len(block), end - block_start)
                    parts.append(block[slice_from:slice_to])
                total_chars = block_end
        return "".join(parts), total_chars, size_bytes

    try:
        import asyncio
        chunk, total_chars, size_bytes = await asyncio.to_thread(_read_paginated)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        return {"error": f"Failed to read JMX file: {e}"}

    truncated = (start + len(chunk)) < total_chars
    return {
        "jmx_path": jmx_path,
        "content": chunk,
        "offset": start,
        "limit": cap,
        "total_chars": total_chars,
        "truncated": truncated,
        "size_bytes": size_bytes,
    }


def _plan_bytes(jmx_path) -> Optional[bytes]:
    from app.core.config import safe_path
    try:
        with open(safe_path(str(jmx_path or ''), allowed_dirs=[settings.TEST_PLANS_DIR]), 'rb') as f:
            return f.read()
    except (OSError, ValueError):
        return None


async def update_preview(args: dict) -> Optional[dict]:
    """The plan's current load next to the requested one, so the user sees what changes (1000 → 0 ms)."""
    import xml.etree.ElementTree as ET
    content = await asyncio.to_thread(_plan_bytes, args.get('jmx_path'))
    if content is None:
        return None
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return None
    props = lambda element: {p.get('name'): (p.text or '').strip() for p in element if p.get('name')}
    group = next((g for g in root.iter() if g.tag.endswith('ThreadGroup') and g.get('enabled') != 'false'), None)
    timer = next((t for t in root.iter() if t.tag.endswith('Timer') and t.get('enabled') != 'false'
                  and 'ConstantTimer.delay' in props(t)), None)
    current = {}
    if group is not None:
        values = props(group)
        for key, prop in (('concurrent_users', 'ThreadGroup.num_threads'), ('ramp_up_seconds', 'ThreadGroup.ramp_time'),
                          ('duration_seconds', 'ThreadGroup.duration')):
            raw_val = values.get(prop, '')
            if raw_val.isascii() and raw_val.isdigit():
                current[key] = int(raw_val)
    if timer is not None:
        values = props(timer)
        try:
            delay = float(values['ConstantTimer.delay']) + float(values.get('RandomTimer.range') or 0) / 2
            if math.isfinite(delay):
                current['think_time_ms'] = round(delay)
        except (ValueError, OverflowError):
            pass
    elif group is not None:
        current['think_time_ms'] = 0  # No timer: requests follow each other at once.
    asked = [key for key in ('concurrent_users', 'ramp_up_seconds', 'duration_seconds', 'think_time_ms')
             if args.get(key) is not None]
    return {'current': {key: current.get(key) for key in asked}} if asked else None


async def extractor_preview(args: dict) -> Optional[dict]:
    """What sets the variable today, which the new JSON path replaces."""
    import xml.etree.ElementTree as ET
    from app.services import trial_run
    content = await asyncio.to_thread(_plan_bytes, args.get('jmx_path'))
    if content is None:
        return None
    try:
        outline = trial_run.outline(content)
    except (ET.ParseError, ValueError):
        return None
    sampler = next((item for item in outline['samplers'] if item['label'] == args.get('sampler')), None)
    existing = next((item for item in (sampler or {}).get('extractors', []) if item['variable'] == args.get('variable')), None)
    return {'current': {'extractor': f"{existing['kind']}: {existing['expression']}" if existing else None}}


async def set_json_extractor(jmx_path: str, sampler: str, variable: str, json_path: str) -> dict:
    """Take ``variable`` from ``sampler``'s JSON response at ``json_path``, replacing whatever set it before.

    Without it an assistant could see that a boundary extractor missed the token, and change nothing.
    """
    from app.core.config import safe_path
    from app.services import trial_run
    try:
        jmx_path = safe_path(jmx_path, allowed_dirs=[settings.TEST_PLANS_DIR])
    except ValueError as e:
        return {"error": str(e), "error_category": "input_error"}
    if not trial_run._SIMPLE_PATH.fullmatch(json_path or ''):
        return {"error": "json_path must be a plain path such as $.data.token", "error_category": "input_error"}
    def _read_bytes(path: str) -> bytes:
        with open(path, "rb") as f:
            return f.read()

    try:
        before = await asyncio.to_thread(_read_bytes, jmx_path)
    except OSError as e:
        return {"error": f"JMX file not found: {e}", "error_category": "input_error"}
    import xml.etree.ElementTree as ET
    try:
        samplers = (await asyncio.to_thread(trial_run.outline, before))['samplers']
    except ValueError as e:
        return {"error": str(e), "error_category": "input_error"}
    except ET.ParseError as e:
        return {"error": f"Invalid JMX XML: {e}", "error_category": "input_error"}
    labels = [item['label'] for item in samplers]
    existing = next((item for item in samplers if item['label'] == sampler), None)
    if existing is None:
        # Exact names only. A short name such as "quotes" can match more than one request,
        # and the caller retries with a name from this list.
        needle = (sampler or "").strip().lower()
        if needle and len(labels) > 50:
            prioritized = [label for label in labels if needle in label.lower()]
            rest = [label for label in labels if needle not in label.lower()]
            shown = (prioritized + rest)[:50]
        else:
            shown = labels[:50]
        available = ", ".join(repr(label) for label in shown) if shown else "(none)"
        if len(labels) > len(shown):
            available += (
                f" (+{len(labels) - len(shown)} more; call parse_jmx_tree or "
                "get_jmx_content to inspect all requests)"
            )
        return {
            "error": f"No request named {sampler!r} in the plan. Available requests: {available}",
            "available_requests": labels,
            "error_category": "input_error",
        }
    replaced = next((item for item in existing['extractors'] if item['variable'] == variable), None)
    try:
        content = await asyncio.to_thread(
            trial_run.with_json_extractor, before, sampler, variable, json_path, replace=replaced is not None
        )
    except ValueError as e:
        return {"error": str(e), "error_category": "input_error"}
    failures, _issues = await asyncio.to_thread(jmx_lint.check, content.decode("utf-8"))
    if failures:
        return {"error": "The plan was not changed: " + jmx_lint.describe(failures), "issues": failures}

    def _atomic_write_bytes() -> None:
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=os.path.dirname(os.path.abspath(jmx_path)),
                prefix=".jmx_",
                suffix=".tmp",
                delete=False,
            ) as f:
                temp_path = f.name
                f.write(content)
            os.replace(temp_path, jmx_path)
        finally:
            if temp_path and os.path.exists(temp_path):
                os.remove(temp_path)

    await asyncio.to_thread(_atomic_write_bytes)
    return {"jmx_path": jmx_path, "updated": True, "sampler": sampler, "variable": variable, "json_path": json_path,
            "replaced": {"kind": replaced["kind"], "expression": replaced["expression"]} if replaced else None}


async def list_test_plans(project_id: Optional[str] = None) -> dict:
    """List the test plans in the app, optionally of one project, with the IDs other tools take."""
    from app.services.storage import store
    return {"test_plans": [
        {"test_plan_id": plan.id, "name": plan.name, "project_id": plan.project_id, "jmx_path": plan.jmx_path,
         "test_type": plan.test_config.test_type.value}
        for plan in store.test_plans.values() if project_id is None or plan.project_id == project_id]}


async def validate_jmx(jmx_path: str) -> dict:
    """Validate a JMX file by parsing it and checking structure.

    Args:
        jmx_path: Path to the .jmx file to validate.
    """
    try:
        from app.core.config import safe_path
        jmx_path = safe_path(jmx_path)
    except ValueError as e:
        return {"valid": False, "error": str(e)}

    if not await asyncio.to_thread(os.path.exists, jmx_path):
        return {"valid": False, "error": f"File not found: {jmx_path}"}

    def _read_and_lint() -> tuple[str, list]:
        with open(jmx_path, "r", encoding="utf-8") as stream:
            text = stream.read()
        return text, jmx_lint.lint(text)

    try:
        content, issues = await asyncio.to_thread(_read_and_lint)
        failures = jmx_lint.errors(issues)
        # A plan with its problems found already needs no JMeter start to confirm them.
        loaded = await asyncio.to_thread(jmx_lint.load_check, content) if not failures else None
        return {
            "valid": not failures and (loaded is None or loaded['ok'] is not False),
            "issues": [issue['message'] for issue in failures],
            "warnings": [issue['message'] for issue in issues if issue['severity'] == 'warning'],
            "jmeter_load": loaded,
        }
    except Exception as e:
        return {"valid": False, "error": str(e)}


async def update_jmx(
    jmx_path: str,
    test_type: str = None,
    concurrent_users: int = None,
    duration_seconds: int = None,
    ramp_up_seconds: int = None,
    think_time_ms: int = None,
) -> dict:
    """Update parameters on an existing JMX file by parsing, modifying, and rebuilding.

    Args:
        jmx_path: Path to the .jmx file.
        test_type: New test type.
        concurrent_users: New concurrent user count.
        duration_seconds: New duration in seconds.
        ramp_up_seconds: New ramp-up time.
        think_time_ms: New think time.
    """
    try:
        from app.core.config import safe_path
        jmx_path = safe_path(jmx_path, allowed_dirs=[settings.TEST_PLANS_DIR])
    except ValueError as e:
        return {"error": str(e)}

    if not await asyncio.to_thread(os.path.exists, jmx_path):
        return {"error": f"JMX file not found: {jmx_path}"}

    try:
        tree = await asyncio.to_thread(parse_jmx, jmx_path)

        def _walk(node):
            """Yield all nodes in the JMX tree at any depth."""
            if isinstance(node, dict):
                yield node
                for c in node.get("children", []) or []:
                    yield from _walk(c)

        # ThreadGroups are nested under TestPlan — search recursively,
        # not just the top level.
        thread_groups = [
            n for n in _walk(tree) if "ThreadGroup" in n.get("testclass", "")
        ]
        if not thread_groups and any(
            v is not None for v in (concurrent_users, duration_seconds, ramp_up_seconds)
        ):
            return {"error": "No ThreadGroup found in JMX file"}

        for field_name, field_val, min_val in (
            ("concurrent_users", concurrent_users, 1),
            ("ramp_up_seconds", ramp_up_seconds, 0),
            ("duration_seconds", duration_seconds, 0),
            ("think_time_ms", think_time_ms, 0),
        ):
            if field_val is not None:
                if isinstance(field_val, bool) or not isinstance(field_val, int) or field_val < min_val:
                    return {"error": f"{field_name} must be an integer >= {min_val}"}

        applied: dict = {}
        skipped: list = []

        for tg in thread_groups:
            props = tg.get("properties", {})
            if concurrent_users is not None:
                if "ThreadGroup.num_threads" in props:
                    props["ThreadGroup.num_threads"] = str(concurrent_users)
                    applied["concurrent_users"] = concurrent_users
                else:
                    skipped.append("concurrent_users")
            if ramp_up_seconds is not None:
                if "ThreadGroup.ramp_time" in props:
                    props["ThreadGroup.ramp_time"] = str(ramp_up_seconds)
                    applied["ramp_up_seconds"] = ramp_up_seconds
                else:
                    skipped.append("ramp_up_seconds")
            if duration_seconds is not None:
                if "ThreadGroup.duration" in props:
                    props["ThreadGroup.duration"] = str(duration_seconds)
                    applied["duration_seconds"] = duration_seconds
                else:
                    skipped.append("duration_seconds")
                if "ThreadGroup.scheduler" in props:
                    props["ThreadGroup.scheduler"] = duration_seconds > 0

        # Think time lives in timer elements (ConstantTimer / *RandomTimer all
        # store the delay under the "ConstantTimer.delay" property in JMX).
        if think_time_ms is not None:
            timer_found = False
            for node in _walk(tree):
                if "Timer" in node.get("testclass", ""):
                    tprops = node.get("properties", {})
                    if "ConstantTimer.delay" in tprops:
                        if "RandomTimer.range" in tprops:
                            # The same spread new plans get (±25%). Left alone, a range of 500 kept a
                            # think time set to 0 at 0-500 ms.
                            low, spread = round(think_time_ms * 0.75), think_time_ms * 0.5
                            tprops["ConstantTimer.delay"] = str(low)
                            tprops["RandomTimer.range"] = str(float(spread))
                            if node.get("testclass") == "UniformRandomTimer":
                                node["testname"] = f"Think Time: {low}-{round(low + spread)}ms"
                        else:
                            tprops["ConstantTimer.delay"] = str(think_time_ms)
                        timer_found = True
            if not timer_found and think_time_ms > 0:
                # A plan made for a target rate has no timer; a timer on each thread group delays every
                # request in it, with the spread new plans get.
                low, spread = round(think_time_ms * 0.75), think_time_ms * 0.5
                for tg in thread_groups:
                    tg.setdefault("children", []).insert(0, {
                        "testclass": "UniformRandomTimer", "testname": f"Think Time: {low}-{round(low + spread)}ms",
                        "enabled": True, "children": [],
                        "properties": {"ConstantTimer.delay": str(low), "RandomTimer.range": str(float(spread))}})
                timer_found = bool(thread_groups)
            if timer_found or think_time_ms == 0:  # No timer is already no think time.
                applied["think_time_ms"] = think_time_ms
            else:
                skipped.append("think_time_ms")

        new_xml = await asyncio.to_thread(build_jmx, tree)
        # The changed plan passes the same checks as a new one, or the file stays as it was.
        failures, _issues = await asyncio.to_thread(jmx_lint.check, new_xml)
        if failures:
            return {"error": "The plan was not changed: " + jmx_lint.describe(failures), "issues": failures}

        def _atomic_write_text() -> None:
            temp_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=os.path.dirname(os.path.abspath(jmx_path)),
                    prefix=".jmx_",
                    suffix=".tmp",
                    delete=False,
                ) as f:
                    temp_path = f.name
                    f.write(new_xml)
                os.replace(temp_path, jmx_path)  # A failed write leaves the old plan whole.
            finally:
                if temp_path and os.path.exists(temp_path):
                    os.remove(temp_path)

        await asyncio.to_thread(_atomic_write_text)
        await _record_load(jmx_path, applied)

        result = {
            "jmx_path": jmx_path,
            "updated": True,
            "applied": applied,
            "skipped": sorted(set(skipped)),
        }
        if test_type is not None:
            # test_type changes the whole load profile (thread group type,
            # timers, durations) — it cannot be patched onto an existing plan.
            result["note"] = (
                f"test_type='{test_type}' was NOT applied: changing test type "
                "requires generating a new plan with create_jmx."
            )
        return result
    except Exception as e:
        return {"error": str(e)}


async def _record_load(jmx_path: str, applied: dict) -> None:
    """Keep the plan's saved settings, which the app shows, in step with what its file now runs."""
    from app.services.execution_lifecycle import execution_lifecycle
    from app.services.storage import store
    fields = {key: value for key, value in applied.items()
              if key in ('concurrent_users', 'duration_seconds', 'ramp_up_seconds', 'think_time_ms')}
    if not fields:
        return
    target = os.path.normcase(os.path.realpath(jmx_path))
    for plan in list(store.test_plans.values()):
        if plan.jmx_path and os.path.normcase(os.path.realpath(plan.jmx_path)) == target:
            config = plan.test_config.model_copy(update=fields)
            await execution_lifecycle.register_plan(plan.model_copy(update={'test_config': config}))


async def import_jmx(source_path: str, project_id: str = "default",
                     target_name: str = "") -> dict:
    """Import an externally created JMX file into the project's test_plans directory.

    Args:
        source_path: Absolute path to the .jmx file on disk.
        project_id: Target project ID.
        target_name: Name for the imported test plan.
    """
    from app.core.config import safe_path
    from app.services.execution_lifecycle import execution_lifecycle, validate_id
    try:
        validate_id(project_id)
        source_path = safe_path(source_path)
        name = target_name or os.path.splitext(os.path.basename(source_path))[0]
        target_dir = os.path.join(settings.TEST_PLANS_DIR, project_id)
        target_path = safe_path(os.path.join(target_dir, f"{name}.jmx"), allowed_dirs=[settings.TEST_PLANS_DIR])
        target_path = safe_path(target_path, allowed_dirs=[target_dir])
    except ValueError as error:
        return {"error": str(error)}

    if not await asyncio.to_thread(os.path.exists, source_path):
        return {"error": f"Source file not found: {source_path}"}

    if not source_path.endswith(".jmx"):
        return {"error": "File must be a .jmx file"}

    try:
        source_size = await asyncio.to_thread(os.path.getsize, source_path)
    except OSError as error:
        return {"error": str(error)}
    if source_size > _MAX_IMPORT_JMX_BYTES:
        return {"error": f"JMX file too large (max {_MAX_IMPORT_JMX_BYTES // (1024 * 1024)} MB)"}

    try:
        # Validate the source before creating a destination; existing files are
        # never overwritten or deleted on validation failure.
        await asyncio.to_thread(parse_jmx, source_path)
    except Exception as error:
        return {"error": f"Invalid JMX import: {error}"}
    from app.services.storage import store
    if project_id != "default" and store.get_project(project_id) is None:
        return {"error": f"Project not found: {project_id}"}
    from pathlib import Path

    def _copy_jmx_exclusive() -> None:
        source_content = Path(source_path).read_bytes()
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        with open(target_path, "xb") as destination:
            destination.write(source_content)

    try:
        await asyncio.to_thread(_copy_jmx_exclusive)
    except (ValueError, OSError) as error:
        return {"error": str(error)}
    reg_task = asyncio.create_task(
        execution_lifecycle.register_path(target_path, project_id=project_id, name=name)
    )
    try:
        plan = await asyncio.shield(reg_task)
    except BaseException:
        # Wait for registration to settle before deciding whether to remove target_path
        # so cancellation after DB commit never deletes a durably registered JMX.
        while not reg_task.done():
            try:
                await asyncio.shield(reg_task)
            except BaseException:
                pass
        reg_succeeded = not reg_task.cancelled() and reg_task.exception() is None
        if not reg_succeeded:
            try:
                real_target = os.path.realpath(target_path)
                registered = any(
                    getattr(existing, "jmx_path", None) and os.path.realpath(existing.jmx_path) == real_target
                    for existing in store.test_plans.values()
                )
                if not registered and os.path.isfile(target_path):
                    os.remove(target_path)
            except OSError:
                pass
        raise

    return {
        "source_path": source_path,
        "jmx_path": target_path,  # Named as every other tool names a plan file, for execute_test and the rest.
        "test_plan_id": plan.id,
        "project_id": project_id,
        "message": f"JMX file imported to {target_path}",
    }


# Tool definitions
jmx_tools = [
    Tool(
        name="create_jmx",
        description="Generate a JMeter .jmx test plan from API endpoint definitions and save it. Includes ordering, extractors, assertions and the load shape of the test type. It checks the plan and has JMeter load it before saving, so the plan needs no further validation; a plan with errors is refused with the issues to fix.",
        parameters={
            "type": "object",
            "properties": {
                "test_name": {"type": "string", "description": "Name for the test plan"},
                "endpoints": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "Endpoint name"},
                            "method": {"type": "string", "enum": ["GET", "POST", "PUT", "DELETE", "PATCH"], "description": "HTTP method"},
                            "path": {"type": "string", "description": "URL path, e.g. /api/users"},
                            "headers": {"type": "object", "description": "Request headers"},
                            "query_params": {"type": "object", "description": "Query parameters"},
                            "body": {"type": ["object", "array", "string"], "description": "Request body: JSON object or array, an object for form posts, or a raw string"},
                            "content_type": {"type": "string", "description": "Content-Type header. Use application/x-www-form-urlencoded for form posts"},
                            "expected_status": {"type": "integer", "description": "HTTP status this request must return, as documented: often 201 for create, 204 for delete. Default 200"},
                            "response_checks": {
                                "type": "array", "items": {
                                    "type": "object",
                                    "properties": {
                                        "json_path": {"type": "string", "description": "JSON Path, e.g. $.code"},
                                        "expected": {"type": "string", "description": "Expected value. Omit it to require only that the field exists; do not write *"},
                                    },
                                    "required": ["json_path"],
                                },
                                "description": "Business results to check in the response body; an HTTP 200 can still be a failure",
                            },
                            "phase": {"type": "string", "enum": ["iteration", "once_per_user", "setup"], "description": "iteration: every loop (default). once_per_user: login. setup: once before the load, for shared preparation; its variables do not reach other requests"},
                            "weight": {"type": "integer", "description": "Percent of iterations that run this request, for traffic mixes. Only for requests whose share the document states. Adjacent requests with the same weight run or skip together, so use it on several steps only when the document says they share that share"},
                            "depends_on": {
                                "type": "array", "items": {"type": "string"},
                                "description": "Names of upstream endpoints this one depends on (e.g., ['Login'])"
                            },
                            "order_hint": {"type": "integer", "description": "Execution order hint (lower = earlier)"},
                            "extractions": {
                                "type": "array", "items": {
                                    "type": "object",
                                    "properties": {
                                        "ref_name": {"type": "string", "description": "Variable name, e.g. auth_token"},
                                        "extract_type": {"type": "string", "enum": ["json_path", "regex", "boundary", "xpath", "header"], "description": "Extraction method"},
                                        "expression": {"type": "string", "description": "Extraction expression. JSON path: $.data.token. Regex: \"token\":\"([^\"]+)\". Boundary: left=access_token\"|\"right=\"\""},
                                        "default_value": {"type": "string", "description": "Default if extraction fails"},
                                        "match_number": {"type": "integer", "description": "Which match to use (0=random, 1=first)"},
                                        "template": {"type": "string", "description": "Template for regex groups, e.g. $1$"},
                                        "target_field": {"type": "string", "description": "Target field for header extractions (Set-Cookie, Authorization, etc.)"},
                                    },
                                    "required": ["ref_name", "extract_type", "expression"],
                                },
                                "description": "Variables to extract from this endpoint's response"
                            },
                            "bindings": {
                                "type": "array", "items": {
                                    "type": "object",
                                    "properties": {
                                        "variable_name": {"type": "string", "description": "Variable to inject (must match an extraction ref_name from upstream). For a path variable, write /orders/{id} in path and bind target_location path, target_key id"},
                                        "target_location": {"type": "string", "enum": ["header", "path", "query", "body", "url"], "description": "Where to inject the variable"},
                                        "target_key": {"type": "string", "description": "Key name: header name, query param name, body field name, or URL path placeholder"},
                                        "template": {"type": "string", "description": "Custom template. Default: ${variable_name}. Example: 'Bearer ${auth_token}'"},
                                    },
                                    "required": ["variable_name", "target_location"],
                                },
                                "description": "Variable bindings to inject into this request from upstream extractions"
                            },
                        },
                        "required": ["name", "method", "path"],
                    },
                    "description": "List of API endpoints to test, with optional dependency and extraction metadata",
                },
                "base_url": {"type": "string", "description": "Base URL of the target system"},
                "test_type": {"type": "string", "enum": ["baseline", "concurrency", "ramp_up", "stress", "stability", "spike", "custom"], "description": "Type of performance test"},
                "concurrent_users": {"type": "integer", "description": "Number of concurrent users (default 10)"},
                "duration_seconds": {"type": "integer", "description": "Test duration in seconds (default 300). Set 0 when iterations should stop the run"},
                "ramp_up_seconds": {"type": "integer", "description": "Ramp-up time in seconds (default 30)"},
                "iterations": {"type": "integer", "description": "Stop after this many loops. Use with duration_seconds 0; omit for an open loop limited by duration"},
                "project_id": {"type": "string", "description": "Optional project ID for organizing files"},
                "think_time_ms": {"type": "integer", "description": "Pause between requests. Default 1000 for baseline, ramp_up, stability and custom; 0 for concurrency, stress and spike"},
                "target_rps": {"type": "integer", "description": "Cap on total requests per second"},
                "step_users": {"type": "integer", "description": "ramp_up: users added per step"},
                "step_duration": {"type": "integer", "description": "ramp_up: seconds per step"},
                "stability_hours": {"type": "number", "description": "stability: test length in hours"},
                "csv_data_files": {
                    "type": "array", "items": {
                        "type": "object",
                        "properties": {
                            "variables": {"type": "array", "items": {"type": "string"}, "description": "Column variable names"},
                            "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}, "description": "Data rows from the document"},
                            "filename": {"type": "string", "description": "Existing file in test_data, instead of rows"},
                        },
                        "required": ["variables"],
                    },
                    "description": "Per-user data such as several accounts. Reference columns as ${name}",
                },
            },
            "required": ["test_name", "endpoints", "base_url"],
        },
        handler=create_jmx,
        risk='draft',
    ),
    Tool(
        name="parse_jmx_tree",
        description="Parse a JMX file and return its tree structure (test plan → thread groups → HTTP samplers → assertions).",
        parameters={
            "type": "object",
            "properties": {
                "jmx_path": {"type": "string", "description": "Path to the .jmx file"},
                "max_depth": {"type": "integer", "minimum": 1, "maximum": 32, "default": 6},
                "max_nodes": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 200},
            },
            "required": ["jmx_path"],
        },
        handler=parse_jmx_tree,
    ),
    Tool(
        name="get_jmx_content",
        description="Read the raw XML content of a JMX file with character offset/limit pagination.",
        parameters={
            "type": "object",
            "properties": {
                "jmx_path": {"type": "string", "description": "Path to the .jmx file"},
                "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "Start character offset"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100000, "default": 20000, "description": "Max characters to return"},
            },
            "required": ["jmx_path"],
        },
        handler=get_jmx_content,
    ),
    Tool(
        name="list_test_plans",
        description="List the test plans in the app with their test_plan_id and jmx_path, optionally of one project.",
        parameters={
            "type": "object",
            "properties": {"project_id": {"type": "string", "description": "Only this project's plans"}},
        },
        handler=list_test_plans,
    ),
    Tool(
        name="validate_jmx",
        description="Check a JMX file: broken structure, assertions that check nothing, unresolved variables and paths, and whether JMeter can load it.",
        parameters={
            "type": "object",
            "properties": {
                "jmx_path": {"type": "string", "description": "Path to the .jmx file to validate"},
            },
            "required": ["jmx_path"],
        },
        handler=validate_jmx,
    ),
    Tool(
        name="update_jmx",
        description="Update test parameters (concurrent users, duration, ramp-up, think time) on an existing JMX file.",
        parameters={
            "type": "object",
            "properties": {
                "jmx_path": {"type": "string", "description": "Path to the .jmx file to update"},
                "test_type": {"type": "string", "enum": ["baseline", "concurrency", "ramp_up", "stress", "stability", "spike", "custom"], "description": "NOT applied by this tool — changing test type requires create_jmx on a new plan"},
                "concurrent_users": {"type": "integer", "description": "New concurrent user count"},
                "duration_seconds": {"type": "integer", "description": "New duration in seconds"},
                "ramp_up_seconds": {"type": "integer", "description": "New ramp-up time in seconds"},
                "think_time_ms": {"type": "integer", "description": "New think time in milliseconds"},
            },
            "required": ["jmx_path"],
        },
        handler=update_jmx,
        risk='write',
        preview=update_preview,
    ),
    Tool(
        name="set_json_extractor",
        description="Set where a variable comes from: take it from one request's JSON response at a JSON path. "
                    "Replaces the extractor (JSON, regex or boundary) that set it before, or adds one. "
                    "Use it when a trial run shows a later request failing because a variable was not extracted.",
        parameters={
            "type": "object",
            "properties": {
                "jmx_path": {"type": "string", "description": "Path to the .jmx file"},
                "sampler": {"type": "string", "description": "Exact request name from create_jmx, such as GET /api/quotes. A partial name is rejected; the error lists the plan's request names"},
                "variable": {"type": "string", "description": "Variable name later requests use as ${name}"},
                "json_path": {"type": "string", "description": "Plain JSON path in that response, e.g. $.data.token"},
            },
            "required": ["jmx_path", "sampler", "variable", "json_path"],
        },
        handler=set_json_extractor,
        risk='write',
        preview=extractor_preview,
    ),
    Tool(
        name="import_jmx",
        description="Register a .jmx file as a test plan of a project: it is checked, then copied under the project's "
                    "plans folder. The source must already be inside the app's test plans folder (for example "
                    "where the user saved or uploaded it); files elsewhere on the machine are refused.",
        parameters={
            "type": "object",
            "properties": {
                "source_path": {"type": "string", "description": "Absolute path of the .jmx file, inside the test plans folder"},
                "project_id": {"type": "string", "description": "Target project ID (default: 'default')"},
                "target_name": {"type": "string", "description": "Name for the imported test plan"},
            },
            "required": ["source_path"],
        },
        handler=import_jmx,
        risk='draft',
    ),
]
