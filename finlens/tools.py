"""Declarative OpenAI Function Calling tool schemas and unified ToolDispatcher."""
from __future__ import annotations

import json
import threading
from typing import Any, Callable, Dict, List, Optional, Set

from .calculator import run_python_calculator
from .config import Config
from .retrieval import HybridRetriever
from .verification import CalcStore, EvidenceStore
from .web_search import run_web_fallback_search


LOCAL_SEARCH_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "local_hybrid_search",
        "description": (
            "检索本地财报与研报知识库（自动进行公司简称/股票代码解析、期间校准、BM25关键词+稠密向量并行检索与RRF融合）。"
            "同时覆盖财务报表表格块(table)与管理层讨论/风险/分红等正文叙述块(narrative)，返回分配好 [E#] 编号的原文证据块。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "company": {
                    "type": "string",
                    "description": "目标公司名称、常见简称或6位股票代码（如 '宁德时代'、'CATL'、'300750'、'600519'）",
                },
                "query": {
                    "type": "string",
                    "description": "检索关键词（建议包含具体财务指标名或业务主题，如 '营业收入 归属于上市公司股东的净利润'、'经营活动产生的现金流量净额'、'研发费用'）",
                },
                "period_hint": {
                    "type": "string",
                    "description": "可选的目标报告期间（如 '2026Q3'、'2026H1'、'2025FY'、'2026Q1-Q3' 或 '去年上半年'）",
                },
                "chunk_type": {
                    "type": "string",
                    "enum": ["all", "table", "narrative"],
                    "description": "检索块类型过滤：默认 'all' 同时查表格和正文；纯财务报表查数可选 'table'；查风险/原因/分红文字可选 'narrative'",
                },
                "top_k": {
                    "type": "integer",
                    "description": "返回的最相关证据块数量（1..8，默认 5）",
                },
            },
            "required": ["company", "query"],
        },
    },
}

WEB_SEARCH_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "web_fallback_search",
        "description": (
            "联网检索公开财报公告与财经报道（内置巨潮资讯官方公告 PDF 直取 + 全网搜索兜底）。仅在以下情况调用："
            "1) local_hybrid_search 返回 company_not_found 或 empty；"
            "2) 本地缺少所需报告期且跨期求差也无法推导；"
            "3) 用户明确要求结合最新外部新闻做多源交叉验证。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "company": {"type": "string", "description": "目标公司标准名称（如 '中国移动'、'中国石油'）"},
                "query": {"type": "string", "description": "检索关键词（建议含核心财务指标名，如 '营业收入 归母净利润 经营活动现金流量净额 总资产 负债合计'）"},
                "period_hint": {
                    "type": "string",
                    "description": "目标报告期间规范码（如 '2025FY'、'2026H1'、'2026Q3'），强烈建议传入以定向抓取对应期间官方财报 PDF",
                },
                "max_results": {
                    "type": "integer",
                    "description": "最多抓取的候选网页/PDF数量（1..5，默认 3）",
                },
            },
            "required": ["company", "query"],
        },
    },
}

CALCULATOR_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "python_calculator",
        "description": (
            "受限 AST + Decimal 高精度沙箱计算器。严禁大模型心算！"
            "凡涉及单季与累计求差（如 Q3单季 = Q1-Q3累计 - H1累计、H2 = FY - H1、Q2 = H1 - Q1）、"
            "同比/环比增长率、毛利率/净利率/资产负债率、跨单位换算（元/千元/亿元）或多期求和，必须调用本工具并引用返回的 [C#] 编号。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "expression": {
                    "type": "string",
                    "description": "数学表达式，仅使用 variables 中的变量名、四则运算符(+ - * / **)及 round/abs/min/max。百分比 * 100 或单位换算系数（如 / 100000）直接作为常数写在表达式中，例如 'round((rev - cost) / rev * 100, 2)' 或 'q1_q3 - h1'",
                },
                "variables": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "变量名到证据原文精确数字字符串的映射（如 {'q1_q3': '61625487', 'h1': '60216851'}）。每个数值必须逐字出自 source_evidence_ids 对应原文（可去掉千分位逗号）。",
                },
                "variable_units": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "可选但强烈推荐（涉及跨单位计算或单位转换时必填）：各变量在原文中的原始单位映射（如 {'byd': '元', 'catl': '千元'}）。传入后系统会自动按精确进制换算至目标 unit，严禁在 expression 中手写 1000/100000/100000000 等换算常数！",
                },
                "unit": {
                    "type": "string",
                    "description": "计算结果的单位（如 '千元'、'元'、'亿元'、'%'）",
                },
                "description": {
                    "type": "string",
                    "description": "简短说明本次计算的业务含义与公式口径",
                },
                "source_evidence_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "参与本次计算的证据编号列表（如 ['E1', 'E2']，也可引用前序计算编号 ['C1']）",
                },
            },
            "required": ["expression", "variables", "unit", "description", "source_evidence_ids"],
        },
    },
}


def build_tool_schemas(web_enabled: bool = True) -> List[Dict[str, Any]]:
    if web_enabled:
        return [LOCAL_SEARCH_SCHEMA, WEB_SEARCH_SCHEMA, CALCULATOR_SCHEMA]
    return [LOCAL_SEARCH_SCHEMA, CALCULATOR_SCHEMA]


class ToolDispatcher:
    """Routes model tool_calls to handlers with duplicate-call blocking and search round caps."""

    def __init__(
        self,
        retriever: HybridRetriever,
        evidence_store: EvidenceStore,
        calc_store: CalcStore,
        config: Optional[Config] = None,
    ):
        self.retriever = retriever
        self.evidence_store = evidence_store
        self.calc_store = calc_store
        self.config = config or retriever.config

        self.search_rounds = 0
        self.web_searches = 0
        self.calc_calls = 0
        self.total_tool_calls = 0
        self.local_rounds_by_company: Dict[str, int] = {}
        self.web_searches_by_company: Dict[str, int] = {}
        self.web_bonus_granted: Set[str] = set()
        self.resolved_companies: List[str] = []
        self.ambiguous_candidates: List[Dict[str, str]] = []
        self._seen_signatures: Set[str] = set()
        self._lock = threading.Lock()

        self._handlers: Dict[str, Callable[..., Dict[str, Any]]] = {
            "local_hybrid_search": self._handle_local_search,
            "web_fallback_search": self._handle_web_search,
            "python_calculator": self._handle_calculator,
        }

    def dispatch(self, tool_name: str, raw_arguments: Any) -> Dict[str, Any]:
        with self._lock:
            self.total_tool_calls += 1   # 计数
        if isinstance(raw_arguments, str):  # arguments转换成dict
            try:
                args = json.loads(raw_arguments) if raw_arguments.strip() else {}
            except ValueError as exc:
                return {"status": "error", "error": f"Invalid JSON tool arguments: {exc}"}
        elif isinstance(raw_arguments, dict):
            args = dict(raw_arguments)
        else:
            return {"status": "error", "error": "Tool arguments must be a JSON object"}

        handler = self._handlers.get(tool_name) # 找工具函数
        if handler is None:
            return {
                "status": "error",
                "error": f"Unknown tool '{tool_name}'. Available: {list(self._handlers.keys())}",
            }

        # Duplicate call guard
        sig = f"{tool_name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
        with self._lock:
            if sig in self._seen_signatures:
                return {
                    "status": "duplicate_action",
                    "error": "检测到与此前完全相同的工具调用参数！请勿重复无效调用：如需补查请更换 period_hint 或 query 关键词，否则请基于已有证据作答。",
                }
            self._seen_signatures.add(sig)

        try:
            return handler(**args)
        except TypeError as exc:
            return {"status": "error", "error": f"Invalid parameters for {tool_name}: {exc}"}
        except Exception as exc:
            return {"status": "error", "error": f"{tool_name} failed ({type(exc).__name__}): {exc}"}

    def _handle_local_search(
        self,
        company: str,
        query: str,
        period_hint: str = "",
        chunk_type: str = "all",
        top_k: int = 5,
    ) -> Dict[str, Any]:
        res = self.retriever.resolve_company(company)
        if res.ambiguous:
            with self._lock:
                self.ambiguous_candidates = list(res.candidates)
            return {
                "status": "ambiguous_company",
                "input_company": company,
                "candidates": res.candidates,
                "instruction": "该公司简称命中多个候选主体，严禁自行猜测！请立即停止调用工具，直接向用户列出上述候选公司全称及代码请求澄清。",
            }

        local_companies = self.retriever.store.list_companies()
        if not res.found_in_registry or res.company not in local_companies:
            return {
                "status": "company_not_found",
                "resolved_company": res.company,
                "available_local_companies": local_companies,
                "instruction": (
                    f"本地知识库未收录“{res.company}”的财报（本地仅收录：{local_companies}）。"
                    + (
                        "你可以调用 web_fallback_search（建议同时传入 period_hint）联网检索公开披露信息。"
                        if self.config.web_enabled
                        else "当前已禁用联网搜索，请直接诚实告知用户本地知识库未收录该公司数据（证据不足）。"
                    )
                ),
            }

        canonical_comp = res.company
        with self._lock:
            comp_used = self.local_rounds_by_company.get(canonical_comp, 0)
            if comp_used >= self.config.max_search_rounds or self.search_rounds >= self.config.max_total_search_rounds:
                return {
                    "status": "search_budget_exhausted",
                    "error": f"该公司本地检索已达轮次上限 ({self.config.max_search_rounds})，禁止继续搜索，请基于当前已有证据计算/回答，若确实缺失关键数据请明确返回‘证据不足’。",
                }
            if canonical_comp not in self.resolved_companies:
                self.resolved_companies.append(canonical_comp)
            self.local_rounds_by_company[canonical_comp] = comp_used + 1
            self.search_rounds += 1
            rem_rounds = max(0, self.config.max_search_rounds - self.local_rounds_by_company[canonical_comp])

        top_k = max(1, min(int(top_k or self.config.default_top_k), 8))
        if chunk_type not in ("all", "table", "narrative"):
            chunk_type = "all"

        resolved_period = self.retriever.resolve_period_hint(canonical_comp, period_hint, query)
        try:
            hits = self.retriever.search(
                company=canonical_comp,
                query=query,
                period_hint=period_hint,
                chunk_type=chunk_type,
                top_k=top_k,
            )
            known_periods = self.retriever.store.list_company_periods(canonical_comp)
        except Exception:
            # Refund the consumed round so a transient retrieval failure does not burn
            # the per-company budget (total caps & max_steps still bound retries).
            with self._lock:
                self.local_rounds_by_company[canonical_comp] = max(
                    0, self.local_rounds_by_company.get(canonical_comp, 1) - 1
                )
                self.search_rounds = max(0, self.search_rounds - 1)
            raise

        if not hits:
            return {
                "status": "empty",
                "resolved_company": canonical_comp,
                "resolved_period": resolved_period,
                "available_periods_for_company": known_periods,
                "hits": [],
                "instruction": "未命中相关切片，请尝试精简指标关键词或检查该公司可用报告期列表。",
            }

        out_hits = []
        for h in hits:
            ev = self.evidence_store.register_chunk(h.chunk, origin="local")
            row = h.to_dict()
            row["evidence_id"] = ev.evidence_id
            row["source_tier"] = ev.source_tier
            out_hits.append(row)

        return {
            "status": "ok",
            "resolved_company": canonical_comp,
            "resolved_period": resolved_period,
            "available_periods_for_company": known_periods,
            "remaining_search_rounds": rem_rounds,
            "hits": out_hits,
        }

    def _handle_web_search(
        self,
        company: str,
        query: str,
        period_hint: str = "",
        max_results: int = 3,
    ) -> Dict[str, Any]:
        res = self.retriever.resolve_company(company)
        target_company = res.company if not res.ambiguous and res.company else company.strip()

        with self._lock:
            comp_used = self.web_searches_by_company.get(target_company, 0)
            comp_cap = self.config.max_web_searches + (1 if target_company in self.web_bonus_granted else 0)
            if comp_used >= comp_cap or self.web_searches >= self.config.max_total_web_searches:
                return {
                    "status": "web_budget_exhausted",
                    "company": target_company,
                    "error": f"针对“{target_company}”的联网兜底检索已达上限 ({comp_cap} 次)，请基于已有证据回答或明确说明证据不足。",
                }
            if target_company and target_company not in self.resolved_companies:
                self.resolved_companies.append(target_company)
            self.web_searches_by_company[target_company] = comp_used + 1
            self.web_searches += 1
            self.search_rounds += 1

        try:
            out = run_web_fallback_search(
                company=target_company,
                query=query,
                max_results=max_results,
                config=self.config,
                evidence_store=self.evidence_store,
                period_hint=period_hint,
            )
        except Exception:
            # Refund the consumed web search so a transient failure (bad PDF, network)
            # does not burn the per-company budget (total caps still bound retries).
            with self._lock:
                self.web_searches_by_company[target_company] = max(
                    0, self.web_searches_by_company.get(target_company, 1) - 1
                )
                self.web_searches = max(0, self.web_searches - 1)
                self.search_rounds = max(0, self.search_rounds - 1)
            raise

        with self._lock:
            if (
                out.get("target_period")
                and out.get("period_coverage") == 0.0
                and target_company not in self.web_bonus_granted
                and self.web_searches < self.config.max_total_web_searches
            ):
                self.web_bonus_granted.add(target_company)
                out["adaptive_retry_granted"] = True
            new_cap = self.config.max_web_searches + (1 if target_company in self.web_bonus_granted else 0)
            out["remaining_web_retries_for_company"] = max(
                0, new_cap - self.web_searches_by_company.get(target_company, 0)
            )
        return out

    def _handle_calculator(
        self,
        expression: str,
        variables: Dict[str, Any],
        unit: str,
        description: str,
        source_evidence_ids: List[str],
        variable_units: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        self.calc_calls += 1
        return run_python_calculator(
            expression=expression,
            variables=variables,
            unit=unit,
            description=description,
            source_evidence_ids=source_evidence_ids,
            evidence_store=self.evidence_store,
            calc_store=self.calc_store,
            variable_units=variable_units,
        )
