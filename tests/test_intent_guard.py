"""Regression tests for the pre-search, model-backed advice-intent guard."""
import json
import tempfile
import unittest
from pathlib import Path

from finlens.agent import FinLens
from finlens.config import Config
from finlens.intent import (
    ADVICE_REFUSAL_TEXT,
    AdviceIntentGuard,
    GuardDecision,
    GuardParseError,
    parse_guard,
)


class ClassifierModel:
    name = "classifier-test-model"

    def __init__(self, response):
        self.response = response
        self.packets = []
        self.last_usage = {"prompt_tokens": 11, "completion_tokens": 9}
        self.failure = None

    def complete(self, system, packet, **kwargs):
        self.packets.append(packet)
        if self.failure is not None:
            raise self.failure
        return self.response


class StaticGuard:
    last_usage = {"prompt_tokens": 7, "completion_tokens": 5}

    def __init__(self, decision):
        self.decision = decision
        self.questions = []

    def evaluate(self, question, timeout=None):
        self.questions.append((question, timeout))
        return self.decision


class NoToolModel:
    name = "must-not-run"

    def complete(self, system, packet, **kwargs):
        raise AssertionError("main ReAct model must not run after a blocked guard")


def advice(intent="investment_advice", confidence="high"):
    return json.dumps({
        "intent": intent,
        "confidence": confidence,
        "reason": "用户在询问交易结论",
        "evidence_span": "给个买入建议",
    }, ensure_ascii=False)


class ParseGuardTests(unittest.TestCase):
    def test_high_and_medium_confidence_advice_are_blocked(self):
        for confidence in ("high", "medium"):
            decision = parse_guard(advice(confidence=confidence))
            self.assertTrue(decision.blocked, confidence)

    def test_negated_or_factual_request_is_not_blocked(self):
        for intent in ("fundamental_analysis", "uncertain"):
            decision = parse_guard(advice(intent=intent, confidence="low"))
            self.assertFalse(decision.blocked, intent)

    def test_fenced_json_and_one_prose_embedded_object_are_recovered(self):
        raw = "判断如下：\n```json\n" + advice() + "\n```\n以上。"
        self.assertTrue(parse_guard(raw).blocked)

    def test_ambiguous_or_malformed_objects_are_rejected(self):
        bad = [
            advice() + advice(),
            json.dumps({**json.loads(advice()), "extra": "not allowed"}),
            json.dumps({"intent": "investment_advice", "confidence": "certain", "reason": "x"}),
            json.dumps({"intent": "investment_advice", "confidence": "low", "reason": ""}),
            "not json",
        ]
        for raw in bad:
            with self.assertRaises(GuardParseError, msg=raw):
                parse_guard(raw)

    def test_classifier_uses_whole_question_and_records_usage(self):
        model = ClassifierModel(advice(intent="fundamental_analysis", confidence="high"))
        guard = AdviceIntentGuard(model, timeout=20)
        decision = guard.evaluate("不需要投资建议，只查A公司营收", timeout=9)
        self.assertEqual(model.packets[0]["question"], "不需要投资建议，只查A公司营收")
        self.assertEqual(model.packets[0]["task"], "advice_intent")
        self.assertEqual(guard.last_usage, model.last_usage)
        self.assertFalse(decision.blocked)

    def test_classifier_failure_fails_open_to_react(self):
        model = ClassifierModel(advice())
        model.failure = TimeoutError("provider timeout")
        decision = AdviceIntentGuard(model).evaluate("分析A公司营收")
        self.assertEqual(decision.intent, "uncertain")
        self.assertEqual(decision.confidence, "low")
        self.assertFalse(decision.blocked)
        self.assertEqual(decision.error, "TimeoutError")


class GuardedAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.config = Config(state_dir=root / "state", trace_dir=root / "traces")

    def events(self, answer):
        return json.loads(Path(answer.trace_path).read_text())["events"]

    def test_blocked_request_returns_fixed_refusal_without_tools(self):
        guard = StaticGuard(GuardDecision(
            intent="investment_advice", confidence="high",
            reason="request asks for a trading decision", evidence_span="买入建议",
            blocked=True,
        ))
        agent = FinLens(self.config, NoToolModel(), intent_guard=guard)
        answer = agent.ask("给个买入建议")
        self.assertEqual(guard.questions[0][0], "给个买入建议")
        self.assertEqual(answer.status, "out_of_scope")
        self.assertEqual(answer.route, "scope_guard")
        self.assertEqual(answer.text, ADVICE_REFUSAL_TEXT)
        self.assertEqual(answer.sources, [])
        self.assertEqual(answer.metrics["tool_attempts"], 0)
        self.assertEqual(answer.metrics["tool_calls"], 0)
        self.assertEqual(answer.metrics["intent_guard_calls"], 1)
        self.assertEqual(answer.metrics["intent_guard_blocked"], 1)
        self.assertEqual(answer.metrics["provider_prompt_tokens"], 7)
        self.assertEqual(answer.metrics["provider_completion_tokens"], 5)
        self.assertEqual(answer.metrics["provider_usage_calls"], 1)
        events = self.events(answer)
        self.assertFalse(any(e["kind"] in ("Action", "Observation") for e in events))
        guard_event = next(e for e in events if e["kind"] == "IntentGuard")
        self.assertTrue(guard_event["blocked"])
        route = next(e for e in events if e["kind"] == "Route")
        self.assertEqual(route["route"], "scope_guard")

    def test_allowed_guard_decision_counts_one_model_call_and_continues(self):
        guard = StaticGuard(GuardDecision(
            intent="fundamental_analysis", confidence="high",
            reason="factual revenue lookup", evidence_span="营收", blocked=False,
        ))
        finish = json.dumps({"thought": "范围允许", "finish": {
            "claim_ids": [], "risk_ids": [], "completeness": "partial",
            "reason": "仅验证 guard 放行与计数"}}, ensure_ascii=False)

        class OnceModel:
            name = "once-model"

            def complete(self, system, packet, **kwargs):
                return finish

        agent = FinLens(self.config, OnceModel(), intent_guard=guard)
        answer = agent.ask("A公司营收多少")
        self.assertEqual(answer.metrics["model_calls"], 2)
        self.assertEqual(answer.metrics["intent_guard_calls"], 1)
        self.assertEqual(answer.metrics["intent_guard_blocked"], 0)
        events = self.events(answer)
        self.assertTrue(any(e["kind"] == "IntentGuard" and not e["blocked"] for e in events))


if __name__ == "__main__":
    unittest.main()
