"""Small explicit contracts at the model/tool/evidence trust boundaries."""
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
import re
from typing import Any, Dict, List, Optional


SOURCES = {"local": "本地财报", "news": "网页新闻", "report": "研报摘录"}
METRICS = {
    "revenue": "营业收入", "net_profit": "归母净利润",
    "liabilities": "负债总额", "operating_cashflow": "经营活动现金流量净额",
}
UNITS = {"元": Decimal(1), "千元": Decimal(1000), "万元": Decimal(10000), "亿元": Decimal(100000000)}


@dataclass(frozen=True)
class Fact:
    id: str
    metric: str
    value: str
    unit: str
    period: str
    scope: str = "合并"
    currency: str = "CNY"
    basis: str = "reported"
    evidence_text: str = ""
    evidence_locator: str = ""

    def __post_init__(self):
        if self.metric not in METRICS or self.unit not in UNITS:
            raise ValueError("unsupported financial metric or unit")
        try:
            parsed = Decimal(self.value)
            valid = isinstance(self.value, str) and len(self.value) <= 64 and parsed.is_finite() and abs(parsed) <= Decimal("1e18")
        except (InvalidOperation, TypeError):
            valid = False
        if not valid or not self.id or not re.fullmatch(r"20\d{2}(H[12]|Q[1-4]|FY)", self.period) or not self.scope or not self.currency or not self.basis:
            raise ValueError("fact requires finite value and complete comparison dimensions")

    @property
    def normalized(self):
        return Decimal(self.value) * UNITS[self.unit]

    def key(self, company):
        return (company, self.metric, self.period, self.scope, self.currency, self.basis)


@dataclass(frozen=True)
class Document:
    id: str
    company: str
    source: str
    title: str
    text: str
    published_at: str
    locator: str
    facts: List[Fact] = field(default_factory=list)
    risks: List[str] = field(default_factory=list)
    synthetic: bool = True
    section: str = ""
    page: Optional[int] = None
    source_kind: str = ""
    snapshot_sha256: str = ""
    snapshot_path: str = ""
    pending: List[Dict[str, str]] = field(default_factory=list)
    chunk_type: str = "page"
    origin: str = "local"  # local corpus vs web fetch; used for channel coverage

    def __post_init__(self):
        if self.source not in SOURCES or not self.id or not self.company or not self.locator:
            raise ValueError("invalid source metadata")
        if self.origin not in ("local", "web"):
            raise ValueError("document origin must be local or web")
        date.fromisoformat(self.published_at)
        if not self.synthetic and any(not fact.evidence_text or fact.evidence_locator != self.locator
                                      for fact in self.facts):
            raise ValueError("real financial facts require an exact quote and matching source locator")

    @classmethod
    def from_dict(cls, row):
        row = dict(row)
        row["facts"] = [Fact(**f) for f in row.get("facts", [])]
        return cls(**row)

    def to_dict(self):
        return asdict(self)


@dataclass
class ToolResult:
    status: str  # ok / empty / error
    documents: List[Document] = field(default_factory=list)
    error: Optional[str] = None
    retryable: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Decision:
    thought: str  # A short public decision summary; never private chain-of-thought.
    action: Optional[str] = None
    arguments: Dict[str, str] = field(default_factory=dict)
    claim_ids: List[str] = field(default_factory=list)
    risk_ids: List[str] = field(default_factory=list)
    completeness: str = "partial"
    completeness_reason: str = ""
    finish: bool = False
    out_of_scope: bool = False


@dataclass
class Answer:
    text: str
    company: Optional[str]
    route: str
    status: str
    trace_path: str
    conflicts: List[Dict[str, Any]]
    sources: List[Dict[str, Any]]
    metrics: Dict[str, Any]
    candidates: List[Dict[str, Any]] = field(default_factory=list)
