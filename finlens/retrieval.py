"""Lexical baseline and optional local Chroma + SentenceTransformer hybrid RAG."""
import hashlib
import math
import re
from collections import Counter
from datetime import date
from pathlib import Path
from typing import List

from .router import requested_metrics, requested_period, requested_risk_topics
from .schema import Document


DEFAULT_BGE_REVISION = "7999e1d3359715c523056ef9478215996d62a620"


def tokenize(text):
    words = re.findall(r"[a-z0-9_]+", text.lower())
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        words.extend(run)
        words.extend(run[i:i + 2] for i in range(len(run) - 1))
    return words


class Reranker:
    def rank(self, query, documents, company, as_of, top_k=5):
        cutoff = date.fromisoformat(as_of)
        candidates, rejected, seen = [], [], set()
        for doc in documents:
            reason = None
            fingerprint = (doc.company, doc.source, doc.locator, doc.text)
            if doc.company != company:
                reason = "entity_mismatch"
            elif date.fromisoformat(doc.published_at) > cutoff:
                reason = "future_document"
            elif not doc.text.strip():
                reason = "empty_text"
            elif fingerprint in seen:
                reason = "duplicate"
            if reason:
                rejected.append({"id": doc.id, "reason": reason})
            else:
                seen.add(fingerprint)
                candidates.append(doc)
        if not candidates:
            return [], {"scores": [], "rejected": rejected, "candidate_count": 0}
        bags = [Counter(tokenize(d.title + " " + d.text)) for d in candidates]  # 计算 BM25 风格分数
        avg_length = sum(sum(b.values()) for b in bags) / len(bags)
        terms = set(tokenize(query))
        scored = []
        for doc, bag in zip(candidates, bags):
            score = 0.0
            for term in terms:
                df = sum(term in b for b in bags)
                idf = math.log(1 + (len(bags) - df + .5) / (df + .5))
                tf = bag[term]
                norm = tf + 1.5 * (1 - .75 + .75 * sum(bag.values()) / max(avg_length, 1))
                score += idf * tf * 2.5 / max(norm, 1e-9)
            age = (cutoff - date.fromisoformat(doc.published_at)).days
            score += {"local": .35, "news": .1, "report": .15}[doc.source]
            score += .15 / (1 + age / 30)
            scored.append((score, doc))
        scored.sort(key=lambda pair: (-pair[0], pair[1].id))
        # Reserve structured facts and requested risk disclosures before filling
        # by source diversity and lexical relevance. Otherwise a short top-k can
        # expose narrative pages while hiding the table the model must cite.
        selected, sources, selection_reasons = [], set(), {}
        wanted, period = requested_metrics(query), requested_period(query) # 找出问题要求的指标、期间
        metric_period_docs = {}
        for metric in wanted:  # 保留包含所需数字的文档
            matches = [doc for _, doc in scored if any(
                fact.metric == metric and (not period or fact.period == period)
                for fact in doc.facts)]
            by_period = {}
            for doc in matches:
                matching_periods = {fact.period for fact in doc.facts
                                    if fact.metric == metric and (not period or fact.period == period)}
                for fact_period in matching_periods:
                    previous = by_period.get(fact_period)
                    if previous is None or doc.published_at > previous.published_at:  # 发布时间最新的那篇文档
                        by_period[fact_period] = doc
            ordered = sorted(by_period.items(), key=lambda item: item[0], reverse=True)
            metric_period_docs[metric] = [doc for _, doc in ordered]
            if matches and len(selected) < top_k:  
                chosen = metric_period_docs[metric][0]
                if chosen not in selected:
                    selected.append(chosen)
                    sources.add(chosen.source)
                    selection_reasons[chosen.id] = "structured_fact:" + metric
        topics = requested_risk_topics(query)
        if "风险" in query and len(selected) < top_k: # 如果问题要求风险，优先留一篇包含相应风险原文的文档
            risk_docs = [doc for _, doc in scored if doc.risks and
                         (not topics or any(topic in " ".join(doc.risks) for topic in topics))]
            risk = risk_docs[0] if risk_docs else next((doc for _, doc in scored if doc.risks), None)
            if risk is not None and risk not in selected:
                selected.append(risk)
                sources.add(risk.source)
                selection_reasons[risk.id] = "disclosed_risk"
        # If space remains, expose one earlier period for each requested metric
        # so the model can cite the same facts the coverage planner sees.
        for metric in wanted: # 除最新之外的前期文档依次加入（只要还有名额）
            for doc in metric_period_docs.get(metric, [])[1:]:
                if len(selected) >= top_k:
                    break
                if doc not in selected:
                    selected.append(doc)
                    selection_reasons[doc.id] = "prior_period_fact:" + metric
        # Give each retrieved source a slot before filling by relevance.
        for _, doc in scored:  # 把还没出现过的来源的文档各选一篇进来，补充来源多样性
            if doc.source not in sources and len(selected) < top_k:
                selected.append(doc)
                sources.add(doc.source)
                selection_reasons[doc.id] = "source_diversity"
        for _, doc in scored:
            if doc not in selected and len(selected) < top_k:
                selected.append(doc)
                selection_reasons[doc.id] = "bm25_score"
        return selected, {
            "scores": [{"id": d.id, "score": round(s, 5), "selected": d in selected,
                        "selection_reason": selection_reasons.get(d.id)} for s, d in scored],
            "rejected": rejected, "candidate_count": len(candidates),
        }


class VectorIndex:
    """Versioned local vector index; embeddings never leave this process.

    A collection name includes the corpus fingerprint and embedding-model ID, so
    edits cannot silently reuse stale vectors. Dependencies load only in hybrid
    mode; the lightweight BM25 path remains install-free.
    """

    def __init__(self, documents, path, model_name, embedder=None, client=None, batch_size=32):
        self.documents = list(documents)
        self.model_name = model_name
        self.model_revision = DEFAULT_BGE_REVISION if model_name == "BAAI/bge-small-zh-v1.5" else None
        self.path = Path(path)
        self.batch_size = batch_size
        if embedder is None:
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError:
                raise RuntimeError("hybrid retrieval requires sentence-transformers; install finlens-agent[rag]") from None
            model_cache = self.path.parent / "model-cache"
            model_cache.mkdir(parents=True, exist_ok=True)
            snapshot = (model_cache / "models--BAAI--bge-small-zh-v1.5" / "snapshots" /
                        DEFAULT_BGE_REVISION)
            cached = (self.model_revision is not None and (snapshot / "modules.json").is_file() and
                      (snapshot / "model.safetensors").is_file() and (snapshot / "tokenizer.json").is_file())
            embedder = SentenceTransformer(model_name, cache_folder=str(model_cache),
                                           revision=self.model_revision, local_files_only=cached)
        if client is None:
            try:
                import chromadb
                from chromadb.config import Settings
            except ImportError:
                raise RuntimeError("hybrid retrieval requires chromadb; install finlens-agent[rag]") from None
            self.path.mkdir(parents=True, exist_ok=True)
            client = chromadb.PersistentClient(path=str(self.path),
                                               settings=Settings(anonymized_telemetry=False))
        self.embedder = embedder
        digest = hashlib.sha256()
        digest.update(("hybrid-v2\0" + model_name + "\0" + (self.model_revision or "unversioned")).encode("utf-8"))
        for doc in sorted(self.documents, key=lambda item: item.id):
            for value in (doc.id, doc.company, doc.source, doc.published_at, doc.title, doc.text):
                digest.update(value.encode("utf-8"))
                digest.update(b"\0")
        self.fingerprint = digest.hexdigest()
        self.collection_name = "finlens_" + self.fingerprint[:24]
        self.collection = client.get_or_create_collection(
            name=self.collection_name,
            metadata={"fingerprint": self.fingerprint, "embedding_model": model_name,
                      "embedding_revision": self.model_revision or "unversioned", "schema": "hybrid-v2"})
        self._index_missing()

    @staticmethod
    def _vectors(values):
        return values.tolist() if hasattr(values, "tolist") else values

    def _index_missing(self):
        existing = set(self.collection.get()["ids"]) if self.collection.count() else set()
        missing = [doc for doc in self.documents if doc.id not in existing]
        for start in range(0, len(missing), self.batch_size):
            batch = missing[start:start + self.batch_size]
            # SentenceTransformer truncates at its own token window. Keep the
            # title and beginning of the chunk, while BM25 sees full text.
            texts = [doc.title + "\n" + doc.text[:1800] for doc in batch]
            vectors = self._vectors(self.embedder.encode(texts, normalize_embeddings=True))
            self.collection.upsert(
                ids=[doc.id for doc in batch], embeddings=vectors,
                metadatas=[{"company": doc.company, "source": doc.source,
                            "published_ordinal": date.fromisoformat(doc.published_at).toordinal()}
                           for doc in batch])

    def search(self, query, company, as_of, source=None, top_k=20):
        if not self.documents or not self.collection.count():
            return []
        filters = [{"company": company},
                   {"published_ordinal": {"$lte": date.fromisoformat(as_of).toordinal()}}]
        if source:
            filters.append({"source": source})
        query_text = ("为这个句子生成表示以用于检索相关文章：" + query
                      if self.model_name == "BAAI/bge-small-zh-v1.5" else query)
        vector = self._vectors(self.embedder.encode([query_text], normalize_embeddings=True))
        result = self.collection.query(
            query_embeddings=vector, n_results=min(top_k, self.collection.count()),
            where={"$and": filters}, include=["distances"])
        return list(zip(result["ids"][0], result["distances"][0]))


class HybridReranker:
    """BM25 and dense candidates, merged with rank fusion and source diversity."""

    def __init__(self, vector_index):
        self.vector_index = vector_index
        self.lexical = Reranker()

    def rank(self, query, documents, company, as_of, top_k=5):
        pool_size = max(20, top_k * 4)
        lexical, lexical_report = self.lexical.rank(query, documents, company, as_of, pool_size)
        admissible_ids = {row["id"] for row in lexical_report["scores"]}
        by_id = {doc.id: doc for doc in documents if doc.id in admissible_ids}
        if not by_id:
            return [], {**lexical_report, "mode": "hybrid", "admitted_ids": []}
        sources = {doc.source for doc in by_id.values()}
        source = next(iter(sources)) if len(sources) == 1 else None
        dense = [(doc_id, distance) for doc_id, distance in self.vector_index.search(
            query, company, as_of, source=source, top_k=pool_size) if doc_id in by_id]
        lexical_rank = {doc.id: i for i, doc in enumerate(lexical)}
        dense_rank = {doc_id: i for i, (doc_id, _) in enumerate(dense)}
        distance = dict(dense)
        candidate_ids = set(lexical_rank) | set(dense_rank)
        wanted, period = set(requested_metrics(query)), requested_period(query)
        # A short top-k context must retain a matching structured table and a
        # disclosed risk even when semantic/lexical rank favors narrative pages.
        # These are still drawn only from the entity/date-validated document pool.
        if wanted:
            candidate_ids.update(doc.id for doc in by_id.values() if any(
                fact.metric in wanted and (not period or fact.period == period)
                for fact in doc.facts))
        if "风险" in query:
            candidate_ids.update(doc.id for doc in by_id.values() if doc.risks)
        cutoff = date.fromisoformat(as_of)
        scores = []
        for doc_id in candidate_ids:
            doc = by_id[doc_id]
            # Rank fusion avoids comparing uncalibrated BM25 and vector distances.
            score = (0.55 / (1 + lexical_rank[doc_id]) if doc_id in lexical_rank else 0) + \
                    (0.45 / (1 + dense_rank[doc_id]) if doc_id in dense_rank else 0)
            score += {"local": .015, "report": .01, "news": .005}[doc.source]
            score += .005 / (1 + (cutoff - date.fromisoformat(doc.published_at)).days / 30)
            scores.append((score, doc))
        scores.sort(key=lambda item: (-item[0], item[1].id))
        selected, seen_sources = [], set()
        selection_reasons = {}
        for metric in requested_metrics(query):
            if len(selected) >= top_k:
                break
            matches = [doc for _, doc in scores if any(
                fact.metric == metric and (not period or fact.period == period)
                for fact in doc.facts)]
            if matches:
                chosen = max(matches, key=lambda doc: (
                    doc.published_at, next(score for score, ranked in scores if ranked.id == doc.id)))
                if chosen not in selected:
                    selected.append(chosen)
                    seen_sources.add(chosen.source)
                    selection_reasons[chosen.id] = "structured_fact:" + metric
        if "风险" in query and len(selected) < top_k:
            risk = next((doc for _, doc in scores if doc.risks), None)
            if risk is not None and risk not in selected:
                selected.append(risk)
                seen_sources.add(risk.source)
                selection_reasons[risk.id] = "disclosed_risk"
        for _, doc in scores:
            if doc.source not in seen_sources and len(selected) < top_k:
                selected.append(doc)
                seen_sources.add(doc.source)
                selection_reasons[doc.id] = "source_diversity"
        for _, doc in scores:
            if doc not in selected and len(selected) < top_k:
                selected.append(doc)
                selection_reasons[doc.id] = "fusion_score"
        return selected, {
            "mode": "hybrid", "fusion": "0.55/(1+bm25_rank)+0.45/(1+vector_rank)+small_source_recency_prior",
            "scores": [{"id": doc.id, "score": round(score, 6), "selected": doc in selected,
                        "selection_reason": selection_reasons.get(doc.id),
                        "bm25_rank": lexical_rank.get(doc.id), "vector_rank": dense_rank.get(doc.id),
                        "vector_distance": round(distance[doc.id], 6) if doc.id in distance else None}
                       for score, doc in scores],
            "rejected": lexical_report["rejected"], "candidate_count": len(by_id),
            "bm25_candidates": len(lexical), "vector_candidates": len(dense),
            "admitted_ids": sorted(by_id),
        }


def extractive_excerpt(text, query, max_chars=500):
    """Keep query-bearing sentences; never ask a model to rewrite numbers."""
    if len(text) <= max_chars:
        return text
    terms = set(tokenize(query))
    sentences = re.split(r"(?<=[。！？\n])", text)
    scored = sorted(enumerate(sentences), key=lambda x: (-len(terms & set(tokenize(x[1]))), x[0]))
    selected, used = [], 0
    for index, sentence in scored:
        remaining = max_chars - used - 1
        if remaining <= 0:
            break
        piece = sentence[:remaining]
        selected.append((index, piece))
        used += len(piece) + 1
    return "".join(s for _, s in sorted(selected)) + "…[已压缩]"
