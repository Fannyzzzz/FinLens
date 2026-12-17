"""Parallel BM25 + Dense Vector Retrieval with Standard Reciprocal Rank Fusion (RRF)."""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional

from .config import Config
from .index_store import IndexStore
from .periods import parse_period
from .resolver import CompanyResolution, EntityResolver
from .schema import ChunkRecord, SearchHit


_CORE_SECTIONS = (
    "主要会计数据和财务指标",
    "主要财务数据和指标",
    "主要财务数据",
    "合并资产负债表",
    "合并及公司资产负债表",
    "合并利润表",
    "合并及公司利润表",
    "合并现金流量表",
    "合并及公司现金流量表",
)

_NUMERIC_INTENT_KEYWORDS = (
    "营收",
    "收入",
    "利润",
    "净利",
    "现金流",
    "资产",
    "负债",
    "毛利",
    "费用",
    "研发",
    "成本",
    "每股收益",
    "收益率",
    "存货",
    "应收",
    "借款",
    "债券",
    "合计",
    "总额",
    "多少",
    "同比",
    "环比",
    "增速",
    "增长",
    "占比",
    "比率",
)


class HybridRetriever:
    """Dual-path local retriever combining exact lexical BM25 and semantic dense embeddings via RRF."""

    def __init__(
        self,
        store: Optional[IndexStore] = None,
        config: Optional[Config] = None,
        resolver: Optional[EntityResolver] = None,
    ):
        self.config = config or (store.config if store else Config())
        self.store = store or IndexStore(self.config)
        self.resolver = resolver or EntityResolver(extra_companies=self.store.list_companies())

    def resolve_company(self, raw_company: str) -> CompanyResolution:
        return self.resolver.resolve(raw_company)

    def resolve_period_hint(self, company: str, period_hint: str, query: str = "") -> str:
        known = self.store.list_company_periods(company) if company else []
        anchor_year = 2026
        if period_hint:
            res = parse_period(period_hint, anchor_year=anchor_year, known_periods=known)
            if res.primary:
                return res.primary
        if query:
            res = parse_period(query, anchor_year=anchor_year, known_periods=known)
            if res.primary:
                return res.primary
        return ""

    def search(
        self,
        company: str,
        query: str,
        period_hint: str = "",
        chunk_type: str = "all",
        top_k: Optional[int] = None,
    ) -> List[SearchHit]:
        top_k = top_k or self.config.default_top_k
        pool_n = max(self.config.recall_pool_size, top_k * 4)
        resolved_period = self.resolve_period_hint(company, period_hint, query)

        # Enhance BM25/Dense query string with canonical period if present
        effective_query = query.strip()
        if resolved_period and resolved_period.lower() not in effective_query.lower():
            effective_query = f"{resolved_period} {effective_query}"

        # Parallel BM25 + Dense recall
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_bm25 = pool.submit(
                self.store.search_bm25, effective_query, company, chunk_type, pool_n
            )
            fut_dense = pool.submit(
                self.store.search_dense, effective_query, company, chunk_type, pool_n
            )
            bm25_results = fut_bm25.result()
            dense_results = fut_dense.result()

        # 1-based ranks for standard RRF: score = w / (k + rank)
        bm25_rank_map: Dict[str, int] = {cid: idx + 1 for idx, (cid, _) in enumerate(bm25_results)}
        bm25_score_map: Dict[str, float] = dict(bm25_results)
        dense_rank_map: Dict[str, int] = {cid: idx + 1 for idx, (cid, _) in enumerate(dense_results)}
        dense_dist_map: Dict[str, float] = dict(dense_results)

        candidate_ids = list(dict.fromkeys(list(bm25_rank_map.keys()) + list(dense_rank_map.keys())))
        if not candidate_ids:
            return []

        chunks_by_id: Dict[str, ChunkRecord] = self.store.get_chunks_by_ids(candidate_ids)
        numeric_intent = any(kw in query for kw in _NUMERIC_INTENT_KEYWORDS)
        wants_parent_scope = "母公司" in query
        # Extract key CJK metric phrases from user query (excluding period words & company name)
        stripped_q = query.replace(company, "")
        stripped_q = re.sub(
            r"20\d{2}\s*年?|(?:第?[一二三四1-4]季度|前三季度|上半年|下半年|半年度|全年|年度|中报|年报|季报|单季|累计|Q[1-4]|H[12]|FY)",
            " ",
            stripped_q,
            flags=re.I,
        )
        metric_phrases = [p for p in re.findall(r"[\u4e00-\u9fff]{2,20}", stripped_q) if p not in ("查询", "查一下", "请问", "多少")]

        rrf_k = self.config.rrf_k
        w_bm25 = self.config.bm25_weight
        w_dense = self.config.dense_weight

        hits: List[SearchHit] = []
        for cid in candidate_ids:
            chunk = chunks_by_id.get(cid)
            if chunk is None:
                continue
            r_bm25 = bm25_rank_map.get(cid)
            r_dense = dense_rank_map.get(cid)

            score = 0.0
            if r_bm25 is not None:
                score += w_bm25 / (rrf_k + r_bm25)
            if r_dense is not None:
                score += w_dense / (rrf_k + r_dense)

            # Soft metadata boost: period alignment, consolidated vs parent scope, body row hit
            meta_boost = 0.0
            if resolved_period:
                if resolved_period in chunk.covered_periods or chunk.report_period == resolved_period:
                    meta_boost += 0.0045
                elif resolved_period[:4] == chunk.report_period[:4]:
                    meta_boost += 0.0010
            if numeric_intent and chunk.chunk_type == "table":
                meta_boost += 0.0025
            if metric_phrases and any(mp in chunk.raw_content for mp in metric_phrases):
                # Reward chunks whose actual table/narrative body contains the queried metric phrase
                meta_boost += 0.0040
            if wants_parent_scope:
                meta_boost += 0.0035 if chunk.scope == "母公司" else -0.0020
            else:
                meta_boost += 0.0025 if chunk.scope == "合并" else -0.0035
            if any(sec in chunk.section for sec in _CORE_SECTIONS):
                meta_boost += 0.0025
                if "主要会计数据" in chunk.section or "主要财务数据" in chunk.section:
                    meta_boost += 0.0015
            if not chunk.doc_id.endswith("-broker"):
                meta_boost += 0.0012

            total_score = score + meta_boost
            hits.append(
                SearchHit(
                    chunk=chunk,
                    rrf_score=total_score,
                    bm25_rank=r_bm25,
                    bm25_score=bm25_score_map.get(cid),
                    dense_rank=r_dense,
                    dense_distance=dense_dist_map.get(cid),
                    meta_boost=meta_boost,
                )
            )

        hits.sort(key=lambda h: (-h.rrf_score, h.chunk.chunk_id))
        return hits[:top_k]
