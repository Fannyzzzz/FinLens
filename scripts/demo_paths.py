"""Three reproducible interview demos; no API key or network required."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from finlens.agent import FinLens
from finlens.config import Config
from finlens.model import DemoModel
from finlens.tools import Corpus, ToolRegistry


ROOT = Path(__file__).resolve().parents[1]
TRACE_DIR = ROOT / "runs" / "demo-traces"
STATE_DIR = ROOT / ".finlens" / "demo-state"


def demo_config(data_path=None):
    return Config(data_path=data_path or Config.data_path,
                  state_dir=STATE_DIR, trace_dir=TRACE_DIR)


def print_metrics(answer):
    print("\n[指标] status=%s route=%s model_calls=%d tool_calls=%d conflicts=%d"
          % (answer.status, answer.route, answer.metrics["model_calls"],
             answer.metrics["tool_calls"], len(answer.conflicts)))
    print("[Trace] " + answer.trace_path)


def path_conflict():
    """Path 1: multi-source conflict and evidence-bound rendering."""
    print("\n" + "=" * 72)
    print("路径 1：多源冲突与证据校验（合成数据，离线 DemoModel）")
    print("=" * 72)
    agent = FinLens(demo_config())
    agent.memory.forget("demo-conflict")
    answer = agent.ask(
        "结合财报和最新新闻，分析星河新能源近期盈利状况和潜在风险",
        session="demo-conflict")
    print(answer.text)
    print_metrics(answer)


def path_real_filing():
    """Path 2: real PDF snapshot with page-level provenance."""
    print("\n" + "=" * 72)
    print("路径 2：真实财报快照与页码溯源（离线 DemoModel）")
    print("=" * 72)
    agent = FinLens(demo_config(ROOT / "runs" / "real" / "corpus.json"))
    agent.memory.forget("demo-real")
    answer = agent.ask(
        "查宁德时代2026年上半年的营业收入和归母净利润",
        session="demo-real")
    print(answer.text)
    print_metrics(answer)


def path_reflection():
    """Path 3: empty tool result becomes an Observation, then channel switch."""
    print("\n" + "=" * 72)
    print("路径 3：错误恢复与反思（注入 news_search 空结果）")
    print("=" * 72)
    config = demo_config()
    corpus = Corpus(config.data_path)
    registry = ToolRegistry(corpus, faults={"news_search": ["empty"]})
    agent = FinLens(config, DemoModel(), registry)
    agent.memory.forget("demo-recovery")
    answer = agent.ask("结合财报和新闻分析星河新能源盈利风险", session="demo-recovery")
    print(answer.text)
    print_metrics(answer)
    events = json.loads(Path(answer.trace_path).read_text(encoding="utf-8"))["events"]
    print("\n[决策链]")
    for event in events:
        if event["kind"] == "Action":
            print("  Action      step=%s tool=%s" % (event["step"], event["tool"]))
        elif event["kind"] == "Observation":
            print("  Observation step=%s tool=%s status=%s error=%s"
                  % (event["step"], event["tool"], event["status"],
                     event.get("error") or "-"))
        elif event["kind"] == "Verification":
            print("  Verification conflicts=%d" % len(event.get("conflicts", [])))
    print("\n[讲解点] news_search 的空结果回灌为 Observation，下一步切到 report_search；"
          "8亿元与80000万元归一化后相同，因此不会误报冲突。")


PATHS = {
    "1": path_conflict,
    "2": path_real_filing,
    "3": path_reflection,
}


def main(argv=None):
    parser = argparse.ArgumentParser(description="FinLens 离线面试演示路径")
    parser.add_argument("--path", choices=("1", "2", "3", "all"), default="all",
                        help="只运行一条路径，或 all 依次运行三条")
    args = parser.parse_args(argv)
    selected = ("1", "2", "3") if args.path == "all" else (args.path,)
    for name in selected:
        PATHS[name]()
    print("\n完成。trace 位于 %s" % TRACE_DIR)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
