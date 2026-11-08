"""Legacy question-parsing helpers.

These keyword/regex parsers are the FALLBACK path used when the QuerySpec
model call (P3) is unavailable or returns an invalid spec. They are scheduled
for demotion: the metric vocabulary lives in the metric registry (P1) and
question understanding moves to the model-backed QuerySpec layer (P3). Nothing
here should gain new keywords.
"""
import re

from . import metrics_registry


def requested_metrics(question):
    """Legacy keyword extraction; superseded by QuerySpec but kept as fallback."""
    metrics = []
    for metric_id, entry in metrics_registry.iter_all():
        if any(word in question for word in entry["synonyms"]):
            if metric_id == "net_profit" and any(
                    label in question for label in ("扣非", "扣除非经常性损益", "利润总额", "营业利润", "毛利")):
                if not any(word in question for word in ("归属于上市公司股东的净利润", "归母净利润")):
                    continue
            metrics.append(metric_id)
    if "盈利" in question:
        for metric in ("revenue", "net_profit"):
            if metric not in metrics:
                metrics.append(metric)
    return metrics


def unsupported_metrics(question):
    """Metrics still outside all tiers (interim list from the registry)."""
    return [name for name in metrics_registry.interim_unsupported()
            if name in question]


def requested_period(question):
    match = re.search(r"20\d{2}(?:H[12]|Q[1-4]|FY)", question, re.I)
    if match:
        return match.group(0).upper()
    match = re.search(r"(20\d{2})\s*年?\s*(?:第?([一二三四1234])季度|上半年|半年度|年度|全年)", question)
    if not match:
        return None
    suffix = match.group(2)
    if suffix:
        return match.group(1) + "Q" + str("一二三四".index(suffix) + 1 if suffix in "一二三四" else int(suffix))
    return match.group(1) + ("H1" if "上半年" in match.group(0) or "半年度" in match.group(0) else "FY")


def requested_risk_topics(question):
    """Legacy risk-topic keywords; QuerySpec carries free-text risk_hint instead."""
    topics = {
        "原材料": ("原材料", "锂价", "材料价格"),
        "政策": ("政策", "监管"),
        "竞争": ("竞争", "价格战"),
        "宏观": ("宏观", "经济波动"),
        "技术": ("技术", "研发"),
    }
    return [name for name, aliases in topics.items() if any(alias in question for alias in aliases)]
