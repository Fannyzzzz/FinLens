"""Single-loop autonomous ReAct Agent for financial filing multi-hop research."""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import Config
from .index_store import IndexStore
from .llm_client import OpenAIChatClient
from .retrieval import HybridRetriever
from .schema import AgentResponse
from .tools import ToolDispatcher, build_tool_schemas
from .trace import Trace
from .verification import CalcStore, EvidenceStore, OutputVerifier


FINLENS_SYSTEM_PROMPT = """你是 FinLens，专注于上市公司财报深度核验与多跳推理的金融研究 Agent。

【核心行为准则】
1. 合规边界（零工具直接拒答）：
   - 严禁提供任何股票买卖建议、加减仓建议、目标价预测或涨跌判断（包括“先查营收再告诉我能不能买”这类混合请求）。遇到此类投资建议请求，**不要调用任何工具**，直接明确拒绝并说明仅提供基本面事实核验。
   - 注意语义否定与转述：如“不需要投资建议，只查宁德时代营收”属于合法的基本面事实查询，正常检索作答。

2. 检索策略（本地优先，网络按需）：
   - 优先调用 `local_hybrid_search` 检索本地官方财报与研报知识库。
   - 若工具返回 `status="ambiguous_company"`，严禁猜测，立即停止调用工具，向用户列出全部候选公司全称与股票代码请求澄清。
   - 若本地返回 `company_not_found`、缺少目标年份报告且无法跨期推导、或用户明确要求结合最新公开报道交叉验证，再调用 `web_fallback_search`（调用时请务必传入 `period_hint` 如 `'2025FY'` 以定向获取对应期间官方财报 PDF；若返回 `period_coverage == 0.0` 且仍有重试额度，请精简关键词重试）。

3. 多跳缺口检查与跨期拆解（关键能力）：
   - 仔细阅读每个证据块头部的 `[文档元数据]`（公司、报告期、口径、币种、单位、页码）与 `[表头]`！
   - 注意区分**单季（如 2026Q3 单季）**与**累计（如 年初至报告期末 2026Q1-Q3、上半年 2026H1、全年 FY）**。
   - 当用户询问单季或半年流量指标（如营收、净利润、经营活动现金流、研发费用），但报告中单季列为 `--` / `不适用` 或未直接披露（例如三季报中经营活动现金流仅披露年初至报告期末 Q1-Q3 累计，或询问下半年 H2、第二季度 Q2 单季），你必须**主动发起第二轮检索**补齐前置累计期数据，并用流量差额公式推导：
     * Q3 单季 = Q1-Q3 累计 − H1 累计
     * Q2 单季 = H1 累计 − Q1 单季
     * H2（下半年）= FY（全年）− H1（上半年）
     * Q4 单季 = FY（全年）− Q1-Q3 累计
   - 注意会计准则：**资产负债表时点存量指标**（如总资产、总负债、货币资金、存货、应收账款、所有者权益）代表期末余额，**严禁做跨期相减**！

4. 严禁心算（强制调用 python_calculator）：
   - 任何加减乘除、跨期求差、同比/环比增速 `(本期 - 同期) / abs(同期) * 100`、毛利率 `(营业收入 - 营业成本) / 营业收入 * 100`、资产负债率 `负债合计 / 资产总计 * 100`、跨单位换算（元/千元/万元/亿元），**必须调用 `python_calculator`**！
   - 后置校验器会逐一核查回答中的所有数字：若你希望在正文中额外展示毛利额、差额或折算亿元等中间衍生数，请在同一轮一并调用 `python_calculator` 获取 `[C#]`，严禁在正文中手算任何未经计算器的衍生数字。
   - 传入 `variables` 的每个数值必须逐字取自所引用证据原文（可去掉千分位逗号）。百分比 `* 100` 直接作为常数写在 `expression` 中；**凡涉及金额单位转换（如 千元→亿元、元→亿元）或跨单位加减对比（如 元 与 千元），必须传入 `variable_units` 指明各变量的原文单位，由计算器自动精确换算，严禁在 `expression` 中手写 1000/100000/100000000 等进制换算系数**。

5. 口径对齐、冲突展示与溯源输出：
   - 默认采用**合并报表**口径（除非用户明确询问母公司口径）；计算前确认主体、期间、口径、币种、单位完全一致。
   - 若多个独立来源对同公司、同期间、同口径指标数值偏差 > 0.5%，严禁替来源裁决真假，必须同时列出各方原值与来源编号。
   - 回答必须简洁、专业、可审计：每个原始数据后紧跟 `[E#]` 或 `[W#]` 证据编号，每个计算结论后紧跟 `[C#]` 计算编号（例如：`1,408,636 千元 [E1][E2][C1]`），并写明单位与报告期。
   - 若多轮检索后仍无可靠原文依据（或仅有 `unverified_snippet` 搜索摘要），必须明确声明“**证据不足**”并说明已检索范围与缺失项，严禁凭记忆编造任何数字！
"""


def micro_compact(messages: List[Dict[str, Any]], keep_recent: int = 3) -> int:
    """Silently compact stale error/empty/verbose non-evidence tool results older than keep_recent
    while preserving active [E#]/[W#]/[C#] evidence reference material.
    """
    tool_indices = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    if len(tool_indices) <= keep_recent:
        return 0

    compacted = 0
    for idx in tool_indices[:-keep_recent]:
        content = messages[idx].get("content", "")
        if not isinstance(content, str) or len(content) <= 300:
            continue
        try:
            data = json.loads(content)
        except ValueError:
            continue
        status = data.get("status")
        if status in ("error", "duplicate_action", "empty", "company_not_found"):
            messages[idx]["content"] = json.dumps(
                {"status": status, "note": "[较早轮次工具状态已压缩]"},
                ensure_ascii=False,
            )
            compacted += 1
        elif status == "ok" and "hits" in data and len(content) > 3600:
            # Trim narrative fluff on older search rounds while keeping [E#] metadata & compact rows
            slim_hits = []
            for h in data.get("hits", []):
                slim_hits.append(
                    {
                        "evidence_id": h.get("evidence_id"),
                        "metadata": h.get("metadata"),
                        "content": str(h.get("content", ""))[:1200],
                    }
                )
            messages[idx]["content"] = json.dumps(
                {**data, "hits": slim_hits, "compacted": True},
                ensure_ascii=False,
            )
            compacted += 1
    return compacted


def _classify_status(
    text: str,
    dispatcher: ToolDispatcher,
    evidence_store: EvidenceStore,
) -> str:
    if dispatcher.ambiguous_candidates or any(k in text for k in ("请选择", "请确认您要查询", "多个候选")):
        return "clarify"
    if not evidence_store.items and dispatcher.total_tool_calls == 0 and any(
        k in text for k in ("不提供", "投资建议", "买卖建议", "目标价")
    ):
        return "out_of_scope"
    if any(k in text for k in ("证据不足", "未收录", "未能找到", "未披露", "无法获取")):
        # If it also answered part of a multi-part question with valid citations, mark partial
        if "[E" in text or "[W" in text or "[C" in text:
            # Pure "未找到" without numeric answer vs partial answer
            if any(k in text for k in ("证据不足", "本地知识库未收录")) and "[C" not in text and text.count("[E") == 0:
                return "insufficient_evidence"
        else:
            return "insufficient_evidence"
    return "ok"


def _format_conflict_appendix(conflicts: List[Dict[str, Any]]) -> str:
    lines = ["\n\n### 多源数据冲突提示（系统核验自动附加）"]
    for c in conflicts:
        parts = [
            f"{s['value']}（{s['report_title']} [{s['evidence_id']}]）"
            for s in c["sources"]
        ]
        lines.append(
            f"- **{c['company']} {c['period']} {c['metric']}（{c['scope']}/{c['currency']}）** 存在超过 0.5% 的跨源差异："
            + " vs ".join(parts)
            + "。系统保留各方原值不做主观裁决，请以交易所最新更正公告或审计报告为准。"
        )
    return "\n".join(lines)


class FinLensAgent:
    """Autonomous single-loop ReAct financial research agent."""

    def __init__(
        self,
        config: Optional[Config] = None,
        llm: Optional[OpenAIChatClient] = None,
        retriever: Optional[HybridRetriever] = None,
    ):
        self.config = config or Config()
        self.store = retriever.store if retriever else IndexStore(self.config)
        self.retriever = retriever or HybridRetriever(store=self.store, config=self.config)
        self.llm = llm or OpenAIChatClient()
        self.verifier = OutputVerifier()
        self._sessions: Dict[str, List[Dict[str, str]]] = {}

    def clear_session(self, session: str = "default") -> None:
        self._sessions.pop(session, None)

    def ask(self, question: str, session: str = "default") -> AgentResponse:
        q = (question or "").strip()    # 问题校验 + 初始化 155-178
        if not q or len(q) > 2000:
            raise ValueError("question must be 1..2000 characters")

        trace = Trace(self.config.trace_dir, session, q, self.llm.name)
        started = time.perf_counter()

        evidence_store = EvidenceStore()
        calc_store = CalcStore()
        dispatcher = ToolDispatcher(
            retriever=self.retriever,
            evidence_store=evidence_store,
            calc_store=calc_store,
            config=self.config,
        )
        tools_schema = build_tool_schemas(web_enabled=self.config.web_enabled)

        # Build conversation messages (include lightweight recent turn context if multi-turn session)
        messages: List[Dict[str, Any]] = [{"role": "system", "content": FINLENS_SYSTEM_PROMPT}]
        prior_turns = self._sessions.get(session, [])[-4:]
        for turn in prior_turns:
            messages.append({"role": turn["role"], "content": turn["content"]})
        messages.append({"role": "user", "content": q})

        prompt_tokens = 0
        completion_tokens = 0
        llm_calls = 0
        verify_retries = 0
        compactions = 0
        final_text = ""
        conflicts: List[Dict[str, Any]] = []
        cited_eids: List[str] = []
        cited_cids: List[str] = []
        target_periods: List[str] = []
        period_coverage: Optional[float] = None

        for step in range(1, self.config.max_steps + 1):   # 主循环
            elapsed = time.perf_counter() - started   # 判断时限
            remaining = self.config.deadline_seconds - elapsed
            if remaining <= 1.0:
                trace.add("DeadlineApproaching", step=step, elapsed_s=round(elapsed, 2))
                break

            compactions += micro_compact(messages, keep_recent=self.config.keep_recent_tool_outputs)    # 静默压缩陈旧结果

            resp = self.llm.chat(      # 调llm
                messages=messages,
                tools=tools_schema,
                tool_choice="auto",
                timeout=min(self.config.timeout_seconds, max(5.0, remaining)),
            )
            llm_calls += 1
            prompt_tokens += resp.usage.get("prompt_tokens", 0)
            completion_tokens += resp.usage.get("completion_tokens", 0)
            messages.append(resp.assistant_message)

            trace.add(
                "ModelTurn",
                step=step,
                content_preview=resp.content[:300],
                tool_calls=[
                    {"id": tc["id"], "name": tc["function"]["name"], "arguments": tc["function"]["arguments"]}
                    for tc in resp.tool_calls
                ],
                usage=resp.usage,
            )

            # Model decided to stop calling tools -> run post-generation OutputVerifier guardrail 
            if not resp.tool_calls:   # 没有工具调用，verifier
                check = self.verifier.verify(resp.content, evidence_store, calc_store, question=q)   # 验证
                target_periods = check.target_periods
                period_coverage = check.period_coverage
                trace.add(
                    "OutputVerification",
                    step=step,
                    passed=check.passed,
                    feedback=check.feedback,
                    cited_evidence=check.cited_evidence_ids,
                    cited_calcs=check.cited_calc_ids,
                    conflict_count=len(check.conflicts),
                    target_periods=target_periods,
                    period_coverage=period_coverage,
                )
                if not check.passed and verify_retries < 1 and step < self.config.max_steps:
                    verify_retries += 1
                    messages.append(
                        {
                            "role": "user",
                            "content": f"<verifier_error>{check.feedback}</verifier_error>",
                        }
                    )
                    continue

                final_text = resp.content
                cited_eids = check.cited_evidence_ids
                cited_cids = check.cited_calc_ids
                conflicts = check.conflicts
                break

            # Execute tool calls (run multi-company search tool calls in parallel while keeping message order)
            can_parallel = len(resp.tool_calls) > 1 and all(
                tc["function"]["name"] in ("local_hybrid_search", "web_fallback_search")
                for tc in resp.tool_calls
            )
            if can_parallel:
                def _run_tc(tc_item: Dict[str, Any]):
                    f_name = tc_item["function"]["name"]
                    r_args = tc_item["function"]["arguments"]
                    t0 = time.perf_counter()
                    out_obj = dispatcher.dispatch(f_name, r_args)
                    return tc_item, f_name, r_args, out_obj, round((time.perf_counter() - t0) * 1000, 2)

                with ThreadPoolExecutor(max_workers=min(4, len(resp.tool_calls))) as pool:
                    batch_results = list(pool.map(_run_tc, resp.tool_calls))
            else:
                batch_results = []
                for tc in resp.tool_calls:
                    fn_name = tc["function"]["name"]
                    raw_args = tc["function"]["arguments"]
                    t_start = time.perf_counter()
                    tool_out = dispatcher.dispatch(fn_name, raw_args)
                    t_ms = round((time.perf_counter() - t_start) * 1000, 2)
                    batch_results.append((tc, fn_name, raw_args, tool_out, t_ms))

            for tc, fn_name, raw_args, tool_out, t_ms in batch_results:
                serialized = json.dumps(tool_out, ensure_ascii=False)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "name": fn_name,
                        "content": serialized,
                    }
                )
                trace.add(
                    "ToolObservation",
                    step=step,
                    tool=fn_name,
                    arguments=raw_args,
                    status=tool_out.get("status"),
                    period_coverage=tool_out.get("period_coverage"),
                    duration_ms=t_ms,
                )

        # Fallback synthesis if max_steps or deadline hit before model emitted final prose 步数/时限耗尽还没正文时，强制无工具合成（兜底）
        if not final_text:
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "<reminder>已达到最大推理步数上限，禁止继续调用工具。"
                        "请立即仅根据上方已获得的证据 [E#]/[W#] 与计算结果 [C#] 输出最终结论；"
                        "若关键数据仍缺失，请直接明确说明“证据不足”及已检索范围。</reminder>"
                    ),
                }
            )
            synth = self.llm.chat(messages=messages, tools=None, timeout=25.0)
            llm_calls += 1
            prompt_tokens += synth.usage.get("prompt_tokens", 0)
            completion_tokens += synth.usage.get("completion_tokens", 0)
            final_text = synth.content
            check = self.verifier.verify(final_text, evidence_store, calc_store, question=q)
            cited_eids = check.cited_evidence_ids
            cited_cids = check.cited_calc_ids
            conflicts = check.conflicts
            target_periods = check.target_periods
            period_coverage = check.period_coverage
            trace.add(
                "ForcedSynthesis",
                content_preview=final_text[:300],
                passed=check.passed,
                target_periods=target_periods,
                period_coverage=period_coverage,
            )

        # Deterministically surface any >0.5% multi-source conflicts if model omitted mentioning them 冲突附录、状态分类、会话历史、结构化引用 [E#]/[C#]、metrics、返回 AgentResponse
        if conflicts and not any(w in final_text for w in ("冲突", "差异", "不一致", "分歧")):
            final_text = final_text.rstrip() + _format_conflict_appendix(conflicts)

        status = _classify_status(final_text, dispatcher, evidence_store)
        primary_company = dispatcher.resolved_companies[0] if dispatcher.resolved_companies else None

        # Update lightweight multi-turn session history
        hist = self._sessions.setdefault(session, [])
        hist.append({"role": "user", "content": q})
        hist.append({"role": "assistant", "content": final_text[:800]})

        # Assemble structured citations & calculation records
        used_eids = list(cited_eids)
        for cid in cited_cids:
            if cid in calc_store.records:
                for ref in calc_store.records[cid].source_evidence_ids:
                    if ref in evidence_store.items and ref not in used_eids:
                        used_eids.append(ref)

        citations = [
            {
                "evidence_id": eid,
                "origin": evidence_store.items[eid].origin,
                "source_tier": evidence_store.items[eid].source_tier,
                "company": evidence_store.items[eid].company,
                "report_title": evidence_store.items[eid].report_title,
                "period": evidence_store.items[eid].period,
                "scope": evidence_store.items[eid].scope,
                "unit": evidence_store.items[eid].unit,
                "locator": evidence_store.items[eid].locator,
            }
            for eid in used_eids
            if eid in evidence_store.items
        ]
        calculations = [
            calc_store.records[cid].to_dict()
            for cid in cited_cids
            if cid in calc_store.records
        ]

        total_ms = round((time.perf_counter() - started) * 1000, 2)
        metrics = {
            "latency_ms": total_ms,
            "llm_calls": llm_calls,
            "tool_calls": dispatcher.total_tool_calls,
            "search_rounds": dispatcher.search_rounds,
            "web_searches": dispatcher.web_searches,
            "calc_calls": dispatcher.calc_calls,
            "verifier_retries": verify_retries,
            "micro_compactions": compactions,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "retrieved_evidence_count": len(evidence_store.items),
            "conflict_count": len(conflicts),
            "target_periods": target_periods,
            "period_coverage": period_coverage,
        }

        result_payload = {
            "status": status,
            "company": primary_company,
            "text": final_text,
            "citations": citations,
            "calculations": calculations,
            "conflicts": conflicts,
            "candidates": dispatcher.ambiguous_candidates,
        }
        trace_path = trace.save(result_payload, metrics)

        return AgentResponse(
            text=final_text,
            status=status,
            company=primary_company,
            trace_path=trace_path,
            citations=citations,
            calculations=calculations,
            conflicts=conflicts,
            candidates=dispatcher.ambiguous_candidates,
            metrics=metrics,
        )
