import json
import os
import time
import uuid
from datetime import datetime, timezone


class Trace:
    def __init__(self, directory, session, question, backend):
        self.directory = directory
        self.id = uuid.uuid4().hex
        self.started = time.perf_counter()
        self.data = {
            "schema_version": 1, "run_id": self.id, "session_id": session,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "question": question, "backend": backend,
            "thought_semantics": "short_public_decision_summary_not_private_chain_of_thought",
            "events": [],
        }

    def add(self, kind, step=0, **fields):
        self.data["events"].append({"kind": kind, "step": step,
                                    "elapsed_ms": round((time.perf_counter() - self.started) * 1000, 3), **fields})

    def save(self, result, metrics):
        self.data["result"] = result
        self.data["metrics"] = metrics
        self.directory.mkdir(parents=True, exist_ok=True)
        target = self.directory / (self.id + ".json")
        temporary = target.with_suffix(".tmp")
        # Trace contains user questions/evidence; restrictive permissions by default.
        with os.fdopen(os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
            json.dump(self.data, handle, ensure_ascii=False, indent=2)
        temporary.replace(target)
        return str(target.resolve())
