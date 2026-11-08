import hashlib
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from .retrieval import tokenize
from .router import requested_metrics, requested_period
from .schema import Document, ToolResult
from .transport import TransportError, is_transient_error
from .transport import post_json
from .ingest import fetch_search_citation, _validate_public_https


def _citation_priority(citation):
    """Prefer original filings over navigational pages when fetch slots are scarce."""
    url = str(citation.get("url", "")).casefold()
    title = str(citation.get("title", "")).casefold()
    path = url.split("?", 1)[0]
    is_pdf = path.endswith(".pdf")
    official_host = any(host in url for host in (
        "sse.com.cn", "szse.cn", "cninfo.com.cn", "csrc.gov.cn", "cnstock.com", "zqrb.cn"))
    report_title = any(word in title for word in (
        "年度报告", "半年度报告", "季度报告", "年报", "中报", "季报", "annual report"))
    navigation = any(word in url for word in (
        "data.eastmoney.com", "q.stock.sohu.com", "stock.sohu.com", "/notice/", "announcement/index"))
    return (0 if is_pdf else 1, 0 if official_host else 1,
            0 if report_title else 1, 1 if navigation else 0)



TOOL_NAMES = ("local_search", "web_search")
LOCAL_CHANNELS = ("local", "news", "report")


class NoRelevantSearchResults(Exception):
    pass


TOOL_SCHEMAS = [
    {"name": "local_search",
     "description": "检索本地披露切片（财报/公告/新闻/研报渠道）。sources 可选逗号分隔：local,news,report；缺省查全部本地渠道。"},
    {"name": "web_search",
     "description": "联网检索公司官方财报/公告、新闻和研报，抓取原文并抽取可定位的指标与风险。"},
]
for _schema in TOOL_SCHEMAS:
    _schema["arguments"] = {"company": "从用户问题提取的公司全名；允许本地语料之外的公司",
                            "query": "不超过300字符的检索关键词"}
TOOL_SCHEMAS[0]["arguments"]["sources"] = "可选，逗号分隔的本地渠道：local,news,report"


class Corpus:
    def __init__(self, path):
        path = Path(path)
        if path.stat().st_size > 10_000_000:
            raise ValueError("corpus exceeds 10 MB ingestion limit")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.companies = data["companies"]
        if not isinstance(self.companies, dict) or not self.companies:
            raise ValueError("companies must be a nonempty mapping")
        for name, aliases in self.companies.items():
            if not isinstance(name, str) or not isinstance(aliases, list) or not all(isinstance(a, str) and a for a in aliases):
                raise ValueError("invalid company aliases")
        self.as_of = data["as_of"]
        date.fromisoformat(self.as_of)
        self.documents = [Document.from_dict(row) for row in data["documents"]]
        ids, fact_ids = set(), set()
        for doc in self.documents:
            if doc.id in ids or doc.company not in self.companies:
                raise ValueError("duplicate document id or unknown entity")
            ids.add(doc.id)
            if len(doc.text) > 200000 or len(doc.facts) > 30 or len(doc.risks) > 10:
                raise ValueError("document ingestion budget exceeded")
            if any(not isinstance(risk, str) or len(risk) > 500 for risk in doc.risks):
                raise ValueError("risk excerpt limit exceeded")
            for fact in doc.facts:
                if fact.id in fact_ids:
                    raise ValueError("fact IDs must be globally unique")
                fact_ids.add(fact.id)


class ToolRegistry:
    def __init__(self, corpus, sources=("local", "web"), faults=None, retrieval_mode="bm25"):
        self.corpus = corpus
        self.sources = tuple(sources)
        self.retrieval_mode = retrieval_mode
        # Explicit test-only dependency injection, never inferred from user text.
        self.faults = {name: list(values) for name, values in (faults or {}).items()}

    @property
    def local_enabled(self):
        return "local" in self.sources

    @property
    def web_enabled(self):
        return "web" in self.sources

    def available_tools(self, company):
        """Tools backed by a configured source/index (even if this entity has no hits)."""
        available = []
        if self.local_enabled:
            available.append("local_search")
        if self.web_enabled:
            available.append("web_search")
        return available

    def call(self, name, arguments, resolved_company, timeout=15):
        if name not in TOOL_NAMES:
            return ToolResult("error", error="unknown_tool: choose a tool from the allowlist", retryable=True)
        if name == "web_search" and not self.web_enabled:
            return ToolResult("error", error="web_search_disabled: this run has sources=('local',)",
                              retryable=False)
        if name == "local_search" and not self.local_enabled:
            return ToolResult("error", error="local_search_disabled: this run has sources=('web',)",
                              retryable=False)
        if set(arguments) - {"company", "query", "sources"} or {"company", "query"} - set(arguments) \
                or any(not isinstance(v, str) for v in arguments.values()):
            return ToolResult("error", error="invalid_arguments: company and query strings required (sources optional)", retryable=True)
        company, query = arguments["company"], arguments["query"]
        channels = LOCAL_CHANNELS
        if "sources" in arguments:
            requested = tuple(ch.strip() for ch in arguments["sources"].split(",") if ch.strip())
            if not requested or any(ch not in LOCAL_CHANNELS for ch in requested):
                return ToolResult("error", error="invalid_sources: choose from local,news,report", retryable=True)
            channels = requested
        if company != resolved_company:
            return ToolResult("error", error="entity_mismatch: company must match the user query or injected session memory", retryable=True)
        if not query.strip() or len(query) > 300:
            return ToolResult("error", error="invalid_query_length", retryable=True)
        try:
            if self.faults.get(name):
                fault = self.faults[name].pop(0)
                if fault == "empty":
                    return ToolResult("empty", error="Data not found: search completed but returned no matching documents; change keywords or source", retryable=True)
                if fault == "error":
                    raise TimeoutError("injected timeout")
            metadata = {}
            if name == "web_search" and self.web_enabled:
                provider = os.environ.get("FINLENS_SEARCH_PROVIDER", "ensemble").strip().casefold()
                providers = {"bocha": self._bocha_web, "doubao": self._doubao_web,
                             "anysearch": self._anysearch_web}
                if provider == "ensemble":
                    docs, metadata = self._ensemble_web(company, query, timeout, providers)
                elif provider in providers:
                    docs, metadata = providers[provider](company, query, timeout)
                else:
                    return ToolResult("error", error="invalid_search_provider: choose ensemble, bocha, doubao, or anysearch",
                                      retryable=False)
            else:
                # Merged local channels: one call, provenance preserved per document.
                cleaned = query
                for alias in [company] + self.corpus.companies.get(company, []):
                    cleaned = cleaned.replace(alias, "")
                terms = set(tokenize(cleaned))
                candidates = [d for d in self.corpus.documents
                              if d.company == company and d.source in channels]
                if not candidates:
                    if company not in self.corpus.companies:
                        # Expose database keys as observation data. The model, not
                        # a substring/alias heuristic, decides whether an issuer matches.
                        names = sorted({d.company for d in self.corpus.documents
                                        if d.source in channels})
                        if names:
                            return ToolResult("empty", error=(
                                "Data not found: company key '%s' is not in this corpus. "
                                "Available company keys (up to 20): %s. "
                                "A legal name may differ from its stored short name. If a listed key refers to the same issuer, "
                                "retry with that exact key; do not substitute an unrelated company."
                                % (company, json.dumps(names[:20], ensure_ascii=False))), retryable=True)
                    return ToolResult("empty", error="Data not found: no %s records for company '%s' in this corpus" % ("/".join(channels), company), retryable=False)
                if self.retrieval_mode == "hybrid":
                    # HybridReranker must see the full source pool so semantic
                    # neighbors omitted by lexical prefilter remain reachable.
                    docs = candidates
                    return ToolResult("ok", documents=docs)
                wanted, period = set(requested_metrics(query)), requested_period(query)
                # Structured table pages must survive the candidate cap even
                # when lexical overlap is weak (e.g. "盈利" vs "归母净利润").
                priority = [d for d in candidates if any(
                    (not wanted or f.metric in wanted) and (not period or f.period == period)
                    for f in d.facts) or d.risks]
                lexical = [(len(terms & set(tokenize(d.title + " " + d.text))), d) for d in candidates]
                lexical = [(score, d) for score, d in lexical if not terms or score > 0]
                lexical.sort(key=lambda item: (-item[0], -int(item[1].published_at.replace("-", "")), item[1].id))
                docs = list({d.id: d for d in priority + [d for _, d in lexical[:24]]}.values())[:24]
            if not docs:
                if metadata.get("retry_same_arguments"):
                    return ToolResult("error", error="search_transport_error: temporary provider failure; original arguments may be retried once",
                                      retryable=True, metadata=metadata)
                return ToolResult("empty", error=(metadata.get("error") or
                    "Data not found: search completed but returned no matching documents; change keywords or source"),
                    retryable=True, metadata=metadata)
            return ToolResult("ok", documents=docs, metadata=metadata)
        except Exception as exc:
            # Keep public errors useful without exposing keys, request URLs or bodies.
            if isinstance(exc, NoRelevantSearchResults):
                provider_name = os.environ.get("FINLENS_SEARCH_PROVIDER", "ensemble")
                return ToolResult("empty", error="Data not found: web search returned no issuer-matched links; revise keywords or source",
                                  retryable=True, metadata={"provider": provider_name, "provider_calls": 1,
                                                            "search_count": 1, "error": str(exc), "status": "empty"})
            if isinstance(exc, TransportError):
                return ToolResult("error", error="search_transport_error: request failed (%s); changing keywords may not fix a service or network failure" % str(exc),
                                  retryable=True, metadata={"provider": os.environ.get("FINLENS_SEARCH_PROVIDER", "ensemble"), "provider_calls": 1,
                                                            "search_count": 0, "error": str(exc), "retry_same_arguments": is_transient_error(exc)})
            return ToolResult("error", error="tool_error: %s; retry with another available source" % type(exc).__name__, retryable=True,
                              metadata={"retry_same_arguments": is_transient_error(exc)})

    def _bocha_web(self, company, query, timeout):
        """Search with Bocha Web Search API, then fetch cited original pages."""
        api_key = os.environ.get("FINLENS_SEARCH_KEY", "")
        if not api_key:
            raise TransportError("bocha_search_requires_search_key_on_final_credentials_line")
        payload = {"query": (company + " " + query)[:300], "freshness": "noLimit",
                   "summary": True, "count": 8}
        response = post_json("https://api.bochaai.com/v1/web-search", payload, api_key,
                             timeout=max(1, min(float(timeout), 60)))
        api_code = response.get("code")
        if api_code is not None and str(api_code) not in ("200", "0"):
            raise TransportError("bocha_api_status_%s" % str(api_code)[:20])
        data = response.get("data") if isinstance(response.get("data"), dict) else response
        pages = data.get("webPages") or {}
        values = pages.get("value") or [] if isinstance(pages, dict) else []
        citations, filtered_citations = [], 0
        aliases = [company] + self.corpus.companies.get(company, [])
        for result in values:
            if not isinstance(result, dict):
                continue
            url, title = result.get("url", ""), result.get("name", "网页来源")
            parsed = urlparse(url)
            if parsed.scheme == "http":
                url = urlunparse(parsed._replace(scheme="https"))
            if urlparse(url).scheme != "https" or not urlparse(url).hostname:
                continue
            searchable = (str(title) + " " + url + " " + str(result.get("snippet", ""))).casefold()
            if not any(alias.casefold() in searchable for alias in aliases):
                filtered_citations += 1
                continue
            try:
                _validate_public_https(url)
            except ValueError:
                filtered_citations += 1
                continue
            if url not in {item["url"] for item in citations}:
                citations.append({"title": str(title)[:300], "url": url,
                                  "snippet": str(result.get("summary") or result.get("snippet") or "")[:1200],
                                  "published_at": result.get("datePublished")})
        if not citations:
            raise NoRelevantSearchResults("no_relevant_public_citations")
        retrieved_at = datetime.now(timezone.utc).date().isoformat()
        documents, fetched, fetch_errors = [], [], []
        for item in sorted(citations, key=_citation_priority)[:3]:
            try:
                doc, fetch_info = fetch_search_citation(item, company, retrieved_at,
                                                        snapshot_dir=Path("runs/web_snapshots"))
                # Keep the search-provider citation title when the page has no useful title.
                documents.append(doc)
                fetched.append({"document_id": doc.id, "url": doc.locator, **fetch_info})
            except Exception as exc:
                # Search leads remain visible, but can never be mistaken for fetched evidence.
                identity = hashlib.sha256(item["url"].encode()).hexdigest()[:16]
                documents.append(Document(
                    id="bocha-" + identity, company=company, source="news", title=item["title"],
                    text=("博查联网搜索候选链接；原文抓取失败，标题与链接仅作为待核验线索。\n" +
                          item["title"] + "\n" + item["snippet"] + "\n" + item["url"]),
                    published_at=retrieved_at, locator=item["url"], synthetic=False,
                    facts=[], risks=[], source_kind="search_lead", origin="web",
                    pending=[{"metric": "financial_claims", "reason": "original_fetch_failed:" + type(exc).__name__,
                              "locator": item["url"]}]))
                fetch_errors.append({"url": item["url"], "error": type(exc).__name__})
        return documents, {"provider": "bocha", "provider_calls": 1,
                           "search_count": 1,
                           "total_estimated_matches": pages.get("totalEstimatedMatches"),
                           "citations": citations,
                           "filtered_citations": filtered_citations,
                           "original_fetch_count": len(fetched), "extracted_fact_count": sum(x["extracted_facts"] for x in fetched),
                           "fetched_sources": fetched, "fetch_errors": fetch_errors}

    def _doubao_web(self, company, query, timeout):
        """Use Ark's Chat Search Custom and fetch its cited source pages."""
        api_key = os.environ.get("FINLENS_API_KEY", "")
        base = os.environ.get("FINLENS_API_BASE", "").rstrip("/")
        if not api_key or not base:
            raise TransportError("doubao_search_requires_ark_credentials")
        if base.endswith("/chat/completions"):
            base = base[:-len("/chat/completions")]
        if base.endswith("/api/plan"):
            base += "/v3"
        model = os.environ.get("FINLENS_SEARCH_MODEL", "doubao-seed-2-1-pro-260915")
        prompt = ("请搜索并返回与以下上市公司问题相关的公开来源，优先交易所、巨潮资讯和公司官网报告原文。"
                  "列出可点击链接和简短摘要，不要猜测链接。公司：%s。问题：%s。" % (company, query))[:1500]
        response = post_json(base + "/chat/completions", {
            "model": model, "temperature": 0, "max_completion_tokens": 1200,
            "messages": [{"role": "user", "content": prompt}],
            "web_search_options": {},
        }, api_key, timeout=max(1, min(float(timeout), 60)))
        choices = response.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise TransportError("doubao_response_schema_error")
        message = choices[0].get("message") or {}
        answer = str(message.get("content") or "")
        usage = response.get("usage") or {}
        provider_searches = (usage.get("tool_usage") or {}).get("web_search", 0)
        citations, filtered = [], 0
        aliases = [company] + self.corpus.companies.get(company, [])
        for annotation in message.get("annotations") or []:
            if not isinstance(annotation, dict) or annotation.get("type") != "url_citation":
                continue
            item = annotation.get("url_citation") or {}
            url, title = item.get("url", ""), item.get("title", "网页来源")
            parsed = urlparse(url)
            if parsed.scheme == "http":
                url = urlunparse(parsed._replace(scheme="https"))
            if urlparse(url).scheme != "https" or not urlparse(url).hostname:
                continue
            if not any(alias.casefold() in (str(title) + " " + url).casefold() for alias in aliases):
                filtered += 1
                continue
            try:
                _validate_public_https(url)
            except ValueError:
                filtered += 1
                continue
            if url not in {row["url"] for row in citations}:
                citations.append({"title": str(title)[:300], "url": url})
        if not citations:
            raise NoRelevantSearchResults("doubao_returned_no_relevant_citations")
        docs, fetched, errors = self._fetch_citations("doubao", citations, company)
        return docs, {"provider": "doubao", "provider_calls": 1,
                      "search_count": provider_searches if isinstance(provider_searches, int) and provider_searches > 0 else 1,
                      "search_model": model, "answer_excerpt": answer[:1400], "citations": citations,
                      "filtered_citations": filtered, "original_fetch_count": len(fetched),
                      "extracted_fact_count": sum(x["extracted_facts"] for x in fetched),
                      "fetched_sources": fetched, "fetch_errors": errors,
                      "provider_prompt_tokens": usage.get("prompt_tokens"),
                      "provider_completion_tokens": usage.get("completion_tokens")}

    def _anysearch_web(self, company, query, timeout):
        """Use the finance vertical when ticker metadata exists, general search otherwise."""
        aliases = [company] + self.corpus.companies.get(company, [])
        code = next((re.search(r"\b\d{6}\b", alias).group(0) for alias in aliases
                     if re.search(r"\b\d{6}\b", alias)), None)
        payload = {"query": (company + " " + query + " 官方财报 公告")[:300],
                   "zone": "cn", "language": "zh-CN", "max_results": 8, "format": "json"}
        search_mode = "general"
        if code:
            suffix = "SH" if code.startswith(("6", "9")) else "SZ"
            payload.update({"tag": "finance.news",
                            "params": {"type": "announcement", "cn_code": code + "." + suffix}})
            search_mode = "finance_announcement_vertical"
        response = post_json("https://api.anysearch.com/v1/search", payload,
                             os.environ.get("ANYSEARCH_API_KEY", ""), timeout=max(1, min(float(timeout), 60)))
        if str(response.get("code")) not in ("0", "200"):
            # Never print AnySearch error messages: quota responses may include credentials.
            raise TransportError("anysearch_api_status_%s" % str(response.get("code", "unknown"))[:20])
        data = response.get("data") or {}
        rows = data.get("results") or []
        citations, filtered = [], 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            url, title = row.get("url", ""), row.get("title", "网页来源")
            parsed = urlparse(url)
            if parsed.scheme == "http":
                url = urlunparse(parsed._replace(scheme="https"))
            if urlparse(url).scheme != "https" or not urlparse(url).hostname:
                continue
            snippet = str(row.get("content") or row.get("snippet") or "")
            searchable = (str(title) + " " + url + " " + snippet).casefold()
            if not any(alias.casefold() in searchable for alias in aliases):
                filtered += 1
                continue
            try:
                _validate_public_https(url)
            except ValueError:
                filtered += 1
                continue
            if url not in {item["url"] for item in citations}:
                citations.append({"title": str(title)[:300], "url": url, "snippet": snippet[:1400]})
        if not citations:
            raise NoRelevantSearchResults("anysearch_returned_no_relevant_citations")
        docs, fetched, errors = self._fetch_citations("anysearch", citations, company)
        return docs, {"provider": "anysearch", "provider_calls": 1, "search_count": 1,
                      "search_mode": search_mode,
                      "request_id": response.get("request_id"), "total_results": (data.get("metadata") or {}).get("total_results"),
                      "citations": citations, "filtered_citations": filtered,
                      "original_fetch_count": len(fetched),
                      "extracted_fact_count": sum(x["extracted_facts"] for x in fetched),
                      "fetched_sources": fetched, "fetch_errors": errors}

    def _fetch_citations(self, provider, citations, company):
        retrieved_at = datetime.now(timezone.utc).date().isoformat()
        documents, fetched, errors = [], [], []
        for item in sorted(citations, key=_citation_priority)[:3]:
            try:
                doc, fetch_info = fetch_search_citation(item, company, retrieved_at,
                                                        snapshot_dir=Path("runs/web_snapshots"))
                documents.append(doc)
                fetched.append({"document_id": doc.id, "url": doc.locator,
                                "provider": provider, **fetch_info})
            except Exception as exc:
                identity = hashlib.sha256(item["url"].encode()).hexdigest()[:16]
                documents.append(Document(
                    id=provider + "-" + identity, company=company, source="news", title=item["title"],
                    text=(provider + " 搜索候选链接；原文抓取失败，结果只能作为待核验线索。\n" +
                          item["title"] + "\n" + str(item.get("snippet", ""))[:1200] + "\n" + item["url"]),
                    published_at=retrieved_at, locator=item["url"], synthetic=False,
                    source_kind="search_lead", origin="web", pending=[{"metric": "financial_claims",
                    "reason": "original_fetch_failed:" + type(exc).__name__, "locator": item["url"]}]))
                errors.append({"url": item["url"], "error": type(exc).__name__})
        return documents, fetched, errors

    def _ensemble_web(self, company, query, timeout, providers):
        """Query all configured engines once in parallel, then combine their evidence."""
        output = {}
        with ThreadPoolExecutor(max_workers=3) as pool:
            future_map = {pool.submit(method, company, query, timeout): name for name, method in providers.items()}
            for future in as_completed(future_map):
                name = future_map[future]
                try:
                    docs, metadata = future.result()
                    output[name] = (docs, metadata)
                except NoRelevantSearchResults as exc:
                    output[name] = ([], {"provider": name, "provider_calls": 1, "search_count": 1,
                                         "status": "empty", "error": str(exc), "citations": [],
                                         "original_fetch_count": 0, "extracted_fact_count": 0,
                                         "fetched_sources": [], "fetch_errors": []})
                except Exception as exc:
                    error = str(exc) if isinstance(exc, TransportError) else type(exc).__name__
                    output[name] = ([], {"provider": name, "provider_calls": 1, "search_count": 0,
                                         "error": error, "retry_same_arguments": is_transient_error(exc), "citations": [], "original_fetch_count": 0,
                                         "extracted_fact_count": 0, "fetched_sources": [], "fetch_errors": []})
        docs, details, citations, fetched, errors = [], [], [], [], []
        for name in providers:
            provider_docs, metadata = output.get(name, ([], {"provider": name, "provider_calls": 1,
                "search_count": 0, "error": "provider_result_missing", "citations": []}))
            metadata = dict(metadata)
            metadata["status"] = metadata.get("status") or ("ok" if provider_docs else "error")
            details.append(metadata)
            for citation in metadata.get("citations", []):
                citations.append({"provider": name, **citation})
            fetched.extend(metadata.get("fetched_sources", []))
            errors.extend([{**row, "provider": name} for row in metadata.get("fetch_errors", [])])
            docs.extend(provider_docs)
        successful = [row for row in details if row.get("status") == "ok"]
        meta = {"provider": "ensemble", "provider_calls": len(providers),
                "search_count": sum(int(row.get("search_count", 0) or 0) for row in details),
                "provider_results": details, "citations": citations,
                "original_fetch_count": len(fetched),
                "extracted_fact_count": sum(int(row.get("extracted_fact_count", 0) or 0) for row in details),
                "fetched_sources": fetched, "fetch_errors": errors,
                "retry_same_arguments": not docs and any(row.get("retry_same_arguments") for row in details)}
        return docs, meta


