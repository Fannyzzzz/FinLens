"""Reproducible interview demo; no keys or network needed."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from finlens.agent import FinLens


if __name__ == "__main__":
    agent = FinLens()
    agent.memory.forget("interview-demo")
    questions = [
        "查一下A公司营收",
        "那它的负债呢？",
        "帮我结合财报和最新新闻，分析星河新能源近期的盈利状况和潜在风险。",
    ]
    for question in questions:
        answer = agent.ask(question, session="interview-demo")
        print("\n用户：" + question)
        print(answer.text)
        print("route=%s; model_calls=%d; trace=%s" % (answer.route, answer.metrics["model_calls"], answer.trace_path))
