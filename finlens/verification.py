"""EvidenceStore, CalcStore, Numeric Grounding helpers, and OutputVerifier guardrail."""
from __future__ import annotations

import re
import threading
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .periods import parse_period, period_is_covered_by
from .schema import CalculationRecord, ChunkRecord, EvidenceItem, UNITS


_RAW_NUM_RE = re.compile(r"(?<![A-Za-z0-9_])-?\d[\d,]*(?:\.\d+)?(?![A-Za-z0-9_])")
_PAREN_NEG_RE = re.compile(r"[（(]\s*(\d[\d,]*(?:\.\d+)?)\s*[）)]")
_CITATION_TAG_RE = re.compile(r"\[([EWC]\d+)\]")

# Allowed pure scaling constants in formulas (e.g. *100 for %, /100000 for 千元->亿元)
_SCALING_CONSTANTS: Set[Decimal] = {
    Decimal("1"),
    Decimal("2"),
    Decimal("4"),
    Decimal("10"),
    Decimal("12"),
    Decimal("100"),
    Decimal("365"),
    Decimal("1000"),
    Decimal("10000"),
    Decimal("100000"),
    Decimal("1000000"),
    Decimal("100000000"),
}


def extract_numeric_decimals(text: str) -> Set[Decimal]:
    """Extract all numeric values (normalized Decimal, both signed and abs) from raw text."""
    values: Set[Decimal] = set()
    if not text:
        return values
    for m in _RAW_NUM_RE.finditer(text):
        tok = m.group(0).replace(",", "")
        try:
            d = Decimal(tok).normalize()
            values.add(d)
            values.add(abs(d))
        except InvalidOperation:
            continue
    for m in _PAREN_NEG_RE.finditer(text):
        tok = m.group(1).replace(",", "")
        try:
            d = Decimal(tok).normalize()
            values.add(d)
            values.add(-d)
        except InvalidOperation:
            continue
    return values


def number_grounded_in_set(val: Decimal, allowed: Set[Decimal], rel_tol: Decimal = Decimal("0.0005")) -> bool:
    """Check if `val` matches any number in `allowed` (exact or within rounding display tolerance)."""
    norm = val.normalize()
    if norm in allowed or abs(norm) in allowed:
        return True
    # Also check common unit-rescaled display forms (e.g. 165,220,844 千元 displayed as 1,652.21 亿元)
    for scale in (
        Decimal(1),
        Decimal(10),
        Decimal(100),
        Decimal(1_000),
        Decimal(10_000),
        Decimal(100_000),
        Decimal(1_000_000),
        Decimal(100_000_000),
    ):
        scaled = val * scale
        for cand in allowed:
            denom = max(abs(cand), Decimal(1))
            if abs(abs(scaled) - abs(cand)) / denom <= rel_tol:
                return True
    return False


class EvidenceStore:
    """Per-turn registry of retrieved local [E#] and web [W#] evidence chunks."""

    def __init__(self):
        self.items: Dict[str, EvidenceItem] = {}
        self._chunk_to_eid: Dict[str, str] = {}
        self._local_seq = 0
        self._web_seq = 0
        self._lock = threading.Lock()

    def register_chunk(
        self,
        chunk: ChunkRecord,
        origin: str = "local",
        source_tier: str = "official_filing",
    ) -> EvidenceItem:
        with self._lock:
            if chunk.chunk_id in self._chunk_to_eid:
                return self.items[self._chunk_to_eid[chunk.chunk_id]]

            if origin == "local":
                self._local_seq += 1
                eid = f"E{self._local_seq}"
                tier = "web_article" if chunk.doc_id.endswith("-broker") else "official_filing"
            else:
                self._web_seq += 1
                eid = f"W{self._web_seq}"
                tier = source_tier

            item = EvidenceItem(
                evidence_id=eid,
                origin=origin,
                source_tier=tier,
                chunk_id=chunk.chunk_id,
                company=chunk.company,
                period=chunk.report_period,
                covered_periods=list(chunk.covered_periods),
                scope=chunk.scope,
                currency=chunk.currency,
                unit=chunk.unit,
                locator=chunk.source_url,
                quote=chunk.indexed_text,
                report_title=chunk.report_title,
                published_at=chunk.published_at,
                snapshot_sha256=chunk.snapshot_sha256,
            )
            self.items[eid] = item
            self._chunk_to_eid[chunk.chunk_id] = eid
            return item

    def register_web_piece(
        self,
        chunk_id: str,
        company: str,
        title: str,
        text: str,
        url: str,
        source_tier: str,
        period: str = "",
        unit: str = "",
        published_at: str = "",
        sha256: str = "",
    ) -> EvidenceItem:
        with self._lock:
            if chunk_id in self._chunk_to_eid:
                return self.items[self._chunk_to_eid[chunk_id]]
            self._web_seq += 1
            eid = f"W{self._web_seq}"
            item = EvidenceItem(
                evidence_id=eid,
                origin="web",
                source_tier=source_tier,
                chunk_id=chunk_id,
                company=company,
                period=period,
                covered_periods=[period] if period else [],
                scope="合并",
                currency="CNY",
                unit=unit,
                locator=url,
                quote=text,
                report_title=title,
                published_at=published_at,
                snapshot_sha256=sha256,
            )
            self.items[eid] = item
            self._chunk_to_eid[chunk_id] = eid
            return item

    def get(self, eid: str) -> Optional[EvidenceItem]:
        return self.items.get(eid)


class CalcStore:
    """Per-turn registry of deterministic sandbox calculations [C#]."""

    def __init__(self):
        self.records: Dict[str, CalculationRecord] = {}
        self._seq = 0

    def add(
        self,
        expression: str,
        variables: Dict[str, str],
        result: str,
        formatted: str,
        formula_rendered: str,
        unit: str,
        description: str,
        source_evidence_ids: List[str],
        unit_check_warning: Optional[str] = None,
    ) -> CalculationRecord:
        self._seq += 1
        cid = f"C{self._seq}"
        rec = CalculationRecord(
            calc_id=cid,
            expression=expression,
            variables=dict(variables),
            result=result,
            formatted=formatted,
            formula_rendered=formula_rendered,
            unit=unit,
            description=description,
            source_evidence_ids=list(source_evidence_ids),
            unit_check_warning=unit_check_warning,
        )
        self.records[cid] = rec
        return rec


class VerificationCheck:
    def __init__(
        self,
        passed: bool,
        feedback: str = "",
        cited_evidence_ids: Optional[List[str]] = None,
        cited_calc_ids: Optional[List[str]] = None,
        conflicts: Optional[List[Dict[str, Any]]] = None,
        target_periods: Optional[List[str]] = None,
        period_coverage: Optional[float] = None,
    ):
        self.passed = passed
        self.feedback = feedback
        self.cited_evidence_ids = cited_evidence_ids or []
        self.cited_calc_ids = cited_calc_ids or []
        self.conflicts = conflicts or []
        self.target_periods = target_periods or []
        self.period_coverage = period_coverage


_METRIC_LINE_PATTERNS = (
    ("营业收入", re.compile(r"(?:营业总?收入|营收)\s*(?:（[^）]*）)?\s*[|：:为约为]*\s*(-?\d[\d,]*(?:\.\d+)?)\s*(亿元|百万元|万元|千元|元)?")),
    ("归母净利润", re.compile(r"归属于上市公司股东的净利润\s*(?:（[^）]*）)?\s*[|：:为约为]*\s*(-?\d[\d,]*(?:\.\d+)?)\s*(亿元|百万元|万元|千元|元)?")),
    ("扣非净利润", re.compile(r"扣除非经常性损益的?净利润\s*(?:（[^）]*）)?\s*[|：:为约为]*\s*(-?\d[\d,]*(?:\.\d+)?)\s*(亿元|百万元|万元|千元|元)?")),
    ("经营活动现金流", re.compile(r"经营活动产生的现金流量净额\s*(?:（[^）]*）)?\s*[|：:为约为]*\s*(-?\d[\d,]*(?:\.\d+)?)\s*(亿元|百万元|万元|千元|元)?")),
)


def detect_store_conflicts(evidence_store: EvidenceStore, rel_tol: Decimal = Decimal("0.005")) -> List[Dict[str, Any]]:
    """Detect >0.5% numeric discrepancies across distinct sources for the same 6-tuple:
    (company, metric, period, scope, currency, basis='reported').
    Collapses identical file mirrors via snapshot_sha256.
    """
    buckets: Dict[Tuple[str, str, str, str, str], List[Dict[str, Any]]] = {}
    for eid, item in evidence_store.items.items():
        if item.source_tier == "unverified_snippet" or not item.period:
            continue
        # Only compare single-period unambiguous tables/articles to avoid mixing Q3 single vs Q1-Q3 YTD
        if len(item.covered_periods) > 1 and "本报告期" in item.quote and "年初至报告期" in item.quote:
            # First numeric column in summary table corresponds to single report_period
            pass
        for metric_name, pat in _METRIC_LINE_PATTERNS:
            m = pat.search(item.quote)
            if not m:
                continue
            raw_num = m.group(1).replace(",", "")
            inline_unit = m.group(2) or item.unit
            if inline_unit not in UNITS or inline_unit == "%":
                continue
            try:
                norm_yuan = Decimal(raw_num) * UNITS[inline_unit]
            except InvalidOperation:
                continue
            key = (item.company, metric_name, item.period, item.scope, item.currency)
            seen = buckets.setdefault(key, [])
            # Deduplicate identical PDF mirrors by sha256 + normalized value
            if item.snapshot_sha256 and any(
                x["sha256"] == item.snapshot_sha256 and x["norm_yuan"] == norm_yuan for x in seen
            ):
                continue
            seen.append(
                {
                    "evidence_id": eid,
                    "raw_value": m.group(1),
                    "unit": inline_unit,
                    "norm_yuan": norm_yuan,
                    "source_tier": item.source_tier,
                    "report_title": item.report_title,
                    "locator": item.locator,
                    "sha256": item.snapshot_sha256,
                }
            )

    conflicts: List[Dict[str, Any]] = []
    for (company, metric_name, period, scope, currency), rows in buckets.items():
        if len(rows) < 2:
            continue
        # Only flag conflict if distinct documents/sources disagree beyond 0.5%
        distinct_sources = {(r["report_title"], r["locator"].split("#")[0]) for r in rows}
        if len(distinct_sources) < 2:
            continue
        has_diff = False
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                a, b = rows[i]["norm_yuan"], rows[j]["norm_yuan"]
                denom = max(abs(a), abs(b), Decimal(1))
                if abs(a - b) / denom > rel_tol:
                    has_diff = True
                    break
        if has_diff:
            conflicts.append(
                {
                    "company": company,
                    "metric": metric_name,
                    "period": period,
                    "scope": scope,
                    "currency": currency,
                    "tolerance": str(rel_tol),
                    "sources": [
                        {
                            "evidence_id": r["evidence_id"],
                            "value": f"{r['raw_value']}{r['unit']}",
                            "source_tier": r["source_tier"],
                            "report_title": r["report_title"],
                            "locator": r["locator"],
                        }
                        for r in rows
                    ],
                }
            )
    return conflicts


class OutputVerifier:
    """Post-generation guardrail:
    1. All cited [E#]/[W#]/[C#] tags must exist in current turn stores.
    2. Unverified web snippets [W#] cannot be the sole citation for definitive financial figures.
    3. If evidence was retrieved and the answer states concrete financial numbers (not refusal/clarify),
       at least one valid [E#]/[W#]/[C#] citation must be present and large numbers must be grounded.
    4. Unreconciled >0.5% multi-source conflicts must be acknowledged (or appended deterministically).
    """

    def _compute_period_coverage(
        self, question: str, evidence_store: EvidenceStore
    ) -> Tuple[List[str], Optional[float]]:
        if not question:
            return [], None
        pr = parse_period(question, anchor_year=2026)
        targets = [p for p in ([pr.primary] + list(pr.extra)) if p]
        if not targets:
            return [], None
        ev_periods: Set[str] = set()
        for item in evidence_store.items.values():
            if item.source_tier == "unverified_snippet":
                continue
            for p in item.covered_periods or ([item.period] if item.period else []):
                if p:
                    ev_periods.add(p)
        if not ev_periods:
            return targets, 0.0
        covered = sum(1 for tp in targets if period_is_covered_by(tp, ev_periods))
        return targets, round(covered / len(targets), 3)

    def verify(
        self,
        answer_text: str,
        evidence_store: EvidenceStore,
        calc_store: CalcStore,
        question: str = "",
    ) -> VerificationCheck:
        text = (answer_text or "").strip()
        target_periods, period_coverage = self._compute_period_coverage(question, evidence_store)
        tags = _CITATION_TAG_RE.findall(text)
        cited_e: List[str] = []
        cited_c: List[str] = []
        unknown_tags: List[str] = []

        for tag in tags:
            if tag.startswith(("E", "W")):
                if tag in evidence_store.items:
                    if tag not in cited_e:
                        cited_e.append(tag)
                else:
                    unknown_tags.append(tag)
            elif tag.startswith("C"):
                if tag in calc_store.records:
                    if tag not in cited_c:
                        cited_c.append(tag)
                else:
                    unknown_tags.append(tag)

        if unknown_tags:
            valid_ids = list(evidence_store.items.keys()) + list(calc_store.records.keys())
            return VerificationCheck(
                passed=False,
                feedback=(
                    f"回答中引用了不存在的编号 {unknown_tags}。"
                    f"当前可用合法编号仅为：{valid_ids}。请修正引用编号并严禁编造。"
                ),
            )

        # Check if this is a refusal / clarification / insufficient-evidence response
        is_non_numeric_reply = any(
            kw in text
            for kw in (
                "不提供股票",
                "投资建议",
                "买卖建议",
                "证据不足",
                "未能找到",
                "未收录",
                "未披露",
                "无法确定",
                "请确认",
                "请选择",
                "澄清",
            )
        )

        # Strip citation tags, page markers (P116 / 第98页), years (2020..2030), stock codes
        scrubbed = _CITATION_TAG_RE.sub("", text)
        scrubbed = re.sub(r"(?<![A-Za-z0-9])P\s*\d{1,4}(?!\d)|第\s*\d{1,4}\s*页|#page=\d+", " ", scrubbed, flags=re.I)
        scrubbed = re.sub(r"20[12]\d\s*[年\-/QHFY]", " ", scrubbed)
        scrubbed = re.sub(r"(?<!\d)(?:00\d{4}|30\d{4}|60\d{4}|68\d{4})(?!\d)", " ", scrubbed)
        answer_num_matches = re.findall(
            r"(-?\d[\d,]{2,}(?:\.\d+)?|-?\d+\.\d+)\s*(?:亿元|百万元|万元|千元|元|%|个百分点)?",
            scrubbed,
        )

        if answer_num_matches and evidence_store.items and not cited_e and not cited_c and not is_non_numeric_reply:
            return VerificationCheck(
                passed=False,
                feedback=(
                    "回答中包含具体财务数值，但未标注任何证据编号（如 [E1]、[W1] 或计算编号 [C1]）。"
                    "请在每个数据结论后明确附上来源编号。"
                ),
            )

        # Check unverified snippet misuse
        if cited_e and all(evidence_store.items[eid].source_tier == "unverified_snippet" for eid in cited_e):
            if answer_num_matches and not is_non_numeric_reply:
                return VerificationCheck(
                    passed=False,
                    feedback=(
                        f"所引用的 {cited_e} 仅为未抓取到原文的搜索摘要（unverified_snippet），"
                        "不能直接作为确定性财务数值结论，请将其降级表述为待核验线索并说明证据不足。"
                    ),
                )

        # Numeric grounding check on cited evidence + calculator records
        if (cited_e or cited_c) and answer_num_matches:
            allowed_numbers: Set[Decimal] = set()
            # Include all cited evidence numbers + transitively referenced evidence from cited calcs
            relevant_eids = set(cited_e)
            for cid in cited_c:
                rec = calc_store.records[cid]
                relevant_eids.update(rec.source_evidence_ids)
                allowed_numbers.update(extract_numeric_decimals(rec.result))
                allowed_numbers.update(extract_numeric_decimals(rec.formatted))
                allowed_numbers.update(extract_numeric_decimals(rec.formula_rendered))
            for eid in relevant_eids:
                item = evidence_store.get(eid)
                if item:
                    allowed_numbers.update(extract_numeric_decimals(item.quote))

            ungrounded: List[str] = []
            for raw_tok in answer_num_matches:
                clean_tok = raw_tok.replace(",", "")
                try:
                    d = Decimal(clean_tok)
                except InvalidOperation:
                    continue
                if abs(d) in _SCALING_CONSTANTS or abs(d) < Decimal("10"):
                    continue
                if not number_grounded_in_set(d, allowed_numbers, rel_tol=Decimal("0.005")):
                    ungrounded.append(raw_tok)

            if ungrounded:
                return VerificationCheck(
                    passed=False,
                    feedback=(
                        f"检测到以下数值未在所引用的证据原文或 python_calculator 计算结果中出现：{ungrounded[:5]}。"
                        "严禁大模型心算或四舍五入编造数值！若该数值由加减乘除/同比/比率得出，请先调用 python_calculator 工具并引用返回的 [C#] 编号。"
                    ),
                    target_periods=target_periods,
                    period_coverage=period_coverage,
                )

            # Cross-period misattribution guard (only when model claims a definitive answer, NOT honest refusal)
            if target_periods and not is_non_numeric_reply:
                cited_periods: Set[str] = set()
                all_have_period = True
                for eid in relevant_eids:
                    it = evidence_store.get(eid)
                    if not it:
                        continue
                    ps = it.covered_periods or ([it.period] if it.period else [])
                    if not ps:
                        all_have_period = False
                    else:
                        cited_periods.update(ps)
                if all_have_period and cited_periods and not any(
                    period_is_covered_by(tp, cited_periods) for tp in target_periods
                ):
                    return VerificationCheck(
                        passed=False,
                        feedback=(
                            f"期间错配拦截：用户询问的目标期间为 {target_periods}，但所引用的证据期间仅为 {sorted(cited_periods)}（两者不相交）！"
                            "严禁将其他报告期的数据张冠李戴当作目标期间结论；请明确说明目标期间“证据不足”。"
                        ),
                        target_periods=target_periods,
                        period_coverage=period_coverage,
                    )

        conflicts = detect_store_conflicts(evidence_store)
        return VerificationCheck(
            passed=True,
            cited_evidence_ids=cited_e,
            cited_calc_ids=cited_c,
            conflicts=conflicts,
            target_periods=target_periods,
            period_coverage=period_coverage,
        )
