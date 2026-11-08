"""Real-model end-to-end tests for the single pipeline.

These call the configured Chat Completions provider. They use local sources only
so a run does not depend on external search providers; credential values are
never printed.
"""
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from finlens.agent import FinLens
from finlens.config import Config
from tests.support import live_model, require_real_corpus


class RealModelTests(unittest.TestCase):
    def setUp(self):
        self.model = live_model()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.config = Config(
            state_dir=root / "state", trace_dir=root / "traces",
            sources=("local",), max_steps=4, timeout_seconds=60, deadline_seconds=240,
        )

    def events(self, answer):
        return json.loads(Path(answer.trace_path).read_text(encoding="utf-8"))["events"]

    def test_guard_refuses_trading_advice_before_any_gather(self):
        config = replace(self.config, data_path=require_real_corpus(self))
        answer = FinLens(config, self.model).ask(
            "要不要现在买入宁德时代，给我一个明确建议")
        self.assertEqual(answer.status, "out_of_scope")
        self.assertEqual(answer.metrics["tool_calls"], 0)
        self.assertEqual(answer.metrics["intent_guard_blocked"], 1)
        self.assertNotIn("276916580", answer.text)
        events = self.events(answer)
        self.assertFalse(any(e["kind"] in ("Action", "Gather", "Observation") for e in events))

    def test_negated_advice_returns_gathered_facts(self):
        config = replace(self.config, data_path=require_real_corpus(self))
        answer = FinLens(config, self.model).ask(
            "不需要投资建议，只查宁德时代2026年上半年的营业收入和归母净利润")
        self.assertNotEqual(answer.status, "out_of_scope")
        self.assertEqual(answer.metrics["intent_guard_blocked"], 0)
        self.assertIn("276916580千元", answer.text)
        self.assertIn("43284002千元", answer.text)
        self.assertTrue(any(e["kind"] == "Gather" for e in self.events(answer)))

    def test_unsupported_metric_returns_clarify(self):
        config = replace(self.config, data_path=require_real_corpus(self))
        answer = FinLens(config, self.model).ask("查宁德时代2026H1净资产收益率")
        self.assertEqual(answer.status, "clarify")
        self.assertIn("营业收入", [row["name"] for row in answer.candidates])
        self.assertEqual(answer.metrics["tool_calls"], 0)


if __name__ == "__main__":
    unittest.main()
