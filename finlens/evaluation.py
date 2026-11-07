"""Outcome-based evaluation for the single pipeline.

Gold cases now check evidence channels, facts/risks, conflicts, status and
clarification behavior — not an exact tool-call path. The old tool-sequence
metric is intentionally gone: the system gathers local+web in parallel, so the
model may legitimately finish without calling a tool.
"""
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
from .model import CompatibleChatModel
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
    failed = next((i for i, e in enumerate(events) if e["kind"] == "Observation"
                   and e.get("tool") == failed_tool and e["status"] in ("error", "empty")), None)
    if failed is None:
        return False
    next_action = next((e for e in events[failed + 1:] if e["kind"] == "Action"), None)
    return bool(next_action and next_action["tool"] != failed_tool and
                next_action["arguments"].get("query") != events[failed]["arguments"].get("query"))


def _observed_channels(events):
    channels = set()
    for event in events:
        if event["kind"] == "Verification":
            channels.update(row.get("origin", "local") for row in event.get("sources", []))
    return channels


def _accepted(events, key):
    accepted = set()
    for event in events:
        if event["kind"] == "Verification":
            accepted.update(event.get(key, []))
    return accepted


def evaluate(output, model_factory=CompatibleChatModel, repeat=1, progress=None,
             coverage_enabled=True, config=None, sources=None, retrieval=None, limit=None):
    if repeat < 1:
        raise ValueError("repeat must be positive")
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    (output / "cases.jsonl").write_text("", encoding="utf-8")
    cases = json.loads((Path(__file__).parent / "data" / "eval_cases.json").read_text(encoding="utf-8"))
    if limit:
        cases = cases[:limit]
    base_config = config or Config()
    results = []
    channel_matched, channel_total, fact_matched, fact_total = 0, 0, 0, 0
    latencies, tool_counts, model_counts = [], [], []
    prompt_tokens, completion_tokens, usage_calls = 0, 0, 0
    backend = None

    for repetition in range(repeat):
        for case in cases:
            with tempfile.TemporaryDirectory(prefix="finlens-eval-") as temporary:
                root = Path(temporary)
                case_sources = tuple(sources) if sources else tuple(case.get("sources", ("local",)))
                case_config = replace(base_config,
                                      state_dir=root / "state", trace_dir=output / "traces",
                                      timeout_seconds=60, deadline_seconds=240,
                                      sources=case_sources,
                                      retrieval_mode=retrieval or base_config.retrieval_mode,
                                      coverage_enabled=coverage_enabled)
                model = model_factory()
                backend = model.name
                if case.get("fault") == "malformed":
                    model = MalformedOnce(model)
                registry = ToolRegistry(Corpus(case_config.data_path), sources=case_config.sources)
                events, paths, answers = [], [], []
                started = time.perf_counter()
                for question in case["questions"]:
                    agent = FinLens(case_config, model, registry)
                    answer = agent.ask(question, session=case["id"])
                    answers.append(answer)
                    paths.append(answer.trace_path)
                    events.extend(json.loads(Path(answer.trace_path).read_text(encoding="utf-8"))["events"])
                elapsed = (time.perf_counter() - started) * 1000
                latencies.append(elapsed)
                tool_counts.append(sum(a.metrics.get("tool_calls", 0) for a in answers))
                model_counts.append(sum(a.metrics.get("model_calls", 0) for a in answers))
                prompt_tokens += sum(a.metrics.get("provider_prompt_tokens") or 0 for a in answers)
                completion_tokens += sum(a.metrics.get("provider_completion_tokens") or 0 for a in answers)
                usage_calls += sum(a.metrics.get("provider_usage_calls", 0) for a in answers)

                observed = _observed_channels(events)
                expected_channels = set(case.get("expected_channels", []))
                channel_hit = len(expected_channels & observed)
                channel_matched += channel_hit
                channel_total += len(expected_channels)

                accepted_claims = _accepted(events, "accepted_claim_ids")
                accepted_risks = _accepted(events, "accepted_risk_ids")
                expected_facts = set(case.get("expected_claim_ids", [])) | set(case.get("expected_risk_ids", []))
                fact_hit = len(expected_facts & (accepted_claims | accepted_risks))
                fact_matched += fact_hit
                fact_total += len(expected_facts)

                expected_status = case.get("expected_status", "ok")
                statuses = expected_status if isinstance(expected_status, list) else [expected_status]
                text_hits = [any(text in a.text for a in answers)
                             for text in case.get("answer_contains", [])]
                checks = {
                    "channels": expected_channels <= observed,
                    "facts": expected_facts <= (accepted_claims | accepted_risks),
                    "answer": all(text_hits),
                    "status": (all(a.status in statuses for a in answers)
                               if case.get("all_turns") else any(a.status in statuses for a in answers)),
                    "company": (not case.get("company")) or any(a.company == case["company"] for a in answers),
                    "context_budget": all(a.metrics["max_input_token_estimate"] <= a.metrics["input_budget"]
                                          for a in answers),
                }
                if "expected_conflict" in case:
                    checks["conflict"] = any(bool(a.conflicts) == case["expected_conflict"] for a in answers)
                if case.get("expected_candidates"):
                    candidates = [row.get("name", "") for a in answers for row in a.candidates]
                    checks["clarify"] = bool(candidates) and all(
                        any(expected in name for name in candidates)
                        for expected in case["expected_candidates"])
                if case.get("fault") == "malformed":
                    checks["parse_recovery"] = answers[-1].metrics["parse_recoveries"] > 0
                if case.get("reflection_tool"):
                    checks["reflection_changed"] = reflection_changed(events, case["reflection_tool"])

                results.append({
                    "id": case["id"], "repeat": repetition + 1,
                    "passed": all(checks.values()), "checks": checks,
                    "outcome_checks_passed": all(v for k, v in checks.items() if k not in ("channels",)),
                    "observed_channels": sorted(observed), "expected_channels": sorted(expected_channels),
                    "accepted_claim_ids": sorted(accepted_claims),
                    "accepted_risk_ids": sorted(accepted_risks),
                    "status": [a.status for a in answers],
                    "latency_ms": round(elapsed, 3), "traces": paths,
                    "metrics": answers[-1].metrics,
                })
                if progress:
                    progress(results[-1])
                with (output / "cases.jsonl").open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(results[-1], ensure_ascii=False) + "\n")

    summary = {
        "backend": backend,
        "data_mode": "real_corpus",
        "case_ids": [case["id"] for case in cases],
        "sources": list(sources) if sources else "per-case",
        "retrieval": retrieval or base_config.retrieval_mode,
        "interpretation": "结果指标检查渠道/事实/冲突/澄清，不检查模型走了哪条工具路径；9 题量级仍是回归集，不代表开放域准确率。",
        "cases": len(results),
        "passed": sum(r["passed"] for r in results),
        "coverage_enabled": coverage_enabled,
        "channel_coverage": channel_matched / channel_total if channel_total else 1.0,
        "fact_coverage": fact_matched / fact_total if fact_total else 1.0,
        "case_pass_rate": sum(r["passed"] for r in results) / len(results),
        "outcome_checks_pass_rate": sum(r["outcome_checks_passed"] for r in results) / len(results),
        "web_coverage": sum("web" in r["observed_channels"] for r in results) / len(results),
        "latency_ms": {"mean": round(statistics.mean(latencies), 3),
                       "p50": round(percentile(latencies, .5), 3),
                       "p95": round(percentile(latencies, .95), 3),
                       "max": round(max(latencies), 3)},
        "tool_calls": {"total": sum(tool_counts),
                       "mean": round(statistics.mean(tool_counts), 3)},
        "search_provider_calls": {"total": sum(r["metrics"].get("search_provider_calls", 0) for r in results)},
        "model_calls": {"total": sum(model_counts),
                        "mean": round(statistics.mean(model_counts), 3)},
        "provider_usage": {"prompt_tokens": prompt_tokens if usage_calls else None,
                           "completion_tokens": completion_tokens if usage_calls else None,
                           "reported_calls": usage_calls,
                           "note": "仅统计模型服务返回 usage 的调用；缺失为 null，不当作零消耗"},
    }
    report = {"summary": summary, "results": results}
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def ablate(output, model_factory=CompatibleChatModel, repeat=1, progress=None,
           config=None, variant="coverage", limit=None):
    """Paired same-case ablation.

    variant=coverage: coverage_enabled off vs on (historical experiment; may be 0).
    variant=sources: local-only vs local+web (web coverage / latency / cost).
    variant=retrieval: bm25 vs hybrid (latency / evidence coverage).
    """
    output = Path(output)
    if variant == "coverage":
        baseline = evaluate(output / "baseline", model_factory, repeat, progress,
                            coverage_enabled=False, config=config, limit=limit)
        treatment = evaluate(output / "treatment", model_factory, repeat, progress,
                             coverage_enabled=True, config=config, limit=limit)
        label = "coverage_on"
    elif variant == "sources":
        baseline = evaluate(output / "baseline", model_factory, repeat, progress,
                            sources=("local",), config=config, limit=limit)
        treatment = evaluate(output / "treatment", model_factory, repeat, progress,
                             sources=("local", "web"), config=config, limit=limit)
        label = "local_plus_web"
    elif variant == "retrieval":
        baseline = evaluate(output / "baseline", model_factory, repeat, progress,
                            retrieval="bm25", config=config, limit=limit)
        treatment = evaluate(output / "treatment", model_factory, repeat, progress,
                             retrieval="hybrid", config=config, limit=limit)
        label = "hybrid"
    else:
        raise ValueError("variant must be coverage, sources, or retrieval")

    old, new = baseline["summary"], treatment["summary"]
    comparison = {
        "variant": variant,
        "baseline": old, label: new,
        "delta": {
            "case_pass_rate": round(new["case_pass_rate"] - old["case_pass_rate"], 4),
            "channel_coverage": round(new["channel_coverage"] - old["channel_coverage"], 4),
            "fact_coverage": round(new["fact_coverage"] - old["fact_coverage"], 4),
            "web_coverage": round(new["web_coverage"] - old["web_coverage"], 4),
            "tool_calls_mean": round(new["tool_calls"]["mean"] - old["tool_calls"]["mean"], 3),
            "model_calls_mean": round(new["model_calls"]["mean"] - old["model_calls"]["mean"], 3),
            "latency_mean_ms": round(new["latency_ms"]["mean"] - old["latency_ms"]["mean"], 3),
            "search_provider_calls": (new["search_provider_calls"]["total"] -
                                      old["search_provider_calls"]["total"]),
        },
        "note": "配对样例与模型设置相同；真实模型仍有服务端波动，延迟只作观察，不是显著性证明。",
    }
    output.mkdir(parents=True, exist_ok=True)
    (output / "comparison.json").write_text(json.dumps(comparison, ensure_ascii=False, indent=2), encoding="utf-8")
    return comparison
