# AI & MCP Stepped-Concurrency Benchmark Kit / AI 与 MCP 阶梯并发压测基准套件

Zero-Java, reproducible stepped-concurrency benchmarks for **LLM Streaming Gateways** (OpenAI / Anthropic SSE: TTFT, TPOT, Tokens/s, Stream Interruption Rate) and **Streamable-HTTP MCP Servers** (`initialize` + `tools/call` + JSON-RPC/tool error detection), powered by `jmeter-ai-agent`'s native `AsyncStreamEngine`, `ReportParser`, `FactLedger`, and `FactValidator`.

零 Java 依赖、一键可复现的 **LLM 流式网关**（TTFT / TPOT / Tokens/s / 流中断率）与 **Streamable-HTTP MCP Server**（会话握手、`tools/call` 并发与协议错误识别）阶梯并发压测基准套件，产物自动经 `FactValidator` 零偏差自检。

---

## 1. 60-Second Zero-Dependency Demo / 60 秒零外网依赖演示

Starts an in-process Mock LLM SSE Gateway with a simulated GPU batching TTFT knee, runs stepped concurrency, detects the knee automatically, and writes `benchmark_summary.json` + `benchmark_report.md` (with `FactValidator` 0-mismatch verification):

启动内置 Mock LLM SSE 网关（模拟高并发排队 TTFT 拐点），执行阶梯并发压测并输出经 `FactValidator` 0 偏差校验的报告：

```bash
python3 benchmarks/run_ai_benchmark.py \
  --mode demo \
  --concurrency-steps 1,4,8 \
  --duration 5 \
  --output-dir benchmarks/output/demo
```

---

## 2. Benchmark Ollama / vLLM / LiteLLM + Optional Prometheus Evidence / 压测真实 LLM 网关与 Prometheus 证据

Pass credentials **only** via `--api-key-env` (an environment variable name). Keys remain in memory and are never written to `snapshot.workload.json`, `result.jtl`, `benchmark_summary.json`, or `benchmark_report.md`.

请通过 `--api-key-env` 传入环境变量名，密钥仅驻留内存，绝不落盘或回显到任何报告文件：

```bash
# Example: Local Ollama or vLLM (OpenAI-compatible SSE) + optional Prometheus node metrics
export BENCH_LLM_API_KEY="sk-your-key-if-required"

python3 benchmarks/run_ai_benchmark.py \
  --mode llm-sse \
  --target-url http://127.0.0.1:8000/v1/chat/completions \
  --model qwen2.5-7b-instruct \
  --protocol openai_sse \
  --api-key-env BENCH_LLM_API_KEY \
  --concurrency-steps 1,4,8,16 \
  --duration 15 \
  --prometheus-url http://127.0.0.1:9090 \
  --output-dir benchmarks/output/vllm-run
```

For Anthropic-compatible `/v1/messages` endpoints, switch `--protocol anthropic_sse`:

```bash
python3 benchmarks/run_ai_benchmark.py \
  --mode llm-sse \
  --target-url https://api.example.internal/v1/messages \
  --model claude-sonnet-4-20250514 \
  --protocol anthropic_sse \
  --api-key-env BENCH_LLM_API_KEY \
  --concurrency-steps 1,4,8 \
  --duration 15 \
  --output-dir benchmarks/output/anthropic-run
```

---

## 3. Benchmark Any Streamable-HTTP MCP Server / 压测开源 MCP Server

### Step 1: Discover Available Tools Safely / 第一步：安全探测工具清单

When running `jmeter-ai-agent` as an MCP server, call the built-in `inspect_mcp_server` tool (enforces `policy.yaml` host whitelist and SSRF protection) to fetch `tools/list` schemas before choosing read-only tools to benchmark.

### Step 2: Run Stepped Concurrency Load / 第二步：执行阶梯并发压测

Use `--session-mode reuse_session` to test steady-state tool throughput, or `--session-mode new_session_per_request` to stress session handshake and connection pooling:

```bash
python3 benchmarks/run_ai_benchmark.py \
  --mode mcp \
  --target-url http://127.0.0.1:8080/mcp \
  --tool-name query_metrics_window \
  --tool-args-json '{"service": "checkout", "window_minutes": 15}' \
  --session-mode reuse_session \
  --concurrency-steps 1,4,8,16 \
  --duration 15 \
  --output-dir benchmarks/output/mcp-run
```

---

## Output Artifacts / 产物清单

Every run writes the following files under `--output-dir`:

- `runs/<step_execution_id>/result.jtl`: Standard JMeter-compatible CSV (Latency = TTFT for SSE streams).
- `runs/<step_execution_id>/stream_metrics.jsonl`: Per-sample telemetry sidecar (`ttft_ms`, `tpot_ms`, `output_tokens`, `tokens_per_sec`, `interrupted`, `protocol_error_code`).
- `benchmark_summary.json`: Machine-readable per-step metrics, knee detection result, optional Prometheus evidence, and `FactValidator` summary.
- `benchmark_report.md`: Ready-to-share Markdown report with copy-pasteable reproduction command, stepped table, knee conclusion, and `FactValidator` 0-mismatch verification badge.
