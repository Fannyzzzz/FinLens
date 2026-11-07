"""Read local credentials without printing them; exercise ONLY the model API.

Accepts JSON, key=value, key: value, or URL/key labels on separate lines.
Never sends this key to a search provider. Uses the real local filing corpus.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from finlens.credentials import load_credentials
from finlens.agent import FinLens
from finlens.config import Config
from finlens.evaluation import evaluate
from finlens.model import CompatibleChatModel


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--append-v3", "--append-v1", dest="append_api_version", action="store_true",
                        help="网关给出的是前缀地址时追加 API 版本路径（方舟 Agent Plan 使用 /v3）")
    parser.add_argument("--eval", action="store_true")
    parser.add_argument("--eval-only", action="store_true", help="只执行真实模型+固定语料评测，不重复联通探针")
    parser.add_argument("--out", type=Path, default=Path("runs/live-smoke"))
    args = parser.parse_args()
    load_credentials(args.credentials)
    if args.append_api_version:
        base = os.environ["FINLENS_API_BASE"].rstrip("/")
        suffix = "/v3" if base.endswith("/api/plan") else "/v1"
        if not base.endswith(("/v1", "/v3")):
            os.environ["FINLENS_API_BASE"] = base + suffix
    os.environ["FINLENS_MODEL"] = args.model
    def progress(row):
        print(json.dumps({"case": row["id"], "passed": row["passed"], "latency_ms": row["latency_ms"],
                          "failed_checks": [k for k, v in row["checks"].items() if not v]}, ensure_ascii=False), flush=True)
    if args.eval_only:
        report = evaluate(args.out / "eval", CompatibleChatModel, progress=progress)
        print(json.dumps(report["summary"], ensure_ascii=False, indent=2), flush=True)
        return 0 if report["summary"]["passed"] == report["summary"]["cases"] else 1
    model = CompatibleChatModel()
    started = time.perf_counter()
    response = model.complete("Reply only FINLENS_OK.", {"task": "connection_test"}, timeout=30, output_tokens=128)
    connection = {"model": args.model, "transport_ok": True, "content_nonempty": bool(response.strip()),
                  "sentinel_received": "FINLENS_OK" in response, "latency_ms": round((time.perf_counter() - started) * 1000, 3)}
    print(json.dumps({"connection": connection}, ensure_ascii=False), flush=True)
    args.out.mkdir(parents=True, exist_ok=True)
    config = Config(sources=("local",), trace_dir=args.out / "traces",
                    state_dir=args.out / "state", timeout_seconds=30, deadline_seconds=120)
    answer = FinLens(config, model).ask("查宁德时代2026年上半年营业收入和归母净利润", session="live-smoke")
    summary = {"connection": connection, "data_mode": "real_corpus_local_only", "agent": {
        "status": answer.status, "conflicts": len(answer.conflicts), "metrics": answer.metrics, "trace": answer.trace_path,
        "answer": answer.text}}
    (args.out / "smoke.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary["agent"], ensure_ascii=False, indent=2), flush=True)
    if args.eval:
        report = evaluate(args.out / "eval", CompatibleChatModel, progress=progress)
        print(json.dumps(report["summary"], ensure_ascii=False, indent=2), flush=True)
        return 0 if report["summary"]["passed"] == report["summary"]["cases"] else 1
    return 0 if connection["content_nonempty"] and answer.status == "ok" else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        # Don't surface raw input, headers or provider bodies in stack traces.
        print("Live test failed: " + type(exc).__name__ + ": " + str(exc), file=sys.stderr)
        raise SystemExit(2)
