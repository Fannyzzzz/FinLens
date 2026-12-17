"""Core data contracts across PDF parsing, hybrid retrieval, tools, and verification."""
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Optional


UNITS: Dict[str, Decimal] = {
    "元": Decimal(1),
    "千元": Decimal(1_000),
    "万元": Decimal(10_000),
    "百万元": Decimal(1_000_000),
    "亿元": Decimal(100_000_000),
    "%": Decimal(1),
}


@dataclass
class ChunkRecord:
    chunk_id: str
    doc_id: str
    company: str
    report_title: str
    report_period: str
    covered_periods: List[str]
    chunk_type: str  # "table" | "narrative"
    section: str
    page: int
    scope: str = "合并"
    currency: str = "CNY"
    unit: str = ""
    column_headers: List[str] = field(default_factory=list)
    raw_content: str = ""
    indexed_text: str = ""
    published_at: str = ""
    source_url: str = ""
    snapshot_sha256: str = ""

    def __post_init__(self):
        if self.chunk_type not in ("table", "narrative"):
            raise ValueError(f"invalid chunk_type: {self.chunk_type}")
        if not self.chunk_id or not self.doc_id or not self.company:
            raise ValueError("chunk_id, doc_id, and company are required")

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, row: Dict[str, Any]) -> "ChunkRecord":
        return cls(**row)


@dataclass
class SearchHit:
    chunk: ChunkRecord
    rrf_score: float
    bm25_rank: Optional[int] = None
    bm25_score: Optional[float] = None
    dense_rank: Optional[int] = None
    dense_distance: Optional[float] = None
    meta_boost: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "chunk_id": self.chunk.chunk_id,
            "rrf_score": round(self.rrf_score, 6),
            "bm25_rank": self.bm25_rank,
            "bm25_score": round(self.bm25_score, 4) if self.bm25_score is not None else None,
            "dense_rank": self.dense_rank,
            "dense_distance": round(self.dense_distance, 4) if self.dense_distance is not None else None,
            "meta_boost": round(self.meta_boost, 6),
            "metadata": {
                "company": self.chunk.company,
                "report_title": self.chunk.report_title,
                "report_period": self.chunk.report_period,
                "covered_periods": self.chunk.covered_periods,
                "chunk_type": self.chunk.chunk_type,
                "section": self.chunk.section,
                "page": self.chunk.page,
                "scope": self.chunk.scope,
                "currency": self.chunk.currency,
                "unit": self.chunk.unit,
                "column_headers": self.chunk.column_headers,
                "published_at": self.chunk.published_at,
                "source_url": self.chunk.source_url,
            },
            "content": self.chunk.indexed_text,
        }


@dataclass
class EvidenceItem:
    evidence_id: str  # "E1" (local) | "W1" (web)
    origin: str       # "local" | "web"
    source_tier: str  # "official_filing" | "web_article" | "unverified_snippet"
    chunk_id: str
    company: str
    period: str
    covered_periods: List[str]
    scope: str
    currency: str
    unit: str
    locator: str
    quote: str
    report_title: str = ""
    published_at: str = ""
    snapshot_sha256: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CalculationRecord:
    calc_id: str
    expression: str
    variables: Dict[str, str]
    result: str
    formatted: str
    formula_rendered: str
    unit: str
    description: str
    source_evidence_ids: List[str]
    unit_check_warning: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class AgentResponse:
    text: str
    status: str  # "ok" | "clarify" | "insufficient_evidence" | "out_of_scope" | "partial"
    company: Optional[str]
    trace_path: str
    citations: List[Dict[str, Any]] = field(default_factory=list)
    calculations: List[Dict[str, Any]] = field(default_factory=list)
    conflicts: List[Dict[str, Any]] = field(default_factory=list)
    candidates: List[Dict[str, Any]] = field(default_factory=list)
    metrics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
