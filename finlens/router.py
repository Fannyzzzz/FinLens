import re
from dataclasses import dataclass


ALIASES = {
    "revenue": ("营收", "营业收入", "收入"),
    "net_profit": ("归母净利润", "净利润", "利润"),
    "liabilities": ("负债", "债务"),
    "operating_cashflow": ("现金流", "现金流量"),
}
RISK_TOPICS = {
    "原材料": ("原材料", "锂价", "材料价格"),
    "政策": ("政策", "监管"),
    "竞争": ("竞争", "价格战"),
    "宏观": ("宏观", "经济波动"),
    "技术": ("技术", "研发"),
}


def requested_metrics(question):
    metrics = [metric for metric, words in ALIASES.items() if any(word in question for word in words)]
    if "盈利" in question:
        for metric in ("revenue", "net_profit"):
            if metric not in metrics:
                metrics.append(metric)
    return metrics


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
    return [name for name, aliases in RISK_TOPICS.items() if any(alias in question for alias in aliases)]


@dataclass
class Route:
    name: str
    reason: str


class Router:
    def route(self, question):
        metrics = requested_metrics(question)
        complex_terms = ("分析", "风险", "比较", "对比", "同比", "环比", "新闻", "最新", "近期", "研报", "结合", "核验", "交叉", "冲突", "盈利", "趋势")
        if len(metrics) == 1 and not any(word in question for word in complex_terms):
            return Route("simple", "单一财务指标，可由固定财报查询流程回答")
        return Route("react", "需要多源证据、比较或风险分析")
