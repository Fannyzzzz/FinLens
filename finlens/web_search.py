"""Web fallback search with:
1. Tier-0 Official Disclosure Adapter (cninfo.com.cn `topSearch` -> `hisAnnouncement` PDF direct fetch)
2. Period-anchored web search query construction & period-aware candidate ranking
3. Syndicated media repost deduplication (title similarity + core fingerprint clustering)
4. 25MB official PDF support + fast statement-page prefiltering + multi-metric diverse chunk selection
5. Explicit `period_coverage` signal for agent self-rescue & evaluation observability
"""
from __future__ import annotations

import hashlib
import html as htmlmod
import ipaddress
import json
import os
import pickle
import re
import socket
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlencode, urlparse, urlunparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from rank_bm25 import BM25Okapi

from .config import Config
from .index_store import tokenize_financial
from .pdf_parser import _extract_unit, parse_pdf_to_chunks
from .periods import (
    infer_periods_in_text,
    parse_period,
    parse_range,
    period_is_covered_by,
)
from .schema import ChunkRecord
from .transport import post_json
from .verification import EvidenceStore


_PORTAL_SUFFIX_RE = re.compile(
    r"\s*[-_—|｜]\s*(?:腾讯新闻|新浪财经|新浪网|新京报|凤凰网|凤凰财经|东方财富网|证券之星|雪球|同花顺财经|搜狐财经|网易财经|界面新闻|财联社|每日经济新闻|中国经济网|证券时报网).*$"
)
_CNINFO_NOISE_WORDS = (
    "英文",
    "已取消",
    "取消",
    "提示性",
    "说明会",
    "董事会",
    "监事会",
    "核查意见",
    "审核意见",
    "审计报告",
    "内控",
    "内部控制",
    "社会责任",
    "可持续发展",
    "ESG",
    "补充公告",
    "更正公告",
)


def validate_public_https(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("url_must_be_public_https")
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("host_not_public")
    try:
        addrs = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addrs = [
                ipaddress.ip_address(row[4][0])
                for row in socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
            ]
        except OSError:
            raise ValueError("dns_resolution_failed") from None
    if not addrs or any(not addr.is_global for addr in addrs):
        raise ValueError("ip_not_global")


class _SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_public_https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _normalize_title_fingerprint(title: str) -> str:
    stripped = _PORTAL_SUFFIX_RE.sub("", str(title or "").strip())
    return re.sub(r"[^\u4e00-\u9fffa-z0-9]", "", stripped.casefold())


def deduplicate_citations(citations: Sequence[Dict[str, str]]) -> List[Dict[str, str]]:
    """Collapse syndicated media reposts (e.g. Tencent/Sina/BJNews reposting the exact same wire story)
    while never collapsing distinct official PDFs.
    """
    kept: List[Dict[str, str]] = []
    kept_fps: List[str] = []

    for cit in citations:
        url = str(cit.get("url", "")).casefold()
        if url.split("?", 1)[0].endswith(".pdf"):
            kept.append(cit)
            continue
        fp = _normalize_title_fingerprint(cit.get("title", ""))
        if not fp:
            kept.append(cit)
            continue
        is_dup = False
        for prev_fp in kept_fps:
            if fp == prev_fp:
                is_dup = True
                break
            if len(fp) >= 12 and len(prev_fp) >= 12 and (fp[:14] == prev_fp[:14]):
                if SequenceMatcher(None, fp, prev_fp).ratio() >= 0.78:
                    is_dup = True
                    break
            elif SequenceMatcher(None, fp, prev_fp).ratio() >= 0.85:
                is_dup = True
                break
        if not is_dup:
            kept.append(cit)
            kept_fps.append(fp)
    return kept


def _citation_priority(item: Dict[str, str], target_period: str = "") -> Tuple[int, int, int, int, int]:
    url = str(item.get("url", "")).casefold()
    title = str(item.get("title", ""))
    snippet = str(item.get("snippet", ""))
    is_pdf = url.split("?", 1)[0].endswith(".pdf")
    official = any(h in url for h in ("cninfo.com.cn", "sse.com.cn", "szse.cn", "csrc.gov.cn", "hkexnews.hk"))
    is_report = any(w in title for w in ("年度报告", "半年度报告", "季度报告", "年报", "中报", "季报", "公告"))
    is_summary_pdf = is_pdf and "摘要" in title

    period_bucket = 1
    if target_period:
        explicit_period = item.get("period") or ""
        cand_periods = ([explicit_period] if explicit_period else []) + infer_periods_in_text(f"{title} {snippet}")
        if cand_periods:
            period_bucket = 0 if period_is_covered_by(target_period, cand_periods) else 2

    return (
        period_bucket,
        0 if is_pdf else 1,
        0 if official else 1,
        1 if is_summary_pdf else 0,  # Prefer full filing over summary when both match target period
        0 if is_report else 1,
    )


def _clean_html_to_paragraphs(raw_html: str) -> Tuple[str, List[str]]:
    title_m = re.search(r"(?is)<title[^>]*>(.*?)</title>", raw_html)
    page_title = htmlmod.unescape(re.sub(r"\s+", " ", title_m.group(1))).strip()[:200] if title_m else ""

    cleaned = re.sub(r"(?is)<(script|style|noscript|nav|footer|header|iframe)[^>]*>.*?</\1>", " ", raw_html)
    cleaned = re.sub(r"(?is)<br\s*/?>", "\n", cleaned)
    cleaned = re.sub(r"(?is)</(p|div|tr|li|h[1-6]|section|article)>", "\n", cleaned)
    cleaned = re.sub(r"(?s)<[^>]+>", " ", cleaned)
    cleaned = htmlmod.unescape(cleaned)

    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in cleaned.splitlines()]
    lines = [ln for ln in lines if len(ln) >= 15]

    paragraphs: List[str] = []
    buf: List[str] = []
    cur_len = 0
    for ln in lines:
        buf.append(ln)
        cur_len += len(ln)
        if cur_len >= 420:
            paragraphs.append("\n".join(buf))
            buf = []
            cur_len = 0
    if buf:
        paragraphs.append("\n".join(buf))
    return page_title, paragraphs


def _top_bm25_indices(texts: List[str], query: str, k: int = 2) -> List[int]:
    if not texts:
        return []
    if len(texts) <= k:
        return list(range(len(texts)))
    tokenized = [tokenize_financial(t) for t in texts]
    q_toks = tokenize_financial(query)
    if not q_toks or not any(tokenized):
        return list(range(min(k, len(texts))))
    bm25 = BM25Okapi(tokenized)
    scores = bm25.get_scores(q_toks)
    ranked = sorted(range(len(texts)), key=lambda idx: (-scores[idx], idx))
    return ranked[:k]


_METRIC_CONCEPT_GROUPS: List[Tuple[str, Tuple[str, ...]]] = [
    ("revenue", ("营业收入", "营业总收入", "主营业务收入", "营运收入")),
    ("net_profit", ("归属于母公司", "归属于上市公司股东的净利润", "归母净利润", "股东应占溢利", "净利润")),
    ("cfo", ("经营活动产生的现金流量净额", "经营活动现金流", "经营现金流")),
    ("total_assets", ("资产总计", "总资产", "资产总额")),
    ("total_liab", ("负债合计", "总负债", "负债总额")),
    ("rd", ("研发费用", "研发投入", "研发开支")),
    ("gross", ("营业成本", "毛利率")),
]


def _select_diverse_pdf_chunks(chunks: Sequence[ChunkRecord], company: str, query: str, k: int = 4) -> List[int]:
    """Select up to `k` chunks from a parsed PDF maximizing both BM25 relevance and coverage
    across distinct requested financial metrics (e.g. Income Statement + Balance Sheet Assets + Liabilities).
    """
    if not chunks:
        return []
    if len(chunks) <= k:
        return list(range(len(chunks)))

    texts = [c.indexed_text for c in chunks]
    tokenized = [tokenize_financial(t) for t in texts]
    q_toks = tokenize_financial(f"{company} {query}")
    base_scores = (
        list(BM25Okapi(tokenized).get_scores(q_toks))
        if q_toks and any(tokenized)
        else [0.0] * len(chunks)
    )

    # Identify which metric concepts the query is asking for
    requested_groups = [
        aliases
        for _, aliases in _METRIC_CONCEPT_GROUPS
        if any(a in query for a in aliases)
    ]

    # Add structural prior: prefer consolidated (`合并`) table chunks with actual numbers
    adj_scores: List[float] = []
    for idx, ch in enumerate(chunks):
        s = float(base_scores[idx])
        if ch.chunk_type == "table":
            s += 2.5
        if ch.scope == "母公司" and "母公司" not in query:
            s -= 4.0
        if any(m in ch.section for m in ("主要会计数据", "主要财务数据", "财务概要", "合并资产负债表", "合并及公司资产负债表", "合并利润表", "合并及公司利润表", "合并现金流量表", "合并及公司现金流量表")):
            s += 4.0
        if any(k in ch.indexed_text[:280] for k in ("国际财务报告", "合并财务状况表", "合并综合收益表")) and "国际" not in query:
            s -= 18.0
        adj_scores.append(s)

    selected: List[int] = []
    covered_group_idxs: Set[int] = set()

    for _ in range(min(k, len(chunks))):
        best_idx = -1
        best_val = -1e9
        for idx, ch in enumerate(chunks):
            if idx in selected:
                continue
            bonus = 0.0
            for g_i, aliases in enumerate(requested_groups):
                if g_i not in covered_group_idxs and any(a in ch.raw_content for a in aliases):
                    bonus += 65.0
            cand_val = adj_scores[idx] + bonus
            if cand_val > best_val:
                best_val = cand_val
                best_idx = idx
        if best_idx < 0:
            break
        selected.append(best_idx)
        for g_i, aliases in enumerate(requested_groups):
            if any(a in chunks[best_idx].raw_content for a in aliases):
                covered_group_idxs.add(g_i)

    return selected


def _cninfo_period_spec(target_period: str) -> Tuple[str, str, str, Tuple[str, ...]]:
    """Map canonical period (e.g. '2025FY', '2026H1', '2026Q3') to cninfo category + seDate + title filters."""
    parsed = parse_range(target_period) if target_period else None
    if not parsed:
        return (
            "category_ndbg_szsh;category_bndbg_szsh;category_sjdbg_szsh;category_yjdbg_szsh",
            "",
            "",
            ("年度报告", "年报", "半年度报告", "半年报", "季度报告", "季报"),
        )
    year, start, end = parsed
    if (start, end) == (1, 4):
        return (
            "category_ndbg_szsh",
            f"{year + 1}-01-01~{year + 1}-12-31",
            str(year),
            ("年度报告", "年报"),
        )
    if (start, end) == (1, 2):
        return (
            "category_bndbg_szsh",
            f"{year}-07-01~{year}-10-31",
            str(year),
            ("半年度报告", "半年报", "中期报告", "中报"),
        )
    if (start, end) in ((3, 3), (1, 3)):
        return (
            "category_sjdbg_szsh",
            f"{year}-10-01~{year}-12-31",
            str(year),
            ("第三季度报告", "三季度报告", "三季报"),
        )
    if (start, end) == (1, 1):
        return (
            "category_yjdbg_szsh",
            f"{year}-04-01~{year}-06-30",
            str(year),
            ("第一季度报告", "一季度报告", "一季报"),
        )
    if (start, end) == (2, 2):
        return (
            "category_bndbg_szsh;category_yjdbg_szsh",
            f"{year}-04-01~{year}-10-31",
            str(year),
            ("半年度报告", "半年报", "第一季度报告", "一季报"),
        )
    if (start, end) == (3, 4):
        return (
            "category_ndbg_szsh;category_bndbg_szsh",
            f"{year}-07-01~{year + 1}-06-30",
            str(year),
            ("年度报告", "年报", "半年度报告", "半年报"),
        )
    return ("category_ndbg_szsh;category_bndbg_szsh;category_sjdbg_szsh;category_yjdbg_szsh", "", str(year), ())


def _search_cninfo_filings(
    company: str,
    target_period: str = "",
    timeout: float = 12.0,
) -> List[Dict[str, str]]:
    """Tier-0 official A-share / HKEX filing lookup via cninfo.com.cn."""
    top_url = "https://www.cninfo.com.cn/new/information/topSearch/query"
    his_url = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
    validate_public_https(top_url)
    validate_public_https(his_url)

    opener = build_opener(_SafeRedirect())
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; FinLens/0.3)",
        "Referer": "https://www.cninfo.com.cn/",
        "X-Requested-With": "XMLHttpRequest",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    }

    req_top = Request(
        top_url,
        data=urlencode({"keyWord": company, "maxNum": 10}).encode("utf-8"),
        headers=headers,
    )
    with opener.open(req_top, timeout=timeout) as resp:
        raw_matches = json.loads(resp.read(200_000).decode("utf-8", errors="replace"))

    if not isinstance(raw_matches, list) or not raw_matches:
        return []

    # Score entity matches: exact name/code match first, A-share preferred over HK-share
    comp_clean = company.strip().casefold()
    candidates = []
    for row in raw_matches:
        if not isinstance(row, dict) or str(row.get("delisted", "")).lower() == "true":
            continue
        zwjc = str(row.get("zwjc") or "").strip()
        code = str(row.get("code") or "").strip()
        org_id = str(row.get("orgId") or "").strip()
        cat = str(row.get("category") or "")
        mkt_type = str(row.get("type") or "")
        if not code or not org_id:
            continue
        if comp_clean not in zwjc.casefold() and zwjc.casefold() not in comp_clean and comp_clean != code.casefold():
            continue
        exact_name = 0 if (zwjc.casefold() == comp_clean or code.casefold() == comp_clean) else 1
        a_share_rank = 0 if "A股" in cat else (1 if "港股" in cat else 2)
        candidates.append((exact_name, a_share_rank, code, org_id, mkt_type, zwjc))

    if not candidates:
        return []
    candidates.sort(key=lambda x: (x[0], x[1]))

    category, se_date, must_year, title_kws = _cninfo_period_spec(target_period)
    out: List[Dict[str, str]] = []
    seen_urls: Set[str] = set()

    for _, a_share_rank, code, org_id, mkt_type, zwjc in candidates[:2]:
        if mkt_type == "shj" or code.startswith(("6", "900")):
            column = "sse"
        elif mkt_type == "szj" or code.startswith(("0", "3", "200")):
            column = "szse"
        elif mkt_type == "hke":
            column = "hke"
        else:
            column = "third"

        form: Dict[str, Any] = {
            "pageNum": 1,
            "pageSize": 20,
            "column": column,
            "tabName": "fulltext",
            "stock": f"{code},{org_id}",
            "isHLtitle": "true",
        }
        if column in ("sse", "szse"):
            form["category"] = category
        elif must_year:
            form["searchkey"] = f"{must_year}"
        if se_date:
            form["seDate"] = se_date

        req_his = Request(his_url, data=urlencode(form).encode("utf-8"), headers=headers)
        with opener.open(req_his, timeout=timeout) as resp:
            his_data = json.loads(resp.read(500_000).decode("utf-8", errors="replace"))

        anns = (his_data or {}).get("announcements") or []
        for ann in anns:
            if not isinstance(ann, dict):
                continue
            raw_title = re.sub(r"</?em>", "", str(ann.get("announcementTitle") or "")).strip()
            adjunct = str(ann.get("adjunctUrl") or "").lstrip("/")
            if not raw_title or not adjunct or not adjunct.lower().endswith(".pdf"):
                continue
            if any(nw in raw_title for nw in _CNINFO_NOISE_WORDS):
                continue
            if must_year and must_year not in raw_title:
                continue
            if title_kws and not any(kw in raw_title for kw in title_kws):
                continue

            pdf_url = f"https://static.cninfo.com.cn/{adjunct}"
            if pdf_url in seen_urls:
                continue
            seen_urls.add(pdf_url)

            ts_ms = ann.get("announcementTime")
            pub_date = ""
            if isinstance(ts_ms, (int, float)) and ts_ms > 0:
                pub_date = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).date().isoformat()

            inferred = infer_periods_in_text(raw_title)
            ann_period = inferred[0] if inferred else target_period
            full_title = raw_title if zwjc in raw_title else f"{zwjc}：{raw_title}"
            out.append(
                {
                    "title": full_title[:240],
                    "url": pdf_url,
                    "snippet": f"巨潮资讯官方披露公告：{full_title}",
                    "published_at": pub_date,
                    "period": ann_period,
                }
            )
        if out and a_share_rank == 0:
            break

    out.sort(key=lambda item: _citation_priority(item, target_period))
    return out


def _build_period_search_phrase(target_period: str) -> str:
    parsed = parse_range(target_period) if target_period else None
    if not parsed:
        return ""
    y, s, e = parsed
    if (s, e) == (1, 4):
        return f"{y}年报 全年"
    if (s, e) == (1, 2):
        return f"{y}年中报 上半年"
    if (s, e) == (3, 3):
        return f"{y}年三季报 第三季度"
    if (s, e) == (1, 3):
        return f"{y}年三季报 前三季度"
    if (s, e) == (1, 1):
        return f"{y}年一季报 第一季度"
    return target_period


def _search_bocha(
    company: str,
    query: str,
    target_period: str = "",
    timeout: float = 18.0,
) -> List[Dict[str, str]]:
    search_key = os.environ.get("FINLENS_SEARCH_KEY", "")
    if not search_key:
        return []

    # Avoid stuffing 6+ metric keywords that trigger latest-period SEO template hijacking
    q_tokens = [t for t in query.replace(company, "").split() if t]
    period_phrase = _build_period_search_phrase(target_period)
    if period_phrase and len(q_tokens) >= 4:
        concise_metrics = [t for t in q_tokens if not re.search(r"20\d{2}|年度报告|年报|中报|季报", t)][:2]
        effective_q = f"{company} {period_phrase} {' '.join(concise_metrics)} 同比".strip()
    elif period_phrase and str(parse_range(target_period)[0]) not in query:
        effective_q = f"{company} {period_phrase} {query}".strip()
    else:
        effective_q = f"{company} {query}".strip()

    payload = {
        "query": effective_q[:250],
        "freshness": "noLimit",
        "summary": True,
        "count": 10,
    }
    resp = post_json("https://api.bochaai.com/v1/web-search", payload, search_key, timeout=timeout)
    data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
    pages = (data or {}).get("webPages") or {}
    rows = pages.get("value") or [] if isinstance(pages, dict) else []
    citations: List[Dict[str, str]] = []
    seen_urls = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "")
        parsed = urlparse(url)
        if parsed.scheme == "http":
            url = urlunparse(parsed._replace(scheme="https"))
        if urlparse(url).scheme != "https" or url in seen_urls:
            continue
        title = str(row.get("name") or "网页来源")[:240]
        snippet = str(row.get("summary") or row.get("snippet") or "")[:900]
        if company.casefold() not in (title + " " + snippet + " " + url).casefold():
            continue
        seen_urls.add(url)
        inferred = infer_periods_in_text(f"{title} {snippet}")
        citations.append(
            {
                "title": title,
                "url": url,
                "snippet": snippet,
                "published_at": str(row.get("datePublished") or "")[:10],
                "period": inferred[0] if inferred else "",
            }
        )
    return citations


def _search_doubao_ark(company: str, query: str, timeout: float = 25.0) -> List[Dict[str, str]]:
    api_key = os.environ.get("FINLENS_API_KEY", "")
    base = os.environ.get("FINLENS_API_BASE", "").rstrip("/")
    search_model = os.environ.get("FINLENS_SEARCH_MODEL", "").strip()
    if not api_key or not base or not search_model:
        return []
    prompt = (
        f"请搜索上市公司“{company}”关于“{query}”的官方财报公告或权威财经报道，"
        "直接返回最相关的链接引用。"
    )
    resp = post_json(
        base + "/chat/completions",
        {
            "model": search_model,
            "temperature": 0,
            "max_tokens": 800,
            "messages": [{"role": "user", "content": prompt}],
            "web_search_options": {},
        },
        api_key,
        timeout=timeout,
    )
    choices = resp.get("choices") or []
    if not choices:
        return []
    msg = choices[0].get("message") or {}
    citations: List[Dict[str, str]] = []
    seen_urls = set()
    for ann in msg.get("annotations") or []:
        if not isinstance(ann, dict) or ann.get("type") != "url_citation":
            continue
        item = ann.get("url_citation") or {}
        url = str(item.get("url") or "")
        parsed = urlparse(url)
        if parsed.scheme == "http":
            url = urlunparse(parsed._replace(scheme="https"))
        if urlparse(url).scheme != "https" or url in seen_urls:
            continue
        seen_urls.add(url)
        title = str(item.get("title") or "网页来源")[:240]
        snippet = str(msg.get("content") or "")[:600]
        inferred = infer_periods_in_text(f"{title} {snippet}")
        citations.append(
            {
                "title": title,
                "url": url,
                "snippet": snippet,
                "published_at": "",
                "period": inferred[0] if inferred else "",
            }
        )
    return citations


def run_web_fallback_search(
    company: str,
    query: str,
    max_results: int,
    config: Config,
    evidence_store: EvidenceStore,
    period_hint: str = "",
) -> Dict[str, Any]:
    """Search official filings (Tier-0 cninfo) + public web, deduplicate reposts, parse PDFs/HTML
    with 0 extra LLM calls, and emit explicit `period_coverage` diagnostics.
    """
    if not config.web_enabled:
        return {
            "status": "disabled",
            "error": "当前运行为 local-only 模式，web_fallback_search 已禁用，请仅依据本地证据回答或说明证据不足。",
        }
    company = (company or "").strip()
    query = (query or "").strip()
    if not company or not query:
        return {"status": "error", "error": "company and query are required"}
    max_results = max(1, min(int(max_results or 3), 5))

    # Resolve target period from explicit period_hint or query text
    target_period = ""
    for src_text in (period_hint, query):
        if src_text:
            pr = parse_period(src_text, anchor_year=2026)
            if pr.primary:
                target_period = pr.primary
                break

    citations: List[Dict[str, str]] = []
    errors: List[str] = []

    # Tier-0: Direct official filing lookup on cninfo.com.cn (fast, exact period PDF)
    try:
        cninfo_hits = _search_cninfo_filings(
            company=company,
            target_period=target_period,
            timeout=min(config.timeout_seconds, 12.0),
        )
        citations.extend(cninfo_hits)
    except Exception as exc:
        errors.append(f"cninfo:{type(exc).__name__}")

    # Tier-1: General web search (only needed if Tier-0 didn't already find official PDFs, or query asks news)
    wants_news = any(w in query for w in ("新闻", "报道", "舆情", "快讯", "传闻", "事件"))
    if not citations or wants_news:
        try:
            bocha_hits = _search_bocha(
                company=company,
                query=query,
                target_period=target_period,
                timeout=min(config.timeout_seconds, 18.0),
            )
            existing_urls = {c["url"] for c in citations}
            citations.extend(c for c in bocha_hits if c["url"] not in existing_urls)
        except Exception as exc:
            errors.append(f"bocha:{type(exc).__name__}")

    if not citations:
        try:
            ark_hits = _search_doubao_ark(company, query, timeout=min(config.timeout_seconds, 22.0))
            citations.extend(ark_hits)
        except Exception as exc:
            errors.append(f"ark_search:{type(exc).__name__}")

    if not citations:
        return {
            "status": "empty",
            "company": company,
            "query": query,
            "target_period": target_period,
            "period_coverage": 0.0 if target_period else None,
            "hits": [],
            "errors": errors,
            "message": "联网检索未返回与该公司匹配的公开来源。",
        }

    # Period-aware ranking + syndicated media repost deduplication
    citations.sort(key=lambda item: _citation_priority(item, target_period))
    citations = deduplicate_citations(citations)

    today = datetime.now(timezone.utc).date().isoformat()
    snapshot_dir = Path(config.web_snapshot_dir)
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    hits: List[Dict[str, Any]] = []
    opener = build_opener(_SafeRedirect())
    has_official_pdf_hit = False

    for cit in citations[:max_results]:
        # Once we successfully parsed a full official filing PDF covering the target period,
        # skip downloading redundant summary PDFs or secondary news pages to save 5~10s latency.
        if has_official_pdf_hit and not wants_news:
            break

        url = cit["url"]
        title = cit["title"]
        snippet = cit.get("snippet", "")
        pub_date = cit.get("published_at") or today
        cit_period = cit.get("period", "")

        try:
            validate_public_https(url)
            url_looks_pdf = url.split("?", 1)[0].lower().endswith(".pdf")
            max_bytes = 25_000_000 if url_looks_pdf else 8_000_000
            fetch_timeout = 22 if url_looks_pdf else 12
            req = Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; FinLens/0.3)",
                    "Referer": "https://www.cninfo.com.cn/" if "cninfo.com.cn" in url else url,
                    "Accept": "application/pdf,text/html;q=0.9,*/*;q=0.1",
                },
            )
            with opener.open(req, timeout=fetch_timeout) as resp:
                final_url = resp.geturl()
                validate_public_https(final_url)
                raw = resp.read(max_bytes + 1)
                ctype = resp.headers.get_content_type().lower()
                charset = resp.headers.get_content_charset() or "utf-8"
            if len(raw) > max_bytes:
                raise ValueError(f"content_exceeds_{max_bytes // 1_000_000}mb")

            sha256 = hashlib.sha256(raw).hexdigest()
            is_pdf = raw.startswith(b"%PDF-") or ctype == "application/pdf" or final_url.lower().endswith(".pdf")

            if is_pdf:
                snap_file = snapshot_dir / f"{sha256[:24]}.pdf"
                if not snap_file.exists():
                    snap_file.write_bytes(raw)
                chunks_cache = snapshot_dir / f"{sha256[:24]}.chunks_docling_v1.pkl"
                all_chunks: Optional[List[ChunkRecord]] = None
                if chunks_cache.is_file():
                    try:
                        with chunks_cache.open("rb") as fh:
                            all_chunks = pickle.load(fh)
                    except Exception:
                        all_chunks = None

                if not all_chunks:
                    doc_id = f"webpdf-{sha256[:10]}"
                    meta_cache = Path(config.index_dir) / "doc_meta_cache.json"
                    all_chunks = parse_pdf_to_chunks(
                        pdf_path=snap_file,
                        doc_id=doc_id,
                        company=company,
                        report_title=title,
                        report_period=cit_period,
                        published_at=pub_date,
                        source_url=final_url,
                        meta_cache_path=meta_cache,
                        max_full_parse_pages=14,
                        focus_query=query,
                    )
                    try:
                        with chunks_cache.open("wb") as fh:
                            pickle.dump(all_chunks, fh, protocol=pickle.HIGHEST_PROTOCOL)
                    except Exception:
                        pass

                picked_idxs = _select_diverse_pdf_chunks(all_chunks, company=company, query=query, k=6)
                for idx in picked_idxs:
                    ch = all_chunks[idx]
                    ev = evidence_store.register_chunk(ch, origin="web", source_tier="official_filing")
                    hits.append(
                        {
                            "evidence_id": ev.evidence_id,
                            "source_tier": ev.source_tier,
                            "chunk_type": ch.chunk_type,
                            "title": title,
                            "locator": ev.locator,
                            "unit": ch.unit,
                            "period": ch.report_period,
                            "covered_periods": list(ch.covered_periods),
                            "content": ch.indexed_text,
                        }
                    )
                if picked_idxs and (
                    not target_period
                    or any(
                        period_is_covered_by(target_period, all_chunks[i].covered_periods or [all_chunks[i].report_period])
                        for i in picked_idxs
                    )
                ):
                    has_official_pdf_hit = True
            else:
                text_decoded = raw.decode(charset, errors="replace")
                html_title, paragraphs = _clean_html_to_paragraphs(text_decoded)
                if not paragraphs:
                    raise ValueError("empty_html_body")
                picked_idxs = _top_bm25_indices(paragraphs, f"{company} {query}", k=2)
                for p_i, idx in enumerate(picked_idxs, 1):
                    para = paragraphs[idx]
                    detected_periods = infer_periods_in_text(f"{html_title or title} {para}")
                    para_period = detected_periods[0] if detected_periods else cit_period
                    para_unit = _extract_unit(para)
                    meta_header = (
                        f"[网页证据] 公司: {company} | 标题: {html_title or title} "
                        f"| 报告期: {para_period or '未明确'} | 来源级别: web_article "
                        f"| 日期: {pub_date} | URL: {final_url}\n{para}"
                    )
                    ev = evidence_store.register_web_piece(
                        chunk_id=f"webhtml-{sha256[:10]}:p{p_i}",
                        company=company,
                        title=html_title or title,
                        text=meta_header,
                        url=final_url,
                        source_tier="web_article",
                        period=para_period,
                        unit=para_unit,
                        published_at=pub_date,
                        sha256=sha256,
                    )
                    hits.append(
                        {
                            "evidence_id": ev.evidence_id,
                            "source_tier": ev.source_tier,
                            "title": html_title or title,
                            "locator": final_url,
                            "period": para_period,
                            "covered_periods": detected_periods or ([para_period] if para_period else []),
                            "unit": para_unit,
                            "content": meta_header,
                        }
                    )
        except Exception as exc:
            url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()[:10]
            lead_text = (
                f"[未核验搜索摘要 - 严禁直接作为确定性数值结论] 标题: {title}\n"
                f"摘要: {snippet}\nURL: {url} (原文抓取失败原因: {type(exc).__name__})"
            )
            ev = evidence_store.register_web_piece(
                chunk_id=f"websnip-{url_hash}",
                company=company,
                title=title,
                text=lead_text,
                url=url,
                source_tier="unverified_snippet",
                period=cit_period,
                published_at=pub_date,
            )
            hits.append(
                {
                    "evidence_id": ev.evidence_id,
                    "source_tier": "unverified_snippet",
                    "title": title,
                    "locator": url,
                    "period": cit_period,
                    "covered_periods": [cit_period] if cit_period else [],
                    "content": lead_text,
                }
            )

    # Compute first-class `period_coverage` signal over verified hits
    verified_hits = [h for h in hits if h.get("source_tier") != "unverified_snippet"]
    matched_periods: Set[str] = set()
    period_matched_count = 0
    for h in verified_hits:
        h_periods = h.get("covered_periods") or ([h["period"]] if h.get("period") else [])
        for p in h_periods:
            if p:
                matched_periods.add(p)
        if target_period and period_is_covered_by(target_period, h_periods):
            period_matched_count += 1

    if target_period:
        period_coverage: Optional[float] = (
            round(period_matched_count / len(verified_hits), 3) if verified_hits else 0.0
        )
    else:
        period_coverage = None

    result: Dict[str, Any] = {
        "status": "ok" if hits else "empty",
        "company": company,
        "query": query,
        "target_period": target_period,
        "matched_periods": sorted(matched_periods),
        "period_coverage": period_coverage,
        "hits": hits,
    }
    if target_period and period_coverage == 0.0:
        result["period_mismatch_warning"] = (
            f"注意：本次检索未命中目标期间 {target_period} 的有效原文（当前命中的期间为：{sorted(matched_periods) or ['未识别']}）。"
            f"切勿将其他期间的数据当作 {target_period} 回答！若仍有重试额度，请改用精简关键词（如 '{company} {_build_period_search_phrase(target_period)} 营收 净利润'）重试一次；否则请明确说明 {target_period} 证据不足。"
        )
    return result
