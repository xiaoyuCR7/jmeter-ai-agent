# 中文首发推广稿（V2EX / 掘金）

> 发布前检查：文中所有 `[TODO: ...]` 占位符请替换为真实实测数据或发布链接，切勿保留未填占位符。

## 1. V2EX 分享创造帖草稿

**标题**：开源了一个给 Claude Code / Cursor / CI 用的压测执行后端：支持 JMeter + LLM SSE (TTFT/TPOT) + MCP Server 压测，带策略护栏与数字核验

**正文**：

最近团队在用 Claude Code / Cursor 帮忙做接口和大模型网关的压测，踩了三个特别痛的坑：

1. **不敢放权**：让 AI 直接敲命令跑压测，万一改错环境把生产域名打挂了怎么办？
2. **数字编造**：让模型读完 JTL 日志写分析报告，经常把 P95、TPS 写漂，审报告比自己跑还累。
3. **测不了 AI 网关**：传统工具只看 HTTP 总耗时，看不到 LLM 流式输出的 TTFT（首字延迟）、TPOT（单 token 延迟）、Tokens/s 和断流率，也没法压 Streamable-HTTP 的 MCP Server。

所以我们把之前的桌面压测工具彻底升级成了一个 **Headless-First 的压测执行与证据后端**（Apache 2.0 开源）：`jmeter-ai-agent`。

### 核心做了什么

- **双引擎三类负载**：原生跑 Apache JMeter 5.6.3（HTTP/JMX），同时内置异步流式引擎，直接压 OpenAI / Anthropic 兼容的 **LLM SSE 网关**（产出 TTFT/TPOT/Tokens/s/断流率）和 **Streamable-HTTP MCP Server**（完整 `initialize -> initialized -> tools/call -> DELETE` 会话）。
- **Policy-as-Code + SQLite 审批单**：通过 `policy.yaml` 控制域名白名单/黑名单、并发与时长上限；代码里 `auto_approve_tools` 默认空列表（严格 opt-in），超限或未授权工具自动生成 SQLite 审批单，审批通过后再放行。`docker compose up` 挂载的 `jmeter-agent-backend/policy.example.yaml` 不是空列表：它对 `localhost`、`127.0.0.1`、`staging.*` 和 `*.staging.internal` 自动放行 `execute_test`、`start_capacity_search`、`update_jmx`、`trial_run_plan`、`run_llm_benchmark`、`run_mcp_benchmark`，上限 500 线程、3600 秒。若要让每次受策略管控的工具调用都等待审批单（管理员直接调用 `POST /api/v1/test-plans/{id}/execute` 执行无脚本 JMX 不经过 `auto_approve_tools`），请将其复制为 `policy.yaml`，设置 `POLICY_HOST_PATH=./policy.yaml` 并把 `auto_approve_tools` 设为 `[]`，然后执行 `docker compose up -d` 重建后端容器以生效新挂载（`docker compose restart` 仍会沿用示例策略）。压测目标凭据仅通过 `BENCH_*` 环境变量名引用，不落盘、不回显。
- **确定性证据链**：解析器把指标写入 `FactLedger`，`FactValidator` 自动核验 AI 报告中提取出的指标声明（P95/P99/TPS/TTFT 等），编造的指标直接拦下。
- **白盒记忆与假设闭环（v2.1/v2.2）**：内置 SQLite FTS5 trigram 中文/短词经验检索、可证伪假设台账与零内部 LLM Key 的外部助手协同循环，并针对真实大模型网关补齐推理模型 `max_completion_tokens`、HTTP/1.1 Keep-Alive 排空复用、显式代理/自定义 CA 与 Grok Bot 审批单互操作。
- **闭环分发**：内置 GitHub Actions PR 性能门禁、单向只读 Slack / 飞书卡片推送（9 类默认生命周期事件，复用 SSRF / DNS Pinning / 禁 3xx 重定向）、跨平台 `scripts/init_env.py` 初始化脚本，以及证据与审批台（`docker compose --profile ui up -d`）。该控制台只读，但持有审批令牌时可以批准或拒绝工单。

### 90 秒本地体验（无需 Java / Docker / 外部 API Key）

```bash
git clone https://github.com/xiaoyuCR7/jmeter-ai-agent.git
cd jmeter-ai-agent
pip install -r jmeter-agent-backend/requirements.txt
python3 docs/launch/demo_90s_runner.py
```

脚本会在本地 `127.0.0.1` 起模拟 LLM SSE 网关，完整演示：并发拐点定位 → `FactValidator` 拦截编造报告 → `policy.yaml` 拦截生产域名与超预算并发 → PR 门禁评论与飞书/Slack 卡片预览。

- 仓库地址：`https://github.com/xiaoyuCR7/jmeter-ai-agent`
- 90 秒演示视频：[TODO: 补充 Bilibili / YouTube 演示链接]
- 欢迎提 Issue 或用仓库里的「Seed Team Feedback」模板反馈真实使用场景！

## 2. 掘金技术深文草稿

**标题**：如何让 AI 编程助手安全地跑压测？我用 MCP + Policy-as-Code + FactValidator 造了一个确定性压测后端

**摘要**：当 Claude Code、Cursor 和 GitHub Actions 开始接管性能回归，压测基础设施需要从「点按钮的 GUI」演进为「带安全护栏、可核验数字、原生支持 LLM SSE 与 MCP 负载的 Headless 后端」。本文拆解 `jmeter-ai-agent` 的四层架构设计与落地细节。

### 一、为什么不能让 Agent 直接在终端跑 `jmeter` 或 `wrk`

1. **安全边界缺失**：Prompt 约束挡不住环境变量改写或域名拼错；必须在执行前做确定性的 Host 白名单、Deny 规则与并发上限校验。
2. **长任务与断连问题**：压测动辄几分钟，MCP 工具调用不能死等；需要后台任务状态机 + 带 HMAC 签名的异步回调 + 轮询兜底。
3. **LLM / MCP 新负载缺口**：大模型网关的真实体验瓶颈往往在 KV-Cache 排队导致的 TTFT P95 拐点，而不是普通 HTTP 平均耗时。
4. **报告幻觉**：AI 写性能结论时容易把 P95 和平均值混用，甚至编造优化幅度，必须用确定性账本做数学核验。

### 二、核心架构拆解

1. **MCP + Headless 鉴权层**：
   - `DEPLOY_MODE=headless` 下强校验 `MCP_API_TOKENS`（普通只读与工具调用）与 `APPROVAL_API_TOKEN`（审批与写操作）隔离，端口默认仅绑定 `127.0.0.1`，缺令牌直接拒绝启动（Fail-Closed）。
2. **Policy-as-Code 与审批单状态机**：
   - 代码里 `policy.yaml` 的 `auto_approve_tools` 默认空列表（显式 opt-in）。Compose 挂载的 `policy.example.yaml` 会放行上面列出的 6 个工具，直到改成 `[]`。命中 `denied_hosts` 直接拒绝，超预算或含脚本的 JMX 自动创建带请求指纹（`request_hash` + `plan_sha256`）的 SQLite 审批单，防止审批后篡改（TOCTOU）。
3. **双执行引擎（JMeter + AsyncStreamEngine）**：
   - JMeter 5.6.3 负责传统 HTTP/API 复杂链路；
   - `AsyncStreamEngine` 负责 LLM SSE（`openai_sse` / `anthropic_sse`）与 Streamable-HTTP MCP Server，同时落盘标准 `result.jtl` 与 `stream_metrics.jsonl`，复用到同一套报告解析器与基线对比引擎。
4. **FactLedger + FactValidator + 单向只读分发**：
   - `FactValidator` 核验报告中的指标声明（百分位、吞吐、错误率、TTFT/TPOT/Tokens/s）；
   - `GoalRuntime` 提供后台绝对只读的周期回归巡检（断言从不自动起压测），回归时通过 Slack Block Kit / 飞书签名卡片推送只读告警。

### 三、本地一键复现实验

```bash
pip install -r jmeter-agent-backend/requirements.txt
python3 docs/launch/demo_90s_runner.py
```

[TODO: 补充在真实自建模型网关（如 vLLM / Ollama）上的实测 TTFT P95 与 Tokens/s 阶梯对比表及复现命令]

### 四、开源地址与共建

- GitHub：`https://github.com/xiaoyuCR7/jmeter-ai-agent`
- 中文文档：`README.zh-CN.md` 与 `docs/guides/`（含 Claude Code / Cursor、OpenAI Dots / Grok Bot、Slack / 飞书 + PR Gate 完整配置指南）
- 种子团队反馈入口：欢迎在 GitHub Issues 选择 **Seed Team Feedback & Onboarding** 模板提交你的真实压测场景。
