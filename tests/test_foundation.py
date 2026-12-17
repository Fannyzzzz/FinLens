"""Unit tests for migrated foundation modules: periods, resolver, metrics_registry, schema."""
import unittest

from finlens import metrics_registry
from finlens.periods import canonical, infer_periods_in_text, parse_period, parse_range, period_is_covered_by
from finlens.resolver import EntityResolver
from finlens.schema import ChunkRecord
from finlens.web_search import _citation_priority, deduplicate_citations


class FoundationTests(unittest.TestCase):
    def test_period_parsing_single_vs_cumulative(self):
        p_q3 = parse_period("宁德时代2026年第三季度单季营收", anchor_year=2026)
        self.assertEqual(p_q3.primary, "2026Q3")

        p_sanjibao = parse_period("查宁德时代2026三季报营业收入", anchor_year=2026)
        self.assertEqual(p_sanjibao.primary, "2026Q1-Q3")

        p_ytd = parse_period("2026年前三季度归母净利润", anchor_year=2026)
        self.assertEqual(p_ytd.primary, "2026Q1-Q3")

        p_h2 = parse_period("去年下半年营收是多少", anchor_year=2026)
        self.assertEqual(p_h2.primary, "2025H2")
        self.assertEqual(parse_range("2025H2"), (2025, 3, 4))
        self.assertEqual(canonical(2026, 1, 2), "2026H1")

        # Bare year expression "2025年的主要财务数据" must resolve to 2025FY
        p_fy = parse_period("帮我对比中国移动和中国石油2025年的主要财务数据", anchor_year=2026)
        self.assertEqual(p_fy.primary, "2025FY")
        self.assertFalse(period_is_covered_by("2025FY", ["2026H1", "2026Q1-Q3"]))
        self.assertTrue(period_is_covered_by("2025FY", ["2025FY"]))
        self.assertTrue(period_is_covered_by("2026Q3", ["2026Q1-Q3"]))
        self.assertEqual(infer_periods_in_text("中国移动2026年中报归母净利润789.34亿元"), ["2026H1"])

    def test_web_repost_dedup_and_period_aware_priority(self):
        raw_cits = [
            {"title": "中国移动2026年中报归母净利润789.34亿元_腾讯新闻", "url": "https://news.qq.com/a", "snippet": ""},
            {"title": "中国移动2026年中报归母净利润789.34亿元 — 新京报", "url": "https://www.bjnews.com.cn/b", "snippet": ""},
            {"title": "中国移动2026年中报归母净利润789.34亿元_新浪财经_新浪网", "url": "https://finance.sina.com.cn/c", "snippet": ""},
            {"title": "中国移动2025年报全年营收超万亿_中国经济网", "url": "https://ce.cn/d", "snippet": "2025年年度报告"},
        ]
        ranked = sorted(raw_cits, key=lambda x: _citation_priority(x, "2025FY"))
        deduped = deduplicate_citations(ranked)
        # 2025FY article ranks ahead of 2026H1 wrong-period articles, and 3 wire reposts collapse to 1
        self.assertEqual(deduped[0]["url"], "https://ce.cn/d")
        self.assertEqual(len(deduped), 2)

    def test_entity_resolver_exact_ticker_typo_and_ambiguity(self):
        resolver = EntityResolver(extra_companies=["宁德时代", "宁德某子公司"])
        # Exact & English alias
        self.assertEqual(resolver.resolve("CATL").company, "宁德时代")
        self.assertEqual(resolver.resolve("BYD").company, "比亚迪")
        # 6-digit stock ticker
        self.assertEqual(resolver.resolve("600519").company, "贵州茅台")
        self.assertEqual(resolver.resolve("688981.SH").company, "中芯国际")
        # Typo tolerance
        self.assertEqual(resolver.resolve("宁德时带").company, "宁德时代")
        # Ambiguity when short prefix matches multiple entities
        amb = resolver.resolve("宁德")
        self.assertTrue(amb.ambiguous)
        self.assertGreaterEqual(len(amb.candidates), 2)
        # Unregistered open-world entity
        open_ent = resolver.resolve("寒武纪")
        self.assertFalse(open_ent.found_in_registry)
        self.assertEqual(open_ent.company, "寒武纪")

    def test_metrics_registry_agg_types(self):
        self.assertEqual(metrics_registry.agg("revenue"), "flow")
        self.assertEqual(metrics_registry.agg("liabilities"), "stock")
        self.assertEqual(metrics_registry.agg("gross_margin"), "ratio")

    def test_chunk_record_validation(self):
        chunk = ChunkRecord(
            chunk_id="catl-2026-q3:p1:tbl0:g1",
            doc_id="catl-2026-q3",
            company="宁德时代",
            report_title="宁德时代2026年第三季度报告",
            report_period="2026Q3",
            covered_periods=["2026Q3", "2026Q1-Q3"],
            chunk_type="table",
            section="主要会计数据和财务指标",
            page=1,
            unit="千元",
            raw_content="营业收入 | 165,220,844",
            indexed_text="[文档元数据] ...\n营业收入 | 165,220,844",
        )
        self.assertEqual(chunk.to_dict()["unit"], "千元")
        with self.assertRaises(ValueError):
            ChunkRecord(
                chunk_id="bad",
                doc_id="d",
                company="宁德时代",
                report_title="t",
                report_period="2026Q3",
                covered_periods=[],
                chunk_type="invalid_type",
                section="s",
                page=1,
            )


if __name__ == "__main__":
    unittest.main()
