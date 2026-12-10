# 90-Second Product Demo Storyboard & Recording Script

This script drives the 90-second launch video / terminal recording for **jmeter-ai-agent** using `docs/launch/demo_90s_runner.py`. Everything runs locally on `127.0.0.1:0` mock targets with no Java/JMeter install, no external API keys, and no committed binary videos or large GIFs.

## Prerequisites

Install the backend Python packages on the host first:

```bash
pip install -r jmeter-agent-backend/requirements.txt
```

## Storyboard (4 Acts · 90 Seconds)

| Window | Act | Visual / Terminal Cue | EN Narration | ZH 解说 |
| :--- | :--- | :--- | :--- | :--- |
| **0:00 – 0:20** | **Act 1: LLM SSE Concurrency Knee** | `demo_90s_runner.py` starts local loopback Mock LLM SSE gateway and runs `c=1` vs `c=4`, printing TTFT P95 jump (>2x baseline) and knee detection. | "AI coding assistants can write load tests, but raw shell commands don't measure streaming LLM latency. Watch `jmeter-ai-agent` run a stepped SSE benchmark locally and pinpoint the exact concurrency where TTFT P95 crosses 2x baseline." | 「AI 编程助手能写压测脚本，但普通 HTTP 工具测不出大模型流式首字延迟。看 `jmeter-ai-agent` 跑一轮阶梯并发 SSE 压测，直接定位 TTFT P95 超过基线 2 倍的拐点。」 |
| **0:20 – 0:45** | **Act 2: FactValidator Catches Hallucination** | Terminal compares a fabricated low-TTFT claim (`valid=False`, non-empty `mismatches`) against a report grounded in `FactLedger` (`valid=True`, `mismatches=0`). | "Instead of trusting an LLM to summarize logs, `FactLedger` stores deterministic metrics and `FactValidator` checks extracted metric claims—instantly flagging a fabricated 10ms TTFT report while passing the measured numbers." | 「不让大模型自由发挥总结日志：`FactLedger` 落盘确定性指标，`FactValidator` 核验报告里的指标声明——编造的 10ms TTFT 立刻被拦下，真实指标一次性通过。」 |
| **0:45 – 1:10** | **Act 3: Policy-as-Code Guardrail** | `PolicyEvaluator` returns `deny` for `prod.api.example.com` and `require_approval` for `concurrency=200` exceeding `max_threads=50`. | "Before any load hits a target, `policy.yaml` enforces host allowlists, deny patterns, and thread budgets. Production targets are denied outright, and over-budget runs pause for a human approval ticket. `auto_approve_tools` is empty in code. The policy file Compose mounts auto-approves six tools for localhost and staging until you set that list to empty." | 「任何流量发出前都要经过 `policy.yaml` 护栏：生产域名直接 `deny`，超预算并发自动挂起等待人工审批单。代码里 `auto_approve_tools` 默认空列表。Compose 挂载的策略文件会在你把它改回空列表之前，对 localhost 和 staging 自动放行 6 个工具。」 |
| **1:10 – 1:30** | **Act 4: PR Gate + Read-Only IM Cards** | Terminal prints deterministic PR Gate Markdown marker preview plus Slack Block Kit and Feishu Interactive Card structure. | "Finished runs emit idempotent GitHub PR performance comments and one-way read-only Slack or Feishu cards—giving teams verifiable performance evidence without turning chat into a load trigger." | 「压测结束自动生成幂等 GitHub PR 性能门禁评论与单向只读 Slack / 飞书卡片——团队第一时间看到可核验的证据，且聊天群绝不会误触发压测。」 |

## Reproducible Recording Commands

### Terminal Recording with `asciinema`

```bash
# Quick smoke check first (~5 seconds)
python3 docs/launch/demo_90s_runner.py --fast

# Record full 90s terminal cast (keep .cast/.mp4 outside git)
asciinema rec -c "python3 docs/launch/demo_90s_runner.py" /tmp/jmeter-ai-agent-90s.cast
```

### Screen Recording with OBS Studio

1. Set terminal font to 16pt monospace on a 1920x1080 canvas (`120x32` window).
2. Run `python3 docs/launch/demo_90s_runner.py` in a clean shell with no private environment variables visible.
3. Export MP4 locally and upload directly to GitHub Releases or YouTube/Bilibili — **do not commit binary videos or large GIFs into this repository**.
