"""Metric registry: the data-driven replacement for hardcoded metric enums.

Three tiers: tier 1 metrics are extracted directly from disclosure tables using
per-metric row patterns and table anchors; tier 2 metrics are derived from
tier-1 facts via registered formulas; everything else goes through the open
extraction layer (P3.5) or an honest "not located" answer.

The registry is DATA (finlens/data/metric_registry.json). Adding a metric is a
data edit, never a code change.
"""
import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


_REGISTRY_PATH = Path(__file__).parent / "data" / "metric_registry.json"


@lru_cache(maxsize=1)
def _load():
    raw = json.loads(_REGISTRY_PATH.read_text(encoding="utf-8"))
    entries = {}
    order = []
    for row in raw["metrics"]:
        entry = dict(row)
        if entry.get("extraction") and entry["extraction"].get("pdf_row"):
            entry["pdf_row_re"] = re.compile(entry["extraction"]["pdf_row"])
        entries[entry["id"]] = entry
        order.append(entry["id"])
    raw["entries"] = entries
    raw["order"] = order
    return raw


def reload_registry():
    _load.cache_clear()


def _entry(metric_id):
    entry = _load()["entries"].get(metric_id)
    if entry is None:
        raise KeyError("unknown metric id: %s" % metric_id)
    return entry


def all_ids():
    return list(_load()["order"])


def direct_ids():
    return [mid for mid in all_ids() if _entry(mid)["tier"] == 1]


def derived_ids():
    return [mid for mid in all_ids() if _entry(mid)["tier"] == 2]


def iter_all():
    """(id, entry) in registry order; entries are internal dicts, do not mutate."""
    for mid in all_ids():
        yield mid, _entry(mid)


def iter_direct():
    for mid in direct_ids():
        yield mid, _entry(mid)


def entry(metric_id):
    return dict(_entry(metric_id))


def name(metric_id):
    return _entry(metric_id)["name"]


def names_map():
    return {mid: _entry(mid)["name"] for mid in all_ids()}


def synonyms(metric_id):
    return list(_entry(metric_id)["synonyms"])


def pdf_row_pattern(metric_id):
    entry = _entry(metric_id)
    pattern = entry.get("pdf_row_re")
    if pattern is None:
        raise KeyError("metric %s has no pdf_row extraction" % metric_id)
    return pattern


def table_kind(metric_id):
    extraction = _entry(metric_id).get("extraction") or {}
    return extraction.get("table")


def extraction_config(metric_id):
    extraction = _entry(metric_id).get("extraction")
    return dict(extraction) if extraction else None


def web_label(metric_id):
    entry = _entry(metric_id)
    if entry.get("web_label"):
        return entry["web_label"]
    return entry["name"]


def derived_config(metric_id):
    entry = _entry(metric_id)
    return dict(entry["derived"]) if entry.get("derived") else None


def register_open_metric(label):
    """Register a tier-3 open metric (runtime only, not persisted to disk).

    The label is the row name as written in disclosure tables (e.g. 研发费用);
    open facts use id "open:<label>" so citations stay stable across runs.
    """
    label = (label or "").strip()
    if not 2 <= len(label) <= 20:
        raise ValueError("open metric label must be 2-20 characters")
    banned = set("{}[]<>\\|^*`")
    if any(ch in banned for ch in label):
        raise ValueError("open metric label contains banned characters")
    # Metric id IS the label: spec tags, coverage rows and fact.metric all use
    # the same string, and a label equal to a registry id cannot occur (it
    # would have resolved as a registry metric instead of reaching open tier).
    data = _load()
    if label not in data["entries"]:
        data["entries"][label] = {"id": label, "name": label, "tier": 3,
                                  "synonyms": [label], "extraction": None,
                                  "derived": None, "open": True}
        data["order"].append(label)
    return label


def is_open_metric(metric_id):
    entry = _load()["entries"].get(metric_id)
    return bool(entry and entry.get("open"))


def agg(metric_id):
    """flow / stock / ratio — whether period-interval subtraction is legal."""
    for entry in _load()["metrics"]:
        if entry["id"] == metric_id:
            return entry.get("agg", "stock")
    return "stock"


def interim_unsupported():
    """Metrics not yet covered by any tier; asking for them clarifies (for now)."""
    return list(_load()["interim_unsupported"])


def resolve_word(word):
    """Map a metric word/id to a registry id; exact id/name wins, then longest synonym."""
    if not word:
        return None
    for mid in all_ids():
        if word == mid or word == name(mid):
            return mid
    best = None
    for mid in all_ids():
        for synonym in synonyms(mid):
            if word == synonym or word in synonym or synonym in word:
                length = len(synonym)
                if best is None or length > best[1]:
                    best = (mid, length)
    return best[0] if best else None


@dataclass
class DerivedNeed:
    metric_id: str
    requires: tuple


def derived_requirements(metric_id):
    config = derived_config(metric_id)
    if not config:
        return None
    return DerivedNeed(metric_id=metric_id, requires=tuple(config["requires"]))
