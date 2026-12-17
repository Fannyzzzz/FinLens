"""Append-only local run history and human-readable answer snapshots."""
import json
from datetime import datetime
from pathlib import Path


def _safe_text(value):
    if not isinstance(value, str):
        return value
    return value.encode("utf-8", "replace").decode("utf-8")


def record(history_path: Path, question: str, response, session: str = "default"):
    history_path = Path(history_path)
    history_path.parent.mkdir(parents=True, exist_ok=True)
    trace_path = Path(response.trace_path)
    answers_dir = history_path.parent / "answers"
    answers_dir.mkdir(parents=True, exist_ok=True)
    answer_path = answers_dir / (trace_path.stem + ".md")
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    answer_path.write_text(
        f"# {_safe_text(question)}\n\n"
        f"- 时间: {now}\n"
        f"- 状态: {response.status}\n"
        f"- 公司: {response.company or '未指定'}\n"
        f"- Trace: {trace_path}\n\n"
        f"{_safe_text(response.text)}\n",
        encoding="utf-8",
        errors="replace",
    )
    entry = {
        "time": now,
        "session": _safe_text(session),
        "question": _safe_text(question),
        "status": response.status,
        "company": response.company,
        "trace_path": str(trace_path),
        "answer_path": str(answer_path.resolve()),
        "metrics": response.metrics,
    }
    with history_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def read(history_path: Path):
    history_path = Path(history_path)
    if not history_path.exists():
        return []
    entries = []
    for line in history_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            entries.append(row)
    return entries
