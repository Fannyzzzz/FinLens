"""QuerySpec: model-proposed spec validated by code; legacy fallback preserved."""
import unittest

from finlens.queryspec import (QuerySpecParser, RequiredSpec, build_required_from_question,
                               build_required_from_spec, resolve_relative_period)


class FakeModel:
    name = "fake-spec-model"
    def __init__(self, output=None, error=None):
        self.output = output
        self.error = error
    def complete(self, system, packet, **kwargs):
        if self.error:
            raise self.error
        return self.output


class ValidationTests(unittest.TestCase):
    def test_registry_metrics_pass_and_unknown_open_flagged(self):
        spec = build_required_from_spec(
            {"metrics": ["营业收入", "毛利率", "市盈率"], "periods": [], "risk": False},
            anchor_year=2026, known_periods=["2026H1", "2026Q3"])
        self.assertIn("revenue", spec.metrics)
        self.assertIn("gross_margin", spec.metrics)
        # 市盈率注册表外 → 不再澄清，进入第 3 层开放抽取目标
        self.assertIn("市盈率", spec.open_metrics)
        self.assertNotIn("metric", spec.ambiguous)

    def test_interim_unsupported_clarifies(self):
        spec = build_required_from_spec(
            {"metrics": ["净资产收益率"], "periods": [], "risk": False},
            2026, ["2026H1"])
        self.assertIn("metric", spec.ambiguous)

    def test_explicit_and_relative_periods(self):
        spec = build_required_from_spec(
            {"metrics": ["revenue"],
             "periods": [{"kind": "explicit", "value": "2026H1"},
                         {"kind": "relative", "expr": "去年Q3"}]},
            2026, ["2026H1", "2026Q3", "2025Q3"])
        self.assertEqual(spec.period, "2026H1")
        self.assertIn("2025Q3", spec.extra_periods)

    def test_relative_period_calendar_is_code_owned(self):
        self.assertEqual(resolve_relative_period("去年Q3", 2026, []), "2025Q3")
        self.assertEqual(resolve_relative_period("去年", 2026, []), "2025FY")
        self.assertEqual(resolve_relative_period("今年H1", 2026, []), "2026H1")
        self.assertEqual(resolve_relative_period("近三期", 2026, ["2026Q3", "2026Q2", "2026Q1"]),
                         "2026Q3")
        self.assertEqual(resolve_relative_period("最新", 2026, []), "")

    def test_crosscheck_and_risk_flow_into_spec(self):
        spec = build_required_from_spec(
            {"metrics": ["revenue"], "periods": [], "risk": True,
             "risk_hint": "海外扩张", "crosscheck": True, "comparison": False},
            2026, ["2026H1"])
        self.assertTrue(spec.risk)
        self.assertEqual(spec.risk_hint, "海外扩张")
        self.assertTrue(spec.crosscheck)


class FallbackTests(unittest.TestCase):
    def test_legacy_builder_matches_previous_keyword_behavior(self):
        spec = build_required_from_question("结合财报和新闻分析宁德时代2026H1盈利和风险",
                                            web_enabled=True)
        self.assertIn("revenue", spec.metrics)
        self.assertIn("net_profit", spec.metrics)
        self.assertEqual(spec.period, "2026H1")
        self.assertTrue(spec.risk)
        self.assertTrue(spec.crosscheck)
        self.assertEqual(spec.source, "legacy")


class ParserTests(unittest.TestCase):
    def test_valid_spec_parsed(self):
        raw = '{"entity": "宁德时代", "metrics": ["revenue"], "periods": [{"kind": "explicit", "value": "2026H1"}], "risk": false, "crosscheck": false, "ambiguous": []}'
        result = QuerySpecParser(FakeModel(raw)).parse("查宁德时代2026H1营收", 2026, ["2026H1"], ["宁德时代"])
        self.assertTrue(result.used_model)
        self.assertFalse(result.error)
        self.assertEqual(result.entity_raw, "宁德时代")
        self.assertEqual(result.spec.metrics, ["revenue"])

    def test_model_failure_falls_back_to_legacy(self):
        result = QuerySpecParser(FakeModel(error=TimeoutError())).parse(
            "查宁德时代2026H1营收", 2026, ["2026H1"], ["宁德时代"])
        self.assertIsNone(result.spec)
        self.assertEqual(result.error, "TimeoutError")

    def test_garbage_output_falls_back(self):
        result = QuerySpecParser(FakeModel("好的，我来帮你查！")).parse(
            "查宁德时代2026H1营收", 2026, ["2026H1"], ["宁德时代"])
        self.assertIsNone(result.spec)
        self.assertEqual(result.error, "invalid_json")

    def test_fenced_json_recovered(self):
        raw = '好的：```json\n{"entity": "", "metrics": ["revenue"], "periods": [], "ambiguous": []}\n```'
        result = QuerySpecParser(FakeModel(raw)).parse("查营收", 2026, ["2026H1"], ["宁德时代"])
        self.assertIsNotNone(result.spec)


class RequiredSpecTests(unittest.TestCase):
    def test_to_dict_round_trip_fields(self):
        spec = RequiredSpec(metrics=["revenue"], period="2026H1", risk=True, source="legacy")
        payload = spec.to_dict()
        self.assertEqual(payload["metrics"], ["revenue"])
        self.assertEqual(payload["source"], "legacy")


if __name__ == "__main__":
    unittest.main()
