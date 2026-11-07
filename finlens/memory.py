import json
import re
import sqlite3
from datetime import datetime, timezone

from .retrieval import extractive_excerpt


def estimate_tokens(value):
    """UTF-8 byte upper estimate for byte-tokenizers; not billing-token precision."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return len(text.encode("utf-8"))


class EntityMemory:
    """Persist model-confirmed entities per session; never gate on the local corpus."""
    def __init__(self, path, companies):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.companies = companies
        with sqlite3.connect(str(path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS entities (session TEXT PRIMARY KEY, company TEXT NOT NULL, updated_at TEXT NOT NULL)")

    def forget(self, session):
        with sqlite3.connect(str(self.path)) as db:
            db.execute("DELETE FROM entities WHERE session=?", (session,))

    def get(self, session):
        with sqlite3.connect(str(self.path)) as db:
            row = db.execute("SELECT company FROM entities WHERE session=?", (session,)).fetchone()
        return row[0] if row else None

    def resolve_context(self, question, session):
        """Return memory only for an anaphoric follow-up; explicit entities go to the model."""
        # “他/她” are common colloquial substitutes for 它 in follow-ups;
        # exclude “其他/其它” so an unrelated question is not resolved by memory.
        pronoun = re.search(r"(?<!其)(?:它|他|她)(?:们)?|该公司|这家公司|这家企业|那家公司", question)
        residual = question[:pronoun.start()] + question[pronoun.end():] if pronoun else question
        # Remove the anaphoric phrase before looking for a named entity; otherwise
        # “那家公司呢” would count as an explicit “...公司” mention.
        explicit_marker = re.search(r"[\u4e00-\u9fffA-Za-z0-9·]{2,}(?:公司|集团|股份|有限责任公司|有限公司|新能源|储能|光伏|汽车|科技)", residual)
        if pronoun and not explicit_marker:
            previous = self.get(session)
            if previous:
                return previous, "session_memory"
        return None, "model_entity_extraction"

    def remember(self, company, session):
        if not isinstance(company, str) or not company.strip() or len(company) > 100:
            return False
        with sqlite3.connect(str(self.path)) as db:
            db.execute("INSERT OR REPLACE INTO entities VALUES (?, ?, ?)",
                       (session, company.strip(), datetime.now(timezone.utc).isoformat()))
        return True

    def resolve_for_simulator(self, question, session):
        """Deterministic demo-only entity extraction; live requests use the LLM."""
        hits = [name for name, aliases in self.companies.items()
                if any(alias in question for alias in [name] + aliases)]
        if len(hits) == 1:
            self.remember(hits[0], session)
            return hits[0], "simulator_entity_extraction"
        return self.resolve_context(question, session)


class ContextBudgetError(ValueError):
    pass


class ContextMemory:
    def __init__(self, config):
        self.config = config
        self.observations = []
        self.compressions = 0
        self.observation_compressions = 0
        self.packet_truncations = 0
        self.max_input_tokens = 0

    def observe(self, tool, arguments, result, query):
        documents = []
        for doc in result.documents:
            documents.append({
                "id": doc.id, "source": doc.source,
                "excerpt": extractive_excerpt(doc.text, query, 450),
            })
        entry = {"tool": tool, "arguments": dict(arguments), "status": result.status,
                 "error": result.error, "retryable": result.retryable, "documents": documents,
                 "compressed": False}
        original = sum(estimate_tokens(d.text) for d in result.documents)
        while estimate_tokens(entry) > self.config.observation_tokens and documents:
            documents.pop()
        if estimate_tokens(entry) > self.config.observation_tokens:
            entry["arguments"] = {k: v[:40] for k, v in arguments.items()}
            entry["error"] = result.error[:100] if result.error else None
        if estimate_tokens(entry) > self.config.observation_tokens:
            entry["arguments"] = {}
            entry["error"] = result.error[:60] if result.error else None
        compressed = original > sum(estimate_tokens(d["excerpt"]) for d in documents)
        self.compressions += int(compressed)
        self.observation_compressions += int(compressed)
        entry["compressed"] = compressed
        self.observations.append(entry)
        return entry

    def build(self, system, base, evidence):
        """Reserve output + message framing; keep most recent error/observation.

        Immutable facts are in the separate verifier store; model context only
        contains a bounded view. Missing catalog entries cannot be cited by model.
        """
        packet = dict(base)
        packet["evidence"] = list(evidence)
        packet["observations"] = list(self.observations[-4:])
        limit = self.config.context_tokens - self.config.output_tokens

        def size():
            return estimate_tokens(system) + estimate_tokens(packet) + 128

        before = size()
        while size() > limit and len(packet["observations"]) > 1:
            packet["observations"].pop(0)
        if size() > limit and packet["observations"]:
            packet["observations"][-1] = {k: v for k, v in packet["observations"][-1].items() if k != "documents"}
        while size() > limit and packet["evidence"]:
            packet["evidence"].pop()
        if size() > limit:
            raise ContextBudgetError("fixed prompt exceeds input budget")
        packet["context_truncated"] = size() < before
        # Account for the final flag as well; don't silently overflow.
        while size() > limit and packet["evidence"]:
            packet["evidence"].pop()
        if size() > limit:
            raise ContextBudgetError("prompt framing exceeds input budget")
        self.compressions += int(packet["context_truncated"])
        self.packet_truncations += int(packet["context_truncated"])
        self.max_input_tokens = max(self.max_input_tokens, size())
        return packet
