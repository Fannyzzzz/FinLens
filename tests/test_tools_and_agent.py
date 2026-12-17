"""Deterministic unit tests for AST calculator, Numeric Grounding, OutputVerifier,
ToolDispatcher, and FinLensAgent self-repair loop (offline, zero network).
"""
import json
import tempfile
import unittest
from pathlib import Path

from unittest.mock import patch

from finlens.agent import FinLensAgent
from finlens.calculator import run_python_calculator
from finlens.config import Config
from finlens.llm_client import LLMResponse
from finlens.retrieval import HybridRetriever
from finlens.schema import ChunkRecord
from finlens.tools import ToolDispatcher
from finlens.verification import CalcStore, EvidenceStore, OutputVerifier


class ScriptedLLM:
    """Deterministic scripted LLM client for testing ReAct loop and Verifier self-repair."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.name = "scripted-test-llm"

    def chat(self, messages, tools=None, tool_choice="auto", timeout=30.0, max_tokens=1800):
        idx = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        fn = self.responses[idx]
        return fn(messages) if callable(fn) else fn


def _make_chunk(cid, company, period, unit, scope, content, sha="sha1"):
    return ChunkRecord(
        chunk_id=cid,
        doc_id=cid.split(":")[0],
        company=company,
        report_title=f"{company}{period}报告",
        report_period=period,
        covered_periods=[period],
        chunk_type="table",
        section="主要会计数据和财务指标",
        page=1,
        scope=scope,
        currency="CNY",
        unit=unit,
        column_headers=["项目", "本报告期"],
        raw_content=content,
        indexed_text=f"[文档元数据] 公司:{company} | 报告期:{period} | 口径:{scope} | 单位:{unit}\n{content}",
        published_at="2026-10-21",
        source_url=f"{cid}.pdf#page=1",
        snapshot_sha256=sha,
    )


class CalculatorAndVerifierTests(unittest.TestCase):
    def setUp(self):
        self.ev_store = EvidenceStore()
        self.calc_store = CalcStore()
        c_q3 = _make_chunk(
            "catl-q3:p1",
            "宁德时代",
            "2026Q1-Q3",
            "千元",
            "合并",
            "经营活动产生的现金流量净额 | 61,625,487",
        )
        c_h1 = _make_chunk(
            "catl-h1:p7",
            "宁德时代",
            "2026H1",
            "千元",
            "合并",
            "经营活动产生的现金流量净额 | 60,216,851",
        )
        self.e1 = self.ev_store.register_chunk(c_q3)
        self.e2 = self.ev_store.register_chunk(c_h1)

    def test_calculator_exact_decimal_and_grounding(self):
        res = run_python_calculator(
            expression="q1_q3 - h1",
            variables={"q1_q3": "61,625,487", "h1": "60216851"},
            unit="千元",
            description="2026Q3单季经营现金流 = Q1-Q3累计 - H1累计",
            source_evidence_ids=["E1", "E2"],
            evidence_store=self.ev_store,
            calc_store=self.calc_store,
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["calc_id"], "C1")
        self.assertEqual(res["result"], "1408636")
        self.assertIsNone(res["unit_check_warning"])

    def test_calculator_rejects_ungrounded_number(self):
        bad = run_python_calculator(
            expression="q1_q3 - h1",
            variables={"q1_q3": "61625999", "h1": "60216851"},  # 61625999 is fabricated!
            unit="千元",
            description="fabricate test",
            source_evidence_ids=["E1", "E2"],
            evidence_store=self.ev_store,
            calc_store=self.calc_store,
        )
        self.assertEqual(bad["status"], "error")
        self.assertIn("原文数字回验失败", bad["error"])

    def test_calculator_blocks_unsafe_ast(self):
        unsafe = run_python_calculator(
            expression="__import__('os').system('echo pwn')",
            variables={"x": "61625487"},
            unit="千元",
            description="attack",
            source_evidence_ids=["E1"],
            evidence_store=self.ev_store,
            calc_store=self.calc_store,
        )
        self.assertEqual(unsafe["status"], "error")

    def test_calculator_enforces_declarative_unit_conversion_and_warns_scope(self):
        c_yuan = _make_chunk("other:p1", "宁德时代", "2026Q1", "元", "母公司", "营业收入 | 100,000,000")
        e3 = self.ev_store.register_chunk(c_yuan)

        # 1. Omitting variable_units when cited evidence has mixed units is blocked
        blocked = run_python_calculator(
            expression="a - b",
            variables={"a": "61625487", "b": "100000000"},
            unit="千元",
            description="missing variable_units",
            source_evidence_ids=["E1", e3.evidence_id],
            evidence_store=self.ev_store,
            calc_store=self.calc_store,
        )
        self.assertEqual(blocked["status"], "error")
        self.assertIn("variable_units", blocked["error"])

        # 2. Passing manual scale constants alongside variable_units is blocked to prevent double scaling
        dup_scale = run_python_calculator(
            expression="round(a / 100000 - b / 100000000, 2)",
            variables={"a": "61625487", "b": "100000000"},
            variable_units={"a": "千元", "b": "元"},
            unit="亿元",
            description="duplicate scale",
            source_evidence_ids=["E1", e3.evidence_id],
            evidence_store=self.ev_store,
            calc_store=self.calc_store,
        )
        self.assertEqual(dup_scale["status"], "error")
        self.assertIn("请勿在 expression 中重复书写", dup_scale["error"])

        # 3. Declarative variable_units converts 61,625,487 千元 (616.25487 亿元) - 100,000,000 元 (1 亿元) = 615.25 亿元
        res = run_python_calculator(
            expression="round(a - b, 2)",
            variables={"a": "61625487", "b": "100000000"},
            variable_units={"a": "千元", "b": "元"},
            unit="亿元",
            description="auto unit alignment + scope warning",
            source_evidence_ids=["E1", e3.evidence_id],
            evidence_store=self.ev_store,
            calc_store=self.calc_store,
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["result"], "615.25")
        self.assertEqual(len(res["unit_conversions"]), 2)
        self.assertIn("不同报表口径", res["unit_check_warning"])

    def test_verifier_detects_invalid_ids_mental_math_and_conflicts(self):
        verifier = OutputVerifier()
        # 1. Invalid ID [E99]
        chk1 = verifier.verify("营收为 61,625,487 千元 [E99]。", self.ev_store, self.calc_store)
        self.assertFalse(chk1.passed)
        self.assertIn("E99", chk1.feedback)

        # 2. Mental math without calling python_calculator (1,408,636 not in E1/E2 raw text yet!)
        chk2 = verifier.verify("经计算，Q3单季现金流为 1,408,636 千元 [E1][E2]。", self.ev_store, self.calc_store)
        self.assertFalse(chk2.passed)
        self.assertIn("python_calculator", chk2.feedback)

        # 3. After calling python_calculator -> [C1] exists -> passes!
        run_python_calculator(
            "a - b",
            {"a": "61625487", "b": "60216851"},
            "千元",
            "diff",
            ["E1", "E2"],
            self.ev_store,
            self.calc_store,
        )
        chk3 = verifier.verify("经计算，Q3单季现金流为 1,408,636 千元 [E1][E2][C1]。", self.ev_store, self.calc_store)
        self.assertTrue(chk3.passed)

        # 4. Multi-source >0.5% conflict detection (same company, period, metric, scope)
        c_rep1 = _make_chunk("doc1:p1", "比亚迪", "2026H1", "千元", "合并", "营业收入 | 300,000,000", sha="s1")
        c_rep2 = _make_chunk("doc2:p1", "比亚迪", "2026H1", "千元", "合并", "营业收入 | 310,000,000", sha="s2")
        c_rep2.report_title = "某第三方研报"
        self.ev_store.register_chunk(c_rep1)
        self.ev_store.register_chunk(c_rep2, origin="web", source_tier="web_article")
        chk4 = verifier.verify("比亚迪2026H1营业收入为 300,000,000 千元 [E3]。", self.ev_store, self.calc_store)
        self.assertTrue(chk4.passed)
        self.assertEqual(len(chk4.conflicts), 1)
        self.assertEqual(chk4.conflicts[0]["metric"], "营业收入")

    def test_agent_loop_self_repairs_when_verifier_rejects_bad_citation(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(trace_dir=Path(tmp) / "traces", web_enabled=False)
            # Turn 1: call local_hybrid_search
            tc = {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "local_hybrid_search",
                    "arguments": json.dumps({"company": "贵州茅台", "query": "2026Q3 营业收入", "period_hint": "2026Q3"}),
                },
            }
            r1 = LLMResponse(content="", tool_calls=[tc], assistant_message={"role": "assistant", "content": "", "tool_calls": [tc]})
            # Turn 2: model cites non-existent [E99] -> OutputVerifier rejects!
            r2 = LLMResponse(
                content="贵州茅台2026Q3单季营业收入为 40,267,482,684.56 元 [E99]。",
                tool_calls=[],
                assistant_message={"role": "assistant", "content": "贵州茅台2026Q3单季营业收入为 40,267,482,684.56 元 [E99]。"},
            )
            # Turn 3: model fixes citation to [E1] after receiving <verifier_error>
            r3 = LLMResponse(
                content="贵州茅台2026Q3单季营业收入为 40,267,482,684.56 元 [E1]。",
                tool_calls=[],
                assistant_message={"role": "assistant", "content": "贵州茅台2026Q3单季营业收入为 40,267,482,684.56 元 [E1]。"},
            )
            agent = FinLensAgent(config=cfg, llm=ScriptedLLM([r1, r2, r3]))
            ans = agent.ask("查贵州茅台2026Q3单季营收")
            self.assertEqual(ans.status, "ok")
            self.assertEqual(ans.metrics["verifier_retries"], 1)
            self.assertIn("[E1]", ans.text)
            self.assertNotIn("[E99]", ans.text)

    def test_verifier_period_coverage_and_cross_period_misattribution_guard(self):
        verifier = OutputVerifier()
        ev_store = EvidenceStore()
        calc_store = CalcStore()
        ev_store.register_web_piece(
            chunk_id="webhtml-1:p1",
            company="中国移动",
            title="中国移动2026年中报归母净利润789.34亿元",
            text="[网页证据] 2026H1 归母净利润 789.34 亿元",
            url="https://example.com/a",
            source_tier="web_article",
            period="2026H1",
        )
        # 1. Honest refusal on wrong-period evidence: passes=True, period_coverage=0.0 recorded in metrics!
        honest = verifier.verify(
            "证据不足：仅检索到 2026H1 归母净利润 789.34 亿元 [W1]，未找到 2025 年全年数据。",
            ev_store,
            calc_store,
            question="中国移动2025年的主要财务数据",
        )
        self.assertTrue(honest.passed)
        self.assertEqual(honest.target_periods, ["2025FY"])
        self.assertEqual(honest.period_coverage, 0.0)

        # 2. Passing off 2026H1 data as a definitive 2025FY answer: blocked by cross-period guard!
        dishonest = verifier.verify(
            "中国移动 2025 年全年归母净利润为 789.34 亿元 [W1]。",
            ev_store,
            calc_store,
            question="中国移动2025年的主要财务数据",
        )
        self.assertFalse(dishonest.passed)
        self.assertIn("期间错配拦截", dishonest.feedback)

    def test_per_company_web_budget_and_adaptive_retry_on_zero_coverage(self):
        cfg = Config(max_web_searches=2, max_total_web_searches=6)
        disp = ToolDispatcher(
            retriever=HybridRetriever(config=cfg),
            evidence_store=EvidenceStore(),
            calc_store=CalcStore(),
            config=cfg,
        )
        fake_miss = {
            "status": "ok",
            "company": "中国移动",
            "query": "q",
            "target_period": "2025FY",
            "matched_periods": ["2026H1"],
            "period_coverage": 0.0,
            "hits": [],
        }
        with patch("finlens.tools.run_web_fallback_search", return_value=dict(fake_miss)):
            # Parallel company A & company B do NOT starve each other's per-company budget
            r_a1 = disp.dispatch("web_fallback_search", {"company": "中国移动", "query": "q1", "period_hint": "2025FY"})
            r_b1 = disp.dispatch("web_fallback_search", {"company": "中国石油", "query": "q1", "period_hint": "2025FY"})
            self.assertEqual(r_a1["status"], "ok")
            self.assertEqual(r_b1["status"], "ok")
            # Zero period_coverage granted +1 adaptive retry (cap = 2 + 1 = 3 for 中国移动)
            self.assertTrue(r_a1.get("adaptive_retry_granted"))
            self.assertEqual(r_a1["remaining_web_retries_for_company"], 2)
            r_a2 = disp.dispatch("web_fallback_search", {"company": "中国移动", "query": "q2", "period_hint": "2025FY"})
            r_a3 = disp.dispatch("web_fallback_search", {"company": "中国移动", "query": "q3", "period_hint": "2025FY"})
            r_a4 = disp.dispatch("web_fallback_search", {"company": "中国移动", "query": "q4", "period_hint": "2025FY"})
            self.assertEqual(r_a2["status"], "ok")
            self.assertEqual(r_a3["status"], "ok")
            self.assertEqual(r_a4["status"], "web_budget_exhausted")


if __name__ == "__main__":
    unittest.main()
