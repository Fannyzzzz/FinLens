import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from .agent import FinLens
from .config import Config
from .credentials import load_credentials
from .evaluation import ablate, evaluate
from .history import format_entry as format_history_entry
from .history import read as read_history
from .history import record as record_history
from .ingest import build_corpus
from .model import CompatibleChatModel, DemoModel
from .retrieval import HybridReranker, Reranker, VectorIndex
from .tools import Corpus


def _run_mode(args):
    if args.mode == "demo":
        return "demo"
    return "live-web" if getattr(args, "live_news", False) else "live-local"


def _save_history(args, question, answer):
    """Never let an index write failure hide a successfully computed answer."""
    try:
        record_history(args.history, question, answer, _run_mode(args), args.session)
    except (OSError, UnicodeError) as exc:
        print("history warning: " + str(exc), file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="finlens", description="FinLens 基本面分析与多源核验 Agent")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("ask", "chat"):
        command = sub.add_parser(name)
        if name == "ask":
            command.add_argument("question")
            command.add_argument("--json", action="store_true")
        command.add_argument("--mode", choices=("demo", "live"), default="demo")
        command.add_argument("--credentials", type=Path, help="读取模型凭证；文件最后一行可选放置博查搜索 Key")
        command.add_argument("--model", help="覆盖 FINLENS_MODEL")
        command.add_argument("--append-v3", "--append-v1", dest="append_api_version", action="store_true",
                             help="追加兼容 API 版本路径（方舟 Agent Plan 自动使用 /v3）")
        command.add_argument("--web-only", "--live-news", dest="live_news", action="store_true",
                             help="在线模式：只搜索网页，不检索本地财报/研报；--live-news 为兼容别名")
        command.add_argument("--search-provider", choices=("ensemble", "bocha", "doubao", "anysearch"),
                             default="ensemble", help="联网搜索引擎；ensemble 并行查询三家并合并原文证据")
        command.add_argument("--session", default="default")
        command.add_argument("--data", type=Path, default=Config.data_path)
        command.add_argument("--state-dir", type=Path, default=Path(".finlens"))
        command.add_argument("--trace-dir", type=Path, default=Path("runs/traces"))
        command.add_argument("--history", type=Path, default=Path("runs/history.jsonl"),
                             help="追加本地运行索引；答案副本写到同目录 answers/")
        command.add_argument("--max-steps", type=int, default=6)
        command.add_argument("--deadline-seconds", type=float, default=90,
                             help="总运行时限；也限制联网搜索和重试的累计时间")
        command.add_argument("--timeout-seconds", type=float, default=30,
                             help="单次模型/工具请求超时；总运行时限仍会限制累计等待时间")
        command.add_argument("--no-coverage", action="store_true")
        command.add_argument("--retrieval", choices=("bm25", "hybrid"), default="bm25")
        command.add_argument("--vector-dir", type=Path, default=Config.vector_dir)
        command.add_argument("--embedding-model", default=Config.embedding_model)
    for name in ("eval", "ablate"):
        command = sub.add_parser(name)
        command.add_argument("--mode", choices=("demo", "live"), default="demo")
        command.add_argument("--credentials", type=Path)
        command.add_argument("--model")
        command.add_argument("--append-v3", "--append-v1", dest="append_api_version", action="store_true")
        command.add_argument("--out", type=Path, default=Path("runs/" + name))
        command.add_argument("--repeat", type=int, default=1)
        if name == "eval":
            command.add_argument("--no-coverage", action="store_true")
    command = sub.add_parser("ingest")
    command.add_argument("--manifest", type=Path, default=Path(__file__).parent / "data" / "real_sources.json")
    command.add_argument("--snapshot-dir", type=Path, default=Path("runs/real/raw"))
    command.add_argument("--out", type=Path, default=Path("runs/real/corpus.json"))
    command.add_argument("--report", type=Path, default=Path("runs/real/ingest_report.json"))
    command.add_argument("--fetch", action="store_true")
    command.add_argument("--refresh", action="store_true")
    command = sub.add_parser("index", help="为语料建立本地 Chroma 向量索引")
    command.add_argument("--data", type=Path, default=Config.data_path)
    command.add_argument("--vector-dir", type=Path, default=Config.vector_dir)
    command.add_argument("--embedding-model", default=Config.embedding_model)
    command = sub.add_parser("search", help="不调用大模型，查看 BM25 或混合检索结果")
    command.add_argument("query")
    command.add_argument("--company", required=True)
    command.add_argument("--data", type=Path, default=Config.data_path)
    command.add_argument("--retrieval", choices=("bm25", "hybrid"), default="hybrid")
    command.add_argument("--vector-dir", type=Path, default=Config.vector_dir)
    command.add_argument("--embedding-model", default=Config.embedding_model)
    command.add_argument("--top-k", type=int, default=5)
    command = sub.add_parser("history", help="查看历史提问、答案、trace 和本地快照位置")
    command.add_argument("--history", type=Path, default=Path("runs/history.jsonl"))
    command.add_argument("--limit", type=int, default=20, help="显示最近 N 条；0 表示全部")
    command.add_argument("--question", help="按问题关键词过滤")
    command.add_argument("--json", action="store_true")
    command = sub.add_parser("forget")
    command.add_argument("--session", default="default")
    command.add_argument("--state-dir", type=Path, default=Path(".finlens"))
    args = parser.parse_args(argv)
    try:
        if args.command not in ("forget", "ingest", "index", "search", "history"):
            if args.credentials:
                if args.mode != "live":
                    raise ValueError("--credentials requires explicit --mode live")
                load_credentials(args.credentials)
            if args.model:
                os.environ["FINLENS_MODEL"] = args.model
            if getattr(args, "live_news", False):
                os.environ["FINLENS_SEARCH_PROVIDER"] = getattr(args, "search_provider", "ensemble")
            if args.append_api_version:
                base = os.environ.get("FINLENS_API_BASE", "").rstrip("/")
                if not base:
                    raise ValueError("--append-v3 requires a configured model API base")
                suffix = "/v3" if base.endswith("/api/plan") else "/v1"
                os.environ["FINLENS_API_BASE"] = base if base.endswith(("/v1", "/v3")) else base + suffix
        if args.command == "history":
            entries = read_history(args.history)
            if args.question:
                entries = [entry for entry in entries if args.question in (entry.get("question") or "")]
            if args.limit < 0:
                raise ValueError("limit must be non-negative")
            if args.limit:
                entries = entries[-args.limit:]
            if args.json:
                print(json.dumps(entries, ensure_ascii=False, indent=2))
            elif entries:
                for index, entry in enumerate(entries, 1):
                    print(format_history_entry(entry, index))
                    print()
            else:
                print("暂无历史记录：" + str(args.history))
            return 0
        if args.command == "ingest":
            report = build_corpus(args.manifest, args.snapshot_dir, args.out, args.report,
                                  fetch=args.fetch, refresh=args.refresh)
            print(json.dumps({"documents": report["document_count"], "facts": report["fact_count"],
                              "risks": report["risk_count"], "pending": len(report["pending"]), "corpus": report["corpus"],
                              "report": str(args.report.resolve())}, ensure_ascii=False, indent=2))
            return 0
        if args.command == "index":
            corpus = Corpus(args.data)
            index = VectorIndex(corpus.documents, args.vector_dir, args.embedding_model)
            print(json.dumps({"collection": index.collection_name, "documents": index.collection.count(),
                              "fingerprint": index.fingerprint, "vector_dir": str(args.vector_dir)},
                             ensure_ascii=False, indent=2))
            return 0
        if args.command == "search":
            corpus = Corpus(args.data)
            if args.company not in corpus.companies:
                raise ValueError("unknown company: " + args.company)
            if args.top_k < 1:
                raise ValueError("top_k must be positive")
            reranker = (HybridReranker(VectorIndex(corpus.documents, args.vector_dir, args.embedding_model))
                        if args.retrieval == "hybrid" else Reranker())
            docs, ranking = reranker.rank(args.query, corpus.documents, args.company, corpus.as_of, args.top_k)
            print(json.dumps({"mode": args.retrieval, "results": [
                {"id": doc.id, "title": doc.title, "source": doc.source, "locator": doc.locator,
                 "score": next((row for row in ranking["scores"] if row["id"] == doc.id), {})}
                for doc in docs], "candidate_count": ranking["candidate_count"]},
                ensure_ascii=False, indent=2))
            return 0
        if args.command == "eval":
            report = evaluate(args.out, CompatibleChatModel if args.mode == "live" else DemoModel,
                              args.repeat, coverage_enabled=not args.no_coverage)
            print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
            print("Report: " + str((args.out / "report.json").resolve()))
            return 0 if report["summary"]["passed"] == report["summary"]["cases"] else 1
        if args.command == "ablate":
            comparison = ablate(args.out, CompatibleChatModel if args.mode == "live" else DemoModel, args.repeat)
            print(json.dumps(comparison["delta"], ensure_ascii=False, indent=2))
            print("Comparison: " + str((args.out / "comparison.json").resolve()))
            return 0
        if args.command == "forget":
            agent = FinLens(Config(state_dir=args.state_dir))
            agent.memory.forget(args.session)
            print("已清除该会话的公司指代记忆；历史 trace 文件单独保留。")
            return 0
        config = Config(data_path=args.data, state_dir=args.state_dir, trace_dir=args.trace_dir,
                        max_steps=args.max_steps, deadline_seconds=args.deadline_seconds,
                        timeout_seconds=args.timeout_seconds,
                        live_news=args.live_news,
                        coverage_enabled=not args.no_coverage, retrieval_mode=args.retrieval,
                        vector_dir=args.vector_dir, embedding_model=args.embedding_model)
        model = CompatibleChatModel() if args.mode == "live" else DemoModel()
        agent = FinLens(config, model)
        if args.command == "ask":
            answer = agent.ask(args.question, args.session)
            _save_history(args, args.question, answer)
            print(json.dumps(asdict(answer), ensure_ascii=False, indent=2) if args.json else answer.text + "\n\nTrace: " + answer.trace_path)
            return 0
        print("FinLens | %s | 输入 /exit 退出，/forget 清除公司指代" % model.name)
        while True:
            try:
                question = input("\n你> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if question == "/exit":
                return 0
            if question == "/forget":
                agent.memory.forget(args.session)
                print("公司指代记忆已清除。")
            elif question:
                answer = agent.ask(question, args.session)
                _save_history(args, question, answer)
                print("\n" + answer.text + "\nTrace: " + answer.trace_path)
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as exc:
        print("FinLens error: " + str(exc), file=sys.stderr)
        return 2
