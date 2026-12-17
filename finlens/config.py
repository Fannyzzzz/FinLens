"""Global configuration for FinLens."""
from dataclasses import dataclass
from pathlib import Path


PACKAGE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_ROOT.parent


@dataclass
class Config:
    raw_pdf_dir: Path = PROJECT_ROOT / "data" / "raw_pdfs"
    manifest_path: Path = PROJECT_ROOT / "data" / "raw_pdfs" / "manifest.json"
    index_dir: Path = PROJECT_ROOT / "data" / "index"
    model_cache_dir: Path = PROJECT_ROOT / ".finlens" / "model-cache"
    docling_models_dir: Path = PROJECT_ROOT / ".finlens" / "docling-models"
    trace_dir: Path = PROJECT_ROOT / "runs" / "traces"
    history_path: Path = PROJECT_ROOT / "runs" / "history.jsonl"
    web_snapshot_dir: Path = PROJECT_ROOT / "runs" / "web_snapshots"

    # Retrieval configuration
    embedding_provider: str = "local"  # "local" (BGE) | "api" | "bm25_only"
    embedding_model: str = "BAAI/bge-small-zh-v1.5"
    rrf_k: int = 60
    bm25_weight: float = 0.55
    dense_weight: float = 0.45
    recall_pool_size: int = 60
    default_top_k: int = 5

    # Agent loop budgets
    max_steps: int = 6
    max_search_rounds: int = 4
    max_total_search_rounds: int = 8
    max_web_searches: int = 4
    max_total_web_searches: int = 6
    deadline_seconds: float = 90.0
    timeout_seconds: float = 30.0
    web_enabled: bool = True
    keep_recent_tool_outputs: int = 3

    def __post_init__(self):
        if self.rrf_k < 1 or self.recall_pool_size < 1 or self.default_top_k < 1:
            raise ValueError("retrieval rank parameters must be positive")
        if self.max_steps < 1 or self.max_search_rounds < 1:
            raise ValueError("step and search budgets must be positive")
        if self.embedding_provider not in ("local", "api", "bm25_only"):
            raise ValueError("embedding_provider must be local, api, or bm25_only")
