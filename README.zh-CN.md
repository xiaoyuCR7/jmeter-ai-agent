<div align="center">

# JMeter AI Agent

**面向「脑肌分离」架构的无头性能工程与 AI 原生压测底座。**

为 Claude Code、Cursor、OpenAI Dots、Grok Bot 或 GitHub Actions 提供受策略护栏保护的压测执行与确定性证据后端——原生支持 Apache JMeter 5.6.3、LLM SSE 流式压测（TTFT / TPOT / Tokens/s）与 Streamable-HTTP MCP Server 压测，并由 `FactValidator` 逐项校验报告中的指标声明。

[English](README.md) · **简体中文**

[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![JMeter](https://img.shields.io/badge/Apache%20JMeter-5.6.3-D22128?logo=apachejmeter&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-Streamable%20HTTP-6f42c1)
![Docker](https://img.shields.io/badge/Docker-Compose%20Ready-2496ED?logo=docker&logoColor=white)

<img src=".github/assets/report-evidence-zh.png" alt="确定性需求判定与证据台账" width="100%">

</div>

## 从这里开始

两种用法：

- **本地桌面界面**：用 `./start.sh` 打开完整 Vue 界面。打开之后怎么导入，见 [本地桌面模式](#本地桌面模式完整-vue-3-界面)。
- **无头后端**：用 Docker Compose 启动，再通过 MCP 接到 Claude Code、Cursor 或 CI。见 [60 秒快速启动](#60-秒快速启动无头-docker-compose)。

## 为什么采用「脑肌分离」？

大多数「AI + 压测」工具把模型包在一个聊天框里，压测后给出一句「P95 偏高，建议加缓存」。这类结论既无法用于团队验收（数字缺乏核验、容易幻觉），也不敢在真实内网放手让 AI 自动施压。

JMeter AI Agent 将 **外部 AI 大脑**（你的编程助手或 CI 工作流）与 **确定性执行肌肉**（部署在内网/VPC 的无头后端）彻底解耦：

| 对比维度 | 纯聊天式 AI 压测工具 | JMeter AI Agent（脑肌分离） |
|---|---|---|
| **数字可信度** | 模型读日志自由发挥，分位数易编造 | 确定性 `FactLedger` + `FactValidator` 数学核验报告中可识别的指标声明（分位数、吞吐量、错误率、TTFT/TPOT、Tokens/s） |
| **AI 原生靶标** | 仅限传统 HTTP/REST | 原生零 Java **LLM SSE**（TTFT / TPOT / Tokens/s / 断流率）+ **MCP Server**（`tools/list`、JSON-RPC `isError`、会话模式）+ **Apache JMeter 5.6.3** |
| **安全与审批** | 提示词软约束或纯人工点按钮 | `policy.yaml` 主机黑白名单、并发/时长预算、显式 opt-in `auto_approve_tools` 与 SQLite **审批单** |
| **团队集成** | 封闭在独立 Web 界面中 | **Streamable-HTTP MCP**（`/api/v1/mcp`）、GitHub PR 门禁、Slack/飞书单向卡片与可选 `--profile ui` 控制台（只读，审批令牌可处理工单） |

## 系统架构

```mermaid
flowchart LR
    B["外部 AI 大脑<br/>(Claude Code / Cursor / Dots / CI)"] -->|Streamable-HTTP MCP<br/>Bearer Token| G["策略与审批门禁<br/>(policy.yaml + SQLite 审批单)"]
    G -->|零 Java 异步引擎| E1["Async Stream 引擎<br/>(LLM SSE & MCP Server)"]
    G -->|标准 JMX| E2["Apache JMeter 5.6.3<br/>(本地或容器隔离)"]
    E1 --> F["确定性证据层<br/>(FactLedger + FactValidator + 假设台账)"]
    E2 --> F
    F -->|只读持续巡检| W["GoalRuntime<br/>(7x24 SQLite 水位线巡检)"]
    F -->|单向证据卡片| IM["Slack / 飞书 / PR 评论"]
    F -.->|只读查看与审批| UI["可选控制台<br/>(--profile ui，令牌可审批)"]
```

## 60 秒快速启动（无头 Docker Compose）

```bash
git clone https://github.com/xiaoyuCR7/jmeter-ai-agent.git
cd jmeter-ai-agent

# 1. 一键跨平台生成强随机 Bearer 令牌与 .env / .env.bench（兼容 Linux / macOS / Windows PowerShell）
python scripts/init_env.py
# 或手动初始化：cp .env.example .env && openssl rand -hex 24

# 2. 启动无头执行后端（默认仅绑定本机 127.0.0.1:8000）
docker compose up -d

# 3. 可选：同时启动证据与审批控制台（http://127.0.0.1:8080）
docker compose --profile ui up -d
```

`docker compose up` 挂载的是 `jmeter-agent-backend/policy.example.yaml`。代码里 `auto_approve_tools` 默认是空列表，因此每次写入或执行都要审批单。这份随仓库提供的策略文件并不是空的：它对 `localhost`、`127.0.0.1`、`staging.*` 和 `*.staging.internal` 自动放行 `execute_test`、`start_capacity_search`、`update_jmx`、`trial_run_plan`、`run_llm_benchmark`、`run_mcp_benchmark`，上限是 500 线程、3600 秒。若要让每次受策略管控的工具调用都等待审批单，把它复制为 `policy.yaml`，设置 `POLICY_HOST_PATH=./policy.yaml` 并把 `auto_approve_tools` 设为 `[]`，然后运行 `docker compose up -d` 重建后端容器以生效新挂载（`docker compose restart` 仍会沿用示例策略）。

`--profile ui` 控制台是只读的，但持有审批令牌时可以批准或拒绝工单。

一行命令接入 Claude Code：

```bash
claude mcp add --transport http jmeter-agent \
  http://127.0.0.1:8000/api/v1/mcp \
  --header "Authorization: Bearer <YOUR_MCP_API_TOKEN>"
```

`MCP_API_TOKENS` 用于工具调用和只读接口，不能审批，也不能调用管理接口（`POST /api/v1/ai/model-configs`、重新生成分析、追问）。审批用 `APPROVAL_API_TOKENS`；该列表为空时，单独的 `APPROVAL_API_TOKEN` 仍然可以审批，即使同时设置了 `ADMIN_API_TOKENS`。一旦 `APPROVAL_API_TOKENS` 非空，单值会被忽略，启动日志和 401 会说明应改用列表。管理接口需要 `ADMIN_API_TOKENS`。

`extract_performance_requirements` 等工具使用服务端模型。不持有管理员令牌时，可在 `.env` 预置 `AI_MODEL_ID`、`AI_MODEL`、`AI_MODEL_API_KEY`（仅当 `ai_models_config.json` 为空时生效，密钥不会写入数据卷）。报告里的数字仍来自 `get_execution_evidence` 和 `verify_report_claims`（`valid: false` 表示校验完成但声明不符，不是工具调用失败）。

`docker compose up` 的命名卷对容器用户 uid 10001 可写。把宿主机目录挂进容器时，目录也必须对该用户可写（`sudo chown -R 10001:10001 <宿主机目录>`）。镜像不以 root 运行；目录不可写时会在 SQLite 报错前退出，并给出上述提示。

### 本地压测演示

无需 Java、无需 Docker、无需外部 API Key，即可对内置本地 Mock 靶场体验 LLM SSE 与 MCP Server 压测。请先在宿主机安装后端 Python 依赖：

```bash
# 兼容 Bash 与 Windows PowerShell
pip install -r jmeter-agent-backend/requirements.txt
cd jmeter-agent-backend
python ../benchmarks/run_ai_benchmark.py --mode demo
```

## 核心能力

- **确定性证据与防幻觉校验（`FactLedger` + `FactValidator`）**：流式 JTL 精确分位数解析、不可变基线快照、Prometheus 服务端指标（主机、JVM/HikariCP、MySQL），以及在输出性能报告或 PR 评论前通过 `verify_report_claims` 自动拦截 `MetricClaimExtractor` 识别出的编造指标声明。
- **原生零 Java LLM SSE 与 MCP Server 压测**：面向 OpenAI 兼容（`/v1/chat/completions`）与 Anthropic 兼容（`/v1/messages`）流式接口实测 TTFT（P50/P95/P99）、TPOT、Tokens/s 与断流率；通过 `inspect_mcp_server` 发现 `tools/list` 并以 `async_stream`（支持 `reuse_session` / `new_session_per_request`）或零 Groovy 标准 JMeter 5.6.3 `.jmx` 压测 MCP Server。
- **策略即代码与 SQLite 审批单**：`policy.yaml` 强制校验目标主机白名单/黑名单、并发与时长预算以及 `allowed_api_key_envs`（运行凭据仅驻留内存、零落盘）。代码中 `auto_approve_tools` 默认为空列表 `[]`（显式 opt-in）；超预算或未授权调用自动暂停并返回 `approval_required` 审批单，由人工凭 `APPROVAL_API_TOKEN` 决定放行或拒绝。Compose 挂载的 `policy.example.yaml` 会放行下面快速启动里列出的 6 个工具，直到你换成 `auto_approve_tools: []`。
- **7×24 只读持续巡检（`GoalRuntime`）**：基于 SQLite（`watch_goals` & `goal_run_logs`）的轻量周期只读回归监测，支持执行水位线去重、冷却防告警风暴与进程重启断点续跑。严格只读，绝不自动发起压测。
- **单向团队 IM 卡片与 GitHub PR 门禁**：向 Slack（Block Kit）与飞书（交互式卡片 + 官方 HMAC-SHA256 签名）单向推送脱敏证据与告警卡片，或通过 `.github/workflows/perf-pr-gate.yml` 为带 `perf-test` 标签的 PR 自动生成经过 `FactValidator` 核验的评论。

## MCP 工具速查表

下表列出核心无头与 MCP 压测工作流工具（完整实时工具清单与 JSON Schema 请通过 `/api/v1/mcp` 调用 `tools/list` 获取）。所有内置 MCP 工具均声明明确风险等级（`read` / `draft` / `write` / `execute`）；无头模式下，`write` 与 `execute` 工具除非显式配置在 `policy.yaml` 的 `auto_approve_tools` 且满足预算约束，否则一律进入审批单流程。

| 工具名 | 风险等级 | 作用 |
|---|---|---|
| `validate_jmx` | `read` | 对 `.jmx` 测试计划执行静态校验与安全检查 |
| `get_execution_status` | `read` | 查询压测执行状态与 `report_status` |
| `get_execution_evidence` | `read` | 获取确定性指标、需求判定、基线对比与 Prometheus 证据 |
| `verify_report_claims` | `read` | 对照 `FactSheet` 数学校验报告草稿中的可识别指标声明 |
| `get_capacity_search` | `read` | 查询容量探索分步结果与拐点 |
| `inspect_mcp_server` | `read` | 在策略护栏下探测目标 MCP Server 的 `tools/list` 清单 |
| `list_watch_goals` | `read` | 列出已配置的只读 `GoalRuntime` 巡检目标 |
| `get_watch_goal` | `read` | 查看巡检目标的水位线检查点与运行日志 |
| `create_project` | `draft` | 创建压测项目空间 |
| `create_jmx` | `draft` | 生成新的 JMeter `.jmx` 测试计划 |
| `import_jmx` | `draft` | 将已有 `.jmx` 文件导入项目 |
| `update_jmx` | `write` | 修改已有 `.jmx` 测试计划 |
| `set_json_extractor` | `write` | 为测试计划新增或更新 JSON 提取器 |
| `import_openapi_spec` | `write` | 导入能够生成的 OpenAPI 接口。`endpoints_found` 是规范里的数量，`endpoints_built` 是写入计划的数量；跳过和占位说明在 `warnings` 里。不会编造凭据 |
| `update_project_env` | `write` | 更新项目环境变量与目标服务地址 |
| `cancel_execution` | `write` | 中止排队中或运行中的压测执行 |
| `save_performance_requirements` | `write` | 持久化量化性能需求 |
| `promote_execution_to_baseline` | `write` | 将已完成执行固化为当前性能基线 |
| `generate_mcp_test_plan` | `write` | 导出零 Groovy 的标准 JMeter 5.6.3 MCP 压测 `.jmx` |
| `create_watch_goal` | `write` | 创建持久化只读回归巡检目标 |
| `update_watch_goal_status` | `write` | 暂停、恢复或取消只读巡检目标 |
| `recall_project_memory` | `read` | 召回执行或项目的确定性事实、历史假设与 FTS5 匹配的团队经验 |
| `list_hypotheses` | `read` | 按状态列出项目假设并获取 `hypothesis_id` 供验证重跑使用 |
| `list_experiences` | `read` | 列出或按 SQLite FTS5 全文检索团队已确认的项目经验（已知问题/复盘/标准） |
| `get_memory_overview` | `read` | 查看项目白盒记忆概览（事实数、假设各状态统计与超 90 天待复审经验数） |
| `propose_hypothesis` | `write` | 基于某次执行提出可证伪假设（严格写入 `untested` 状态，支持结构化预测） |
| `decide_hypothesis` | `write` | 人工/审批决断假设为 `confirmed`、`refuted` 或 `deprecated` 并记录备注 |
| `save_experience` | `write` | 保存团队确认的经验条目到项目知识库（受策略审批控制） |
| `list_approval_tickets` | `read` | 分页查询 Headless/MCP 审批单列表（支持状态与项目筛选，参数自动脱敏） |
| `get_approval_ticket_status` | `read` | 查询单个审批单的最新状态（pending/approved/denied/expired/consumed） |
| `list_executions` | `read` | 分页列出历史压测执行记录与核心精简指标 |
| `list_capacity_searches` | `read` | 列出容量探索实验列表（支持按计划、项目、状态筛选） |
| `cancel_capacity_search` | `write` | 取消运行中的容量探索实验并停止当前步进任务 |
| `trial_run_plan` | `execute` | 1 用户 1 轮次预检试跑（不污染正式执行历史） |
| `execute_test` | `execute` | 异步启动持续 JMeter 压测 |
| `execute_distributed` | `execute` | 启动分布式 JMeter 压测 |
| `start_capacity_search` | `execute` | 自动阶梯加压直至触发首个需求失败、错误率超限或吞吐拐点 |
| `start_verification_run` | `execute` | 按白盒假设预测负载重跑以证伪或证实 |
| `run_llm_benchmark` | `execute` | 零 Java LLM SSE 流式压测（TTFT / TPOT / Tokens/s / 断流率） |
| `run_mcp_benchmark` | `execute` | 压测 Streamable-HTTP MCP Server（`async_stream` 或 `jmeter` 引擎） |

## 本地桌面模式（完整 Vue 3 界面）

如果需要带可视化 JMX 树编辑器、WebSocket 实时曲线与 25 家内置 AI 模型预设的完整本地桌面版：

**环境要求**：Python 3.11+、Node.js 20+、Java 11+ 与 [Apache JMeter 5.6.3](https://jmeter.apache.org/download_jmeter.cgi)（将 `bin/` 与 `lib/` 解压到仓库根目录，或设置 `JMETER_HOME` / 加入 `PATH`）。

这是本地桌面模式（Docker 之外默认 `DEPLOY_MODE=local`）。`./start.sh` 会打印带本地访问令牌的地址，用该链接打开界面。它不是无头 Compose 后端：无头模式使用自己的 Bearer 令牌（`MCP_API_TOKENS`，以及审批和管理令牌），不接受本地令牌。`docker compose --profile ui` 仅提供只读证据控制台（持有审批令牌时可审批或拒绝工单）。把这个 Vue 开发服务器指到无头后端会得到 401，侧栏显示 AI 服务未连接。

```bash
pip install -r jmeter-agent-backend/requirements.txt
npm install --prefix jmeter-agent-frontend
./start.sh        # Linux / macOS。后端和 Vite 开始监听后才打印地址。
start.bat         # Windows（stop.bat 可同时关闭前后端）
```

### 打开界面之后

1. 用脚本打印的地址打开界面。地址里带本地访问令牌。
2. 点「从文档开始」。
3. 切到「OpenAPI 地址」。默认停着的「上传或粘贴文档」是用 AI 生成计划，需要先在设置里添加模型。响应时间要求写在持续时间前面，并用逗号、并且或 and 连上时，持续时间会保留。
4. 填入这份小示例：

   `https://raw.githubusercontent.com/xiaoyuCR7/jmeter-ai-agent/main/examples/desktop-demo-openapi.yaml`

   它只有 3 个公开的 ReqRes GET 接口，不需要 API key。
5. 点「导入」。这一步按规范直接生成测试计划，不调用 AI。
6. 直接运行生成的计划。导入保存的是连通试跑：1 个用户、1 次循环，不按时间无限循环。确认能通之后再提高线程数。10 个用户、300 秒的无限循环会把公开接口的限流打满。
7. 运行结束后看应用内报告，也可以打开 JMeter HTML 报告。计划里已经成功的请求不会被写成非法或未定义路径。目标是 reqres.in、httpbin.org 这类公开示例时，建议只谈这份计划的负载和客户端测到的结果。

仓库根目录的 `reqres-openapi.yaml` 更大，里面有需要鉴权的接口，以及 `/{resource}` 这类路径参数，不适合第一次试跑。

没有配置 AI 模型时，导入、执行和看确定性报告仍然可用。跑完后的 AI 分析会被跳过。

<table>
  <tr>
    <td width="50%"><img src=".github/assets/project-overview-zh.png" alt="项目概览：闭环进度与最近执行"><br><sub><b>项目概览</b>：配置进度与最近判定结果</sub></td>
    <td width="50%"><img src=".github/assets/requirements-zh.png" alt="性能需求：AI 草稿、原文核对与负载模型"><br><sub><b>性能需求</b>：AI 草稿、原文核对与负载模型</sub></td>
  </tr>
  <tr>
    <td width="50%"><img src=".github/assets/report-trends-zh.png" alt="报告趋势：响应时间、吞吐量与错误率曲线"><br><sub><b>趋势</b>：响应时间、吞吐量、错误率与分位数</sub></td>
    <td width="50%"><img src=".github/assets/runs-zh.png" alt="执行记录：判定、关键指标与 AI 分析状态"><br><sub><b>执行记录</b>：每次执行的判定与关键数字一目了然</sub></td>
  </tr>
</table>

## 文档索引

- **助手与团队接入指南**
  - [Claude Code 与 Cursor MCP 接入指南](docs/guides/claude-code-mcp.md)
  - [OpenAI Dots / Grok Bot 与远程隧道接入指南](docs/guides/openai-dots-and-grok-bot.md)
  - [团队 IM 单向卡片、GitHub PR 门禁与只读巡检指南](docs/guides/team-im-and-pr-gate.md)
- **操作规范与架构文档**
  - [SKILL.md](SKILL.md) — 外部 AI 助手调用 MCP 的标准操作纪律
  - [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — 系统模块分工与确定性边界说明
  - [.env.example](.env.example)、[docker-compose.yml](docker-compose.yml) 与 [scripts/init_env.py](scripts/init_env.py) — 生产级无头部署与跨平台令牌初始化
  - [benchmarks/README.md](benchmarks/README.md) 与 [CHANGELOG.md](CHANGELOG.md) — LLM/MCP 压测基准套件与版本变更日志

## 开发与测试

```bash
# 后端测试（兼容 Bash / PowerShell）
cd jmeter-agent-backend
pip install -r requirements-dev.txt
pytest tests -q

# 前端测试与类型检查（从仓库根目录执行）
cd jmeter-agent-frontend
npm install
npm run test:run
npx vue-tsc --noEmit
```

## 许可证

[Apache License 2.0](LICENSE)。Apache JMeter 是 Apache 软件基金会的商标，本项目与其没有隶属或背书关系。
