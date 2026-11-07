"""Ten transparent gold cases; fixture regression != real LLM capability eval."""
import json
import math
import statistics
import tempfile
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

from .agent import FinLens
from .config import Config
from .model import DemoModel
from .tools import Corpus, ToolRegistry


class MalformedOnce:
    def __init__(self, inner):
        self.inner = inner
        self.name = inner.name + "+malformed_once"
        self.calls = 0

    def complete(self, *args, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return '{"thought": "broken JSON", "action": '
        return self.inner.complete(*args, **kwargs)

    @property
    def last_usage(self):
        return getattr(self.inner, "last_usage", {})


def percentile(values, fraction):
    return sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)] if values else 0


def reflection_changed(events, failed_tool):
    # Model transport/parser errors are NOT tool failures and have no query.
    failed = next((i for i, e in enumerate(events) if e["kind"] == "Observation"
                   and e.get("tool") == failed_tool and e["status"] in ("error", "empty")), None)
    if failed is None:
        return False
    next_action = next((e for e in events[failed + 1:] if e["kind"] == "Action"), None)
    return bool(next_action and next_action["tool"] != failed_tool and
                next_action["arguments"].get("query") != events[failed]["arguments"].get("query"))


def evaluate(output, model_factory=DemoModel, repeat=1, progress=None, coverage_enabled=True):
    if repeat < 1:
        raise ValueError("repeat must be positive")
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    (output / "cases.jsonl").write_text("", encoding="utf-8")
    cases = json.loads((Path(__file__).parent / "data" / "eval_cases.json").read_text(encoding="utf-8"))
    results, matched_total, slots_total, latencies, tool_counts, tool_attempt_counts, model_counts = [], 0, 0, [], [], [], []
    prompt_tokens, completion_tokens, usage_calls = 0, 0, 0
    backend = None
    for repetition in range(repeat):
        for case in cases:
            with tempfile.TemporaryDirectory(prefix="finlens-eval-") as temporary:
                root = Path(temporary)
                config = Config(state_dir=root / "state", trace_dir=output / "traces", timeout_seconds=30,
                                deadline_seconds=120, coverage_enabled=coverage_enabled)
                if case["fault"] == "long":
                    payload = json.loads(config.data_path.read_text(encoding="utf-8"))
                    payload["documents"][0]["text"] *= 500
                    path = root / "long.json"
                    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                    config = replace(config, data_path=path)
                faults = {"news_search": ["empty"]} if case["fault"] == "empty" else {"local_financials": ["error"]} if case["fault"] == "error" else {}
                corpus = Corpus(config.data_path)
                registry = ToolRegistry(corpus, faults=faults)
                model = model_factory()
                backend = model.name
                if case["fault"] == "malformed":
                    model = MalformedOnce(model)
                events, paths, answers = [], [], []
                start = time.perf_counter()
                for question in case["questions"]:
                    # Deliberately rebuild to verify persistence beyond a Python object.
                    agent = FinLens(config, model, registry)
                    answer = agent.ask(question, session=case["id"])
                    answers.append(answer)
                    paths.append(answer.trace_path)
                    events.extend(json.loads(Path(answer.trace_path).read_text(encoding="utf-8"))["events"])
                elapsed = (time.perf_counter() - start) * 1000
                latencies.append(elapsed)
                actions = [event for event in events if event["kind"] == "Action"]
                tool_counts.append(sum(a.metrics.get("tool_calls", 0) for a in answers))
                tool_attempt_counts.append(sum(a.metrics.get("tool_attempts", 0) for a in answers))
                model_counts.append(sum(a.metrics["model_calls"] for a in answers))
                prompt_tokens += sum(a.metrics.get("provider_prompt_tokens") or 0 for a in answers)
                completion_tokens += sum(a.metrics.get("provider_completion_tokens") or 0 for a in answers)
                usage_calls += sum(a.metrics.get("provider_usage_calls", 0) for a in answers)
                actual = Counter((e["tool"], e["arguments"].get("company")) for e in actions if
                                 isinstance(e["arguments"].get("query"), str) and 0 < len(e["arguments"]["query"]) <= 300)
                expected = Counter((tool, case["company"]) for tool in case["expected_tools"])
                matched = sum((actual & expected).values())
                slots = max(len(actions), sum(expected.values()))
                matched_total += matched
                slots_total += slots
                verification = [e for e in events if e["kind"] == "Verification"]
                accepted = set(verification[-1]["accepted_claim_ids"]) if verification else set()
                answer_gold = case
                alternate = case.get("alternate_if_news_recovered")
                if alternate and alternate["trigger_claim_id"] in accepted:
                    answer_gold = alternate
                checks = {
                    "tools_exact": actual == expected and len(actions) == sum(expected.values()),
                    "answer": all(s in answer.text for s in answer_gold["answer_contains"]),
                    "gold_claims": set(case["expected_claim_ids"]) <= accepted,
                    "conflict": bool(answer.conflicts) == answer_gold["expected_conflict"],
                    "route": answer.route == case["expected_route"],
                    "entity": answer.company == case["company"],
                    "context_budget": all(a.metrics["max_input_token_estimate"] <= a.metrics["input_budget"] for a in answers),
                }
                if case["id"] in ("empty_retry", "error_retry"):
                    checks["reflection_changed_tool_and_query"] = reflection_changed(events, "news_search" if case["id"] == "empty_retry" else "local_financials")
                if case["fault"] == "malformed":
                    checks["parse_recovery"] = answer.metrics["parse_recoveries"] > 0
                if case["fault"] == "long":
                    checks["compressed"] = answer.metrics["context_compressions"] > 0
                if case["id"] == "simple_revenue":
                    checks["zero_model_calls"] = answer.metrics["model_calls"] == 0
                if case["id"] == "no_evidence":
                    checks["abstention"] = not accepted and answer.status == "insufficient_evidence"
                results.append({
                    "id": case["id"], "repeat": repetition + 1, "passed": all(checks.values()), "checks": checks,
                    "evidence_checks_passed": all(v for k, v in checks.items() if k != "tools_exact"),
                    "gold_outcome": "news_recovered" if answer_gold is not case else "primary",
                    "tool_accuracy": matched / slots if slots else 1.0,
                    "actual_tools": [e["tool"] for e in actions], "expected_tools": case["expected_tools"],
                    "latency_ms": round(elapsed, 3), "status": answer.status, "traces": paths,
                    "metrics": answer.metrics,
                })
                if progress:
                    progress(results[-1])
                with (output / "cases.jsonl").open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(results[-1], ensure_ascii=False) + "\n")
    summary = {
        "backend": backend, "data_mode": "synthetic_fixture",
        "interpretation": "离线策略模拟器只测控制流回归；live模型+fixture可测调度，均不能代表真实金融准确率。",
        "cases": len(results), "passed": sum(r["passed"] for r in results),
        "coverage_enabled": coverage_enabled,
        "tool_accuracy": matched_total / slots_total if slots_total else 1.0,
        "tool_accuracy_definition": "sum(multiset_intersection(actual(tool,company),gold))/sum(max(actual_count,gold_count)); invalid arguments and extra calls are penalized",
        "case_pass_rate": sum(r["passed"] for r in results) / len(results),
        "evidence_checks_pass_rate": sum(r["evidence_checks_passed"] for r in results) / len(results),
        "latency_ms": {"mean": round(statistics.mean(latencies), 3), "p50": round(percentile(latencies, .5), 3),
                       "p95": round(percentile(latencies, .95), 3), "max": round(max(latencies), 3)},
        "latency_scope": "per case, includes all turns, local persistence and trace reads; excludes model construction and corpus setup",
        "tool_calls": {"total": sum(tool_counts), "mean": round(statistics.mean(tool_counts), 3)},
        "tool_attempts": {"total": sum(tool_attempt_counts), "mean": round(statistics.mean(tool_attempt_counts), 3),
                           "note": "包含被重复动作守卫拦截的 Action；tool_calls 只统计真正进入 ToolRegistry.call 的执行次数"},
        "model_calls": {"total": sum(model_counts), "mean": round(statistics.mean(model_counts), 3)},
        "provider_usage": {"prompt_tokens": prompt_tokens if usage_calls else None,
                           "completion_tokens": completion_tokens if usage_calls else None,
                           "reported_calls": usage_calls,
                           "note": "仅统计模型服务返回 usage 的调用；缺失为 null，不当作零消耗"},
    }
    report = {"summary": summary, "results": results}
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def ablate(output, model_factory=DemoModel, repeat=1, progress=None):
    """Paired same-case comparison; model stochasticity remains a limitation."""
    output = Path(output)
    baseline = evaluate(output / "baseline", model_factory, repeat, progress, coverage_enabled=False)
    coverage = evaluate(output / "coverage", model_factory, repeat, progress, coverage_enabled=True)
    old, new = baseline["summary"], coverage["summary"]
    comparison = {
        "baseline": old, "coverage": new,
        "delta": {
            "case_pass_rate": round(new["case_pass_rate"] - old["case_pass_rate"], 4),
            "evidence_checks_pass_rate": round(new["evidence_checks_pass_rate"] - old["evidence_checks_pass_rate"], 4),
            "tool_calls_mean": round(new["tool_calls"]["mean"] - old["tool_calls"]["mean"], 3),
            "model_calls_mean": round(new["model_calls"]["mean"] - old["model_calls"]["mean"], 3),
            "latency_mean_ms": round(new["latency_ms"]["mean"] - old["latency_ms"]["mean"], 3),
            "provider_prompt_tokens": (new["provider_usage"]["prompt_tokens"] - old["provider_usage"]["prompt_tokens"]
                                       if new["provider_usage"]["prompt_tokens"] is not None and
                                       old["provider_usage"]["prompt_tokens"] is not None else None),
            "provider_completion_tokens": (new["provider_usage"]["completion_tokens"] - old["provider_usage"]["completion_tokens"]
                                           if new["provider_usage"]["completion_tokens"] is not None and
                                           old["provider_usage"]["completion_tokens"] is not None else None),
        },
        "note": "配对样例和模型设置相同；live 模型仍有服务端波动，延迟只作观察，不是显著性证明。",
    }
    output.mkdir(parents=True, exist_ok=True)
    (output / "comparison.json").write_text(json.dumps(comparison, ensure_ascii=False, indent=2), encoding="utf-8")
    return comparison
