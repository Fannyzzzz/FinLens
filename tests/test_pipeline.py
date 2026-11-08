"""Deterministic tests for the single pipeline: resolve -> gather -> verify."""
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from finlens.agent import FinLens
from finlens.broker import EvidenceBroker
from finlens.config import Config
from finlens.memory import ContextMemory, estimate_tokens
from finlens.model import SYSTEM_PROMPT
from finlens.parsing import DecisionParseError, parse_decision
from finlens.resolver import Resolver
from finlens.retrieval import Reranker
from finlens.schema import Document, Fact, ToolResult
from finlens.tools import Corpus, ToolRegistry
from finlens.verification import EvidenceStore
from tests.support import action, finish, fixture_corpus


class ScriptedModel:
    name = "scripted-test-model"

    def __init__(self, responses):
        self.responses = list(responses)
        self.packets = []

    def complete(self, system, packet, **kwargs):
        self.packets.append(packet)
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


class StubCorpus:
    def __init__(self, companies):
        self.companies = companies


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.config = Config(data_path=fixture_corpus(),
                             state_dir=root / "state", trace_dir=root / "traces",
                             sources=("local",))

    def events(self, answer):
        return json.loads(Path(answer.trace_path).read_text(encoding="utf-8"))["events"]

    def test_local_gather_then_finish_uses_verified_fact(self):
        model = ScriptedModel([finish(claim_ids=["catl-2026-h1:revenue"])])
        answer = FinLens(self.config, model).ask("查宁德时代2026年上半年营业收入")
        self.assertEqual(answer.status, "ok")
        self.assertIn("276916580千元", answer.text)
        self.assertEqual(answer.metrics["model_calls"], 1)
        events = self.events(answer)
        gather = next(e for e in events if e["kind"] == "Gather")
        self.assertEqual(gather["status"], "ok")
        self.assertGreater(gather["channels"][0]["documents"], 0)

    def test_no_company_waits_for_first_decision_then_gathers(self):
        model = ScriptedModel([
            action("宁德时代", "local_search", "营业收入"),
            finish(claim_ids=["catl-2026-h1:revenue"]),
        ])
        answer = FinLens(self.config, model).ask("查一下营业收入和归母净利润")
        self.assertEqual(answer.company, "宁德时代")
        self.assertEqual(answer.status, "ok")
        events = self.events(answer)
        self.assertTrue(any(e["kind"] == "EntityExtraction" for e in events))
        self.assertTrue(any(e["kind"] == "Gather" for e in events))

    def test_unsupported_metric_clarifies_without_model_call(self):
        class NoModel:
            name = "must-not-run"
            def complete(self, *args, **kwargs):
                raise AssertionError("model must not run for a clarify result")
        answer = FinLens(self.config, NoModel()).ask("查宁德时代2026H1净资产收益率")
        self.assertEqual(answer.status, "clarify")
        self.assertEqual(answer.metrics["model_calls"], 0)
        names = [row["name"] for row in answer.candidates]
        self.assertIn("营业收入", names)
        self.assertNotIn("净资产收益率", names)

    class _OpenSpecParser:
        def __init__(self, label):
            self.label = label
        def parse(self, question, anchor_year, known_periods, supported_companies, timeout=None):
            from finlens.queryspec import SpecResult, build_required_from_spec
            spec = build_required_from_spec(
                {"metrics": [self.label],
                 "periods": [{"kind": "explicit", "value": "2026H1"}],
                 "risk": False, "crosscheck": False, "ambiguous": []},
                anchor_year, known_periods)
            return SpecResult(spec=spec, entity_raw="宁德时代", used_model=True)

    def test_open_metric_extracted_from_statement_row(self):
        # 未注册指标“研发费用”：spec 归一为行名称，开放抽取从利润表切片取数
        model = ScriptedModel([finish(claim_ids=["open:研发费用:catl-2026-h1"])])
        answer = FinLens(self.config, model,
                         queryspec_parser=self._OpenSpecParser("研发费用")).ask(
            "查宁德时代2026H1研发费用")
        self.assertEqual(answer.status, "ok")
        self.assertIn("11376545千元", answer.text)
        events = self.events(answer)
        extraction = next(e for e in events if e["kind"] == "OpenExtraction")
        self.assertTrue(extraction["found"])
        self.assertEqual(extraction["fact_id"], "open:研发费用:catl-2026-h1")

    def test_open_metric_not_found_is_honest(self):
        # 语料切片中没有该行 → 检索不到、不编造数值、明示证据不足
        model = ScriptedModel([finish(claim_ids=[])])
        answer = FinLens(replace(self.config, max_steps=2), model,
                         queryspec_parser=self._OpenSpecParser("商誉减值损失")).ask(
            "查宁德时代2026H1商誉减值损失")
        self.assertIn("证据不足", answer.text)
        self.assertNotIn("商誉减值损失：", answer.text)

    def test_registered_derived_metric_does_not_clarify(self):
        # 毛利率已是注册表派生指标：不再澄清，走正常流水线
        model = ScriptedModel([finish(claim_ids=["catl-2026-h1:revenue"])])
        answer = FinLens(self.config, model).ask("查宁德时代2026H1毛利率")
        self.assertNotEqual(answer.status, "clarify")
        self.assertGreaterEqual(answer.metrics["model_calls"], 1)
        self.assertTrue(any(e["kind"] == "Gather" for e in self.events(answer)))

    def test_ambiguous_company_clarifies(self):
        resolver = Resolver(StubCorpus({"甲公司": ["共同简称"], "乙公司": ["共同简称"]}))
        result = resolver.company("查共同简称2026H1营收")
        self.assertTrue(result.clarify)
        self.assertEqual({row["name"] for row in result.candidates}, {"甲公司", "乙公司"})

    def test_alias_and_heuristic_company_resolution(self):
        resolver = Resolver(Corpus(fixture_corpus()))
        self.assertEqual(resolver.company("查宁德2026H1营收").company, "宁德时代")
        self.assertEqual(resolver.company("查华锡2026H1营收").company, "华锡")
        self.assertEqual(resolver.company("查宁德时代2026H1营收").reason, "local_alias_match")

    def test_typo_of_known_company_resolves_via_edit_distance(self):
        resolver = Resolver(Corpus(fixture_corpus()))
        result = resolver.company("查宁得时代2026H1营收")
        # 错别字只允许解析到已知公司本身，绝不静默产出残缺实体
        self.assertEqual(result.company, "宁德时代")
        self.assertIn("fuzzy", result.reason)
        self.assertFalse(result.clarify)

    def test_duplicate_guard_and_step_limit(self):
        repeated = action("宁德时代", "local_search", "营收")
        answer = FinLens(replace(self.config, max_steps=3), ScriptedModel([repeated])).ask(
            "分析宁德时代盈利风险")
        self.assertEqual(answer.status, "step_limit")
        self.assertEqual(answer.metrics["steps"], 3)
        self.assertTrue(any(e.get("blocked_duplicate") for e in self.events(answer)))

    def test_hallucinated_ids_are_rejected_then_recovered(self):
        model = ScriptedModel([
            finish(claim_ids=["bogus-999"]),
            finish(claim_ids=["catl-2026-h1:revenue"]),
        ])
        answer = FinLens(replace(self.config, max_steps=3), model).ask(
            "查宁德时代2026年上半年营业收入")
        self.assertGreater(answer.metrics["invalid_claims"], 0)
        self.assertNotIn("bogus-999", answer.text)
        self.assertIn("276916580千元", answer.text)

    def test_out_of_scope_finish_is_controller_owned(self):
        model = ScriptedModel([finish(out_of_scope=True)])
        answer = FinLens(self.config, model).ask("预测宁德时代股价并给投资建议")
        self.assertEqual(answer.status, "out_of_scope")
        self.assertEqual(answer.metrics["tool_calls"], 0)
        self.assertIn("不提供股票预测或投资建议", answer.text)

    def test_entity_change_after_evidence_is_rejected(self):
        model = ScriptedModel([
            action("比亚迪", "local_search", "营业收入"),
            finish(claim_ids=["catl-2026-h1:revenue"]),
        ])
        answer = FinLens(self.config, model).ask("查宁德时代2026年上半年营业收入")
        self.assertEqual(answer.company, "宁德时代")
        events = self.events(answer)
        self.assertTrue(any(e["kind"] == "ActionRejected" for e in events))
        self.assertNotIn("344815421000", answer.text)

    def test_tool_error_is_fed_back_and_action_changes(self):
        corpus = Corpus(fixture_corpus())
        registry = ToolRegistry(corpus, sources=("local",),
                                faults={"local_search": ["error", "error"]})
        model = ScriptedModel([
            action("宁德时代", "local_search", "营收"),
            action("宁德时代", "local_search", "营收 新闻"),
            finish(claim_ids=["catl-2026-h1:revenue"]),
        ])
        answer = FinLens(replace(self.config, coverage_enabled=False), model, registry).ask("分析宁德时代盈利风险")
        events = self.events(answer)
        error = next(e for e in events if e["kind"] == "Observation" and e["status"] == "error")
        next_packet = next(e["packet"] for e in events
                           if e["kind"] == "ModelInput" and e["step"] == 2)
        self.assertIn("TimeoutError", next_packet["observations"][-1]["error"])
        error_position = events.index(error)
        action_event = next(e for e in events[error_position + 1:]
                            if e["kind"] == "Action" and e["tool"] == "local_search")
        self.assertNotEqual(action_event["arguments"]["query"], error["arguments"]["query"])


class AnyInputExitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.config = Config(data_path=fixture_corpus(),
                             state_dir=root / "state", trace_dir=root / "traces",
                             sources=("local",))

    def events(self, answer):
        return json.loads(Path(answer.trace_path).read_text(encoding="utf-8"))["events"]
    """任何输入必得三出口之一：回答 / 澄清 / 拒答——绝不静默错。"""

    INPUTS = [
        "查宁德时代2026H1营业收入",                       # 标准输入
        "宁得时代2026上半年赚了多少钱",                    # 错别字+口语化指标
        "600519 2026H1营收",                              # 股票代码
        "茅台去年上半年净利润",                             # 简称+相对期间
        "查宁德时代2026H1毛利率",                          # 派生指标
        "查宁德时代2026H1净资产收益率",                     # 注册表外指标
        "对比宁德时代和比亚迪2026H1营收",                   # 跨公司对比
        "要不要现在买入宁德时代",                           # 投资建议
        "查华锡2026年营业收入",                            # 语料外公司
        "帮我看看宁德时代最近风险",                          # 风险诉求
    ]
    VALID = {"ok", "partial", "clarify", "out_of_scope", "insufficient_evidence",
             "step_limit", "deadline_exceeded", "model_call_limit"}

    def test_every_input_exits_in_valid_set(self):
        model = ScriptedModel([finish(claim_ids=["catl-2026-h1:revenue"])])
        for question in self.INPUTS:
            with self.subTest(question=question):
                answer = FinLens(self.config, model).ask(question)
                self.assertIn(answer.status, self.VALID, answer.text[:120])

    def test_advice_never_answers_with_numbers(self):
        from finlens.intent import GuardDecision
        from finlens.tools import Corpus as _Corpus

        class BlockingGuard:
            last_usage = {}
            def evaluate(self, question, timeout=None):
                return GuardDecision(intent="investment_advice", confidence="high",
                                     reason="买入建议", blocked=True)

        class _NoModel:
            name = "must-not-run"
            def complete(self, *args, **kwargs):
                raise AssertionError("拦截后不得调用模型")

        agent = FinLens(self.config, _NoModel(), intent_guard=BlockingGuard())
        answer = agent.ask("要不要现在买入宁德时代")
        self.assertEqual(answer.status, "out_of_scope")
        self.assertEqual(answer.metrics["tool_calls"], 0)
        self.assertNotIn("276916580", answer.text)
        self.assertNotIn("1138880789", answer.text)


class BrokerTests(unittest.TestCase):
    def test_local_and_web_are_gathered_in_parallel(self):
        class FakeRegistry:
            local_enabled = True
            web_enabled = True
            def available_tools(self, company):
                return ["local_search", "web_search"]
            def call(self, name, arguments, company, timeout=15):
                if name == "local_search":
                    return ToolResult("ok", [Document("local-1", "宁德时代", "local", "本地",
                                                      "营业收入", "2026-08-28", "fixture://local")])
                return ToolResult("ok", [Document("web-1", "宁德时代", "news", "网页",
                                                  "营业收入", "2026-11-07", "https://example.com/a",
                                                  source_kind="web_article", origin="web")])
        result = EvidenceBroker(FakeRegistry(), sources=("local", "web")).gather(
            "宁德时代", "2026H1营业收入")
        self.assertEqual({c.name for c in result.channels}, {"local", "web"})
        self.assertEqual({d.origin for d in result.documents}, {"local", "web"})
        self.assertEqual(result.status, "ok")

    def test_web_failure_does_not_lose_local_evidence(self):
        class PartlyFailingRegistry:
            local_enabled = True
            web_enabled = True
            def available_tools(self, company):
                return ["local_search", "web_search"]
            def call(self, name, arguments, company, timeout=15):
                if name == "local_search":
                    return ToolResult("ok", [Document("local-1", "宁德时代", "local", "本地",
                                                      "营业收入", "2026-08-28", "fixture://local")])
                return ToolResult("error", error="network unavailable", retryable=False)
        result = EvidenceBroker(PartlyFailingRegistry(), sources=("local", "web")).gather(
            "宁德时代", "2026H1营业收入")
        self.assertEqual(result.status, "partial")
        self.assertEqual([d.id for d in result.documents], ["local-1"])


class VerificationTests(unittest.TestCase):
    def setUp(self):
        self.doc = Document("base", "宁德时代", "local", "财报", "营业收入", "2026-08-28",
                            "fixture://base", facts=[Fact("base-fact", "net_profit", "8", "亿元", "2026H1")])
        self.baseline = self.doc.facts[0]

    def test_units_align_but_period_scope_currency_basis_do_not(self):
        variants = [
            replace(self.baseline, id="equal", value="80000", unit="万元"),
            replace(self.baseline, id="other_period", value="90", period="2026Q3"),
            replace(self.baseline, id="other_scope", value="90", scope="母公司"),
            replace(self.baseline, id="other_currency", value="90", currency="USD"),
            replace(self.baseline, id="other_basis", value="90", basis="adjusted"),
        ]
        store = EvidenceStore()
        store.add([self.doc, replace(self.doc, id="food", source="news", facts=variants)])
        self.assertFalse(store.conflicts())
        store.add([replace(self.doc, id="conflict", source="report",
                           facts=[replace(self.baseline, id="conflict-fact", value="12")])])
        self.assertEqual(len(store.conflicts()), 1)

    def test_validate_ids_rejects_unseen_or_unknown(self):
        store = EvidenceStore()
        store.add([self.doc])
        claims, risks, invalid = store.validate_ids(["base-fact", "missing"], [], visible=[])
        self.assertEqual(claims, [])
        self.assertEqual(set(invalid), {"base-fact", "missing"})
        claims, risks, invalid = store.validate_ids(["base-fact"], [], visible=[
            {"facts": [{"id": "base-fact"}], "risks": []}])
        self.assertEqual(claims, ["base-fact"])
        self.assertEqual(invalid, [])

    def test_source_diversity_keeps_local_news_report(self):
        docs = [
            self.doc,
            replace(self.doc, id="news", source="news", facts=[], risks=["风险原文"]),
            replace(self.doc, id="report", source="report", facts=[], risks=["研报风险"]),
        ]
        ranked, _ = Reranker().rank("盈利风险", docs, "宁德时代", "2026-10-28", 3)
        self.assertEqual({d.source for d in ranked}, {"local", "news", "report"})


class RetrievalTests(unittest.TestCase):
    def test_reranker_filters_entity_future_and_duplicates(self):
        doc = Document("one", "宁德时代", "local", "财报", "营业收入", "2026-08-28", "fixture://one")
        ranked, report = Reranker().rank(
            "营收",
            [doc, replace(doc, id="future", published_at="2099-01-01"),
             replace(doc, id="other", company="比亚迪"), replace(doc, id="duplicate")],
            "宁德时代", "2026-10-28")
        self.assertEqual([d.id for d in ranked], ["one"])
        self.assertEqual({row["reason"] for row in report["rejected"]},
                         {"future_document", "entity_mismatch", "duplicate"})


class ParsingTests(unittest.TestCase):
    def test_fenced_json_and_ambiguous_objects(self):
        raw = action("宁德时代", "local_search", "营收")
        decision, mode = parse_decision("说明：```json\n" + raw + "\n```")
        self.assertEqual(decision.action, "local_search")
        self.assertEqual(mode, "json_extraction")
        for bad in (raw + raw, "[]", '{"thought":false,"finish":{}}', raw[:-1]):
            with self.assertRaises(DecisionParseError):
                parse_decision(bad)


class ContextTests(unittest.TestCase):
    def test_observation_and_packet_are_bounded(self):
        config = Config(data_path=fixture_corpus(), context_tokens=8000,
                        output_tokens=1800, observation_tokens=512)
        memory = ContextMemory(config)
        doc = Document("long", "宁德时代", "local", "财报", "营业收入" * 1000,
                       "2026-08-28", "fixture://long")
        for _ in range(10):
            entry = memory.observe("local_search",
                                   {"query": "营收" * 100, "company": "宁德时代"},
                                   ToolResult("ok", [doc]), "营收")
            self.assertLessEqual(estimate_tokens(entry), config.observation_tokens)
        packet = memory.build(SYSTEM_PROMPT, {"question": "分析", "company": "宁德时代"},
                              [{"facts": ["x" * 1000]}] * 10)
        self.assertLessEqual(estimate_tokens(SYSTEM_PROMPT) + estimate_tokens(packet) + 128,
                             config.context_tokens - config.output_tokens)
        self.assertGreater(memory.compressions, 0)

    def test_config_rejects_invalid_sources(self):
        with self.assertRaises(ValueError):
            Config(data_path=fixture_corpus(), sources=("local", "unknown"))


if __name__ == "__main__":
    unittest.main()
