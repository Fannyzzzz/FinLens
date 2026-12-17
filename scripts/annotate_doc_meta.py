"""Annotate document-level metadata for all PDFs in manifest.json using 1 LLM call per PDF,
caching results by PDF SHA-256 in data/index/doc_meta_cache.json.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from finlens.config import Config
from finlens.index_store import IndexStore
from finlens.llm_client import OpenAIChatClient


def main() -> int:
    parser = argparse.ArgumentParser(description="Annotate PDF document metadata via LLM")
    parser.add_argument("--force", action="store_true", help="Re-annotate even if cached by SHA-256")
    parser.add_argument("--model", help="Override LLM model")
    args = parser.parse_args()

    config = Config()
    store = IndexStore(config)
    llm = OpenAIChatClient(model=args.model)
    results = store.annotate_manifest_metadata(llm, force_refresh=args.force)
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
