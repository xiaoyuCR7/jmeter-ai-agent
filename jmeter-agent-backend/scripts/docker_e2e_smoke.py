#!/usr/bin/env python3
"""End-to-end Docker smoke test for headless deployment (E2E-1 & E2E-2).

Uses only Python standard library modules so it can run directly in CI without
installing backend dependencies on the host runner.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import time
from pathlib import Path

OVER_BUDGET_JMX = """<?xml version="1.0" ?>
<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">
  <hashTree>
    <TestPlan guiclass="TestPlanGui" testclass="TestPlan" testname="Smoke Over Budget Plan" enabled="true">
      <stringProp name="TestPlan.comments"/>
      <boolProp name="TestPlan.functional_mode">false</boolProp>
      <boolProp name="TestPlan.tearDown_on_shutdown">true</boolProp>
      <boolProp name="TestPlan.serialize_threadgroups">false</boolProp>
      <elementProp name="TestPlan.user_defined_variables" elementType="Arguments" guiclass="ArgumentsPanel" testclass="Arguments" testname="User Defined Variables" enabled="true">
        <collectionProp name="Arguments.arguments"/>
      </elementProp>
    </TestPlan>
    <hashTree>
      <ConfigTestElement guiclass="HttpDefaultsGui" testclass="ConfigTestElement" testname="HTTP Request Defaults" enabled="true">
        <stringProp name="HTTPSampler.protocol">https</stringProp>
        <stringProp name="HTTPSampler.domain">staging.example.com</stringProp>
        <stringProp name="HTTPSampler.port"/>
        <stringProp name="HTTPSampler.path"/>
        <stringProp name="HTTPSampler.contentEncoding"/>
      </ConfigTestElement>
      <hashTree/>
      <ThreadGroup guiclass="ThreadGroupGui" testclass="ThreadGroup" testname="Over Budget Group" enabled="true">
        <stringProp name="ThreadGroup.on_sample_error">continue</stringProp>
        <elementProp name="ThreadGroup.main_controller" elementType="LoopController" guiclass="LoopControlPanel" testclass="LoopController" testname="Loop Controller" enabled="true">
          <boolProp name="LoopController.continue_forever">false</boolProp>
          <intProp name="LoopController.loops">-1</intProp>
        </elementProp>
        <stringProp name="ThreadGroup.num_threads">10</stringProp>
        <stringProp name="ThreadGroup.ramp_time">5</stringProp>
        <boolProp name="ThreadGroup.scheduler">true</boolProp>
        <stringProp name="ThreadGroup.duration">30</stringProp>
        <stringProp name="ThreadGroup.delay">0</stringProp>
      </ThreadGroup>
      <hashTree>
        <HTTPSamplerProxy guiclass="HttpTestSampleGui" testclass="HTTPSamplerProxy" testname="health" enabled="true">
          <stringProp name="HTTPSampler.domain"/>
          <stringProp name="HTTPSampler.port"/>
          <stringProp name="HTTPSampler.protocol"/>
          <stringProp name="HTTPSampler.path">/api/health</stringProp>
          <stringProp name="HTTPSampler.method">GET</stringProp>
          <elementProp name="HTTPsampler.Arguments" elementType="Arguments" guiclass="HTTPArgumentsPanel" testclass="Arguments" testname="User Defined Variables" enabled="true">
            <collectionProp name="Arguments.arguments"/>
          </elementProp>
        </HTTPSamplerProxy>
        <hashTree/>
      </hashTree>
    </hashTree>
  </hashTree>
</jmeterTestPlan>
"""


def _run_cmd(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, capture_output=True, check=check)


def _dump_logs(container_id: str | None) -> None:
    if not container_id:
        return
    proc = _run_cmd(["docker", "logs", container_id], check=False)
    sys.stderr.write(f"\n--- docker logs ({container_id}) ---\n")
    if proc.stdout:
        sys.stderr.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    sys.stderr.write("--- end docker logs ---\n")


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    host: str | None = None,
    token: str | None = None,
    json_body: dict | None = None,
    timeout: float = 20.0,
) -> tuple[int, str]:
    headers: dict[str, str] = {}
    if host is not None:
        headers["Host"] = host
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    body_bytes: bytes | None = None
    if json_body is not None:
        body_bytes = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        return resp.status, data
    finally:
        conn.close()


def _start_container(args: argparse.Namespace, container_name: str) -> str:
    cmd = [
        "docker",
        "run",
        "-d",
        "--name",
        container_name,
        "-p",
        f"127.0.0.1:{args.port}:{args.port}",
        "-v",
        f"{args.data_dir}:/app/data",
        "-v",
        f"{args.plans_dir}:/app/test_plans",
        "-v",
        f"{args.reports_dir}:/app/reports",
        "-v",
        f"{args.test_data_dir}:/app/test_data",
        "-v",
        f"{args.capacity_dir}:/app/capacity_searches",
        "-v",
        f"{args.policy_file}:/app/policy.yaml:ro",
        "-e",
        "DEPLOY_MODE=headless",
        "-e",
        "HOST=0.0.0.0",
        "-e",
        f"PORT={args.port}",
        "-e",
        f"ALLOWED_HOSTS={json.dumps([args.allowed_host])}",
        "-e",
        f"MCP_API_TOKENS={json.dumps([args.mcp_token])}",
        "-e",
        f"APPROVAL_API_TOKEN={args.approval_token}",
        "-e",
        "POLICY_FILE=/app/policy.yaml",
        args.image,
    ]
    proc = _run_cmd(cmd, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"docker run failed: {proc.stderr.strip()}")
    container_id = proc.stdout.strip()
    if not container_id:
        raise RuntimeError("docker run succeeded without returning a container ID")
    return container_id


def _wait_healthy(container_id: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    last_status = "unknown"
    while time.monotonic() < deadline:
        proc = _run_cmd(
            [
                "docker",
                "inspect",
                "--format",
                "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
                container_id,
            ],
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"docker inspect failed: {proc.stderr.strip()}")
        state, health = proc.stdout.strip().split("|", 1)
        last_status = f"{state}/{health}"
        if state in {"exited", "dead"}:
            raise RuntimeError(f"Container exited unexpectedly (state={state})")
        if health == "healthy":
            return
        time.sleep(2.0)
    raise RuntimeError(f"Timed out waiting for container to become healthy (last={last_status})")


def _verify_in_container_loopback_health(container_id: str, port: int) -> None:
    probe = (
        f"import urllib.request; "
        f"r = urllib.request.urlopen('http://127.0.0.1:{port}/health', timeout=5); "
        f"assert r.status == 200, r.status"
    )
    proc = _run_cmd(["docker", "exec", container_id, "python", "-c", probe], check=False)
    if proc.returncode != 0:
        raise AssertionError(
            f"In-container loopback /health probe failed: {proc.stderr.strip() or proc.stdout.strip()}"
        )


def _verify_headless_writable_paths(container_id: str) -> None:
    """The jmeter user must be able to write logs and the default model-config file."""
    probe = (
        "import os, tempfile\n"
        "log_dir = '/app/logs'\n"
        "if not os.access(log_dir, os.W_OK):\n"
        "    raise SystemExit(f'not writable: {log_dir}')\n"
        "log_path = os.path.join(log_dir, 'writability.check')\n"
        "with open(log_path, 'w', encoding='utf-8') as handle:\n"
        "    handle.write('ok')\n"
        "os.remove(log_path)\n"
        "config_path = os.environ.get('AI_MODELS_CONFIG_FILE', '')\n"
        "if not config_path.startswith('/app/data/'):\n"
        "    raise SystemExit(f'AI_MODELS_CONFIG_FILE is not under /app/data: {config_path!r}')\n"
        "parent = os.path.dirname(config_path) or '.'\n"
        "os.makedirs(parent, exist_ok=True)\n"
        "fd, temporary = tempfile.mkstemp(dir=parent, prefix='.ai_models_')\n"
        "os.close(fd)\n"
        "os.remove(temporary)\n"
    )
    proc = _run_cmd(["docker", "exec", container_id, "python", "-c", probe], check=False)
    if proc.returncode != 0:
        raise AssertionError(
            "Headless log/model paths are not writable by the container user: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )


def _assert_status(actual: int, expected: int, label: str, body: str) -> None:
    if actual != expected:
        raise AssertionError(f"{label}: expected HTTP {expected}, got {actual}. Body: {body}")


def run_smoke(args: argparse.Namespace) -> None:
    plans_dir = Path(args.plans_dir)
    data_dir = Path(args.data_dir)
    jmx_file = plans_dir / "smoke_over_budget.jmx"
    jmx_file.write_text(OVER_BUDGET_JMX, encoding="utf-8")
    jmx_file.chmod(0o644)

    container_id: str | None = None
    first_name = f"{args.container_name}-1"
    second_name = f"{args.container_name}-2"

    try:
        # Step 1: Start container on non-default port with ALLOWED_HOSTS excluding 127.0.0.1
        print(f"[1/4] Starting container {first_name} on PORT={args.port} ...")
        container_id = _start_container(args, first_name)
        _wait_healthy(container_id, args.timeout)

        # Verify in-container loopback /health exemption (127.0.0.1 is NOT in ALLOWED_HOSTS)
        _verify_in_container_loopback_health(container_id, args.port)
        _verify_headless_writable_paths(container_id)
        # Verify host-side /health reachability using the configured allowed host
        status, body = _http_request(args.port, "GET", "/health", host=args.allowed_host)
        _assert_status(status, 200, "host-side /health probe", body)
        print("  OK: container healthy; in-container loopback and host-side /health returned 200")

        # Step 2: E2E-2 headless security boundaries
        print("[2/4] Verifying headless security boundaries (401/400/403) ...")
        status, body = _http_request(args.port, "GET", "/api/v1/approvals", host=args.allowed_host)
        _assert_status(status, 401, "missing token", body)

        status, body = _http_request(
            args.port, "GET", "/api/v1/approvals", host="evil.example.com", token=args.mcp_token
        )
        _assert_status(status, 400, "disallowed Host header", body)

        status, body = _http_request(
            args.port, "GET", "/api/v1/approvals", host=args.allowed_host, token=args.mcp_token
        )
        _assert_status(status, 200, "MCP token GET /api/v1/approvals", body)

        status, body = _http_request(
            args.port,
            "POST",
            "/api/v1/approvals/nonexistent/decide",
            host=args.allowed_host,
            token=args.mcp_token,
            json_body={"approved": True},
        )
        _assert_status(status, 403, "MCP token POST /approvals/.../decide", body)

        status, body = _http_request(
            args.port,
            "PUT",
            "/api/v1/system/paths",
            host=args.allowed_host,
            token=args.mcp_token,
            json_body={},
        )
        _assert_status(status, 403, "MCP token PUT /api/v1/system/paths", body)
        print("  OK: 401 / 400 / 200 / 403 security boundaries verified")

        # Step 3: Real JMX + policy interception + SQLite persistence
        print("[3/4] Calling MCP initialize + execute_test on over-budget .jmx ...")
        status, body = _http_request(
            args.port,
            "POST",
            "/api/v1/mcp",
            host=args.allowed_host,
            token=args.mcp_token,
            json_body={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "docker-smoke", "version": "1.0"},
                },
            },
        )
        _assert_status(status, 200, "MCP initialize", body)
        init_payload = json.loads(body)
        if "result" not in init_payload or "protocolVersion" not in init_payload["result"]:
            raise AssertionError(f"Unexpected MCP initialize response: {body}")

        started = time.monotonic()
        status, body = _http_request(
            args.port,
            "POST",
            "/api/v1/mcp",
            host=args.allowed_host,
            token=args.mcp_token,
            json_body={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "execute_test",
                    "arguments": {"jmx_path": "/app/test_plans/smoke_over_budget.jmx"},
                },
            },
        )
        elapsed = time.monotonic() - started
        _assert_status(status, 200, "MCP tools/call execute_test", body)
        if elapsed > 15.0:
            raise AssertionError(f"execute_test blocked for {elapsed:.1f}s (expected immediate fail-fast)")

        call_result = json.loads(body)["result"]
        if call_result.get("isError") is not True:
            raise AssertionError(f"Expected isError=True for over-budget JMX, got: {body}")
        tool_payload = json.loads(call_result["content"][0]["text"])
        data = tool_payload.get("data") or {}
        reason = str(data.get("reason") or "")
        if data.get("status") != "approval_required" or not data.get("ticket_id"):
            raise AssertionError(f"Expected approval_required with ticket_id, got: {tool_payload}")
        if "max_threads" not in reason.lower():
            raise AssertionError(f"Expected thread-budget rejection reason (max_threads), got: {reason!r}")
        ticket_id = data["ticket_id"]

        db_path = data_dir / "jmeter_agent.db"
        if not db_path.is_file() or db_path.stat().st_size == 0:
            raise AssertionError(f"Expected non-empty SQLite DB in mounted volume: {db_path}")
        print(
            f"  OK: ticket_id={ticket_id} (reason={reason}) persisted to "
            f"{db_path} ({db_path.stat().st_size} bytes) in {elapsed:.2f}s"
        )

        # Step 4: Replace container and verify ticket persistence + 200/409 decide flow
        print("[4/4] Replacing container to verify SQLite volume persistence and 200/409 decide ...")
        _run_cmd(["docker", "rm", "-f", container_id], check=True)
        container_id = None

        container_id = _start_container(args, second_name)
        _wait_healthy(container_id, args.timeout)

        status, body = _http_request(
            args.port, "GET", "/api/v1/approvals", host=args.allowed_host, token=args.mcp_token
        )
        _assert_status(status, 200, "GET /api/v1/approvals after replacement", body)
        tickets = json.loads(body)
        matched = [t for t in tickets if t.get("ticket_id") == ticket_id]
        if not matched or matched[0].get("status") != "pending":
            raise AssertionError(f"Ticket {ticket_id} missing or not pending after container replacement: {tickets}")

        status, body = _http_request(
            args.port,
            "POST",
            f"/api/v1/approvals/{ticket_id}/decide",
            host=args.allowed_host,
            token=args.approval_token,
            json_body={"approved": True},
        )
        _assert_status(status, 200, "first decide (approve)", body)
        if json.loads(body).get("status") != "approved":
            raise AssertionError(f"Expected status=approved, got: {body}")

        status, body = _http_request(
            args.port,
            "POST",
            f"/api/v1/approvals/{ticket_id}/decide",
            host=args.allowed_host,
            token=args.approval_token,
            json_body={"approved": False},
        )
        _assert_status(status, 409, "duplicate decide conflict", body)
        print("  OK: ticket survived container replacement; decide returned 200 then 409")
    except Exception:
        _dump_logs(container_id)
        raise
    finally:
        if container_id:
            _run_cmd(["docker", "rm", "-f", container_id], check=False)


def main() -> int:
    default_name = f"jmeter-ai-agent-smoke-{os.getpid()}-{int(time.time())}"
    parser = argparse.ArgumentParser(description="Headless Docker E2E smoke test")
    parser.add_argument("--image", required=True)
    parser.add_argument("--container-name", default=default_name)
    parser.add_argument("--port", type=int, default=8010)
    parser.add_argument("--allowed-host", default="mcp.example.com")
    parser.add_argument("--mcp-token", required=True)
    parser.add_argument("--approval-token", required=True)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--plans-dir", required=True)
    parser.add_argument("--reports-dir", required=True)
    parser.add_argument("--test-data-dir", required=True)
    parser.add_argument("--capacity-dir", required=True)
    parser.add_argument("--policy-file", required=True)
    parser.add_argument("--timeout", type=float, default=90.0)
    args = parser.parse_args()
    for name in ("data_dir", "plans_dir", "reports_dir", "test_data_dir", "capacity_dir", "policy_file"):
        setattr(args, name, str(Path(getattr(args, name)).resolve()))
    run_smoke(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
