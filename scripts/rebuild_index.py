"""Rebuild local FinLens SQLite + BM25 + ChromaDB hybrid index using Docling TableFormer pipeline."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from finlens.index_store import IndexStore


def main() -> int:
    store = IndexStore()
    stats = store.ingest_manifest(force_rebuild=True)
    docs = stats.pop("documents", [])
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    print(f"Indexed {len(docs)} PDFs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
