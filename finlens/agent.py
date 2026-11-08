"""Single ReAct pipeline: resolve -> gather local+web -> verify -> render.

There is no demo/live or local/web mode switch inside the controller. A turn
always follows the same shape; the configured sources only decide which
channels the broker attempts.
"""
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from .broker import EvidenceBroker
from .config import Config
from .coverage import CoveragePlanner
from .intent import ADVICE_REFUSAL_TEXT, AdviceIntentGuard
from .memory import ContextBudgetError, ContextMemory, EntityMemory
from .model import CompatibleChatModel, SYSTEM_PROMPT
from .queryspec import QuerySpecParser, build_required_from_question, RequiredSpec
from .parsing import DecisionParseError, parse_decision
from .resolver import Resolver
from .retrieval import HybridReranker, Reranker, VectorIndex
from .schema import Answer, METRICS, SOURCES, ToolResult
from .ingest import extract_open_metric as _extract_open_metric
from . import metrics_registry as metric_registry
from .tools import Corpus, TOOL_SCHEMAS, ToolRegistry
from .trace import Trace
from .transport import TransportError
from .verification import EvidenceStore


def _base_metrics(config, guard_decision, guard_usage):
    usage_ok = all(isinstance(guard_usage.get(name), int)
                   for name in ("prompt_tokens", "completion_tokens"))
    return {
        "model_calls": 1 if guard_decision is not None else 0,
        "tool_attempts": 0, "tool_calls": 0, "parse_recoveries": 0,
        "reflection_events": 0, "failed_observations": 0, "invalid_claims": 0,
        "steps": 0, "search_provider_calls": 0,
        "provider_prompt_tokens": (guard_usage.get("prompt_tokens") or None) if guard_decision is not None else None,
        "provider_completion_tokens": (guard_usage.get("completion_tokens") or None) if guard_decision is not None else None,
        "provider_usage_calls": int(guard_decision is not None and usage_ok),
        "intent_guard_calls": int(guard_decision is not None),
        "intent_guard_blocked": 0,
        "intent_guard_intent": guard_decision.intent if guard_decision else None,
        "gather_status": None, "gather_ms": 0.0, "local_documents": 0, "web_documents": 0,
        "clarify": None, "latency_ms": 0.0,
        "context_compressions": 0, "observation_compressions": 0,
        "packet_truncations": 0, "max_input_token_estimate": 0,
        "input_budget": config.context_tokens - config.output_tokens,
        "conflict_count": 0, "retrieved_documents": 0,
    }


class FinLens:
    def __init__(self, config=None, model=None, registry=None, intent_guard=None,
                 queryspec_parser=None):
        self.config = config or Config()
        if not Path(self.config.data_path).is_file():
            raise ValueError("corpus not found: %s; run `python3 -m finlens dev ingest --fetch`"
                             % self.config.data_path)
        self.corpus = Corpus(self.config.data_path)
        if model is None:
            raise ValueError("FinLens requires a chat model")
        self.model = model
        self.registry = registry or ToolRegistry(
            self.corpus, sources=self.config.sources,
            retrieval_mode=self.config.retrieval_mode)
        self.memory = EntityMemory(self.config.state_dir / "memory.sqlite3", self.corpus.companies)
        self.resolver = Resolver(self.corpus)
        self.reranker = (HybridReranker(VectorIndex(self.corpus.documents, self.config.vector_dir,
                                                    self.config.embedding_model))
                         if self.config.retrieval_mode == "hybrid" else Reranker())
        self.broker = EvidenceBroker(
            self.registry, sources=self.config.sources,
            web_timeout=self.config.web_timeout_seconds,
            deadline=self.config.deadline_seconds,
            local_timeout=self.config.timeout_seconds)
        self.intent_guard = intent_guard
        if self.intent_guard is None and isinstance(self.model, CompatibleChatModel):
            self.intent_guard = AdviceIntentGuard(self.model)
        self.queryspec_parser = queryspec_parser or (
            QuerySpecParser(self.model)
            if isinstance(self.model, CompatibleChatModel) else None)

    def ask(self, question, session="default", resolved=None):
        if not isinstance(question, str) or not question.strip() or len(question) > 1500:
            raise ValueError("question must be 1..1500 characters")
        if not isinstance(session, str) or not session or len(session) > 128:
            raise ValueError("session must be 1..128 characters")
        config = self.config
        trace = Trace(config.trace_dir, session, question, self.model.name)
        trace.add("SystemPrompt", content=SYSTEM_PROMPT,
                  sha256=hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest())

        guard_decision, guard_usage = None, {}
        if self.intent_guard is not None:
            guard_decision = self.intent_guard.evaluate(question, timeout=config.timeout_seconds)
            guard_usage = getattr(self.intent_guard, "last_usage", {}) or {}
            trace.add("IntentGuard", **guard_decision.to_dict())

        metrics = _base_metrics(config, guard_decision, guard_usage)
        if guard_decision is not None and guard_decision.blocked:
            metrics["intent_guard_blocked"] = 1
            metrics["latency_ms"] = round((time.perf_counter() - trace.started) * 1000, 3)
            trace.add("Route", route="scope_guard", reason="pre_search_investment_advice_intent")
            result = {"text": ADVICE_REFUSAL_TEXT, "company": None, "route": "scope_guard",
                      "status": "out_of_scope", "conflicts": [], "sources": [], "candidates": []}
            path = trace.save(result, metrics)
            return Answer(trace_path=path, metrics=metrics, **result)

        trace.add("Route", route="react", reason="统一流水线：本地与联网并行取证")

        anchor_year = int((datetime.now(timezone.utc).date().year)
                          if config.web_enabled else int(str(self.corpus.as_of)[:4]) if False
                          else int(self.corpus.as_of[:4]))
        known_periods = sorted({f.period for d in self.corpus.documents for f in d.facts})
        required = None
        spec_entity_raw, spec_candidates = "", []
        if self.queryspec_parser is not None:
            spec_result = self.queryspec_parser.parse(
                question, anchor_year, known_periods, list(self.corpus.companies),
                timeout=config.timeout_seconds)
            metrics["queryspec_calls"] = metrics.get("queryspec_calls", 0) + 1
            metrics["queryspec_ok"] = metrics.get("queryspec_ok", 0) + int(bool(spec_result.spec))
            trace.add("QuerySpec", used_model=spec_result.used_model, error=spec_result.error,
                      entity_raw=spec_result.entity_raw,
                      spec=spec_result.spec.to_dict() if spec_result.spec else None)
            if spec_result.spec is not None:
                required = spec_result.spec
                spec_entity_raw = spec_result.entity_raw
                spec_candidates = spec_result.entity_candidates
        if required is None:
            required = build_required_from_question(question, web_enabled=config.web_enabled)
        elif required.source == "queryspec" and not required.metrics \
                and "metric" not in required.ambiguous:
            # 模型没映射出任何指标时，用 legacy 关键词结果兜底，绝不空转
            legacy = build_required_from_question(question, web_enabled=config.web_enabled)
            required.metrics = legacy.metrics
            required.period = required.period or legacy.period
            required.risk = required.risk or legacy.risk
            required.risk_hint = required.risk_hint or legacy.risk_hint
            required.crosscheck = required.crosscheck or legacy.crosscheck

        memory_company, memory_resolution = self.memory.resolve_context(question, session)
        entity_input = spec_entity_raw or question
        resolution = self.resolver.resolve(
            entity_input, memory_company if memory_resolution == "session_memory" else "")
        if spec_candidates:
            for candidate in spec_candidates:
                if all(row.get("name") != candidate for row in resolution.company.candidates):
                    resolution.company.candidates.append({"name": candidate, "ticker": ""})
            if not resolution.company.company and resolution.company.candidates:
                resolution.company.clarify = True
                resolution.clarify = True
        if resolved:
            if resolved.get("company"):
                resolution.company.company = resolved["company"]
                resolution.company.clarify = False
                resolution.company.reason = "user_confirmed"
            if resolved.get("metrics"):
                resolution.metric.metrics = list(resolved["metrics"])
                resolution.metric.clarify = False
                # 用户已确认的指标同步覆盖 spec，取消其 metric 歧义
                required.metrics = list(resolved["metrics"])
                required.ambiguous = [a for a in required.ambiguous if a != "metric"]
                required.open_metrics = [m for m in required.open_metrics
                                         if m in required.metrics]
        # spec 声明的暂不支持指标（ROE/EBITDA 等）触发澄清；
        # 未注册指标走第 3 层开放抽取，不澄清
        spec_metric_clarify = "metric" in required.ambiguous
        if spec_metric_clarify:
            resolution.metric.clarify = True
            resolution.clarify = True
        if "entity" in required.ambiguous and resolution.company.candidates and not resolution.company.company:
            resolution.company.clarify = True
            resolution.clarify = True
        comparison_entities = []
        if required.comparison and required.comparison_entities:
            comparison_entities = required.comparison_entities[:3]
        if len(comparison_entities) >= 2 and not (resolved and resolved.get("company")):
            # 跨公司对比：按实体扇出子查询，合并结论（增量3：比较从拒绝变为支持）
            sub_answers = []
            for entity in comparison_entities:
                sub = self.ask(question, session=session,
                               resolved={"company": entity, "metrics": required.metrics})
                sub_answers.append((entity, sub))
            merged_text = "\n\n".join(
                "【%s】\n%s" % (entity, sub.text) for entity, sub in sub_answers)
            conflicts = [c for _, sub in sub_answers for c in sub.conflicts]
            seen, sources = set(), []
            for _, sub in sub_answers:
                for source in sub.sources:
                    if source["id"] not in seen:
                        seen.add(source["id"])
                        sources.append(source)
            statuses = {sub.status for _, sub in sub_answers}
            if statuses <= {"ok"}:
                status = "ok"
            elif statuses == {"out_of_scope"}:
                status = "out_of_scope"
            else:
                status = "partial"
            metrics["model_calls"] = sum(sub.metrics.get("model_calls", 0) for _, sub in sub_answers)
            metrics["tool_calls"] = sum(sub.metrics.get("tool_calls", 0) for _, sub in sub_answers)
            metrics["gather_status"] = "comparison"
            metrics["comparison_runs"] = [sub.trace_path for _, sub in sub_answers]
            metrics["latency_ms"] = round((time.perf_counter() - trace.started) * 1000, 3)
            trace.add("Comparison", entities=comparison_entities,
                      runs=[sub.trace_path for _, sub in sub_answers], status=status)
            result = {"text": merged_text, "company": None, "route": "comparison",
                      "status": status, "conflicts": conflicts, "sources": sources,
                      "candidates": []}
            path = trace.save(result, metrics)
            return Answer(trace_path=path, metrics=metrics, **result)

        if resolution.clarify and config.clarify:
            payload = resolution.clarify_payload()
            options = "\n".join("%d) %s%s" % (
                index, item.get("name"), ("（" + item["ticker"] + "）") if item.get("ticker") else "")
                for index, item in enumerate(payload["candidates"], 1))
            trace.add("Clarification", **payload)
            metrics["clarify"] = payload["clarify_kind"]
            metrics["latency_ms"] = round((time.perf_counter() - trace.started) * 1000, 3)
            result = {"text": payload["message"] + "\n" + options,
                      "company": resolution.company.company or None,
                      "route": "clarify", "status": "clarify",
                      "conflicts": [], "sources": [], "candidates": payload["candidates"]}
            path = trace.save(result, metrics)
            return Answer(trace_path=path, metrics=metrics, **result)

        if required.metrics and not resolution.metric.metrics:
            resolution.metric.metrics = list(required.metrics)
        company = resolution.company.company or None
        if company:
            self.memory.remember(company, session)
        as_of = (datetime.now(timezone.utc).date().isoformat()
                 if config.web_enabled else self.corpus.as_of)

        context = ContextMemory(config)
        store = EvidenceStore()
        planner = CoveragePlanner(self.corpus, self.registry)
        attempts, ranked_ids = [], []
        coverage_snapshot = None
        status = "ok"
        warnings = []
        reflected_observations = set()
        recovery_requirement = None
        pending_coverage_stop = False
        parse_failed = False
        claim_ids, risk_ids = [], []

        def remaining():
            return config.deadline_seconds - (time.perf_counter() - trace.started)

        def canonical_company(value):
            if not value:
                return value
            resolved = self.resolver.company(value)
            return resolved.company if resolved.company and not resolved.clarify else value

        def gap_text(items):
            labels = []
            for item in items:
                if item["kind"] == "metric":
                    labels.append(METRICS.get(item["name"], item["name"]) + "（" + item["period"] + "）")
                elif item["kind"] == "risk":
                    labels.append("风险原文" + ("（" + item["name"][5:] + "）" if item["name"] != "risk_general" else ""))
                elif item["kind"] == "source":
                    labels.append(SOURCES.get(item["name"], item["name"]))
                else:
                    labels.append("新闻与财报缺少同期间同口径的可比财务数字")
            return "、".join(labels)

        def finish(text, conflicts=None, sources=None, candidates=None):
            metrics["latency_ms"] = metrics.get("latency_ms") or round((time.perf_counter() - trace.started) * 1000, 3)
            metrics["context_compressions"] = context.compressions
            metrics["observation_compressions"] = context.observation_compressions
            metrics["packet_truncations"] = context.packet_truncations
            metrics["max_input_token_estimate"] = context.max_input_tokens
            metrics["conflict_count"] = len(conflicts or [])
            metrics["retrieved_documents"] = len(store.documents)
            result = {"text": text, "company": company, "route": "react", "status": status,
                      "conflicts": conflicts or [], "sources": sources or [],
                      "candidates": candidates or []}
            path = trace.save(result, metrics)
            return Answer(trace_path=path, metrics=metrics, **result)

        trace.add("Memory", company=company, resolution=memory_resolution,
                  injected_into_model=bool(memory_company))

        def observe(tool, args, result, step):
            entry = context.observe(tool, args, result, question)
            if result.metadata:
                entry["provider"] = result.metadata
            trace.add("Observation", step, **entry)
            if result.status != "ok":
                metrics["failed_observations"] += 1

        def can_retry_same_arguments(tool, args):
            signature = (tool, json.dumps(args, sort_keys=True, ensure_ascii=False))
            executed = [a for a in attempts if a["signature"] == signature and a.get("executed")]
            return len(executed) == 1 and executed[-1].get("retry_same_arguments", False)

        def run_tool(tool, args, step, count_attempt=True):
            nonlocal recovery_requirement, coverage_snapshot
            signature = (tool, json.dumps(args, sort_keys=True, ensure_ascii=False))
            repeated = any(a["signature"] == signature for a in attempts)
            retry_allowed = can_retry_same_arguments(tool, args)
            duplicate = repeated and not retry_allowed
            trace.add("Action", step, tool=tool, arguments=args,
                      blocked_duplicate=duplicate, transient_retry=retry_allowed)
            attempt = {"tool": tool, "arguments": args, "signature": signature, "executed": False}
            attempts.append(attempt)
            if count_attempt:
                metrics["tool_attempts"] += 1
            started = time.perf_counter()
            if duplicate:
                result = ToolResult("error", error="duplicate_action: change keywords and tool",
                                    retryable=True)
            elif remaining() <= 0:
                result = ToolResult("error", error="deadline_exceeded", retryable=False)
            else:
                metrics["tool_calls"] += 1
                tool_timeout = (max(config.timeout_seconds, config.web_timeout_seconds)
                                if tool == "web_search" else config.timeout_seconds)
                attempt["executed"] = True
                result = self.registry.call(tool, args, company, timeout=min(tool_timeout, remaining()))
            provider = result.metadata
            if provider.get("provider_calls"):
                calls = int(provider["provider_calls"])
                metrics["search_provider_calls"] += calls
                usage_counted = False
                for field in ("provider_prompt_tokens", "provider_completion_tokens"):
                    amount = provider.get(field)
                    if isinstance(amount, int) and amount >= 0:
                        metrics[field] = (metrics[field] or 0) + amount
                        usage_counted = True
                if usage_counted:
                    metrics["provider_usage_calls"] += calls
                provider_rows = provider.get("provider_results") or [provider]
                for provider_row in provider_rows:
                    trace.add("SearchProvider", step, provider=provider_row.get("provider"),
                              status=provider_row.get("status", result.status),
                              error=provider_row.get("error"), calls=provider_row.get("provider_calls", 1),
                              search_count=provider_row.get("search_count"),
                              search_model=provider_row.get("search_model"),
                              prompt_tokens=provider_row.get("provider_prompt_tokens"),
                              completion_tokens=provider_row.get("provider_completion_tokens"),
                              request_id=provider_row.get("request_id"),
                              search_mode=provider_row.get("search_mode"),
                              total_results=provider_row.get("total_results"),
                              citations=provider_row.get("citations", []),
                              filtered_citations=provider_row.get("filtered_citations", 0),
                              original_fetch_count=provider_row.get("original_fetch_count", 0),
                              extracted_fact_count=provider_row.get("extracted_fact_count", 0),
                              fetched_sources=provider_row.get("fetched_sources", []),
                              fetch_errors=provider_row.get("fetch_errors", []))
            if result.documents:
                selected, ranking = self.reranker.rank(question, result.documents, company, as_of, config.top_k)
                admitted = set(ranking.get("admitted_ids", [s["id"] for s in ranking["scores"]]))
                store.add([d for d in result.documents if d.id in admitted])
                ranked_ids[:] = list(dict.fromkeys(ranked_ids + [d.id for d in selected]))
                trace.add("Rerank", step, **ranking)
                result = ToolResult("ok", selected) if selected else ToolResult(
                    "empty", error="Data not found: all retrieved results failed entity/date relevance checks",
                    retryable=True)
            trace.add("ToolTiming", step, tool=tool,
                      duration_ms=round((time.perf_counter() - started) * 1000, 3))
            attempt["retry_same_arguments"] = (result.status == "error" and
                                               bool(result.metadata.get("retry_same_arguments")))
            attempt["status"] = result.status
            attempt["retryable"] = result.retryable
            observe(tool, args, result, step)
            if tool in {schema["name"] for schema in TOOL_SCHEMAS}:
                recovery_requirement = ({"tool": tool, "query": args.get("query", "")}
                                        if result.status != "ok" and result.retryable else None)
            if config.coverage_enabled:
                coverage_snapshot = planner.assess(required, company, store, attempts,
                                                   config.max_steps - step, remaining())
                trace.add("Coverage", step, **coverage_snapshot.to_dict())
            return result

        def open_extract(step):
            """Tier-3: locate open-metric rows in local snapshots.

            Targets are BOTH freshly proposed labels and previously registered
            open metrics (registration is runtime-only; the fact must be
            re-extracted from corpus text on every ask).
            """
            extracted_any = False
            labels = list(dict.fromkeys(
                list(required.open_metrics) +
                [m for m in required.metrics if metric_registry.is_open_metric(m)]))
            for label in labels:
                docs = [d for d in self.corpus.documents
                        if company and d.company == company and d.origin == "local"]
                found, error = None, None
                try:
                    found, error = _extract_open_metric(label, docs, required.period or "")
                except Exception as exc:
                    error = type(exc).__name__
                if found is None:
                    trace.add("OpenExtraction", metric=label, found=False, error=error)
                    continue
                doc, fact = found
                doc.facts.append(fact)  # frozen dataclass, mutable facts list
                store.adopt_extracted(doc, fact)
                if doc.id not in ranked_ids:
                    ranked_ids.append(doc.id)
                extracted_any = True
                trace.add("OpenExtraction", metric=label, found=True, fact_id=fact.id,
                          value=fact.value + fact.unit, doc=doc.id, locator=doc.locator)
            if extracted_any and config.coverage_enabled:
                coverage_snapshot = planner.assess(required, company, store, attempts,
                                                   config.max_steps - step, remaining())
                trace.add("Coverage", step, **coverage_snapshot.to_dict())
            return extracted_any

        def do_gather(step):
            nonlocal coverage_snapshot
            result = self.broker.gather(company, question)
            trace.add("Gather", step, **result.summary())
            metrics["gather_status"] = result.status
            metrics["gather_ms"] = result.elapsed_ms
            for channel in result.channels:
                if channel.name == "local":
                    metrics["local_documents"] += len(channel.documents)
                    for row in channel.detail.get("tools", []):
                        attempts.append({"tool": row["tool"], "arguments": {},
                                         "signature": (row["tool"], "gather", str(step)),
                                         "executed": True, "status": row["status"],
                                         "retryable": False, "retry_same_arguments": False})
                else:
                    metrics["web_documents"] += len(channel.documents)
                    metrics["search_provider_calls"] += int(channel.detail.get("provider_calls", 0) or 0)
                    attempts.append({"tool": "web_search", "arguments": {},
                                     "signature": ("web_search", "gather", str(step)),
                                     "executed": True, "status": channel.status,
                                     "retryable": False, "retry_same_arguments": False})
            if result.documents:
                selected, ranking = self.reranker.rank(question, result.documents, company, as_of, config.top_k)
                admitted = set(ranking.get("admitted_ids", [s["id"] for s in ranking["scores"]]))
                store.add([d for d in result.documents if d.id in admitted])
                ranked_ids[:] = [d.id for d in selected]
                trace.add("Rerank", step, **ranking)
            if config.coverage_enabled:
                coverage_snapshot = planner.assess(required, company, store, attempts,
                                                   config.max_steps - step, remaining())
                trace.add("Coverage", step, **coverage_snapshot.to_dict())

        gathered = False
        safe_reasons = ("local_alias_match", "session_memory", "user_confirmed")
        if company and resolution.company.reason in safe_reasons:
            do_gather(0)
            open_extract(0)
            gathered = True

        finished = False
        decision = None
        for step in range(1, config.max_steps + 1):
            metrics["steps"] = step
            if remaining() <= 0:
                status = "deadline_exceeded"
                break
            if metrics["model_calls"] >= config.max_model_calls:
                status = "model_call_limit"
                break
            decision = None
            packet = None
            base = {
                "question": question, "company": company, "as_of": as_of,
                "step": step, "remaining_steps": config.max_steps - step,
                "tools": [schema for schema in TOOL_SCHEMAS
                          if schema["name"] in self.registry.available_tools(company)],
                "attempts": [{"tool": a["tool"], "arguments": a["arguments"]} for a in attempts],
            }
            if config.coverage_enabled and coverage_snapshot:
                base["coverage"] = coverage_snapshot.to_dict()
            try:
                packet = context.build(SYSTEM_PROMPT, base,
                                       store.catalog(ranked_ids, question,
                                                     metrics=required.metrics,
                                                     period=required.period or None))
                trace.add("ModelInput", step, packet=packet)
                for observation in packet.get("observations", []):
                    identity = id(observation)
                    if observation.get("status") != "ok" and identity not in reflected_observations:
                        metrics["reflection_events"] += 1
                        reflected_observations.add(identity)
                metrics["model_calls"] += 1
                raw = self.model.complete(SYSTEM_PROMPT, packet,
                                          timeout=min(config.timeout_seconds, remaining()),
                                          output_tokens=config.output_tokens)
                usage = getattr(self.model, "last_usage", {})
                if isinstance(usage, dict) and all(isinstance(usage.get(name), int)
                                                   for name in ("prompt_tokens", "completion_tokens")):
                    metrics["provider_usage_calls"] += 1
                for field, source in (("provider_prompt_tokens", "prompt_tokens"),
                                      ("provider_completion_tokens", "completion_tokens")):
                    if isinstance(usage, dict) and isinstance(usage.get(source), int):
                        metrics[field] = (metrics[field] or 0) + usage[source]
                decision, parse_mode = parse_decision(raw)
                metrics["parse_recoveries"] += int(parse_mode != "json" or parse_failed)
                trace.add("Decision", step, parse_mode=parse_mode, decision={
                    "thought": decision.thought,
                    **({"finish": {"claim_ids": decision.claim_ids, "risk_ids": decision.risk_ids,
                                   "completeness": decision.completeness,
                                   "reason": decision.completeness_reason,
                                   "out_of_scope": decision.out_of_scope}} if decision.finish else
                       {"action": {"tool": decision.action, "arguments": decision.arguments}})})
                parse_failed = False
            except ContextBudgetError:
                status = "context_budget_exceeded"
                break
            except DecisionParseError as exc:
                parse_failed = True
                observe("model_parser", {}, ToolResult("error",
                        error=str(exc) + "; output one valid decision JSON", retryable=True), step)
                continue
            except Exception as exc:
                code = str(exc) if isinstance(exc, TransportError) else type(exc).__name__
                observe("model_backend", {}, ToolResult("error",
                        error=code + "; retry model request", retryable=True), step)
                continue
            trace.add("Thought", step, summary=decision.thought, origin="model_public_summary")

            if decision.action and not gathered:
                extracted = canonical_company(decision.arguments.get("company", "").strip())
                if extracted and extracted != company:
                    trace.add("EntityCorrection", step, previous=company, company=extracted)
                if extracted:
                    company = extracted
                if company:
                    trace.add("EntityExtraction", step, company=company,
                              source="model_action.company", remembered=True)
                    self.memory.remember(company, session)
                    do_gather(step)
                    open_extract(step)
                    gathered = True
                    continue

            if decision.action:
                extracted_company = canonical_company(decision.arguments.get("company", "").strip())
                if company and extracted_company != company and (store.facts or store.risks):
                    trace.add("ActionRejected", step, tool=decision.action,
                              arguments=decision.arguments, reason="entity_changed_within_turn")
                    observe("entity_validator", {}, ToolResult("error", error=(
                        "entity_mismatch: evidence already exists for this company; do not mix entities within this answer"),
                        retryable=True), step)
                    continue
                if extracted_company != company:
                    trace.add("EntityCorrection", step, previous=company, company=extracted_company)
                    coverage_snapshot = None
                    recovery_requirement = None
                    pending_coverage_stop = False
                    company = extracted_company
                    self.memory.remember(company, session)
                    do_gather(step)
                    open_extract(step)
                    continue
                metrics["tool_attempts"] += 1

            available_tools = set(self.registry.available_tools(company))
            if decision.action and decision.action not in available_tools:
                trace.add("ActionRejected", step, tool=decision.action, arguments=decision.arguments,
                          reason="tool_unavailable_for_configured_sources")
                observe("action_validator", {}, ToolResult("error", error=(
                    "tool_unavailable: " + decision.action +
                    " is not configured for this corpus/sources; choose only a tool listed in ModelInput.tools."),
                    retryable=True), step)
                continue
            if (decision.action and pending_coverage_stop and coverage_snapshot and
                    not can_retry_same_arguments(decision.action, decision.arguments)):
                trace.add("CoverageStop", step, decision=coverage_snapshot.decision,
                          reason="no_retryable_available_tool_can_address_missing_slots",
                          missing=coverage_snapshot.missing)
                metrics["coverage_stops"] = metrics.get("coverage_stops", 0) + 1
                claim_ids, risk_ids = store.deterministic_selection(
                    question, metrics=required.metrics, period=required.period or None,
                    risk_hint=required.risk_hint)
                if not claim_ids and not risk_ids and (store.facts or store.risks):
                    claim_ids = [fact.id for _, fact in store.facts.values()][:30]
                    risk_ids = list(store.risks)[:30]
                status = "partial" if (claim_ids or risk_ids) else "insufficient_evidence"
                finished = True
                break
            if decision.finish and decision.out_of_scope:
                status = "out_of_scope"
                return finish("FinLens 只处理公司基本面事实与多源核验，不提供股票预测或投资建议。"
                              "可询问营收、利润、负债或披露的经营风险。")
            if decision.finish:
                claim_ids, risk_ids, invalid = store.validate_ids(
                    decision.claim_ids, decision.risk_ids, packet["evidence"])
                if invalid:
                    metrics["invalid_claims"] += len(invalid)
                    observe("verifier", {}, ToolResult("error",
                            error="unseen_or_unknown_evidence_ids: " + ",".join(invalid)[:500],
                            retryable=True), step)
                    continue
                model_claim_ids, model_risk_ids = list(claim_ids), list(risk_ids)
                if not claim_ids and not risk_ids:
                    claim_ids, risk_ids = store.deterministic_selection(
                    question, metrics=required.metrics, period=required.period or None,
                    risk_hint=required.risk_hint)
                    trace.add("EvidenceSelectionFallback", step,
                              model_claim_ids=model_claim_ids, model_risk_ids=model_risk_ids,
                              claim_ids=claim_ids, risk_ids=risk_ids)
                if config.coverage_enabled:
                    coverage_snapshot = planner.assess(required, company, store, attempts,
                                                       config.max_steps - step, remaining())
                    trace.add("Coverage", step, **coverage_snapshot.to_dict())
                    trace.add("CompletenessJudgment", step, assessment=decision.completeness,
                              reason=decision.completeness_reason,
                              coverage_decision=coverage_snapshot.decision,
                              unresolved=coverage_snapshot.missing,
                              model_claim_ids=model_claim_ids, model_risk_ids=model_risk_ids,
                              selection_source="model" if (model_claim_ids or model_risk_ids) else "deterministic_fallback")
                    if decision.completeness == "partial":
                        status = "partial"
                        if coverage_snapshot.missing:
                            warnings.append("模型判断证据覆盖仍有缺口：" + gap_text(coverage_snapshot.missing) +
                                            ("；" + decision.completeness_reason if decision.completeness_reason else ""))
                        elif decision.completeness_reason:
                            warnings.append("模型判断本次分析为部分完成：" + decision.completeness_reason)
                    elif decision.completeness_reason:
                        trace.add("CompletenessNote", step, reason=decision.completeness_reason)
                finished = True
                break
            if recovery_requirement:
                same_tool = decision.action == recovery_requirement["tool"]
                same_query = (" ".join(decision.arguments["query"].split()).casefold()
                              == " ".join(recovery_requirement["query"].split()).casefold())
                if same_tool and same_query and not can_retry_same_arguments(decision.action, decision.arguments):
                    trace.add("ActionRejected", step, tool=decision.action, arguments=decision.arguments,
                              reason="reflection_requires_new_query_or_tool")
                    observe("action_validator", {}, ToolResult("error", error=(
                        "reflection_requires_new_query_or_tool: previous " + recovery_requirement["tool"] +
                        " query failed; change the query or choose another available tool. No tool was executed."),
                        retryable=True), step)
                    continue
            result = run_tool(decision.action, decision.arguments, step, count_attempt=False)
            pending_coverage_stop = bool(result.status != "ok" and coverage_snapshot and
                coverage_snapshot.decision in ("diminishing_returns", "budget_exhausted") and
                not coverage_snapshot.next_tools)

        if not finished:
            if status == "ok":
                status = "step_limit"
            if decision is None:
                warnings.append("模型不可用或输出格式未恢复，采用已检索证据的确定性降级输出。")
            warnings.append("循环终止原因：%s；结果仅覆盖已取得的证据。" % status)
            claim_ids, risk_ids = store.deterministic_selection(
                question, metrics=required.metrics, period=required.period or None,
                risk_hint=required.risk_hint)

        if (not claim_ids and not risk_ids and status in ("ok", "partial")
                and not (store.facts or store.risks)):
            status = "insufficient_evidence"
        text, conflicts, sources, invalid = store.render(
            company, question, claim_ids, risk_ids, warnings, as_of,
            metrics=required.metrics, period=required.period or None)
        trace.add("Verification", conflicts=conflicts, accepted_claim_ids=claim_ids,
                  accepted_risk_ids=risk_ids, rejected=invalid, sources=sources)
        return finish(text, conflicts, sources)
