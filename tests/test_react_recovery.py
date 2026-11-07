"""Regression checks for scoped routing/recovery behavior.

These tests script model decisions and inject tool faults so the controller's
retry, budget and evidence rules stay deterministic. Real-model end-to-end
coverage lives in test_live_model.py.
"""
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from finlens.agent import FinLens
from finlens.config import Config
from finlens.parsing import DecisionParseError, parse_decision
from finlens.schema import ToolResult
from finlens.tools import Corpus, ToolRegistry
from finlens.transport import TransportError
from tests.support import action as action_json
from tests.support import finish as finish_json


def action(company="星河新能源", query="营收", tool="local_financials"):
    return action_json(company, tool, query)


def finish(**extra):
    claim_ids = extra.pop("claim_ids", [])
    risk_ids = extra.pop("risk_ids", [])
    completeness = extra.pop("completeness", "complete")
    reason = extra.pop("reason", "完成证据核验")
    result = json.loads(finish_json(claim_ids, risk_ids, completeness, reason))
    result["finish"].update(extra)
    return json.dumps(result, ensure_ascii=False)


class ScriptedModel:
    name = "recovery-test-model"

    def __init__(self, responses):
        self.responses = list(responses)
        self.packets = []

    def complete(self, system, packet, **kwargs):
        self.packets.append(packet)
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.config = Config(state_dir=root / "state", trace_dir=root / "traces")
        self.corpus = Corpus(self.config.data_path)

    def events(self, answer):
        return json.loads(Path(answer.trace_path).read_text())["events"]

    def test_negated_advice_reaches_model_and_returns_only_verified_numbers(self):
        model = ScriptedModel([action(), finish(claim_ids=["xh-revenue-h1"])])
        answer = FinLens(self.config, model).ask("不需要投资建议，只查A公司营收")
        self.assertEqual(answer.status, "ok")
        self.assertEqual(answer.metrics["model_calls"], 2)
        self.assertIn("120亿元", answer.text)
        self.assertEqual(model.packets[0]["question"], "不需要投资建议，只查A公司营收")

    def test_scope_decision_is_made_by_model_with_fixed_response(self):
        model = ScriptedModel([finish(out_of_scope=True)])
        answer = FinLens(self.config, model).ask("帮我判断这个买点")
        self.assertEqual(answer.status, "out_of_scope")
        self.assertEqual(answer.metrics["model_calls"], 1)
        self.assertEqual(answer.metrics["tool_calls"], 0)
        self.assertIn("不提供股票预测或投资建议", answer.text)

    def test_three_format_and_argument_errors_can_recover_within_six_steps(self):
        missing = json.loads(action())
        del missing["action"]["arguments"]["company"]
        wrong_type = json.loads(action())
        wrong_type["action"]["arguments"]["query"] = 123
        model = ScriptedModel(["not JSON", json.dumps(missing), json.dumps(wrong_type), action(), finish()])
        answer = FinLens(self.config, model).ask("分析A公司营收")
        self.assertEqual(answer.status, "ok")
        self.assertEqual(answer.metrics["steps"], 5)
        self.assertEqual(answer.metrics["tool_calls"], 1)
        for packet in model.packets[1:4]:
            self.assertEqual(packet["observations"][-1]["tool"], "model_parser")
            self.assertEqual(packet["observations"][-1]["status"], "error")
        self.assertEqual(answer.metrics["parse_recoveries"], 1)

    def test_missing_company_can_be_corrected_even_with_one_local_channel(self):
        corpus = Corpus(self.config.data_path)
        corpus.documents = [d for d in corpus.documents if d.source == "local"]
        model = ScriptedModel([action("星河新能原"), action(), finish()])
        agent = FinLens(self.config, model, ToolRegistry(corpus))
        answer = agent.ask("查星河营收")
        self.assertEqual(answer.company, "星河新能源")
        self.assertEqual(answer.status, "ok")
        self.assertIn("Data not found", model.packets[1]["observations"][-1]["error"])
        self.assertEqual(answer.metrics["tool_calls"], 2)
        self.assertEqual(agent.memory.get("default"), "星河新能源")
        self.assertFalse(any(e["kind"] == "ActionRejected" for e in self.events(answer)))

    def test_injected_memory_does_not_reject_correction_before_evidence(self):
        model = ScriptedModel([action("海岳储能"), finish()])
        agent = FinLens(self.config, model)
        agent.memory.remember("星河新能源", "default")
        answer = agent.ask("它的营收呢？")
        self.assertEqual(model.packets[0]["company"], "星河新能源")
        self.assertEqual(answer.company, "海岳储能")
        self.assertIn("60亿元", answer.text)

    def test_unknown_legal_name_returns_directory_for_model_correction(self):
        registry = ToolRegistry(self.corpus)
        result = registry.call("local_financials", {
            "company": "星河新能源股份有限公司", "query": "营收"}, "星河新能源股份有限公司")
        self.assertEqual(result.status, "empty")
        self.assertFalse(result.documents)  # No code-level alias substitution.
        self.assertTrue(result.retryable)
        self.assertIn('Available company keys', result.error)
        self.assertIn('"星河新能源"', result.error)
        missing_source = registry.call("local_financials", {
            "company": "远山光伏", "query": "营收"}, "远山光伏")
        self.assertFalse(missing_source.retryable)
        self.assertNotIn('Available company keys', missing_source.error)

    def test_model_can_choose_stored_name_from_empty_observation(self):
        class DirectoryModel(ScriptedModel):
            def complete(self, system, packet, **kwargs):
                self.packets.append(packet)
                if not packet['observations']:
                    return action('星河新能源股份有限公司')
                last = packet['observations'][-1]
                if last['status'] == 'empty' and '"星河新能源"' in last['error']:
                    return action('星河新能源')
                return finish()
        model = DirectoryModel([])
        answer = FinLens(self.config, model).ask('不需要投资建议，只查星河营收')
        self.assertEqual(answer.status, 'ok')
        self.assertEqual(answer.company, '星河新能源')
        self.assertEqual(answer.metrics['tool_calls'], 2)
        self.assertIn('120亿元', answer.text)
        self.assertIn('Available company keys', model.packets[1]['observations'][-1]['error'])

    def test_model_selected_claims_are_used_in_coverage_mode(self):
        model = ScriptedModel([action(query="营收 负债"), finish(claim_ids=["xh-revenue-h1"])])
        answer = FinLens(self.config, model).ask("分析A公司营收和负债")
        self.assertEqual(answer.status, "ok")
        self.assertIn("120亿元", answer.text)
        self.assertNotIn("70亿元", answer.text)
        judgment = next(e for e in self.events(answer) if e["kind"] == "CompletenessJudgment")
        self.assertEqual(judgment["selection_source"], "model")

    def test_empty_finish_selection_falls_back_to_question_facts(self):
        model = ScriptedModel([action(query="营收 负债"), finish()])
        answer = FinLens(self.config, model).ask("分析A公司营收和负债")
        self.assertEqual(answer.status, "ok")
        self.assertIn("120亿元", answer.text)
        self.assertIn("70亿元", answer.text)
        self.assertTrue(any(e["kind"] == "EvidenceSelectionFallback"
                            for e in self.events(answer)))

    def test_entity_change_after_evidence_is_still_rejected(self):
        model = ScriptedModel([action(), action("海岳储能"), finish()])
        answer = FinLens(self.config, model).ask("分析A公司营收")
        self.assertEqual(answer.company, "星河新能源")
        self.assertEqual(answer.metrics["tool_calls"], 1)
        self.assertEqual(model.packets[2]["observations"][-1]["tool"], "entity_validator")
        self.assertNotIn("60亿元", answer.text)

    def test_timeout_allows_one_identical_retry(self):
        registry = ToolRegistry(self.corpus, faults={"local_financials": ["error"]})
        model = ScriptedModel([action(), action(), finish()])
        answer = FinLens(self.config, model, registry).ask("分析A公司营收")
        actions = [e for e in self.events(answer) if e["kind"] == "Action"]
        self.assertEqual(answer.status, "ok")
        self.assertEqual(answer.metrics["tool_calls"], 2)
        self.assertEqual(actions[0]["arguments"], actions[1]["arguments"])
        self.assertTrue(actions[1]["transient_retry"])
        self.assertIn("TimeoutError", model.packets[1]["observations"][-1]["error"])

    def test_repeated_timeouts_do_not_allow_third_identical_execution(self):
        registry = ToolRegistry(self.corpus, faults={"local_financials": ["error", "error", "error"]})
        model = ScriptedModel([action()])
        answer = FinLens(replace(self.config, coverage_enabled=False), model, registry).ask("分析A公司营收")
        self.assertEqual(answer.metrics["tool_calls"], 2)
        self.assertEqual(answer.status, "step_limit")
        self.assertTrue(any(e["kind"] == "ActionRejected" for e in self.events(answer)))

    def test_empty_results_and_auth_errors_do_not_grant_identical_retry(self):
        for error in (ToolResult("empty", error="Data not found", retryable=True),
                      ToolResult("error", error="http_status_401", retryable=False)):
            with self.subTest(error=error.error):
                registry = ToolRegistry(self.corpus)
                with patch.object(registry, "call", return_value=error) as call:
                    answer = FinLens(replace(self.config, coverage_enabled=False, max_steps=3),
                                     ScriptedModel([action()]), registry).ask("分析A公司营收")
                self.assertEqual(call.call_count, 1)
                self.assertEqual(answer.metrics["tool_calls"], 1)

    def test_coverage_stop_preserves_evidence_from_earlier_success(self):
        corpus = Corpus(self.config.data_path)
        # Only the local channel is available and no disclosed risk is present,
        # so coverage becomes terminal after the local evidence was admitted.
        corpus.documents = [replace(d, risks=[]) for d in corpus.documents if d.source == "local"]
        normal = ToolRegistry(corpus)

        class SuccessThenErrorRegistry:
            def __init__(self):
                self.calls = 0

            def available_tools(self, company):
                return normal.available_tools(company)

            def call(self, tool, arguments, company, timeout=15):
                self.calls += 1
                if self.calls == 1:
                    return normal.call(tool, arguments, company, timeout=timeout)
                return ToolResult("error", error="injected_permanent_failure", retryable=False)

        registry = SuccessThenErrorRegistry()
        model = ScriptedModel([
            action(query="营业收入 净利润"),
            action(query="净利润 现金流"),
            action(query="经营风险"),
        ])
        answer = FinLens(replace(self.config, max_steps=4), model, registry).ask(
            "分析星河新能源盈利风险")
        events = self.events(answer)
        self.assertTrue(any(e["kind"] == "CoverageStop" for e in events))
        self.assertEqual(answer.status, "partial")
        self.assertIn("120亿元", answer.text)
        self.assertIn("8亿元", answer.text)
        self.assertEqual(answer.metrics["tool_calls"], 2)

    def test_coverage_still_stops_but_sees_last_failure_and_permits_one_retry(self):
        corpus = Corpus(self.config.data_path)
        corpus.documents = [d for d in corpus.documents if d.source == "local"]
        registry = ToolRegistry(corpus, faults={"local_financials": ["error", "error", "error"]})
        model = ScriptedModel([action(query="旧查询"), action(query="新查询"), action(query="新查询"), action(query="另一个查询")])
        answer = FinLens(self.config, model, registry).ask("分析A公司营收")
        events = self.events(answer)
        self.assertEqual(answer.metrics["tool_calls"], 3)
        self.assertLess(answer.metrics["steps"], self.config.max_steps)
        self.assertTrue(any(e["kind"] == "CoverageStop" for e in events))
        self.assertTrue([e for e in events if e["kind"] == "Action"][-1]["transient_retry"])
        self.assertIn("TimeoutError", model.packets[-1]["observations"][-1]["error"])

    def test_ensemble_transport_failure_exposes_retry_classification(self):
        registry = ToolRegistry(self.corpus, live_news=True)
        with patch.dict("os.environ", {"FINLENS_SEARCH_PROVIDER": "ensemble"}), \
             patch.object(registry, "_bocha_web", side_effect=TransportError("network_or_timeout_error")), \
             patch.object(registry, "_doubao_web", side_effect=TransportError("http_status_403")), \
             patch.object(registry, "_anysearch_web", side_effect=TransportError("http_status_503")):
            result = registry.call("web_search", {"company": "星河新能源", "query": "营收"}, "星河新能源")
        self.assertEqual(result.status, "error")
        self.assertTrue(result.metadata["retry_same_arguments"])
        providers = {p["provider"]: p for p in result.metadata["provider_results"]}
        self.assertFalse(providers["doubao"]["retry_same_arguments"])

    def test_free_form_financial_answer_is_still_rejected(self):
        for raw in (finish(answer="营收大概100亿元"), finish(out_of_scope="yes"),
                    finish(out_of_scope=True, claim_ids=["invented"])):
            with self.assertRaises(DecisionParseError):
                parse_decision(raw)


if __name__ == "__main__":
    unittest.main()
