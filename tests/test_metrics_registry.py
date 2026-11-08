"""Metric registry: data-driven metrics, derived facts, interim unsupported."""
import unittest
from dataclasses import replace

from decimal import Decimal
from finlens import metrics_registry
from finlens.ingest import derive_metrics_facts
from finlens.router import requested_metrics, unsupported_metrics
from finlens.schema import Document, Fact, METRICS


class RegistryTests(unittest.TestCase):
    def test_registry_loads_and_covers_legacy_four(self):
        for metric in ("revenue", "net_profit", "operating_cashflow", "liabilities"):
            self.assertIn(metric, metrics_registry.all_ids())
            self.assertIn(metric, METRICS)

    def test_derived_entries_have_formula_and_requires(self):
        config = metrics_registry.derived_config("gross_margin")
        self.assertEqual(config["requires"], ["revenue", "operating_cost"])
        self.assertEqual(config["unit"], "%")
        self.assertIn(metrics_registry.name("gross_margin"), METRICS["gross_margin"])

    def test_interim_unsupported_still_clarifies(self):
        self.assertIn("净资产收益率", unsupported_metrics("查宁德时代2026H1净资产收益率"))
        self.assertEqual(unsupported_metrics("查宁德时代2026H1毛利率"), [])

    def test_legacy_matcher_covers_direct_and_derived(self):
        self.assertEqual(requested_metrics("查宁德时代2026H1毛利率"), ["gross_margin"])
        self.assertIn("net_profit_deducted", requested_metrics("查扣非净利润"))


class DerivedFactTests(unittest.TestCase):
    def _docs(self):
        summary = Document("catl:p7", "宁德时代", "local", "主要财务数据表", "营业收入 营业成本",
                           "2026-07-25", "fixture://p7", facts=[
                               Fact("catl:revenue", "revenue", "276916580", "千元", "2026H1",
                                    evidence_text="营业收入 276,916,580", evidence_locator="fixture://p7"),
                               Fact("catl:operating_cost", "operating_cost", "210654890", "千元", "2026H1",
                                    evidence_text="营业成本 210,654,890", evidence_locator="fixture://p7"),
                           ])
        balance = Document("catl:p74", "宁德时代", "local", "合并资产负债表", "负债合计 资产总计",
                           "2026-07-25", "fixture://p74", facts=[
                               Fact("catl:liabilities", "liabilities", "724925558", "千元", "2026H1",
                                    evidence_text="负债合计", evidence_locator="fixture://p74"),
                               Fact("catl:total_assets", "total_assets", "1138880789", "千元", "2026H1",
                                    evidence_text="资产总计", evidence_locator="fixture://p74"),
                           ])
        return [summary, balance]

    def test_derived_facts_are_computed_from_registry_formulas(self):
        docs = self._docs()
        added = derive_metrics_facts(docs)
        self.assertGreaterEqual(added, 2)
        by_metric = {f.metric: f for d in docs for f in d.facts}
        gross = by_metric["gross_margin"]
        expected = (Decimal("276916580000") - Decimal("210654890000")) / Decimal("276916580000") * 100
        self.assertEqual(float(gross.value), round(float(expected), 4))
        self.assertEqual(gross.unit, "%")
        self.assertEqual(gross.period, "2026H1")
        debt = by_metric["debt_to_asset"]
        self.assertIn("63.65", debt.value)

    def test_derivation_is_idempotent(self):
        docs = self._docs()
        derive_metrics_facts(docs)
        before = {(f.id, f.value) for d in docs for f in d.facts}
        derive_metrics_facts(docs)
        after = {(f.id, f.value) for d in docs for f in d.facts}
        self.assertEqual(before, after)

    def test_derived_facts_require_same_period_parents(self):
        docs = self._docs()
        docs[0].facts[1] = replace(docs[0].facts[1], period="2025H1")  # 营业成本换成上期
        added = derive_metrics_facts(docs)
        by_metric = {f.metric for d in docs for f in d.facts}
        # 毛利率缺同期营业成本 → 不派生；资产负债率两个父指标同期 → 照常派生
        self.assertNotIn("gross_margin", by_metric)
        self.assertIn("debt_to_asset", by_metric)
        self.assertEqual(added, 1)


class RenderGuardTests(unittest.TestCase):
    def test_pseudo_metric_pending_never_renders_without_metric_context(self):
        # 风险-only 问题 metrics=[]；news 文档的 financial_claims pending 不得触发渲染
        from finlens.verification import EvidenceStore
        store = EvidenceStore()
        doc = Document("news-1", "宁德时代", "news", "新闻", "签约新闻", "2026-10-27",
                       "https://example.com/n", synthetic=False,
                       pending=[{"metric": "financial_claims", "reason": "news_text_not_promoted",
                                 "locator": "https://example.com/n"}])
        store.add([doc])
        text, _, _, _ = store.render("宁德时代", "宁德时代主要风险", [], [], [], "2026-10-28",
                                     metrics=[], period=None)
        self.assertNotIn("financial_claims", text)
        self.assertNotIn("指标待核验", text)


if __name__ == "__main__":
    unittest.main()
