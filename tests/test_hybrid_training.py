import json
import importlib.util
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from finlens.agent import FinLens
from finlens.config import Config
from finlens.retrieval import HybridReranker, VectorIndex
from finlens.schema import Document, Fact
from finlens.tools import Corpus, ToolRegistry
from scripts.export_training import _feedback, export
from scripts.train_sft_example import load_prompt_completions
from tests.support import action as build_action
from tests.support import finish as build_finish
from tests.support import fixture_corpus


class ScriptedModel:
    name = "hybrid-test-scripted"

    def __init__(self, responses):
        self.responses = list(responses)

    def complete(self, system, packet, **kwargs):
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


class FakeVector:
    def search(self, query, company, as_of, source=None, top_k=20):
        return [("z-semantic", 0.05), ("future", 0.01), ("other-company", 0.01)]


class FakeEmbedder:
    def __init__(self):
        self.calls = 0
        self.inputs = []

    def encode(self, texts, normalize_embeddings=True):
        self.calls += 1
        self.inputs.append(list(texts))
        return [[float(len(text)), 1.0] for text in texts]


class FakeCollection:
    def __init__(self):
        self.ids = set()
        self.metadatas = {}

    def count(self):
        return len(self.ids)

    def get(self):
        return {"ids": list(self.ids)}

    def upsert(self, ids, embeddings, metadatas):
        self.ids.update(ids)
        self.metadatas.update(zip(ids, metadatas))

    def query(self, query_embeddings, n_results, where, include):
        company = where["$and"][0]["company"]
        cutoff = where["$and"][1]["published_ordinal"]["$lte"]
        source = next((part["source"] for part in where["$and"] if "source" in part), None)
        ids = [doc_id for doc_id in sorted(self.ids) if self.metadatas[doc_id]["company"] == company
               and self.metadatas[doc_id]["published_ordinal"] <= cutoff
               and (source is None or self.metadatas[doc_id]["source"] == source)][:n_results]
        return {"ids": [ids], "distances": [[0.1] * len(ids)]}


class FakeClient:
    def __init__(self):
        self.collections = {}

    def get_or_create_collection(self, name, metadata):
        return self.collections.setdefault(name, FakeCollection())


class HybridTrainingTests(unittest.TestCase):
    def test_hybrid_can_recover_vector_only_candidate_without_leaking_entity_or_future(self):
        docs = [Document("lex-%02d" % i, "A公司", "local", "营业收入", "营业收入稳健", "2026-01-01", "fixture://%d" % i)
                for i in range(30)]
        docs.extend([
            Document("z-semantic", "A公司", "local", "其他", "blue sky", "2026-01-01", "fixture://semantic"),
            Document("future", "A公司", "local", "营业收入", "营业收入", "2027-01-01", "fixture://future"),
            Document("other-company", "B公司", "local", "营业收入", "营业收入", "2026-01-01", "fixture://other"),
        ])
        ranked, report = HybridReranker(FakeVector()).rank("营业收入", docs, "A公司", "2026-10-28", 3)
        self.assertIn("z-semantic", [doc.id for doc in ranked])
        self.assertNotIn("future", report["admitted_ids"])
        self.assertNotIn("other-company", report["admitted_ids"])
        semantic = next(row for row in report["scores"] if row["id"] == "z-semantic")
        self.assertIsNone(semantic["bm25_rank"])
        self.assertEqual(semantic["vector_rank"], 0)

    def test_hybrid_reserves_structured_fact_and_risk_evidence(self):
        docs = [Document("narrative-%02d" % i, "A公司", "local", "归母净利润 原材料价格波动风险",
                         "归母净利润 原材料价格波动风险" * 8, "2026-10-01", "fixture://n%d" % i)
                for i in range(30)]
        docs.extend([
            Document("financial-table", "A公司", "local", "财务数据表", "本期数值见原文", "2026-09-01",
                     "fixture://table", facts=[Fact("f-profit", "net_profit", "12", "亿元", "2026H1")]),
            Document("risk-disclosure", "A公司", "local", "经营风险", "风险披露原文", "2026-09-01",
                     "fixture://risk", risks=["原材料价格波动风险"]),
        ])

        class NarrativeVector:
            def search(self, query, company, as_of, source=None, top_k=20):
                return [(doc.id, 0.1) for doc in docs[:20]]

        ranked, report = HybridReranker(NarrativeVector()).rank(
            "归母净利润 原材料价格波动风险", docs, "A公司", "2026-10-28", 3)
        ids = [doc.id for doc in ranked]
        self.assertIn("financial-table", ids)
        self.assertIn("risk-disclosure", ids)
        reasons = {row["id"]: row["selection_reason"] for row in report["scores"]}
        self.assertEqual(reasons["financial-table"], "structured_fact:net_profit")
        self.assertEqual(reasons["risk-disclosure"], "disclosed_risk")

    def test_vector_index_reuses_matching_snapshot_and_filters_company_date(self):
        docs = [
            Document("one", "A公司", "local", "A营收", "2026年收入", "2026-01-01", "fixture://one"),
            Document("two", "B公司", "news", "B新闻", "2026年收入", "2026-01-01", "fixture://two"),
            Document("three", "A公司", "local", "未来报告", "未来收入", "2027-01-01", "fixture://three"),
        ]
        embedder, client = FakeEmbedder(), FakeClient()
        with tempfile.TemporaryDirectory() as temporary:
            first = VectorIndex(docs, temporary, "test-model", embedder, client, batch_size=2)
            self.assertEqual(first.collection.count(), 3)
            self.assertEqual([row[0] for row in first.search("收入", "A公司", "2026-10-28", "local")], ["one"])
            calls = embedder.calls
            second = VectorIndex(docs, temporary, "test-model", embedder, client)
            self.assertEqual(first.collection_name, second.collection_name)
            self.assertEqual(embedder.calls, calls)
            edited = [replace(docs[0], text="更正后的收入")] + docs[1:]
            third = VectorIndex(edited, temporary, "test-model", embedder, client)
            self.assertNotEqual(third.collection_name, first.collection_name)
            self.assertGreater(embedder.calls, calls)
            chinese = VectorIndex(docs, temporary, "BAAI/bge-small-zh-v1.5", embedder, client)
            chinese.search("归母净利润", "A公司", "2026-10-28", "local")
            self.assertTrue(embedder.inputs[-1][0].startswith("为这个句子生成表示以用于检索相关文章："))

    @unittest.skipUnless(importlib.util.find_spec("chromadb"), "optional chromadb not installed")
    def test_real_chroma_persistence_with_local_test_encoder(self):
        docs = [
            Document("one", "A公司", "local", "营收", "营业收入", "2026-01-01", "fixture://one"),
            Document("two", "B公司", "local", "营收", "营业收入", "2026-01-01", "fixture://two"),
            Document("future", "A公司", "local", "营收", "营业收入", "2027-01-01", "fixture://future"),
        ]
        with tempfile.TemporaryDirectory() as temporary:
            index = VectorIndex(docs, temporary, "local-test-encoder", embedder=FakeEmbedder())
            self.assertEqual([row[0] for row in index.search("营收", "A公司", "2026-10-28", "local")], ["one"])
            reopened = VectorIndex(docs, temporary, "local-test-encoder", embedder=FakeEmbedder())
            self.assertEqual(reopened.collection.count(), 3)

    def test_export_includes_feedback_and_keeps_future_out_of_sft_prompt(self):
        corpus = Corpus(fixture_corpus())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            registry = ToolRegistry(corpus, sources=("local",),
                                    faults={"news_search": ["error", "error"]})
            model = ScriptedModel([
                build_action("宁德时代", "news_search", "盈利 风险 新闻", "先查新闻"),
                build_action("宁德时代", "local_financials", "营业收入 净利润", "新闻失败后切换财报"),
                build_finish(completeness="partial"),
            ])
            answer = FinLens(Config(data_path=fixture_corpus(), sources=("local",),
                                    coverage_enabled=False,
                                    state_dir=root / "state", trace_dir=root / "traces"),
                             model, registry).ask("分析宁德时代2026H1盈利风险")
            output = root / "train.jsonl"
            count = export([answer.trace_path], output)
            rows = [json.loads(line) for line in output.read_text().splitlines()]
            self.assertEqual(len(rows), count)
            self.assertGreaterEqual(count, 2)
            first = rows[0]
            self.assertEqual(first["system_prompt"], first["messages"][0]["content"])
            self.assertEqual(first["user_query"], "分析宁德时代2026H1盈利风险")
            self.assertEqual(first["action"]["tool"], "news_search")
            self.assertEqual(first["environment_feedback"]["status"], "error")
            self.assertFalse(first["sft_eligible"])
            self.assertNotIn("TimeoutError", first["messages"][1]["content"])
            self.assertTrue(any("TimeoutError" in row["messages"][1]["content"] for row in rows[1:]))
            self.assertTrue(all("final_answer" in row and "thought" in row for row in rows))
            examples = load_prompt_completions(output)
            self.assertEqual(len(examples), sum(row["sft_eligible"] for row in rows))
            self.assertEqual(examples[0]["completion"][0]["role"], "assistant")

    def test_rejected_finish_does_not_borrow_later_verification(self):
        events = [
            {"kind": "Decision", "step": 1, "decision": {"thought": "完成", "finish": {"claim_ids": [], "risk_ids": []}}},
            {"kind": "Observation", "step": 1, "tool": "verifier", "status": "error",
             "error": "evidence_gap", "retryable": True},
            {"kind": "ModelInput", "step": 2, "packet": {}},
            {"kind": "Verification", "accepted_claim_ids": [], "accepted_risk_ids": [], "rejected": []},
        ]
        feedback = _feedback(events, 0, events[0]["decision"])
        self.assertEqual(feedback["kind"], "verification_rejected")
        self.assertEqual(feedback["error"], "evidence_gap")

    def test_agent_hybrid_mode_emits_fused_ranking_trace(self):
        corpus = Corpus(fixture_corpus())
        with tempfile.TemporaryDirectory() as temporary, patch("finlens.agent.VectorIndex", return_value=FakeVector()):
            root = Path(temporary)
            registry = ToolRegistry(corpus, sources=("local",), retrieval_mode="hybrid")
            config = Config(data_path=fixture_corpus(), sources=("local",),
                            state_dir=root / "state", trace_dir=root / "traces",
                            retrieval_mode="hybrid")
            model = ScriptedModel([build_finish(claim_ids=["catl-2026-h1:revenue"])])
            answer = FinLens(config, model, registry).ask("查宁德时代2026H1营业收入")
            events = json.loads(Path(answer.trace_path).read_text())["events"]
            reranks = [event for event in events if event["kind"] == "Rerank"]
            self.assertTrue(reranks)
            self.assertTrue(all(event["mode"] == "hybrid" for event in reranks))
            self.assertTrue(any(event["kind"] == "SystemPrompt" for event in events))


if __name__ == "__main__":
    unittest.main()
