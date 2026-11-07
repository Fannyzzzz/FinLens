from dataclasses import dataclass, field
from pathlib import Path


REAL_CORPUS = Path("runs/real/corpus.json")


@dataclass
class Config:
    # Product default: real filing snapshots built by `finlens dev ingest`.
    data_path: Path = REAL_CORPUS
    state_dir: Path = Path(".finlens")
    trace_dir: Path = Path("runs/traces")
    # One pipeline: local and web are gathered in parallel by default.
    sources: tuple = ("local", "web")
    max_steps: int = 5
    max_model_calls: int = 10
    context_tokens: int = 14000
    output_tokens: int = 1800
    observation_tokens: int = 2600
    timeout_seconds: float = 30.0
    deadline_seconds: float = 90.0
    web_timeout_seconds: float = 45.0
    top_k: int = 5
    coverage_enabled: bool = True
    retrieval_mode: str = "bm25"
    vector_dir: Path = Path(".finlens/chroma")
    embedding_model: str = "BAAI/bge-small-zh-v1.5"
    clarify: bool = True

    def __post_init__(self):
        if self.max_steps < 1 or self.max_model_calls < 1 or self.top_k < 1:
            raise ValueError("step/call/top_k budgets must be positive")
        if self.output_tokens < 1 or self.observation_tokens < 512:
            raise ValueError("invalid token budgets")
        if self.context_tokens - self.output_tokens < 6000:
            raise ValueError("reserve at least 6000 conservative input tokens")
        if self.timeout_seconds <= 0 or self.deadline_seconds <= 0:
            raise ValueError("timeouts must be positive")
        if self.web_timeout_seconds <= 0:
            raise ValueError("web timeout must be positive")
        if self.retrieval_mode not in ("bm25", "hybrid") or not self.embedding_model:
            raise ValueError("invalid retrieval configuration")
        if not self.sources or not set(self.sources) <= {"local", "web"}:
            raise ValueError("sources must be a nonempty subset of ('local', 'web')")

    @property
    def local_enabled(self):
        return "local" in self.sources

    @property
    def web_enabled(self):
        return "web" in self.sources
