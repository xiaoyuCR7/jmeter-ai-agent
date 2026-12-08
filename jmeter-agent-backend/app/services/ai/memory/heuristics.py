"""Performance Heuristics — cold-start domain priors, NOT writable memory.

These are engineering common-sense rules used when the hypothesis ledger is empty.
They guide early analysis but are never learned from or modified by LLM output.
"""

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class HeuristicRule:
    """A single immutable heuristic rule."""
    condition: str
    implication: str
    rationale: Optional[str] = None


PERFORMANCE_HEURISTICS: list[HeuristicRule] = [
    HeuristicRule(
        condition="错误率突增（error_rate 从 <1% 跳升至 >5%）",
        implication="优先怀疑资源耗尽（CPU/内存/连接池/线程池）或外部依赖故障，而非代码逻辑错误",
        rationale="突发错误通常由容量上限触发，而非代码路径改变。",
    ),
    HeuristicRule(
        condition="p99 / p95 显著恶化但 p50 保持稳定",
        implication="通常指向队列、GC、连接池等待或锁竞争，而非普遍处理变慢",
        rationale="中位数稳定说明大多数请求正常，长尾恶化指向尾部阻塞。",
    ),
    HeuristicRule(
        condition="吞吐量不再随并发数线性增长",
        implication="系统已到达拐点，瓶颈可能是网络 I/O、数据库、锁或下游服务",
        rationale="线性区结束意味着某个资源成为硬约束。",
    ),
    HeuristicRule(
        condition="响应时间随时间持续上升",
        implication="怀疑内存泄漏、连接池耗尽、缓存膨胀或资源未释放",
        rationale="渐进式恶化通常与累积状态有关。",
    ),
    HeuristicRule(
        condition="高并发下 CPU 高但吞吐低",
        implication="可能存在锁竞争、频繁 GC 或低效序列化",
        rationale="CPU 高但未产生有效吞吐说明忙在无效竞争。",
    ),
    HeuristicRule(
        condition="错误集中在特定接口或 label",
        implication="优先排查该接口依赖的下游服务或数据库表",
        rationale="局部错误比全局错误更容易定位到具体组件。",
    ),
    HeuristicRule(
        condition="压测结束后错误率立刻下降",
        implication="错误与负载强相关，属于容量型问题而非功能性缺陷",
        rationale="负载相关错误多为资源或竞争问题。",
    ),
    # Stage 3 / v2.1 LLM SSE & MCP Server streaming heuristics
    HeuristicRule(
        condition="LLM 流式压测中 TTFT（ttft_p95 / ttft_avg）显著飙升，但 TPOT（tpot_avg）保持稳定",
        implication="优先指向推理队列排队、Prefill 算力饱和、KV Cache 换出或冷启动，而非 Decode 生成阶段瓶颈",
        rationale="首字延迟受排队与 Prefill 主导，后续单 token 耗时稳定说明 Decode 带宽尚未打满。",
    ),
    HeuristicRule(
        condition="LLM 流式压测中 TPOT（tpot_avg）持续升高且 Tokens/s（tokens_per_sec）下降或见顶",
        implication="优先指向 GPU 显存带宽饱和、并发 Batch 过大导致的 Decode 争抢或推理网关限速",
        rationale="Decode 阶段属于访存密集型，单 token 间隔拉长反映显存带宽或调度上限。",
    ),
    HeuristicRule(
        condition="流式断流率（stream_interruption_rate）明显升高",
        implication="优先排查反向代理读超时（proxy_read_timeout）、上游限流（HTTP 429）或长连接被网关提前断开",
        rationale="流未收到正常结束标记即中断，通常源于链路超时策略或配额熔断。",
    ),
    HeuristicRule(
        condition="MCP Server 在 new_session_per_request 模式下延迟显著高于 reuse_session 模式",
        implication="优先指向 initialize 握手开销、会话鉴权链路过重或服务端连接池/会话状态泄漏",
        rationale="两种模式的核心差异在于是否每次请求都新建会话并完成协议握手。",
    ),
    HeuristicRule(
        condition="MCP tools/call 失败集中在协议层（JSON-RPC error、401/429 或异常 SSE 帧）",
        implication="优先排查鉴权令牌、工具参数校验、会话状态丢失或上游限流，而非单纯提升并发资源",
        rationale="协议层错误往往源自会话生命周期或参数契约问题，盲目扩容无法消除。",
    ),
]


def get_heuristics_prompt(
    max_rules: int = 12,
    prefix: str = "## 领域启发式规则（仅作冷启动参考，不可写入知识库）\n\n",
) -> str:
    """Format heuristics as a system prompt fragment."""
    lines = [prefix]
    for i, rule in enumerate(PERFORMANCE_HEURISTICS[:max_rules], 1):
        lines.append(f"{i}. **当 {rule.condition} 时**：{rule.implication}")
        if rule.rationale:
            lines.append(f"   - 原因：{rule.rationale}")
    lines.append("")
    lines.append("请将以上规则仅作为生成假设的启发，所有假设默认状态为 untested，需经后续测试验证。")
    return "\n".join(lines)


def get_relevant_heuristics(keywords: list[str], max_rules: int = 5) -> list[HeuristicRule]:
    """Return heuristics whose condition/implication contains any of the keywords."""
    keywords_lower = [k.lower() for k in keywords]
    matched = []
    for rule in PERFORMANCE_HEURISTICS:
        text = f"{rule.condition} {rule.implication} {rule.rationale or ''}".lower()
        if any(kw in text for kw in keywords_lower):
            matched.append(rule)
        if len(matched) >= max_rules:
            break
    return matched
