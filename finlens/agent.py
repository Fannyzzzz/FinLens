"""Handwritten ReAct controller. No LangChain/LangGraph/Agent framework."""
import json
import hashlib
import time
from datetime import datetime, timezone

from .config import Config
from .coverage import CoveragePlanner
from .intent import ADVICE_REFUSAL_TEXT, AdviceIntentGuard
from .memory import ContextBudgetError, ContextMemory, EntityMemory
from .model import CompatibleChatModel, DemoModel, SYSTEM_PROMPT
from .parsing import DecisionParseError, parse_decision
from .retrieval import HybridReranker, Reranker, VectorIndex
from .router import Router
from .schema import Answer, METRICS, SOURCES, ToolResult
from .tools import Corpus, TOOL_SCHEMAS, ToolRegistry
from .trace import Trace
from .transport import TransportError
from .verification import EvidenceStore


class FinLens:
    def __init__(self, config=None, model=None, registry=None, intent_guard=None):
        self.config = config or Config()
        self.corpus = Corpus(self.config.data_path)
        self.model = model or DemoModel()
        self.registry = registry or ToolRegistry(self.corpus, live_news=self.config.live_news,
                                                retrieval_mode=self.config.retrieval_mode)
        self.memory = EntityMemory(self.config.state_dir / "memory.sqlite3", self.corpus.companies)
        self.router = Router()
        self.reranker = (Reranker() if self.config.live_news else
                         HybridReranker(VectorIndex(self.corpus.documents, self.config.vector_dir,
                                                   self.config.embedding_model))
                         if self.config.retrieval_mode == "hybrid" else Reranker())
        # Only the real chat model gets a model-backed gate. The offline
        # simulator and scripted test models retain their own scope behavior.
        self.intent_guard = intent_guard
        if self.intent_guard is None and isinstance(self.model, CompatibleChatModel):
            self.intent_guard = AdviceIntentGuard(self.model)

    def ask(self, question, session="default"):
        if not isinstance(question, str) or not question.strip() or len(question) > 1500: # 初始化开始
            raise ValueError("question must be 1..1500 characters")
        if not isinstance(session, str) or not session or len(session) > 128:
            raise ValueError("session must be 1..128 characters")
        config = self.config
        trace = Trace(config.trace_dir, session, question, self.model.name)
        trace.add("SystemPrompt", content=SYSTEM_PROMPT,
                  sha256=hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest())
        guard_decision = None
        guard_usage = {}
        if self.intent_guard is not None:
            guard_decision = self.intent_guard.evaluate(question, timeout=config.timeout_seconds)
            guard_usage = getattr(self.intent_guard, "last_usage", {}) or {}
            trace.add("IntentGuard", **guard_decision.to_dict())
            if guard_decision.blocked:
                usage_calls = int(all(isinstance(guard_usage.get(name), int)
                                      for name in ("prompt_tokens", "completion_tokens")))
                guard_metrics = {
                    "model_calls": 1, "tool_attempts": 0, "tool_calls": 0,
                    "parse_recoveries": 0, "reflection_events": 0, "failed_observations": 0,
                    "invalid_claims": 0, "steps": 0, "search_provider_calls": 0,
                    "provider_prompt_tokens": guard_usage.get("prompt_tokens") or None,
                    "provider_completion_tokens": guard_usage.get("completion_tokens") or None,
                    "provider_usage_calls": usage_calls,
                    "latency_ms": round((time.perf_counter() - trace.started) * 1000, 3),
                    "context_compressions": 0, "observation_compressions": 0,
                    "packet_truncations": 0, "max_input_token_estimate": 0,
                    "input_budget": config.context_tokens - config.output_tokens,
                    "conflict_count": 0, "retrieved_documents": 0,
                    "intent_guard_calls": 1, "intent_guard_blocked": 1,
                    "intent_guard_intent": guard_decision.intent,
                }
                trace.add("Route", route="scope_guard", reason="pre_search_investment_advice_intent")
                result = {"text": ADVICE_REFUSAL_TEXT, "company": None, "route": "scope_guard",
                          "status": "out_of_scope", "conflicts": [], "sources": []}
                path = trace.save(result, guard_metrics)
                return Answer(trace_path=path, metrics=guard_metrics, **result)
        route = self.router.route(question)
        if isinstance(self.model, DemoModel):
            # The offline simulator has no LLM; this only simulates its entity
            # extraction and never gates live model requests.
            company, resolution = self.memory.resolve_for_simulator(question, session)
        else:
            company, resolution = self.memory.resolve_context(question, session)
        memory_company = company if resolution == "session_memory" else None
        if route.name == "simple" and (not isinstance(self.model, DemoModel) or company is None):
            route.name = "react"
            route.reason = "模型需从原始问题中提取公司实体并决定工具参数"
        if config.live_news and route.name == "simple":
            route.name = "react"
            route.reason = "联网模式需先搜索网页原文，不使用本地快照"
        trace.add("Route", route=route.name, reason=route.reason)
        context = ContextMemory(config)
        store = EvidenceStore()
        planner = CoveragePlanner(self.corpus, self.registry)
        metrics = {"model_calls": 1 if guard_decision is not None else 0,
                   "tool_attempts": 0, "tool_calls": 0,
                   "parse_recoveries": 0, "reflection_events": 0, "failed_observations": 0,
                   "invalid_claims": 0, "steps": 0,
                   "provider_prompt_tokens": (guard_usage.get("prompt_tokens") or None) if guard_decision is not None else None,
                   "provider_completion_tokens": (guard_usage.get("completion_tokens") or None) if guard_decision is not None else None,
                   "provider_usage_calls": int(guard_decision is not None and
                                               all(isinstance(guard_usage.get(name), int)
                                                   for name in ("prompt_tokens", "completion_tokens"))),
                   "search_provider_calls": 0,
                   "intent_guard_calls": int(guard_decision is not None),
                   "intent_guard_blocked": 0,
                   "intent_guard_intent": guard_decision.intent if guard_decision else None}
        warnings, attempts, ranked_ids = [], [], []
        recovery_requirement = None
        pending_coverage_stop = False
        parse_failed = False
        reflected_observations = set()
        status = "ok"
        claim_ids, risk_ids = [], []
        coverage_snapshot = None
        as_of = datetime.now(timezone.utc).date().isoformat() if config.live_news else self.corpus.as_of  # 初始化结束

        def remaining(): # 计算剩余运行时间
            return config.deadline_seconds - (time.perf_counter() - trace.started)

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

        def finish(text, conflicts=None, sources=None):  # 最终输出和trace保存
            metrics["latency_ms"] = round((time.perf_counter() - trace.started) * 1000, 3)
            metrics["context_compressions"] = context.compressions
            metrics["observation_compressions"] = context.observation_compressions
            metrics["packet_truncations"] = context.packet_truncations
            metrics["max_input_token_estimate"] = context.max_input_tokens
            metrics["input_budget"] = config.context_tokens - config.output_tokens
            metrics["conflict_count"] = len(conflicts or [])
            metrics["retrieved_documents"] = len(store.documents)
            result = {"text": text, "company": company, "route": route.name, "status": status,
                      "conflicts": conflicts or [], "sources": sources or []}
            path = trace.save(result, metrics)
            return Answer(trace_path=path, metrics=metrics, **result)

        trace.add("Memory", company=memory_company, resolution=resolution,
                  injected_into_model=bool(memory_company),
                  extraction="model_action.company" if not memory_company else "session_memory")

        def observe(tool, args, result, step): # 工具结果记录为observation
            entry = context.observe(tool, args, result, question)
            if result.metadata:
                entry["provider"] = result.metadata
            trace.add("Observation", step, **entry)
            if result.status != "ok":
                metrics["failed_observations"] += 1

        def can_retry_same_arguments(tool, args):  # 判断相同参数是否获准重试
            signature = (tool, json.dumps(args, sort_keys=True, ensure_ascii=False))
            executed = [a for a in attempts if a["signature"] == signature and a.get("executed")]
            return len(executed) == 1 and executed[-1].get("retry_same_arguments", False)

        def run_tool(tool, args, step, count_attempt=True):  # 运行工具并记录结果
            nonlocal recovery_requirement, coverage_snapshot
            signature = (tool, json.dumps(args, sort_keys=True, ensure_ascii=False))
            repeated = any(a["signature"] == signature for a in attempts)
            retry_allowed = can_retry_same_arguments(tool, args)
            duplicate = repeated and not retry_allowed # 确定这次调用是不是重复，并记录 Action
            trace.add("Action", step, tool=tool, arguments=args, blocked_duplicate=duplicate, transient_retry=retry_allowed)
            attempt = {"tool": tool, "arguments": args, "signature": signature, "executed": False}
            attempts.append(attempt)
            if count_attempt:
                metrics["tool_attempts"] += 1
            started = time.perf_counter()
            if duplicate:
                result = ToolResult("error", error="duplicate_action: change keywords and tool", retryable=True)
            elif remaining() <= 0:
                result = ToolResult("error", error="deadline_exceeded", retryable=False)
            else:
                metrics["tool_calls"] += 1
                tool_timeout = max(config.timeout_seconds, 60.0) if config.live_news and tool == "web_search" else config.timeout_seconds
                attempt["executed"] = True
                result = self.registry.call(tool, args, company, timeout=min(tool_timeout, remaining())) # 实际调用工具
            provider = result.metadata
            if provider.get("provider_calls"):  # 如果工具结果带有外部搜索服务的调用信息，记录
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
                              total_estimated_matches=provider_row.get("total_estimated_matches"),
                              citations=provider_row.get("citations", []),
                              answer_excerpt=provider_row.get("answer_excerpt"),
                              original_fetch_count=provider_row.get("original_fetch_count", 0),
                              extracted_fact_count=provider_row.get("extracted_fact_count", 0),
                              filtered_citations=provider_row.get("filtered_citations", 0),
                              fetched_sources=provider_row.get("fetched_sources", []),
                              fetch_errors=provider_row.get("fetch_errors", []))
            if result.documents: # 处理搜到的文档
                selected, ranking = self.reranker.rank(question, result.documents, company, as_of, config.top_k)
                # Keep ALL admissible retrieved evidence for verification BEFORE
                # top-k/context compression. Rejected entity/date evidence stays out.
                admitted = set(ranking.get("admitted_ids", [s["id"] for s in ranking["scores"]]))
                store.add([d for d in result.documents if d.id in admitted])
                ranked_ids[:] = list(dict.fromkeys(ranked_ids + [d.id for d in selected]))
                trace.add("Rerank", step, **ranking)
                result = ToolResult("ok", selected) if selected else ToolResult(
                    "empty", error="Data not found: all retrieved results failed entity/date relevance checks", retryable=True)
            trace.add("ToolTiming", step, tool=tool, duration_ms=round((time.perf_counter() - started) * 1000, 3))
            attempt["retry_same_arguments"] = result.status == "error" and bool(result.metadata.get("retry_same_arguments"))
            attempt["status"] = result.status
            attempt["retryable"] = result.retryable
            observe(tool, args, result, step)
            if tool in {schema["name"] for schema in TOOL_SCHEMAS}:
                recovery_requirement = ({"tool": tool, "query": args.get("query", "")}
                                        if result.status != "ok" and result.retryable else None)
            if config.coverage_enabled:
                coverage_snapshot = planner.assess(question, company, store, attempts, route.name,
                                                   config.max_steps - step, remaining())
                trace.add("Coverage", step, **coverage_snapshot.to_dict())
            return result

        if route.name == "simple":  # 简单查询分支，查不到的时候，升级为 ReAct
            metrics["steps"] = 1
            trace.add("Thought", 1, summary="单一指标先走固定财报流程，无需模型调用", origin="router")
            result = run_tool("local_financials", {"company": company, "query": question[:300]}, 1)
            if result.status == "ok":
                claim_ids, risk_ids = store.deterministic_selection(question, simple=True)
            else:
                # Simple-path failure escalates to ReAct with the SAME observation.
                route.name = "react"
                trace.add("RouteEscalation", reason="fixed_flow_failed", route="react")

        if route.name == "react":    # ReAct 主循环
            finished = False
            decision = None
            for step in range(metrics["steps"] + 1, config.max_steps + 1):               # 更新step计数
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
                if isinstance(self.model, DemoModel):
                    base["entity_hints"] = self.corpus.companies
                if config.coverage_enabled and coverage_snapshot:
                    base["coverage"] = coverage_snapshot.to_dict()
                try:
                    packet = context.build(SYSTEM_PROMPT, base, store.catalog(ranked_ids, question))  # 会把基础信息、近期 Observation 和证据目录合成模型输入 packet
                    trace.add("ModelInput", step, packet=packet)
                    for observation in packet.get("observations", []):  # 统计失败 Observation 有多少次被纳入模型上下文
                        identity = id(observation)
                        if observation.get("status") != "ok" and identity not in reflected_observations:
                            metrics["reflection_events"] += 1
                            reflected_observations.add(identity)
                    metrics["model_calls"] += 1
                    raw = self.model.complete(SYSTEM_PROMPT, packet,
                                              timeout=min(config.timeout_seconds, remaining()), output_tokens=config.output_tokens) # 调用大模型，让它根据当前的 SYSTEM_PROMPT 和 packet 决定下一步行动
                    usage = getattr(self.model, "last_usage", {}) # 读取并累计这次模型调用的 token 用量
                    if isinstance(usage, dict) and all(isinstance(usage.get(name), int)
                                                       for name in ("prompt_tokens", "completion_tokens")):
                        metrics["provider_usage_calls"] += 1
                    for field, source in (("provider_prompt_tokens", "prompt_tokens"),
                                          ("provider_completion_tokens", "completion_tokens")):
                        if isinstance(usage, dict) and isinstance(usage.get(source), int):
                            metrics[field] = (metrics[field] or 0) + usage[source]
                    decision, parse_mode = parse_decision(raw)
                    metrics["parse_recoveries"] += int(parse_mode != "json" or parse_failed)
                    trace.add("Decision", step, parse_mode=parse_mode, decision={ # 事件记录完整的结构化选择：模型是要调用哪个工具、传什么参数，还是要结束回答。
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
                    # Error, not raw malformed/private model text, goes back in.
                    observe("model_parser", {}, ToolResult("error", error=str(exc) + "; output one valid decision JSON", retryable=True), step)
                    continue
                except Exception as exc:
                    code = str(exc) if isinstance(exc, TransportError) else type(exc).__name__
                    observe("model_backend", {}, ToolResult("error", error=code + "; retry model request", retryable=True), step)
                    continue
                trace.add("Thought", step, summary=decision.thought, origin="model_public_summary") # Thought 是模型输出里的文字摘要
                if decision.action: # 如果 decision.action 有值，程序会检查公司实体和工具是否可用，然后在[agent.py (line 366)]调用工具
                    extracted_company = decision.arguments.get("company", "").strip()
                    if company and extracted_company != company and store.documents:
                        trace.add("ActionRejected", step, tool=decision.action,
                                  arguments=decision.arguments, reason="entity_changed_within_turn")
                        observe("entity_validator", {}, ToolResult(
                            "error", error="entity_mismatch: evidence already exists for this company; do not mix entities within this answer",
                            retryable=True), step)
                        continue
                    if extracted_company != company:
                        trace.add("EntityCorrection", step, previous=company, company=extracted_company)
                        coverage_snapshot = None
                        recovery_requirement = None
                        pending_coverage_stop = False
                        company = extracted_company
                        self.memory.remember(company, session)
                        trace.add("EntityExtraction", step, company=company,
                                  source="model_action.company", remembered=True)
                    metrics["tool_attempts"] += 1
                available_tools = set(self.registry.available_tools(company))
                if decision.action and decision.action not in available_tools:  # 确认模型选的工具当前是否可用，避免调用没有注册或不适用于当前公司的工具。
                    trace.add("ActionRejected", step, tool=decision.action, arguments=decision.arguments,
                              reason="tool_unavailable_for_loaded_corpus")
                    observe("action_validator", {}, ToolResult("error", error=(
                        "tool_unavailable: " + decision.action +
                        " is not configured for this company/corpus; choose only a tool listed in ModelInput.tools."),
                        retryable=True), step)
                    continue
                if (decision.action and pending_coverage_stop and coverage_snapshot and
                        not can_retry_same_arguments(decision.action, decision.arguments)): # 模型这轮还想调用工具，前一轮工具失败后，Coverage 认为已进入停止搜索状态，并且有一份覆盖情况快照可供参考，模型这次选择的工具和参数不符合“允许重试一次”的条件
                    # Preserve coverage stopping, after the failure was observed.
                    # Entity correction and one transient retry are narrow exceptions.
                    trace.add("CoverageStop", step, decision=coverage_snapshot.decision,
                              reason="no_retryable_available_tool_can_address_missing_slots",
                              missing=coverage_snapshot.missing)
                    metrics["coverage_stops"] = metrics.get("coverage_stops", 0) + 1
                    # Coverage stopping ends the search, not the evidence already
                    # admitted. Select it once so a budget stop cannot masquerade
                    # as "no evidence" after a successful tool call.
                    claim_ids, risk_ids = store.deterministic_selection(question)
                    if not claim_ids and not risk_ids and (store.facts or store.risks):
                        claim_ids = [fact.id for _, fact in store.facts.values()][:30]
                        risk_ids = list(store.risks)[:30]
                    status = "partial" if (claim_ids or risk_ids) else "insufficient_evidence"
                    finished = True
                    break
                if decision.finish and decision.out_of_scope:
                    status = "out_of_scope"
                    return finish("FinLens 只处理公司基本面事实与多源核验，不提供股票预测或投资建议。可询问营收、利润、负债或披露的经营风险。")
                if decision.finish:  # 模型认为可以结束时，程序先做证据校验和完整性检查；通过后才真正结束 ReAct 循环。
                    claim_ids, risk_ids, invalid = store.validate_ids(decision.claim_ids, decision.risk_ids, packet["evidence"])  # 校验模型提交的证据 ID，模型只能引用当前 packet["evidence"] 里出现过、且证据库认可的 ID
                    if invalid:
                        metrics["invalid_claims"] += len(invalid)
                        observe("verifier", {}, ToolResult("error", error="unseen_or_unknown_evidence_ids: " + ",".join(invalid)[:500], retryable=True), step)
                        continue # 发现无效 ID，程序把错误作为 verifier Observation 放回上下文，然后 continue，让模型再做一次决策
                    model_claim_ids, model_risk_ids = list(claim_ids), list(risk_ids)
                    if not claim_ids and not risk_ids:
                        # The model gave no selectable evidence (for example, it
                        # only emitted a finish decision). Keep the turn useful by
                        # deterministically selecting facts relevant to the question,
                        # and record that this was a fallback rather than a model choice.
                        claim_ids, risk_ids = store.deterministic_selection(question)
                        trace.add("EvidenceSelectionFallback", step,
                                  model_claim_ids=model_claim_ids, model_risk_ids=model_risk_ids,
                                  claim_ids=claim_ids, risk_ids=risk_ids)
                    if config.coverage_enabled: # 评估问题要求的数据和风险是否被证据覆盖
                        coverage_snapshot = planner.assess(question, company, store, attempts, route.name,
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
                    else: # 没有启用 Coverage 时，改为检查必要工具是否都用过
                        required = {"web_search"} if config.live_news else {"local_financials", "news_search"}
                        if "研报" in question and not config.live_news:
                            required.add("report_search")
                        missing = required - {a["tool"] for a in attempts}
                        if missing:
                            observe("verifier", {}, ToolResult("error", error="missing_required_tools: " + ",".join(sorted(missing)), retryable=True), step)
                            continue
                    finished = True
                    break
                if recovery_requirement:
                    same_tool = decision.action == recovery_requirement["tool"]
                    same_query = " ".join(decision.arguments["query"].split()).casefold() == " ".join(recovery_requirement["query"].split()).casefold()
                    # Retrying the same channel with changed keywords is valid;
                    # the duplicate-signature guard already blocks exact repeats.
                    if same_tool and same_query and not can_retry_same_arguments(decision.action, decision.arguments):
                        trace.add("ActionRejected", step, tool=decision.action, arguments=decision.arguments,
                                  reason="reflection_requires_new_query_or_tool")
                        observe("action_validator", {}, ToolResult("error", error=(
                            "reflection_requires_new_query_or_tool: previous " + recovery_requirement["tool"] +
                            " query failed; change the query or choose another available tool. No tool was executed."), retryable=True), step)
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
                    if not company:
                        fallback_entity, fallback_resolution = self.memory.resolve_for_simulator(question, session)
                        if fallback_entity:
                            company = fallback_entity
                            self.memory.remember(company, session)
                            trace.add("EntityExtractionFallback", step, company=company,
                                      source="local_alias_after_model_failure", reason=fallback_resolution)
                    # If model failed before any evidence, use one bounded safe tool.
                    if not attempts and company and remaining() > 0:
                        fallback_tool = "web_search" if config.live_news else "local_financials"
                        summary = "模型不可用，降级为有界网页搜索" if config.live_news else "模型不可用，降级为已授权公司的固定财报检索"
                        query = (company + " 最新财报 营收 净利润 负债 现金流 风险" if config.live_news
                                 else company + " 营收 净利润 负债")
                        trace.add("Thought", step, summary=summary, origin="fallback")
                        run_tool(fallback_tool, {"company": company, "query": query}, step)
                    elif not company:
                        warnings.append("模型未能从问题中解析唯一公司实体，未执行工具调用。")
                warnings.append("循环终止原因：%s；结果仅覆盖已取得的证据。" % status)
                claim_ids, risk_ids = store.deterministic_selection(question)
            if not config.live_news and not any(d.source == "local" for d in store.documents.values()):
                warnings.append("未取得有效本地财报，盈利基准尚未完成一手资料核验。")
                if status == "ok":
                    status = "partial"
        if (not claim_ids and not risk_ids and status in ("ok", "partial")
                and not (store.facts or store.risks)):
            status = "insufficient_evidence"
        text, conflicts, sources, invalid = store.render(company, question, claim_ids, risk_ids, warnings, as_of)
        trace.add("Verification", conflicts=conflicts, accepted_claim_ids=claim_ids,
                  accepted_risk_ids=risk_ids, rejected=invalid, sources=sources)
        return finish(text, conflicts, sources)
