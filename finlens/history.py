"""Append-only local run history and human-readable answer files."""
import json
import os
import shlex
import sys
from datetime import datetime
from pathlib import Path


def _safe_text(value):
    """Make web/PDF text writable even if a source decoded into lone surrogates."""
    if not isinstance(value, str):
        return value
    return value.encode("utf-8", "replace").decode("utf-8")


def _command():
    """Prefer the operator-facing wrapper command; fall back to the CLI argv."""
    explicit = os.environ.get("FINLENS_COMMAND")
    if explicit:
        return explicit
    argv = list(sys.argv)
    if argv and argv[0].endswith("__main__.py"):
        return shlex.join(["python3", "-m", "finlens"] + argv[1:])
    return shlex.join(argv)


def _trace_snapshots(trace_path):
    """Read fetched snapshot paths from the trace without trusting its result text."""
    try:
        data = json.loads(Path(trace_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    rows = {}
    for event in data.get("events", []):
        if not isinstance(event, dict) or event.get("kind") != "SearchProvider":
            continue
        provider = event.get("provider")
        for item in event.get("fetched_sources") or []:
            if not isinstance(item, dict):
                continue
            key = item.get("document_id") or item.get("snapshot_path") or item.get("url")
            if not key:
                continue
            rows[key] = {
                "document_id": _safe_text(item.get("document_id")),
                "url": _safe_text(item.get("url")),
                "snapshot_path": _safe_text(item.get("snapshot_path")),
                "sha256": item.get("sha256"),
                "provider": provider,
                "content_type": item.get("content_type"),
                "extracted_facts": item.get("extracted_facts", 0),
            }
    return list(rows.values())


def _answer_snapshots(answer):
    rows = {}
    for source in getattr(answer, "sources", []) or []:
        if not isinstance(source, dict):
            continue
        path = source.get("snapshot_path")
        if not path:
            continue
        rows[path] = {
            "document_id": _safe_text(source.get("id")),
            "url": _safe_text(source.get("locator")),
            "snapshot_path": _safe_text(path),
            "sha256": source.get("snapshot_sha256"),
            "provider": None,
            "content_type": None,
            "extracted_facts": None,
        }
    return list(rows.values())


def record(history_path, question, answer, mode, session, command=None):
    """Append one run and write a readable answer copy.

    The trace remains the authoritative machine-readable record. This index is
    deliberately small so it is cheap to inspect and safe to append per run.
    """
    history_path = Path(history_path)
    history_path.parent.mkdir(parents=True, exist_ok=True)
    trace_path = Path(answer.trace_path)
    try:
        trace_path = trace_path.resolve()
    except OSError:
        pass

    snapshots = {row.get("snapshot_path"): row for row in _trace_snapshots(trace_path) if row.get("snapshot_path")}
    for row in _answer_snapshots(answer):
        snapshots.setdefault(row.get("snapshot_path"), row)
    snapshots = list(snapshots.values())

    answers_dir = history_path.parent / "answers"
    answers_dir.mkdir(parents=True, exist_ok=True)
    answer_path = answers_dir / (trace_path.stem + ".md")
    command = _safe_text(command or _command())
    question = _safe_text(question)
    mode = _safe_text(mode)
    session = _safe_text(session)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    answer_path.write_text(
        "# " + question + "\n\n"
        "- 时间: " + now + "\n"
        "- 模式: " + str(mode) + "\n"
        "- 状态: " + str(answer.status) + "\n"
        "- 命令: " + command + "\n"
        "- Trace: " + str(trace_path) + "\n\n"
        + _safe_text(answer.text) + "\n",
        encoding="utf-8", errors="replace")

    metrics = getattr(answer, "metrics", {}) or {}
    entry = {
        "time": now,
        "mode": mode,
        "session": session,
        "question": question,
        "command": command,
        "status": answer.status,
        "route": answer.route,
        "company": answer.company,
        "trace_path": str(trace_path),
        "answer_path": str(answer_path.resolve()),
        "snapshot_count": len(snapshots),
        "snapshots": snapshots,
        "metrics": {name: metrics.get(name) for name in (
            "latency_ms", "model_calls", "tool_calls", "search_provider_calls",
            "provider_prompt_tokens", "provider_completion_tokens", "conflict_count")},
    }
    with history_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def read(history_path):
    """Read valid JSONL entries; ignore a partially written final line."""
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


def format_entry(entry, index=None):
    prefix = ("#%d " % index) if index is not None else ""
    lines = ["%s%s [%s] %s  %s" % (
        prefix, entry.get("time", "unknown-time"), entry.get("mode", "unknown-mode"),
        entry.get("status", "unknown-status"), entry.get("question", ""))]
    lines.append("  trace:  " + str(entry.get("trace_path", "")))
    lines.append("  answer: " + str(entry.get("answer_path", "")))
    snapshots = entry.get("snapshots") or []
    if snapshots:
        lines.append("  本地文件: %d 个" % len(snapshots))
        for row in snapshots[:3]:
            lines.append("    - %s -> %s" % (row.get("document_id") or "?", row.get("snapshot_path") or "?"))
        if len(snapshots) > 3:
            lines.append("    ... 其余 %d 个见 trace/--json" % (len(snapshots) - 3))
    else:
        lines.append("  本地文件: 0 个")
    command = entry.get("command")
    if command:
        lines.append("  command: " + command)
    return "\n".join(lines)
