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
from .memory import EntityMemory
from .model import CompatibleChatModel
from .retrieval import HybridReranker, Reranker, VectorIndex
from .tools import Corpus, ToolRegistry


DEFAULT_CREDENTIALS = Path("api_key.txt")
DEFAULT_MODEL = "deepseek-v4.1-flash-economy"
DEV_COMMANDS = {"eval", "ablate", "ingest", "index", "search", "history", "forget"}


def _sources(local_only=False):
    return ("local",) if local_only else ("local", "web")


def _configure_credentials(path, model=None, append_v1=False):
    path = Path(path) if path else DEFAULT_CREDENTIALS
    if path.is_file():
        load_credentials(path)
    if model:
        os.environ["FINLENS_MODEL"] = model
    if not os.environ.get("FINLENS_MODEL"):
        # The local credential file may contain only base URL and key; keep the
        # verified default so a bare `finlens "question"` works.
        os.environ["FINLENS_MODEL"] = DEFAULT_MODEL
    base = os.environ.get("FINLENS_API_BASE", "").rstrip("/")
    if base and not base.endswith(("/v1", "/v3", "/api/plan")):
        os.environ["FINLENS_API_BASE"] = base + "/v1"


def _mode(config):
    return "live-web" if config.web_enabled else "live-local"


def _save_history(args, question, answer, config):
    try:
        record_history(args.history, question, answer, _mode(config), args.session)
    except (OSError, UnicodeError) as exc:
        print("history warning: " + str(exc), file=sys.stderr)


def _ask_with_clarify(agent, question, session, assume_top=False, interactive=True):
    resolved = None
    answer = None
    for _ in range(2):
        answer = agent.ask(question, session, resolved=resolved)
        if answer.status != "clarify" or not answer.candidates:
            return answer
        if not interactive:
            return answer
        print("\n" + answer.text)
        try:
            choice = input("请输入编号（回车默认 1）> ").strip() or "1"
        except (EOFError, KeyboardInterrupt):
            print()
            return answer
        if assume_top:
            choice = "1"
        if not choice.isdigit() or not (1 <= int(choice) <= len(answer.candidates)):
            print("无效选择，已保留待确认结果。", file=sys.stderr)
            return answer
        item = answer.candidates[int(choice) - 1]
        if "value" in item:
            resolved = {"metrics": [item["value"]]}
        else:
            resolved = {"company": item.get("name", "")}
    return answer


def _run_question(args):
    config = Config(
        data_path=args.data, state_dir=args.state_dir, trace_dir=args.trace_dir,
        sources=_sources(args.local_only), max_steps=args.max_steps,
        deadline_seconds=args.deadline_seconds, timeout_seconds=args.timeout_seconds,
        coverage_enabled=not args.no_coverage, retrieval_mode=args.retrieval,
        vector_dir=args.vector_dir, embedding_model=args.embedding_model,
    )
    _configure_credentials(args.credentials, args.model, args.append_v1)
    try:
        model = CompatibleChatModel()
    except ValueError as exc:
        print("FinLens error: %s\n请在项目根目录放置 api_key.txt，或设置 "
              "FINLENS_API_BASE / FINLENS_API_KEY / FINLENS_MODEL。" % exc, file=sys.stderr)
        return 2
    agent = FinLens(config, model)
    if args.question:
        answer = _ask_with_clarify(agent, args.question, args.session,
                                   assume_top=args.assume_top,
                                   interactive=not args.non_interactive)
        _save_history(args, args.question, answer, config)
        print(json.dumps(asdict(answer), ensure_ascii=False, indent=2) if args.json
              else answer.text + "\n\nTrace: " + answer.trace_path)
        return 0
    print("FinLens | %s | %s | 输入 /exit 退出，/forget 清除公司指代" %
          (model.name, "+".join(config.sources)))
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
            continue
        if not question:
            continue
        answer = _ask_with_clarify(agent, question, args.session,
                                   assume_top=args.assume_top, interactive=True)
        _save_history(args, question, answer, config)
        print("\n" + answer.text + "\nTrace: " + answer.trace_path)


def _main_parser():
    parser = argparse.ArgumentParser(
        prog="finlens",
        description="FinLens：本地财报 + 联网检索并行的基本面研究 Agent。直接输入问题即可。",
        epilog="高级维护命令见 finlens dev --help。")
    parser.add_argument("question", nargs="?", help="要询问的问题；省略时进入对话模式")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--session", default="default")
    parser.add_argument("--data", type=Path, default=Config.data_path)
    parser.add_argument("--state-dir", type=Path, default=Path(".finlens"))
    parser.add_argument("--trace-dir", type=Path, default=Path("runs/traces"))
    parser.add_argument("--history", type=Path, default=Path("runs/history.jsonl"))
    parser.add_argument("--credentials", type=Path, default=DEFAULT_CREDENTIALS,
                        help="模型凭证文件；默认读取项目根目录 api_key.txt")
    parser.add_argument("--model", help="覆盖 FINLENS_MODEL")
    parser.add_argument("--append-v1", dest="append_v1", action="store_true")
    parser.add_argument("--local-only", action="store_true", help="只查本地语料，不联网")
    parser.add_argument("--max-steps", type=int, default=5)
    parser.add_argument("--deadline-seconds", type=float, default=90)
    parser.add_argument("--timeout-seconds", type=float, default=30)
    parser.add_argument("--no-coverage", action="store_true")
    parser.add_argument("--retrieval", choices=("bm25", "hybrid"), default="bm25")
    parser.add_argument("--vector-dir", type=Path, default=Config.vector_dir)
    parser.add_argument("--embedding-model", default=Config.embedding_model)
    parser.add_argument("--assume-top", action="store_true",
                        help="出现歧义时自动采用第一个候选，不交互")
    parser.add_argument("--non-interactive", action="store_true",
                        help="不等待输入；遇到歧义直接返回 clarify JSON")
    return parser


def _dev_parser():
    parser = argparse.ArgumentParser(prog="finlens dev", description="维护与实验命令")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("eval", "ablate"):
        command = sub.add_parser(name)
        command.add_argument("--out", type=Path, default=Path("runs/" + name))
        command.add_argument("--repeat", type=int, default=1)
        command.add_argument("--credentials", type=Path, default=DEFAULT_CREDENTIALS)
        command.add_argument("--model")
        command.add_argument("--append-v1", dest="append_v1", action="store_true")
        command.add_argument("--data", type=Path, default=Config.data_path)
        command.add_argument("--local-only", action="store_true")
        command.add_argument("--limit", type=int, help="只跑前 N 道题（调试/联网消融用）")
        if name == "eval":
            command.add_argument("--no-coverage", action="store_true")
        else:
            command.add_argument("--variant", choices=("coverage", "sources", "retrieval"),
                                 default="coverage")
    command = sub.add_parser("ingest")
    command.add_argument("--manifest", type=Path,
                         default=Path(__file__).parent / "data" / "real_sources.json")
    command.add_argument("--snapshot-dir", type=Path, default=Path("runs/real/raw"))
    command.add_argument("--out", type=Path, default=Path("runs/real/corpus.json"))
    command.add_argument("--report", type=Path, default=Path("runs/real/ingest_report.json"))
    command.add_argument("--fetch", action="store_true")
    command.add_argument("--refresh", action="store_true")
    command = sub.add_parser("index")
    command.add_argument("--data", type=Path, default=Config.data_path)
    command.add_argument("--vector-dir", type=Path, default=Config.vector_dir)
    command.add_argument("--embedding-model", default=Config.embedding_model)
    command = sub.add_parser("search")
    command.add_argument("query")
    command.add_argument("--company", required=True)
    command.add_argument("--data", type=Path, default=Config.data_path)
    command.add_argument("--retrieval", choices=("bm25", "hybrid"), default="bm25")
    command.add_argument("--vector-dir", type=Path, default=Config.vector_dir)
    command.add_argument("--embedding-model", default=Config.embedding_model)
    command.add_argument("--top-k", type=int, default=5)
    command = sub.add_parser("history")
    command.add_argument("--history", type=Path, default=Path("runs/history.jsonl"))
    command.add_argument("--limit", type=int, default=20)
    command.add_argument("--question")
    command.add_argument("--json", action="store_true")
    command = sub.add_parser("forget")
    command.add_argument("--session", default="default")
    command.add_argument("--state-dir", type=Path, default=Path(".finlens"))
    return parser


def _dev(argv):
    parser = _dev_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "history":
            entries = read_history(args.history)
            if args.question:
                entries = [entry for entry in entries
                           if args.question in (entry.get("question") or "")]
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
        if args.command == "forget":
            memory = EntityMemory(args.state_dir / "memory.sqlite3", {})
            memory.forget(args.session)
            print("已清除该会话的公司指代记忆；历史 trace 文件单独保留。")
            return 0
        if args.command == "ingest":
            report = build_corpus(args.manifest, args.snapshot_dir, args.out, args.report,
                                  fetch=args.fetch, refresh=args.refresh)
            print(json.dumps({"documents": report["document_count"], "facts": report["fact_count"],
                              "risks": report["risk_count"], "pending": len(report["pending"]),
                              "corpus": report["corpus"], "report": str(args.report.resolve())},
                             ensure_ascii=False, indent=2))
            return 0
        if args.command == "index":
            corpus = Corpus(args.data)
            index = VectorIndex(corpus.documents, args.vector_dir, args.embedding_model)
            print(json.dumps({"collection": index.collection_name,
                              "documents": index.collection.count(),
                              "fingerprint": index.fingerprint,
                              "vector_dir": str(args.vector_dir)}, ensure_ascii=False, indent=2))
            return 0
        if args.command == "search":
            corpus = Corpus(args.data)
            if args.company not in corpus.companies:
                raise ValueError("unknown company: " + args.company)
            reranker = (HybridReranker(VectorIndex(corpus.documents, args.vector_dir,
                                                   args.embedding_model))
                        if args.retrieval == "hybrid" else Reranker())
            docs, ranking = reranker.rank(args.query, corpus.documents, args.company,
                                          corpus.as_of, args.top_k)
            print(json.dumps({"mode": args.retrieval, "results": [
                {"id": doc.id, "title": doc.title, "source": doc.source,
                 "origin": doc.origin, "locator": doc.locator,
                 "score": next((row for row in ranking["scores"] if row["id"] == doc.id), {})}
                for doc in docs], "candidate_count": ranking["candidate_count"]},
                ensure_ascii=False, indent=2))
            return 0
        _configure_credentials(args.credentials, args.model, args.append_v1)
        sources = _sources(args.local_only)
        config = Config(data_path=args.data, sources=sources)
        if args.command == "eval":
            report = evaluate(args.out, CompatibleChatModel, args.repeat,
                              coverage_enabled=not args.no_coverage, config=config,
                              limit=args.limit)
            print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
            print("Report: " + str((args.out / "report.json").resolve()))
            return 0 if report["summary"]["passed"] == report["summary"]["cases"] else 1
        comparison = ablate(args.out, CompatibleChatModel, args.repeat, config=config,
                            variant=args.variant, limit=args.limit)
        print(json.dumps(comparison["delta"], ensure_ascii=False, indent=2))
        print("Comparison: " + str((args.out / "comparison.json").resolve()))
        return 0
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as exc:
        print("FinLens error: " + str(exc), file=sys.stderr)
        return 2


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "dev":
        return _dev(argv[1:])
    if argv and argv[0] in DEV_COMMANDS:
        return _dev(argv)
    if argv and argv[0] in ("-h", "--help"):
        _main_parser().print_help()
        return 0
    try:
        args = _main_parser().parse_args(argv)
        return _run_question(args)
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as exc:
        print("FinLens error: " + str(exc), file=sys.stderr)
        return 2
