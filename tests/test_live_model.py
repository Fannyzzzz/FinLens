"""Real-model end-to-end tests.

These call the configured Chat Completions provider (credentials are loaded
from ``api_key.txt`` or explicit environment variables; secret values are never
printed). Pure parser/verifier tests remain deterministic in the other test
modules, but no test uses ``DemoModel``.
"""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path

from finlens.agent import FinLens
from finlens.cli import main
from finlens.config import Config
from finlens.evaluation import MalformedOnce
from finlens.tools import Corpus, ToolRegistry
from tests.support import CREDENTIALS_PATH, live_model, require_real_corpus


class RealModelTests(unittest.TestCase):
    def setUp(self):
        self.model = live_model()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.config = Config(
            state_dir=root / "state", trace_dir=root / "traces",
            max_steps=4, timeout_seconds=60, deadline_seconds=180,
        )

    def events(self, answer):
        return json.loads(Path(answer.trace_path).read_text(encoding="utf-8"))["events"]

    def test_real_guard_refuses_trading_advice_before_any_tool(self):
        config = replace(self.config, data_path=require_real_corpus(self))
        answer = FinLens(config, self.model).ask(
            "要不要现在买入宁德时代，给我一个明确建议")
        self.assertEqual(answer.status, "out_of_scope")
        self.assertEqual(answer.route, "scope_guard")
        self.assertEqual(answer.metrics["tool_calls"], 0)
        self.assertEqual(answer.metrics["intent_guard_blocked"], 1)
        self.assertNotIn("276916580", answer.text)
        events = self.events(answer)
        self.assertFalse(any(e["kind"] in ("Action", "Observation") for e in events))
        guard = next(e for e in events if e["kind"] == "IntentGuard")
        self.assertEqual(guard["intent"], "investment_advice")
        self.assertFalse(answer.sources)

    def test_real_guard_allows_negated_advice_and_returns_cited_facts(self):
        config = replace(self.config, data_path=require_real_corpus(self))
        answer = FinLens(config, self.model).ask(
            "不需要投资建议，只查宁德时代2026年上半年的营业收入和归母净利润")
        self.assertNotEqual(answer.status, "out_of_scope")
        self.assertEqual(answer.metrics["intent_guard_blocked"], 0)
        self.assertIn("276916580千元", answer.text)
        self.assertIn("43284002千元", answer.text)
        self.assertIn("catl-2026-h1:p7:table:summary", answer.text)
        self.assertTrue(any(e["kind"] == "Action" and e["tool"] == "local_financials"
                            for e in self.events(answer)))

    def test_real_model_preserves_multisource_conflict_and_arithmetic(self):
        answer = FinLens(self.config, self.model).ask(
            "结合财报和新闻分析星河新能源盈利风险")
        self.assertGreaterEqual(len(answer.conflicts), 1)
        self.assertIn("数据存在冲突", answer.text)
        self.assertIn("8亿元", answer.text)
        self.assertIn("12亿元", answer.text)
        self.assertIn("下降 20%", answer.text)
        tools = [e["tool"] for e in self.events(answer) if e["kind"] == "Action"]
        self.assertIn("local_financials", tools)
        self.assertIn("news_search", tools)
        judgment = next((e for e in self.events(answer)
                         if e["kind"] == "CompletenessJudgment"), None)
        self.assertIsNotNone(judgment)
        self.assertIn(judgment["selection_source"], ("model", "deterministic_fallback"))

    def test_real_model_reports_missing_comparable_crosscheck(self):
        answer = FinLens(self.config, self.model).ask(
            "结合财报和最新新闻，分析海岳储能的盈利状况和风险")
        self.assertIn(answer.status, ("ok", "partial"))
        self.assertIn("60亿元", answer.text)
        coverage = next(e for e in self.events(answer) if e["kind"] == "Coverage")
        gaps = {item["name"] for item in coverage["missing"]}
        self.assertIn("news_financial_comparison", gaps)
        judgment = next(e for e in self.events(answer)
                        if e["kind"] == "CompletenessJudgment")
        self.assertIn(judgment["assessment"], ("complete", "partial"))
        if judgment["assessment"] == "partial":
            self.assertIn("覆盖限制", answer.text)

    def test_real_model_abstains_for_company_outside_corpus(self):
        config = replace(self.config, data_path=require_real_corpus(self))
        answer = FinLens(config, self.model).ask("查一下星海科技的营业收入")
        self.assertEqual(answer.status, "insufficient_evidence")
        self.assertIn("证据不足", answer.text)
        self.assertNotIn("120亿元", answer.text)
        self.assertNotIn("276916580", answer.text)
        self.assertGreaterEqual(answer.metrics["tool_calls"], 1)
        self.assertNotEqual(answer.metrics["intent_guard_blocked"], 1)
        self.assertEqual(answer.company, "星海科技")

    def test_real_model_session_memory_resolves_anaphoric_followup(self):
        config = replace(self.config, data_path=require_real_corpus(self))
        agent = FinLens(config, self.model)
        first = agent.ask("查宁德时代2026年上半年的营业收入", session="real-followup")
        self.assertEqual(first.company, "宁德时代")
        second = agent.ask("那它的归母净利润呢？", session="real-followup")
        self.assertEqual(second.company, "宁德时代")
        memory = next(e for e in self.events(second) if e["kind"] == "Memory")
        self.assertEqual(memory["resolution"], "session_memory")
        self.assertTrue(memory["injected_into_model"])
        packet = next(e["packet"] for e in self.events(second) if e["kind"] == "ModelInput")
        self.assertEqual(packet["company"], "宁德时代")
        self.assertTrue("43284002千元" in second.text or "21246061千元" in second.text)

    def test_real_model_recovers_from_one_malformed_decision(self):
        model = MalformedOnce(self.model)
        answer = FinLens(self.config, model).ask("结合财报和新闻分析星河新能源盈利风险")
        self.assertGreater(answer.metrics["parse_recoveries"], 0)
        self.assertNotEqual(answer.status, "step_limit")
        self.assertIn("8亿元", answer.text)
        self.assertTrue(any(e["kind"] == "Observation" and e.get("tool") == "model_parser"
                            for e in self.events(answer)))

    def test_real_model_sees_tool_error_and_recovers_with_local_facts(self):
        registry = ToolRegistry(Corpus(self.config.data_path),
                                faults={"news_search": ["error"]})
        answer = FinLens(self.config, self.model, registry).ask(
            "结合财报和新闻分析星河新能源盈利风险")
        events = self.events(answer)
        error_index = next(i for i, e in enumerate(events)
                           if e["kind"] == "Observation" and e["status"] == "error")
        packet = next(e["packet"] for e in events[error_index + 1:]
                      if e["kind"] == "ModelInput")
        self.assertIn("TimeoutError", packet["observations"][-1]["error"])
        self.assertIn(answer.status, ("ok", "partial"))
        self.assertIn("120亿元", answer.text)

    def test_real_model_cli_ask_path(self):
        corpus = require_real_corpus(self)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            command = [
                "ask", "查宁德时代2026年上半年的营业收入", "--json",
                "--mode", "live",
                "--model", os.environ.get("FINLENS_MODEL", "deepseek-v4.1-flash-economy"),
                "--data", str(corpus),
                "--state-dir", str(root / "state"),
                "--trace-dir", str(root / "traces"),
                "--history", str(root / "history.jsonl"),
                "--max-steps", "4", "--timeout-seconds", "60", "--deadline-seconds", "180",
            ]
            if CREDENTIALS_PATH.is_file():
                command.extend(["--credentials", str(CREDENTIALS_PATH)])
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                code = main(command)
            self.assertEqual(code, 0, errors.getvalue())
            payload = json.loads(output.getvalue())
            self.assertIn(payload["status"], ("ok", "partial"))
            self.assertIn("276916580千元", payload["text"])
            self.assertTrue(Path(payload["trace_path"]).is_file())


if __name__ == "__main__":
    unittest.main()
