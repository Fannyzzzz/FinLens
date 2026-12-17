"""Structured JSON trace writer for every FinLens ReAct run."""
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path


class Trace:
    def __init__(self, directory: Path, session: str, question: str, backend: str):
        self.directory = Path(directory)
        self.id = uuid.uuid4().hex
        self.started = time.perf_counter()
        self.data = {
            "schema_version": 2,
            "run_id": self.id,
            "session_id": session,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "question": question,
            "backend": backend,
            "events": [],
        }

    def add(self, kind: str, step: int = 0, **fields):
        self.data["events"].append(
            {
                "kind": kind,
                "step": step,
                "elapsed_ms": round((time.perf_counter() - self.started) * 1000, 3),
                **fields,
            }
        )

    def save(self, result: dict, metrics: dict) -> str:
        self.data["result"] = result
        self.data["metrics"] = metrics
        self.directory.mkdir(parents=True, exist_ok=True)
        target = self.directory / (self.id + ".json")
        temporary = target.with_suffix(".tmp")
        with os.fdopen(
            os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
            "w",
            encoding="utf-8",
        ) as handle:
            json.dump(self.data, handle, ensure_ascii=False, indent=2)
        temporary.replace(target)
        return str(target.resolve())
