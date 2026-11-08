"""Deterministic evidence coverage and marginal-search stopping policy.

Coverage is computed from a validated RequiredSpec (from QuerySpec or the
legacy keyword fallback) plus validated facts and source metadata after each
observation. It guides the next tool choice and exposes gaps; the model still
makes the final completeness judgment. Evidence IDs are validated by the
controller and the verifier before rendering.
"""
import re
from dataclasses import asdict, dataclass

from .queryspec import RequiredSpec


TOOL_SOURCE = {"local_financials": "local", "news_search": "news", "report_search": "report", "web_search": "web"}


@dataclass
class CoverageSnapshot:
    required: dict
    rows: list
    sources: dict
    conflicts: list
    missing: list
    next_tools: list
    decision: str
    reason: str
    remaining_steps: int
    remaining_seconds: float

    def to_dict(self):
        return asdict(self)


class CoveragePlanner:
    def __init__(self, corpus, registry):
        self.corpus = corpus
        self.registry = registry

    def assess(self, required, company, store, attempts, remaining_steps, remaining_seconds):
        assert isinstance(required, RequiredSpec)
        metrics = required.metrics
        period = required.period or ""
        needs_risk = required.risk
        risk_hint_words = [w.strip() for w in re.split(r"[、,，\s]+", required.risk_hint) if w.strip()]
        local_enabled = getattr(self.registry, "local_enabled", True)
        web_enabled = getattr(self.registry, "web_enabled", False)
        expected_sources = ((["local"] if local_enabled else []) +
                            (["web"] if web_enabled else []))
        source_seen = {
            "local": any(d.origin == "local" for d in store.documents.values()),
            # An official filing mirrored by the web search is the same evidence
            # as the local filing snapshot, not independent news coverage.
            "news": any(d.origin == "local" and d.source == "news"
                        and not d.source_kind.startswith("official_filing")
                        for d in store.documents.values()),
            "report": any(d.origin == "local" and d.source == "report"
                          for d in store.documents.values()),
            "web": any(d.origin == "web" for d in store.documents.values()),
        }
        rows, missing = [], []
        for metric in metrics:
            matched = [(d, f) for d, f in store.facts.values()
                       if f.metric == metric and (not period or f.period == period)]
            rows.append({"kind": "metric", "metric": metric,
                         "period": period or "latest_available",
                         "covered": bool(matched), "fact_ids": [f.id for _, f in matched],
                         "source_ids": list(dict.fromkeys(d.id for d, _ in matched))})
            if not matched:
                missing.append({"kind": "metric", "name": metric,
                                "period": period or "latest_available"})
        if needs_risk:
            topics = risk_hint_words or ["general"]
            for topic in topics:
                risk_ids = [risk_id for risk_id, (_, quote) in store.risks.items()
                            if topic == "general" or topic in quote]
                rows.append({"kind": "risk", "topic": topic, "covered": bool(risk_ids),
                             "risk_ids": risk_ids})
                if not risk_ids:
                    missing.append({"kind": "risk", "name": "risk_" + topic})
        comparable_news = any(
            any(d.source == "local" or d.source_kind.startswith("official_filing") for d, _ in group) and
            any(d.source in ("news", "report") and not d.source_kind.startswith("official_filing")
                for d, _ in group)
            for group in store.comparison_groups(metrics=metrics, period=period or None).values())
        if required.crosscheck:
            rows.append({"kind": "crosscheck", "name": "news_financial_comparison",
                         "covered": comparable_news})
            if not comparable_news:
                missing.append({"kind": "crosscheck", "name": "news_financial_comparison"})
        conflicts = [{"metric": c["metric"], "period": c["period"],
                      "fact_ids": [e["fact_id"] for e in c["evidence"]]}
                     for c in store.conflicts(metrics=metrics, period=period or None)]
        attempted = {a["tool"] for a in attempts}
        available_tools = set(self.registry.available_tools(company))
        missing_kinds = {item["kind"] for item in missing}
        has_news_facts = any(doc.source in ("news", "report") and
                             not doc.source_kind.startswith("official_filing")
                             for doc, _ in store.facts.values())
        next_tools = []
        for tool, source in TOOL_SOURCE.items():
            if tool not in available_tools:
                continue
            can_address = ((source in expected_sources and not source_seen.get(source)) or
                           (missing_kinds & {"metric", "risk"} and source in expected_sources) or
                           ("crosscheck" in missing_kinds and
                            (source in ("news", "report", "web") or
                             has_news_facts and source in ("local", "report"))))
            tool_attempts = [a for a in attempts if a["tool"] == tool]
            if tool not in attempted and can_address:
                next_tools.append(tool)
            elif (tool_attempts and len(tool_attempts) < 2 and
                  tool_attempts[-1].get("retryable") and can_address):
                # Permit one changed-query retry for a retryable failure.
                next_tools.append(tool)
        if not missing:
            decision, reason = "sufficient", "all_required_metric_risk_and_source_slots_covered"
        elif remaining_steps <= 0 or remaining_seconds <= 0:
            decision, reason = "budget_exhausted", "step_or_time_budget_exhausted"
        elif next_tools:
            decision, reason = "searchable_gap", "untried_channel_can_address_missing_slots"
        else:
            decision, reason = "diminishing_returns", "no_untried_available_channel_can_address_missing_slots"
        return CoverageSnapshot(
            required={"metrics": metrics, "period": period, "risk": needs_risk,
                      "risk_hint": required.risk_hint,
                      "expected_sources": expected_sources, "sources_are_hints": True,
                      "news_numeric_crosscheck": required.crosscheck,
                      "spec_source": required.source},
            rows=rows, sources=source_seen, conflicts=conflicts, missing=missing, next_tools=next_tools,
            decision=decision, reason=reason, remaining_steps=max(0, remaining_steps),
            remaining_seconds=round(max(0, remaining_seconds), 3))
