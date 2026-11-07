"""Parallel evidence gathering across configured source channels.

One product pipeline: the system gathers local snapshots and live web evidence
at the same time, labels every document with its origin, and lets the ReAct loop
spend its budget on gap-filling rather than on deciding which channel to try
first. Channel failures are per-channel data, never a global abort.
"""
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field


LOCAL_TOOLS = {"local_financials": "local", "news_search": "news", "report_search": "report"}


@dataclass
class ChannelResult:
    name: str
    status: str
    documents: list = field(default_factory=list)
    error: str = ""
    elapsed_ms: float = 0.0
    detail: dict = field(default_factory=dict)

    def to_dict(self):
        return {"channel": self.name, "status": self.status,
                "documents": len(self.documents), "error": self.error,
                "elapsed_ms": self.elapsed_ms, **self.detail}


@dataclass
class GatherResult:
    documents: list
    channels: list
    status: str
    error: str = ""
    elapsed_ms: float = 0.0

    def summary(self):
        return {"status": self.status, "documents": len(self.documents),
                "elapsed_ms": self.elapsed_ms, "channels": [c.to_dict() for c in self.channels]}


class EvidenceBroker:
    def __init__(self, registry, sources=("local", "web"),
                 web_timeout=45.0, deadline=90.0, local_timeout=15.0):
        self.registry = registry
        self.sources = tuple(sources)
        self.web_timeout = web_timeout
        self.deadline = deadline
        self.local_timeout = local_timeout

    def gather(self, company, query):
        started = time.perf_counter()
        tasks = []
        if "local" in self.sources:
            tasks.append(self._local)
        if "web" in self.sources:
            tasks.append(self._web)
        if not tasks:
            return GatherResult([], [], "empty", "no sources enabled",
                                round((time.perf_counter() - started) * 1000, 3))

        channels = []
        with ThreadPoolExecutor(max_workers=max(1, len(tasks))) as pool:
            futures = {pool.submit(task, company, query): task for task in tasks}
            for future in as_completed(futures):
                try:
                    channels.append(future.result())
                except Exception as exc:
                    name = "local" if futures[future] == self._local else "web"
                    channels.append(ChannelResult(name, "error", error=type(exc).__name__))
        # Keep a stable order for trace readability: local then web.
        channels.sort(key=lambda item: 0 if item.name == "local" else 1)

        documents, seen = [], set()
        for channel in channels:
            for doc in channel.documents:
                if doc.id not in seen:
                    seen.add(doc.id)
                    documents.append(doc)
        errors = [c.error for c in channels if c.error]
        if documents and errors:
            status = "partial"
        elif documents:
            status = "ok"
        elif errors:
            status = "error"
        else:
            status = "empty"
        return GatherResult(documents, channels, status, "; ".join(errors),
                            round((time.perf_counter() - started) * 1000, 3))

    def _local(self, company, query):
        started = time.perf_counter()
        tools = [name for name in self.registry.available_tools(company)
                 if name in LOCAL_TOOLS]
        documents, errors, details = [], [], []
        for tool in tools:
            result = self.registry.call(tool, {"company": company, "query": query[:300]},
                                        company, timeout=self.local_timeout)
            if result.documents:
                documents.extend(result.documents)
            if result.error:
                errors.append(result.error)
            details.append({"tool": tool, "status": result.status,
                            "documents": len(result.documents), "error": result.error})
        status = "ok" if documents else ("error" if errors and not documents else "empty")
        return ChannelResult("local", status, documents, "; ".join(errors),
                             round((time.perf_counter() - started) * 1000, 3),
                             {"tools": details})

    def _web(self, company, query):
        started = time.perf_counter()
        result = self.registry.call("web_search",
                                    {"company": company, "query": query[:300]},
                                    company, timeout=self.web_timeout)
        return ChannelResult("web", result.status, result.documents, result.error or "",
                             round((time.perf_counter() - started) * 1000, 3),
                             {"provider_calls": result.metadata.get("provider_calls", 0),
                              "provider": result.metadata.get("provider")})
