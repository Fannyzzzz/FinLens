"""Persistent local knowledge base store:
- chunks.sqlite3: structured ChunkRecord store & metadata lookup
- bm25.pkl: per-company & global BM25Okapi inverted index with financial tokenizer
- chroma/: local persistent dense vector index (BAAI/bge-small-zh-v1.5 or API)
"""
from __future__ import annotations

import hashlib
import json
import os
import pickle
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import jieba
from rank_bm25 import BM25Okapi

from .config import Config
from .pdf_parser import extract_pdf_doc_metadata_llm, parse_pdf_to_chunks
from .schema import ChunkRecord
from .transport import post_json

# Suppress noisy tokenizer /jieba logs in CLI output
jieba.setLogLevel(20)

DEFAULT_BGE_REVISION = "7999e1d3359715c523056ef9478215996d62a620"

_FINANCIAL_TERMS = (
    "营业收入",
    "营业总收入",
    "营业成本",
    "营业利润",
    "利润总额",
    "归母净利润",
    "归属于上市公司股东的净利润",
    "扣非净利润",
    "扣除非经常性损益",
    "经营活动产生的现金流量净额",
    "经营现金流",
    "投资活动产生的现金流量净额",
    "筹资活动产生的现金流量净额",
    "资产总计",
    "总资产",
    "负债合计",
    "负债总额",
    "所有者权益",
    "股东权益",
    "毛利率",
    "净利率",
    "资产负债率",
    "加权平均净资产收益率",
    "基本每股收益",
    "稀释每股收益",
    "研发费用",
    "研发投入",
    "销售费用",
    "管理费用",
    "财务费用",
    "应收账款",
    "应收票据",
    "预付款项",
    "存货",
    "合同负债",
    "合同资产",
    "在建工程",
    "固定资产",
    "无形资产",
    "商誉",
    "短期借款",
    "长期借款",
    "应付债券",
    "应付票据",
    "应付账款",
    "本报告期",
    "年初至报告期末",
    "上年同期",
    "期末余额",
    "期初余额",
    "本期发生额",
    "上期发生额",
    "合并资产负债表",
    "母公司资产负债表",
    "合并利润表",
    "母公司利润表",
    "合并现金流量表",
    "母公司现金流量表",
    "非经常性损益",
)
for _term in _FINANCIAL_TERMS:
    jieba.add_word(_term, freq=20000)

_ALNUM_PERIOD_RE = re.compile(r"20\d{2}(?:q[1-4]-q[1-4]|q[1-4]|h[12]|fy)|[a-z0-9_]+(?:\.[a-z0-9]+)?", re.I)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_STOPWORDS = {"的", "了", "和", "与", "及", "在", "是", "为", "于", "中", "对", "等", "及"}


def tokenize_financial(text: str) -> List[str]:
    """Hybrid financial tokenizer: intact period/ticker codes + jieba search cut + CJK bigrams."""
    if not text:
        return []
    lowered = text.lower()
    tokens: List[str] = []
    # 1. Alphanumeric & canonical period codes (e.g. 2026q3, 2026q1-q3, 300750, roe)
    tokens.extend(_ALNUM_PERIOD_RE.findall(lowered))
    # 2. Jieba search-mode segmentation on CJK runs + 2-grams for compound recall
    for run in _CJK_RUN_RE.findall(text):
        for seg in jieba.cut_for_search(run):
            if seg and seg not in _STOPWORDS:
                tokens.append(seg)
        if len(run) >= 2:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


class EmbeddingProvider:
    def encode_documents(self, texts: Sequence[str]) -> List[List[float]]:
        raise NotImplementedError

    def encode_query(self, query: str) -> List[float]:
        raise NotImplementedError


class LocalBGEEmbedder(EmbeddingProvider):
    """Local BAAI/bge-small-zh-v1.5 sentence-transformer embedder with offline cache support."""

    def __init__(self, model_name: str, cache_dir: Path, batch_size: int = 64):
        from sentence_transformers import SentenceTransformer

        self.model_name = model_name
        self.batch_size = batch_size
        cache_dir = Path(cache_dir)
        cache_dir.mkdir(parents=True, exist_ok=True)
        revision = DEFAULT_BGE_REVISION if model_name == "BAAI/bge-small-zh-v1.5" else None
        snapshot = cache_dir / "models--BAAI--bge-small-zh-v1.5" / "snapshots" / DEFAULT_BGE_REVISION
        cached = bool(
            revision
            and (snapshot / "modules.json").is_file()
            and (snapshot / "model.safetensors").is_file()
            and (snapshot / "tokenizer.json").is_file()
        )
        if cached:
            os.environ.setdefault("HF_HUB_OFFLINE", "1")
            os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
            self.model = SentenceTransformer(str(snapshot), local_files_only=True)
        else:
            self.model = SentenceTransformer(
                model_name,
                cache_folder=str(cache_dir),
                revision=revision,
                local_files_only=False,
            )

    def encode_documents(self, texts: Sequence[str]) -> List[List[float]]:
        truncated = [t[:1800] for t in texts]
        vecs = self.model.encode(
            truncated,
            batch_size=self.batch_size,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return vecs.tolist() if hasattr(vecs, "tolist") else list(vecs)

    def encode_query(self, query: str) -> List[float]:
        prefixed = (
            "为这个句子生成表示以用于检索相关文章：" + query
            if self.model_name == "BAAI/bge-small-zh-v1.5"
            else query
        )
        vecs = self.model.encode([prefixed], normalize_embeddings=True, show_progress_bar=False)
        out = vecs.tolist() if hasattr(vecs, "tolist") else list(vecs)
        return out[0]


class OpenAICompatibleEmbedder(EmbeddingProvider):
    """Optional remote OpenAI-compatible /embeddings provider."""

    def __init__(self, model_name: str, batch_size: int = 32):
        self.model_name = model_name
        self.batch_size = batch_size
        self.base = os.environ.get("FINLENS_API_BASE", "").rstrip("/")
        self.key = os.environ.get("FINLENS_API_KEY", "")
        if not self.base or not self.key:
            raise ValueError("FINLENS_API_BASE and FINLENS_API_KEY required for api embedding")

    def encode_documents(self, texts: Sequence[str]) -> List[List[float]]:
        all_vecs: List[List[float]] = []
        for i in range(0, len(texts), self.batch_size):
            batch = [t[:2000] for t in texts[i : i + self.batch_size]]
            resp = post_json(
                self.base + "/embeddings",
                {"model": self.model_name, "input": batch},
                self.key,
                timeout=45.0,
            )
            rows = sorted(resp.get("data", []), key=lambda r: r.get("index", 0))
            all_vecs.extend(r["embedding"] for r in rows)
        return all_vecs

    def encode_query(self, query: str) -> List[float]:
        return self.encode_documents([query])[0]


def _parse_manifest_entry_worker(args: tuple) -> Tuple[dict, List[ChunkRecord]]:
    entry, raw_pdf_dir, meta_cache_path, parsed_cache_dir = args
    pdf_file = Path(raw_pdf_dir) / entry["filename"]
    cache_dir = Path(parsed_cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"{entry['doc_id']}_{entry['sha256'][:16]}_docling_v4.pkl"
    if cache_file.is_file():
        try:
            with cache_file.open("rb") as fh:
                cached_chunks = pickle.load(fh)
            if isinstance(cached_chunks, list) and cached_chunks:
                return entry, cached_chunks
        except Exception:
            pass
    doc_chunks = parse_pdf_to_chunks(
        pdf_path=pdf_file,
        doc_id=entry["doc_id"],
        company=entry["company"],
        report_title=entry["report_title"],
        report_period=entry["report_period"],
        published_at=entry["published_at"],
        source_url=entry["filename"],
        meta_cache_path=Path(meta_cache_path) if meta_cache_path else None,
    )
    try:
        tmp_c = cache_file.with_suffix(".pkl.tmp")
        with tmp_c.open("wb") as fh:
            pickle.dump(doc_chunks, fh, protocol=pickle.HIGHEST_PROTOCOL)
        tmp_c.replace(cache_file)
    except Exception:
        pass
    return entry, doc_chunks


def compute_manifest_fingerprint(manifest: dict, config: Config) -> str:
    h = hashlib.sha256()
    h.update(f"finlens-idx-v4-docling|{config.embedding_provider}|{config.embedding_model}\n".encode("utf-8"))
    meta_cache = Path(config.index_dir) / "doc_meta_cache.json"
    if meta_cache.is_file():
        h.update(hashlib.sha256(meta_cache.read_bytes()).hexdigest().encode("utf-8"))
        h.update(b"\n")
    for doc in sorted(manifest.get("documents", []), key=lambda d: d["doc_id"]):
        h.update(
            f"{doc['doc_id']}|{doc['company']}|{doc['report_period']}|{doc['sha256']}\n".encode("utf-8")
        )
    return h.hexdigest()


class IndexStore:
    """Manages SQLite chunk metadata, persistent BM25 index, and Chroma dense vector index."""

    def __init__(self, config: Optional[Config] = None, embedder: Optional[EmbeddingProvider] = None):
        self.config = config or Config()
        self.index_dir = Path(self.config.index_dir)
        self.index_dir.mkdir(parents=True, exist_ok=True)
        self.sqlite_path = self.index_dir / "chunks.sqlite3"
        self.bm25_path = self.index_dir / "bm25.pkl"
        self.chroma_dir = self.index_dir / "chroma"
        self.doc_meta_cache_path = self.index_dir / "doc_meta_cache.json"

        self._embedder = embedder
        self._bm25_data: Optional[ dict ] = None
        self._chroma_client = None
        self._chroma_collection = None
        # Guards lazy construction of the embedder, Chroma client and BM25 cache,
        # which must not race across the parallel tool-call threads (agent.py).
        self._init_lock = threading.Lock()
        self._init_sqlite()

    def _init_sqlite(self) -> None:
        with sqlite3.connect(str(self.sqlite_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chunks (
                    chunk_id TEXT PRIMARY KEY,
                    doc_id TEXT NOT NULL,
                    company TEXT NOT NULL,
                    report_title TEXT NOT NULL,
                    report_period TEXT NOT NULL,
                    covered_periods_json TEXT NOT NULL,
                    chunk_type TEXT NOT NULL,
                    section TEXT NOT NULL,
                    page INTEGER NOT NULL,
                    scope TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    column_headers_json TEXT NOT NULL,
                    raw_content TEXT NOT NULL,
                    indexed_text TEXT NOT NULL,
                    published_at TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    snapshot_sha256 TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chunks_company_period ON chunks(company, report_period, chunk_type)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id)")

    @property
    def embedder(self) -> Optional[EmbeddingProvider]:
        if self.config.embedding_provider == "bm25_only":
            return None
        if self._embedder is None:
            with self._init_lock:
                if self._embedder is None:
                    if self.config.embedding_provider == "local":
                        self._embedder = LocalBGEEmbedder(
                            self.config.embedding_model, self.config.model_cache_dir
                        )
                    else:
                        self._embedder = OpenAICompatibleEmbedder(self.config.embedding_model)
        return self._embedder

    def get_meta(self, key: str) -> Optional[str]:
        with sqlite3.connect(str(self.sqlite_path)) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with sqlite3.connect(str(self.sqlite_path)) as conn:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))

    def count_chunks(self) -> int:
        with sqlite3.connect(str(self.sqlite_path)) as conn:
            row = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()
        return int(row[0]) if row else 0

    def list_companies(self) -> List[str]:
        with sqlite3.connect(str(self.sqlite_path)) as conn:
            rows = conn.execute("SELECT DISTINCT company FROM chunks ORDER BY company").fetchall()
        return [r[0] for r in rows]

    def list_company_periods(self, company: str) -> List[str]:
        with sqlite3.connect(str(self.sqlite_path)) as conn:
            rows = conn.execute(
                "SELECT DISTINCT report_period FROM chunks WHERE company = ? ORDER BY report_period",
                (company,),
            ).fetchall()
        return [r[0] for r in rows if r[0]]

    @staticmethod
    def _row_to_chunk(row: tuple) -> ChunkRecord:
        return ChunkRecord(
            chunk_id=row[0],
            doc_id=row[1],
            company=row[2],
            report_title=row[3],
            report_period=row[4],
            covered_periods=json.loads(row[5]),
            chunk_type=row[6],
            section=row[7],
            page=int(row[8]),
            scope=row[9],
            currency=row[10],
            unit=row[11],
            column_headers=json.loads(row[12]),
            raw_content=row[13],
            indexed_text=row[14],
            published_at=row[15],
            source_url=row[16],
            snapshot_sha256=row[17],
        )

    def get_chunks_by_ids(self, chunk_ids: Sequence[str]) -> Dict[str, ChunkRecord]:
        if not chunk_ids:
            return {}
        placeholders = ",".join("?" for _ in chunk_ids)
        with sqlite3.connect(str(self.sqlite_path)) as conn:
            rows = conn.execute(
                f"SELECT * FROM chunks WHERE chunk_id IN ({placeholders})",
                tuple(chunk_ids),
            ).fetchall()
        return {row[0]: self._row_to_chunk(row) for row in rows}

    def get_all_chunks(self, company: Optional[str] = None) -> List[ChunkRecord]:
        with sqlite3.connect(str(self.sqlite_path)) as conn:
            if company:
                rows = conn.execute(
                    "SELECT * FROM chunks WHERE company = ? ORDER BY chunk_id", (company,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM chunks ORDER BY chunk_id").fetchall()
        return [self._row_to_chunk(r) for r in rows]

    def _get_chroma_collection(self, fingerprint: str):
        if self.config.embedding_provider == "bm25_only":
            return None
        with self._init_lock:
            if self._chroma_client is None:
                import chromadb
                from chromadb.config import Settings

                self.chroma_dir.mkdir(parents=True, exist_ok=True)
                self._chroma_client = chromadb.PersistentClient(
                    path=str(self.chroma_dir),
                    settings=Settings(anonymized_telemetry=False),
                )
            coll_name = f"finlens_{fingerprint[:20]}"
            if self._chroma_collection is None or self._chroma_collection.name != coll_name:
                self._chroma_collection = self._chroma_client.get_or_create_collection(
                    name=coll_name,
                    metadata={"hnsw:space": "cosine", "fingerprint": fingerprint},
                )
        return self._chroma_collection

    def build_from_chunks(
        self,
        chunks: Sequence[ChunkRecord],
        fingerprint: str,
        force_rebuild: bool = False,
    ) -> dict:
        started = time.perf_counter()
        if (
            not force_rebuild
            and self.get_meta("fingerprint") == fingerprint
            and self.bm25_path.is_file()
            and self.count_chunks() == len(chunks)
        ):
            coll = self._get_chroma_collection(fingerprint)
            if coll is None or coll.count() == len(chunks):
                return {
                    "status": "reused_cached_index",
                    "fingerprint": fingerprint,
                    "chunk_count": len(chunks),
                    "elapsed_seconds": round(time.perf_counter() - started, 3),
                }

        # Snapshot previous chunk texts + previous fingerprint before overwrite
        prev_fp = self.get_meta("fingerprint")
        prev_texts: Dict[str, str] = {}
        with sqlite3.connect(str(self.sqlite_path)) as conn:
            for cid, itext in conn.execute("SELECT chunk_id, indexed_text FROM chunks").fetchall():
                prev_texts[cid] = itext

        # 1. Write SQLite chunks atomically
        with sqlite3.connect(str(self.sqlite_path)) as conn:
            conn.execute("DELETE FROM chunks")
            conn.executemany(
                """
                INSERT INTO chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        c.chunk_id,
                        c.doc_id,
                        c.company,
                        c.report_title,
                        c.report_period,
                        json.dumps(c.covered_periods, ensure_ascii=False),
                        c.chunk_type,
                        c.section,
                        c.page,
                        c.scope,
                        c.currency,
                        c.unit,
                        json.dumps(c.column_headers, ensure_ascii=False),
                        c.raw_content,
                        c.indexed_text,
                        c.published_at,
                        c.source_url,
                        c.snapshot_sha256,
                    )
                    for c in chunks
                ],
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('fingerprint', ?)",
                (fingerprint,),
            )

        # 2. Build per-company + global BM25Okapi indices
        by_company: Dict[str, Tuple[List[str], List[str], List[List[str]]]] = {}
        global_ids: List[str] = []
        global_types: List[str] = []
        global_tokens: List[List[str]] = []

        for c in chunks:
            toks = tokenize_financial(c.indexed_text)
            global_ids.append(c.chunk_id)
            global_types.append(c.chunk_type)
            global_tokens.append(toks)
            comp_bucket = by_company.setdefault(c.company, ([], [], []))
            comp_bucket[0].append(c.chunk_id)
            comp_bucket[1].append(c.chunk_type)
            comp_bucket[2].append(toks)

        bm25_payload = {
            "fingerprint": fingerprint,
            "global": {
                "ids": global_ids,
                "types": global_types,
                "bm25": BM25Okapi(global_tokens) if global_tokens else None,
            },
            "by_company": {
                comp: {
                    "ids": ids,
                    "types": types,
                    "bm25": BM25Okapi(toks) if toks else None,
                }
                for comp, (ids, types, toks) in by_company.items()
            },
        }
        tmp_bm25 = self.bm25_path.with_suffix(".tmp")
        with tmp_bm25.open("wb") as fh:
            pickle.dump(bm25_payload, fh, protocol=pickle.HIGHEST_PROTOCOL)
        tmp_bm25.replace(self.bm25_path)
        self._bm25_data = bm25_payload

        # 3. Populate Chroma dense vector collection (incremental upsert: reuse unchanged vectors across rebuilds)
        coll = self._get_chroma_collection(fingerprint)
        dense_indexed = 0
        reused_vectors = 0
        if coll is not None and self.embedder is not None:
            existing_ids = set(coll.get(include=[])["ids"]) if coll.count() else set()
            # If switching to a new fingerprint collection, migrate unchanged vectors from previous collection
            if prev_fp and prev_fp != fingerprint and not existing_ids and self._chroma_client is not None:
                prev_coll_name = f"finlens_{prev_fp[:20]}"
                try:
                    existing_colls = {
                        (c.name if hasattr(c, "name") else str(c))
                        for c in self._chroma_client.list_collections()
                    }
                    if prev_coll_name in existing_colls:
                        old_coll = self._chroma_client.get_collection(prev_coll_name)
                        unchanged_chunks = [
                            c for c in chunks if prev_texts.get(c.chunk_id) == c.indexed_text
                        ]
                        for start in range(0, len(unchanged_chunks), 256):
                            batch_c = unchanged_chunks[start : start + 256]
                            got = old_coll.get(
                                ids=[c.chunk_id for c in batch_c],
                                include=["embeddings"],
                            )
                            got_ids = got.get("ids") or []
                            got_embs = got.get("embeddings")
                            if got_ids and got_embs is not None and len(got_embs) == len(got_ids):
                                emb_map = {gid: emb for gid, emb in zip(got_ids, got_embs)}
                                ready = [c for c in batch_c if c.chunk_id in emb_map]
                                if ready:
                                    coll.upsert(
                                        ids=[c.chunk_id for c in ready],
                                        embeddings=[
                                            emb_map[c.chunk_id].tolist()
                                            if hasattr(emb_map[c.chunk_id], "tolist")
                                            else list(emb_map[c.chunk_id])
                                            for c in ready
                                        ],
                                        metadatas=[
                                            {
                                                "company": c.company,
                                                "doc_id": c.doc_id,
                                                "report_period": c.report_period,
                                                "chunk_type": c.chunk_type,
                                                "page": c.page,
                                                "scope": c.scope,
                                                "unit": c.unit or "",
                                            }
                                            for c in ready
                                        ],
                                    )
                                    reused_vectors += len(ready)
                                    existing_ids.update(c.chunk_id for c in ready)
                        self._chroma_client.delete_collection(prev_coll_name)
                except Exception:
                    pass

            new_id_set = {c.chunk_id for c in chunks}
            stale_ids = [eid for eid in existing_ids if eid not in new_id_set]
            if stale_ids:
                coll.delete(ids=stale_ids)

            to_upsert = [
                c
                for c in chunks
                if c.chunk_id not in existing_ids or prev_texts.get(c.chunk_id) != c.indexed_text
            ]

            batch_size = 128
            for start in range(0, len(to_upsert), batch_size):
                batch = to_upsert[start : start + batch_size]
                embeddings = self.embedder.encode_documents([c.indexed_text for c in batch])
                coll.upsert(
                    ids=[c.chunk_id for c in batch],
                    embeddings=embeddings,
                    metadatas=[
                        {
                            "company": c.company,
                            "doc_id": c.doc_id,
                            "report_period": c.report_period,
                            "chunk_type": c.chunk_type,
                            "page": c.page,
                            "scope": c.scope,
                            "unit": c.unit or "",
                        }
                        for c in batch
                    ],
                )
            dense_indexed = coll.count()

        table_count = sum(1 for c in chunks if c.chunk_type == "table")
        return {
            "status": "built",
            "fingerprint": fingerprint,
            "chunk_count": len(chunks),
            "table_chunks": table_count,
            "narrative_chunks": len(chunks) - table_count,
            "dense_indexed": dense_indexed,
            "reused_vectors": reused_vectors,
            "companies": sorted(by_company.keys()),
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        }

    def annotate_manifest_metadata(
        self, llm_client, force_refresh: bool = False, max_workers: int = 4
    ) -> Dict[str, dict]:
        """Run 1 lightweight LLM metadata call per PDF in manifest.json and cache in doc_meta_cache.json."""
        from concurrent.futures import ThreadPoolExecutor, as_completed

        manifest_path = Path(self.config.manifest_path)
        if not manifest_path.is_file():
            raise FileNotFoundError(f"Manifest not found: {manifest_path}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        docs = manifest["documents"]
        results: Dict[str, dict] = {}

        def _worker(entry: dict) -> Tuple[str, dict]:
            pdf_file = Path(self.config.raw_pdf_dir) / entry["filename"]
            meta = extract_pdf_doc_metadata_llm(
                pdf_path=pdf_file,
                llm_client=llm_client,
                cache_path=self.doc_meta_cache_path,
                force_refresh=force_refresh,
            )
            return entry["doc_id"], meta

        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
            futs = [pool.submit(_worker, d) for d in docs]
            for fut in as_completed(futs):
                doc_id, meta = fut.result()
                results[doc_id] = meta
        return {d["doc_id"]: results[d["doc_id"]] for d in docs if d["doc_id"] in results}

    def ingest_manifest(self, force_rebuild: bool = False) -> dict:
        manifest_path = Path(self.config.manifest_path)
        if not manifest_path.is_file():
            raise FileNotFoundError(f"Manifest not found: {manifest_path}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        fingerprint = compute_manifest_fingerprint(manifest, self.config)

        # Fast reuse check before re-parsing the configured corpus
        if (
            not force_rebuild
            and self.get_meta("fingerprint") == fingerprint
            and self.bm25_path.is_file()
            and self.count_chunks() > 0
        ):
            coll = self._get_chroma_collection(fingerprint)
            total = self.count_chunks()
            if coll is None or coll.count() == total:
                return {
                    "status": "reused_cached_index",
                    "fingerprint": fingerprint,
                    "pdf_count": len(manifest["documents"]),
                    "chunk_count": total,
                    "companies": self.list_companies(),
                    "elapsed_seconds": 0.01,
                }

        from concurrent.futures import ProcessPoolExecutor

        parse_started = time.perf_counter()
        all_chunks: List[ChunkRecord] = []
        per_doc_stats = []
        parsed_cache_dir = self.index_dir / "parsed_cache"
        tasks = [
            (entry, str(self.config.raw_pdf_dir), str(self.doc_meta_cache_path), str(parsed_cache_dir))
            for entry in manifest["documents"]
        ]
        with ProcessPoolExecutor(max_workers=2) as pool:
            parsed_pairs = list(pool.map(_parse_manifest_entry_worker, tasks))
        for entry, doc_chunks in parsed_pairs:
            all_chunks.extend(doc_chunks)
            per_doc_stats.append(
                {
                    "doc_id": entry["doc_id"],
                    "company": entry["company"],
                    "pages": entry["pages"],
                    "chunks": len(doc_chunks),
                    "tables": sum(1 for c in doc_chunks if c.chunk_type == "table"),
                }
            )
        parse_seconds = round(time.perf_counter() - parse_started, 3)
        build_stats = self.build_from_chunks(all_chunks, fingerprint, force_rebuild=True)
        build_stats["pdf_count"] = len(manifest["documents"])
        build_stats["parse_seconds"] = parse_seconds
        build_stats["documents"] = per_doc_stats
        return build_stats

    def _load_bm25(self) -> dict:
        if self._bm25_data is None:
            with self._init_lock:
                if self._bm25_data is None:
                    if not self.bm25_path.is_file():
                        raise RuntimeError("BM25 index not built yet; run ingest_manifest() first")
                    with self.bm25_path.open("rb") as fh:
                        self._bm25_data = pickle.load(fh)
        return self._bm25_data

    def search_bm25(
        self,
        query: str,
        company: Optional[str] = None,
        chunk_type: str = "all",
        top_n: int = 25,
    ) -> List[Tuple[str, float]]:
        data = self._load_bm25()
        bucket = data["by_company"].get(company) if company else data["global"]
        if not bucket or bucket["bm25"] is None or not bucket["ids"]:
            return []
        q_tokens = tokenize_financial(query)
        if not q_tokens:
            return []
        scores = bucket["bm25"].get_scores(q_tokens)
        ids = bucket["ids"]
        types = bucket["types"]
        scored_pairs = [
            (ids[i], float(scores[i]))
            for i in range(len(ids))
            if scores[i] > 0 and (chunk_type == "all" or types[i] == chunk_type)
        ]
        scored_pairs.sort(key=lambda item: (-item[1], item[0]))
        return scored_pairs[:top_n]

    def search_dense(
        self,
        query: str,
        company: Optional[str] = None,
        chunk_type: str = "all",
        top_n: int = 25,
    ) -> List[Tuple[str, float]]:
        if self.config.embedding_provider == "bm25_only" or self.embedder is None:
            return []
        fp = self.get_meta("fingerprint")
        if not fp:
            return []
        coll = self._get_chroma_collection(fp)
        if coll is None or coll.count() == 0:
            return []

        filters = []
        if company:
            filters.append({"company": company})
        if chunk_type in ("table", "narrative"):
            filters.append({"chunk_type": chunk_type})
        where_clause = None
        if len(filters) == 1:
            where_clause = filters[0]
        elif len(filters) > 1:
            where_clause = {"$and": filters}

        q_vec = self.embedder.encode_query(query)
        res = coll.query(
            query_embeddings=[q_vec],
            n_results=min(top_n, coll.count()),
            where=where_clause,
            include=["distances"],
        )
        ids = (res.get("ids") or [[]])[0]
        dists = (res.get("distances") or [[]])[0]
        return [(cid, float(dist)) for cid, dist in zip(ids, dists)]
