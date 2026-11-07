from dataclasses import dataclass
from pathlib import Path


@dataclass
class Config:
    data_path: Path = Path(__file__).parent / "data" / "corpus.json"
    state_dir: Path = Path(".finlens")
    trace_dir: Path = Path("runs/traces")
    max_steps: int = 6
    max_model_calls: int = 10
    context_tokens: int = 14000
    output_tokens: int = 1800
    observation_tokens: int = 2600
    timeout_seconds: float = 30.0
    deadline_seconds: float = 90.0
    top_k: int = 5
    live_news: bool = False
    coverage_enabled: bool = True
    retrieval_mode: str = "bm25"
    vector_dir: Path = Path(".finlens/chroma")
    embedding_model: str = "BAAI/bge-small-zh-v1.5"

    def __post_init__(self):
        if self.max_steps < 1 or self.max_model_calls < 1 or self.top_k < 1:
            raise ValueError("step/call/top_k budgets must be positive")
        if self.output_tokens < 1 or self.observation_tokens < 512:
            raise ValueError("invalid token budgets")
        if self.context_tokens - self.output_tokens < 6000:
            raise ValueError("reserve at least 6000 conservative input tokens")
        if self.timeout_seconds <= 0 or self.deadline_seconds <= 0:
            raise ValueError("timeouts must be positive")
        if self.retrieval_mode not in ("bm25", "hybrid") or not self.embedding_model:
            raise ValueError("invalid retrieval configuration")
