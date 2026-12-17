"""Single Q&A entry point for FinLens: pass a question for one-shot answer, or omit for interactive chat."""
from __future__ import annotations

import argparse
import json
import sys

from .agent import FinLensAgent
from .config import Config
from .history import record as record_history
from .index_store import IndexStore
from .llm_client import OpenAIChatClient
from .retrieval import HybridRetriever


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="finlens",
        description="FinLens：直接输入财务问题执行单轮核验，省略问题进入多轮交互对话。",
    )
    parser.add_argument("question", nargs="?", help="要查询的财务问题（省略则进入交互模式）")
    parser.add_argument("--session", default="default", help="会话 ID")
    parser.add_argument("--model", help="覆盖默认大模型名称")
    parser.add_argument("--local-only", action="store_true", help="禁用联网兜底，仅使用本地财报库")
    parser.add_argument("--max-steps", type=int, default=6, help="最大推理步数")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    return parser


def _print_response(resp, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(resp.to_dict(), ensure_ascii=False, indent=2))
        return
    print(resp.text)
    if resp.calculations:
        print("\n[沙箱计算明细]")
        for c in resp.calculations:
            print(f"  [{c['calc_id']}] {c['description']}: {c['formula_rendered']}")
    if resp.citations:
        print("\n[证据溯源]")
        for cit in resp.citations:
            print(
                f"  [{cit['evidence_id']}] {cit['report_title']} | {cit['period']} | "
                f"{cit['scope']} | 单位:{cit['unit'] or '-'} | {cit['locator']}"
            )
    print(
        f"\n[Metrics] status={resp.status} | latency={resp.metrics['latency_ms']}ms | "
        f"llm_calls={resp.metrics['llm_calls']} | tool_calls={resp.metrics['tool_calls']} | "
        f"trace={resp.trace_path}"
    )


def main(argv=None) -> int:
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    config = Config(
        web_enabled=not args.local_only,
        max_steps=args.max_steps,
    )

    llm = OpenAIChatClient(model=args.model)
    store = IndexStore(config)
    # Transparently auto-build local index on first run if empty
    if store.count_chunks() == 0 and config.manifest_path.is_file():
        print("首次运行：正在初始化文档元数据与本地财报双路索引...", file=sys.stderr)
        if not store.doc_meta_cache_path.is_file():
            try:
                store.annotate_manifest_metadata(llm)
            except Exception:
                pass
        store.ingest_manifest(force_rebuild=False)

    retriever = HybridRetriever(store=store, config=config)
    agent = FinLensAgent(config=config, llm=llm, retriever=retriever)

    if args.question:
        resp = agent.ask(args.question, session=args.session)
        record_history(config.history_path, args.question, resp, session=args.session)
        _print_response(resp, as_json=args.json)
        return 0

    print(f"FinLens ({llm.name}) | 输入问题开始查询，/clear 清除会话，/exit 退出")
    while True:
        try:
            q = input("\nFinLens> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not q:
            continue
        if q in ("/exit", "exit", "quit"):
            return 0
        if q == "/clear":
            agent.clear_session(args.session)
            print("会话记忆已清除。")
            continue
        resp = agent.ask(q, session=args.session)
        record_history(config.history_path, q, resp, session=args.session)
        print()
        _print_response(resp, as_json=args.json)


if __name__ == "__main__":
    raise SystemExit(main())
