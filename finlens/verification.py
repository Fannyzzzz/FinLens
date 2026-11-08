"""Evidence-bound output: the model selects IDs, code renders supported claims.

This verifies internal consistency and provenance, not real-world truth. Facts in
the corpus must be curated against originals; raw web snippets remain leads.
"""
from dataclasses import asdict, replace
from decimal import Decimal
from itertools import combinations
import re

from . import metrics_registry
from .router import requested_metrics, requested_period, requested_risk_topics
from .schema import METRICS, SOURCES, UNITS


def evidence_channel(doc):
    """Classify evidence by provenance, not by transport used to fetch it."""
    if doc.source == "local":
        return "local"
    if doc.source_kind.startswith("official_filing") or doc.source_kind == "exchange_filing":
        return "official"
    if doc.source == "report" or doc.source_kind == "web_report":
        return "report"
    return "news"


def number(value):
    return format(Decimal(value).quantize(Decimal("0.01")), "f").rstrip("0").rstrip(".")


def _display_risk(value):
    """Show a risk without repeating its generic prefix in every bullet."""
    text = value.strip()
    for prefix in ("风险提示：", "风险提示:", "风险："):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
    return text.replace("风险：风险：", "风险：").replace("风险:风险:", "风险:")


def period_order(period):
    suffix = period[4:]
    ending_month = {"Q1": 3, "Q2": 6, "Q3": 9, "Q4": 12, "H1": 6, "H2": 12, "FY": 12}[suffix]
    return int(period[:4]), ending_month, {"FY": 3, "H1": 2, "H2": 2}.get(suffix, 1)


def _origin_priority(doc):
    return {"local": 0, "official": 0, "report": 1, "news": 2}.get(evidence_channel(doc), 3)


def _close_value(a, b):
    scale = max(abs(a), abs(b), Decimal(1))
    return abs(a - b) / scale <= Decimal("0.005")


class EvidenceStore:
    def __init__(self):
        self.documents = {}
        self.facts = {}
        self.risks = {}
        self._canonical = []

    @property
    def canonical_ids(self):
        return {row["fact_id"] for row in self._canonical}

    def adopt_extracted(self, doc, fact):
        """Register a post-gather extracted fact on an already-stored document."""
        self.documents.setdefault(doc.id, doc)
        self.facts[fact.id] = (doc, fact)
        self._canonical.append({"key": fact.key(doc.company),
                                "normalized": fact.normalized,
                                "priority": _origin_priority(doc),
                                "fact_id": fact.id})
        if fact.id not in self.canonical_ids:
            pass  # membership re-checked below via property

    def add(self, documents):
        docs = []
        for doc in documents:
            if doc.id in self.documents or any(row.id == doc.id for row in docs):
                continue
            docs.append(doc)
        for doc in docs:
            self.documents[doc.id] = doc
            for fact in doc.facts:
                self.facts[fact.id] = (doc, fact)
                key = fact.key(doc.company)
                match = next((row for row in self._canonical
                              if row["key"] == key and _close_value(row["normalized"], fact.normalized)), None)
                if match is None:
                    self._canonical.append({"key": key, "normalized": fact.normalized,
                                            "priority": _origin_priority(doc),
                                            "fact_id": fact.id})
                elif _origin_priority(doc) < match["priority"]:
                    match.update({"priority": _origin_priority(doc), "fact_id": fact.id})
            for index, risk in enumerate(doc.risks):
                self.risks[doc.id + ":risk:" + str(index)] = (doc, risk)

    def catalog(self, ranked_ids, question="", metrics=None, period=None):
        metrics = metrics if metrics is not None else requested_metrics(question)
        period = period if period is not None else requested_period(question)
        result = []
        for doc_id in ranked_ids:
            doc = self.documents[doc_id]
            result.append({
                "id": doc.id, "source": doc.source,
                "published_at": None if doc.source_kind in ("search_lead", "official_filing_retrieved") else doc.published_at,
                "retrieved_at": doc.published_at if doc.source_kind in ("search_lead", "official_filing_retrieved") else None,
                "facts": [asdict(f) for f in doc.facts
                          if f.id in self.canonical_ids
                          and (not metrics or f.metric in metrics) and (not period or f.period == period)],
                "risks": [{"id": doc.id + ":risk:" + str(i), "quote": r} for i, r in enumerate(doc.risks)],
                "pending": doc.pending[:5],
                "unverified_web_lead": doc.source == "news" and not doc.facts and not doc.risks,
            })
        return result

    def conflicts(self, question="", metrics=None, period=None):
        groups = self.comparison_groups(question, metrics=metrics, period=period)
        conflicts = []
        for key, values in groups.items():
            disagree = False
            for (_, a), (_, b) in combinations(values, 2):
                scale = max(abs(a.normalized), abs(b.normalized), Decimal(1))
                if abs(a.normalized - b.normalized) / scale > Decimal("0.005"):
                    disagree = True
            if disagree:
                conflicts.append({
                    "company": key[0], "metric": key[1], "period": key[2],
                    "scope": key[3], "currency": key[4], "basis": key[5],
                    "relative_tolerance": "0.005",
                    "evidence": [{"document_id": d.id, "fact_id": f.id, "value": f.value, "unit": f.unit,
                                  "source": d.source, "locator": d.locator,
                                  "snapshot_sha256": d.snapshot_sha256,
                                  "snapshot_path": d.snapshot_path} for d, f in values],
                })
        return conflicts

    def comparison_groups(self, question="", metrics=None, period=None):
        groups = {}
        metrics = metrics if metrics is not None else requested_metrics(question)
        period = period if period is not None else requested_period(question)
        for doc, fact in self.facts.values():
            if metrics and fact.metric not in metrics or period and fact.period != period:
                continue
            groups.setdefault(fact.key(doc.company), []).append((doc, fact))
        # Collapse byte-identical mirrors of the same official report. Keep
        # distinct source channels and different values for cross-checking.
        for key, values in list(groups.items()):
            kept, seen = [], set()
            for doc, fact in values:
                if evidence_channel(doc) == "official" and any(
                        other.source == "local" and other_fact.normalized == fact.normalized
                        for other, other_fact in values):
                    continue
                if evidence_channel(doc) == "official" and doc.snapshot_sha256:
                    marker = ("official_snapshot", doc.snapshot_sha256, fact.normalized)
                else:
                    marker = (doc.id, fact.normalized)
                if marker not in seen:
                    seen.add(marker)
                    kept.append((doc, fact))
            groups[key] = kept
        return groups

    def validate_ids(self, claim_ids, risk_ids, visible=None):
        allowed_facts = set(self.facts) & self.canonical_ids
        allowed_risks = set(self.risks)
        if visible is not None:
            allowed_facts &= {f["id"] for d in visible for f in d["facts"]}
            allowed_risks &= {r["id"] for d in visible for r in d["risks"]}
        invalid = [i for i in claim_ids if i not in allowed_facts] + [i for i in risk_ids if i not in allowed_risks]
        return list(dict.fromkeys(i for i in claim_ids if i in allowed_facts)), list(dict.fromkeys(i for i in risk_ids if i in allowed_risks)), invalid

    def deterministic_selection(self, question="", simple=False, metrics=None,
                                period=None, risk_hint=None):
        metrics = metrics if metrics is not None else requested_metrics(question)
        period = period if period is not None else requested_period(question)
        pairs = [(d, f) for d, f in self.facts.values()
                 if f.id in self.canonical_ids
                 and (not metrics or f.metric in metrics) and (not period or f.period == period)]
        if simple and not period and pairs:
            latest = max((f.period for _, f in pairs), key=period_order)
            pairs = [(d, f) for d, f in pairs if f.period == latest]
        topics = [w.strip() for w in re.split(r"[、,，\s]+", risk_hint or "") if w.strip()]
        if not topics:
            topics = requested_risk_topics(question)
        selected_risks = [risk_id for risk_id, (_, quote) in self.risks.items()
                          if not topics or any(topic in quote for topic in topics)]
        return [f.id for d, f in pairs][:30], [] if simple else selected_risks[:30]

    def render(self, company, question, claim_ids, risk_ids, warnings, as_of,
               metrics=None, period=None):
        claims, risks, invalid = self.validate_ids(claim_ids, risk_ids)
        conflicts = self.conflicts(question, metrics=metrics, period=period)
        used = {}

        def citation(doc):
            used[doc.id] = doc
            label = "官方财报" if doc.source_kind.startswith("official_filing") else SOURCES[doc.source]
            return "[" + label + "][" + doc.id + "]"

        lines = [(company or "未识别公司") + "｜基本面证据核验（资料截止 " + as_of + "）"]
        if any(doc.synthetic for doc in self.documents.values()):
            lines.append("演示标识：包含虚构模拟数据，不代表真实公司经营情况。")
        direct = []
        # A fact repeated in an official PDF and several search results should
        # be rendered once, with one citation per independent evidence channel.
        claim_groups = {}
        for fact_id in claims:
            doc, fact = self.facts[fact_id]
            claim_groups.setdefault((fact.key(doc.company), fact.normalized, fact.unit), []).append((doc, fact))
        def doc_priority(pair):
            doc = pair[0]
            return {"local": 0, "official": 0, "report": 1, "news": 2}.get(evidence_channel(doc), 3)
        for pairs in claim_groups.values():
            pairs.sort(key=doc_priority)
            doc, fact = pairs[0]
            cite_docs = []
            channels = set()
            snapshots = set()
            for candidate, _ in pairs:
                channel = evidence_channel(candidate)
                snapshot = candidate.snapshot_sha256 if channel == "official" else None
                if channel in channels or snapshot and snapshot in snapshots:
                    continue
                channels.add(channel)
                if snapshot:
                    snapshots.add(snapshot)
                cite_docs.append(candidate)
            citations = "".join(citation(candidate) for candidate in cite_docs)
            direct.append("- %s %s：%s%s（%s，%s，%s）。%s" % (
                fact.period, metrics_registry.name(fact.metric), fact.value, fact.unit,
                fact.scope, fact.currency, fact.basis, citations))
        # Only deterministic derived claims; never accept free-form numeric prose.
        local = [(d, f) for i, (d, f) in self.facts.items() if i in claims and d.source == "local"]
        profits = sorted([(d, f) for d, f in local if f.metric == "net_profit"], key=lambda pair: period_order(pair[1].period))
        for (old_doc, old), (new_doc, new) in combinations(profits, 2):
            if (new.period[:4].isdigit() and old.period[:4].isdigit()
                    and int(new.period[:4]) - int(old.period[:4]) == 1
                    and new.period[4:] == old.period[4:]
                    and (new.scope, new.currency, new.basis) == (old.scope, old.currency, old.basis)
                    and old.normalized > 0):
                change = (new.normalized - old.normalized) / old.normalized * 100
                direct.append("- 按本地财报口径，%s 归母净利润同比%s %s%%；计算为 (%s−%s)/%s。%s%s" % (
                    new.period, "增长" if change >= 0 else "下降", number(abs(change)),
                    number(new.normalized / UNITS[new.unit]), number(old.normalized / UNITS[new.unit]),
                    number(old.normalized / UNITS[new.unit]),
                    citation(old_doc), citation(new_doc) if new_doc.id != old_doc.id else ""))
        if risks:
            direct.append("以下为与问题相关、由公司披露的风险（共 %d 项，均为来源表述，不代表已发生损失）：" % len(risks))
            for index, risk_id in enumerate(risks, 1):
                doc, risk = self.risks[risk_id]
                direct.append("  %d. %s %s" % (index, _display_risk(risk), citation(doc)))
        if direct:
            lines.extend(["", "结论（直接回答）"])
            lines.extend(direct)
        else:
            lines.extend(["", "结论（直接回答）",
                          "证据不足：当前没有可支持该问题的结构化事实或已整理风险摘录。"])
        verification = []
        if conflicts:
            for conflict in conflicts:
                pieces = []
                for item in conflict["evidence"]:
                    doc = self.documents[item["document_id"]]
                    pieces.append(item["value"] + item["unit"] + citation(doc))
                verification.append("- 数据存在冲突：%s %s（%s/%s/%s）分别为 %s。保留各来源原值，需回查原始公告及更正记录；上述财报口径计算不能消除该分歧。" % (
                    conflict["period"], metrics_registry.name(conflict["metric"]), conflict["scope"], conflict["currency"], conflict["basis"], "；".join(pieces)))
        elif len({evidence_channel(d) for d in self.documents.values() if d.facts}) >= 2:
            comparable = any(len({evidence_channel(d) for d, f in pairs}) >= 2 for pairs in self.comparison_groups(question).values())
            ref_docs = {}
            for pairs in self.comparison_groups(question).values():
                for d, _ in pairs:
                    ref_docs[d.id] = d
            refs = "".join(citation(d) for d in ref_docs.values())
            if comparable:
                verification.append("核验范围：在已检索的同公司、同期间、同口径、同币种、同计量基础结构化数据内，未检测到超过0.5%容差的冲突；不同期间不直接判为冲突。" + refs)
            else:
                verification.append("核验范围：资料来自多个渠道，但缺乏同期间同口径可比较的结构化数据；不同期间不直接判为冲突，不能据此声称来源一致。" + refs)
        else:
            verification.append("核验范围：可比较的结构化多源证据不足，不能据此声称来源一致。")
        if verification:
            lines.extend(["", "核验说明"])
            lines.extend(verification)
        supplemental = []
        for doc in self.documents.values():
            if not doc.synthetic and doc.source == "news" and not doc.facts and not doc.risks:
                retrieved_only = doc.source_kind in ("search_lead", "official_filing_retrieved")
                date_label = "检索时间" if retrieved_only else "发布日期"
                supplemental.append("- 未纳入结论的网页线索：%s（%s：%s）。尚未提升为结构化结论，不作为回答依据。%s" %
                                   (doc.title, date_label, doc.published_at, citation(doc)))
            for issue in doc.pending:
                if metrics and issue.get("metric") in metrics:
                    supplemental.append("- 指标待核验：%s，原因 %s；原文位置 %s。%s" % (
                        metrics_registry.name(issue["metric"])
                        if issue["metric"] in METRICS else issue["metric"],
                        issue["reason"], issue["locator"], citation(doc)))
        if supplemental:
            lines.extend(["", "补充线索（未纳入结论）"])
            lines.extend(supplemental)
        if warnings:
            lines.extend(["", "覆盖限制"])
            for warning in warnings:
                lines.append("  " + warning)
        if used:
            lines.extend(["", "来源索引"])
            for doc in used.values():
                date_label = "检索时间" if doc.source_kind == "search_lead" else "发布日期"
                lines.append("- [%s] %s｜%s %s｜%s%s%s%s" % (
                    doc.id, doc.title, date_label, doc.published_at, doc.locator,
                    "｜模拟" if doc.synthetic else "",
                    "｜快照 SHA256 " + doc.snapshot_sha256 if doc.snapshot_sha256 else "",
                    "｜本地文件 " + doc.snapshot_path if doc.snapshot_path else ""))
        return "\n".join(lines), conflicts, [
            {"id": d.id, "source": d.source, "title": d.title, "locator": d.locator,
             "source_kind": d.source_kind, "origin": d.origin,
             "published_at": None if d.source_kind in ("search_lead", "official_filing_retrieved") else d.published_at,
             "retrieved_at": d.published_at if d.source_kind in ("search_lead", "official_filing_retrieved") else None,
             "synthetic": d.synthetic, "snapshot_sha256": d.snapshot_sha256,
             "snapshot_path": d.snapshot_path} for d in used.values()
        ], invalid
