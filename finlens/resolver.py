"""Company / metric / period resolution before retrieval.

The point is explicit: resolve to the canonical entity and metric when possible;
ask the user (status=clarify) when multiple entities match or when the requested
metric is not one of the four evidence-backed metrics. Unknown entities are not
blocked here: the live web search is allowed to resolve them.
"""
import re
from dataclasses import dataclass, field

from .router import requested_metrics, requested_period, unsupported_metrics
from .schema import METRICS


_SHORT_ALIASES = {
    "宁德时代": ("宁德", "CATL"),
    "比亚迪": ("BYD",),
    "贵州茅台": ("茅台", "600519"),
    "美的集团": ("美的", "Midea", "000333"),
    "隆基绿能": ("隆基", "LONGi", "601012"),
}
_LEADING = re.compile(
    r"^(?:请问|请帮我|请|帮我|麻烦|我想|想|查一下|查一查|查查|查询|查|分析|看看|结合财报和新闻|"
    r"结合财报|结合新闻|结合|一下)+")
_PERIOD_SUFFIX = re.compile(r"20\d{2}\s*年?.*$")
_METRIC_SUFFIX = re.compile(r"的?(?:营业收入|营收|归母净利润|净利润|负债总额|负债|债务|现金流|盈利|毛利率).*$")
_NAME = re.compile(r"[\u4e00-\u9fffA-Za-z0-9·]{2,30}(?:公司|集团|股份|有限责任公司|有限公司|新能源|储能|光伏|汽车|科技)")
_BEFORE_METRIC = re.compile(
    r"([\u4e00-\u9fffA-Za-z0-9·]{2,20}?)(?=的?(?:营业收入|营收|归母净利润|净利润|负债总额|负债|债务|"
    r"现金流|经营活动|盈利|毛利率))")
_BEFORE_YEAR = re.compile(r"([\u4e00-\u9fffA-Za-z0-9·]{2,20})20\d{2}")
_TICKER = re.compile(r"\b\d{6}\b")


@dataclass
class CompanyResolution:
    company: str = ""
    candidates: list = field(default_factory=list)
    clarify: bool = False
    reason: str = ""


@dataclass
class MetricResolution:
    metrics: list = field(default_factory=list)
    unsupported: list = field(default_factory=list)
    clarify: bool = False
    reason: str = ""


@dataclass
class Resolution:
    company: CompanyResolution
    metric: MetricResolution
    period: str = ""
    clarify: bool = False
    question: str = ""

    def to_dict(self):
        return {
            "company": self.company.company,
            "company_candidates": self.company.candidates,
            "company_reason": self.company.reason,
            "metrics": self.metric.metrics,
            "unsupported_metrics": self.metric.unsupported,
            "period": self.period,
            "clarify": self.clarify,
        }

    def clarify_payload(self):
        if self.company.clarify:
            return {
                "clarify_kind": "company",
                "message": "无法唯一确定公司，请选择：",
                "candidates": self.company.candidates,
            }
        return {
            "clarify_kind": "metric",
            "message": "目前只支持营业收入、归母净利润、负债总额、经营活动现金流量净额。请选择要查询的指标：",
            "candidates": [{"name": METRICS[metric], "value": metric} for metric in METRICS],
        }


class Resolver:
    def __init__(self, corpus):
        self.corpus = corpus
        self._names = {}
        for company, aliases in corpus.companies.items():
            names = [company]
            names.extend(_SHORT_ALIASES.get(company, ()))
            names.extend(aliases)
            for name in names:
                if name:
                    self._names.setdefault(name.casefold(), []).append(company)

    def resolve(self, question, memory_company=""):
        company = self.company(question, memory_company)
        metric = self.metrics(question)
        return Resolution(company=company, metric=metric, period=requested_period(question) or "",
                          clarify=company.clarify or metric.clarify, question=question)

    def company(self, question, memory_company=""):
        if memory_company:
            return CompanyResolution(company=memory_company, reason="session_memory")
        folded = question.casefold()
        candidates = []
        for name, companies in self._names.items():
            if name and name in folded:
                for company in companies:
                    if company not in candidates:
                        candidates.append(company)
        ticker = _TICKER.search(question)
        if ticker:
            for name, companies in self._names.items():
                if ticker.group(0).casefold() in name:
                    for company in companies:
                        if company not in candidates:
                            candidates.append(company)
        if len(candidates) == 1:
            return CompanyResolution(company=candidates[0], reason="local_alias_match")
        if len(candidates) > 1:
            return CompanyResolution(candidates=self._candidate_rows(candidates),
                                     clarify=True, reason="ambiguous_local_alias")
        heuristic = self._heuristic(question)
        if heuristic:
            return CompanyResolution(company=heuristic, reason="heuristic_extraction")
        return CompanyResolution(reason="no_company")

    def metrics(self, question):
        supported = requested_metrics(question)
        unsupported = unsupported_metrics(question)
        reason = ""
        if unsupported and not supported:
            reason = "unsupported_metric: " + ",".join(unsupported)
        return MetricResolution(metrics=supported, unsupported=unsupported,
                                clarify=bool(unsupported and not supported), reason=reason)

    def _candidate_rows(self, candidates):
        rows = []
        for company in candidates:
            tickers = [alias for alias in self.corpus.companies.get(company, []) if _TICKER.fullmatch(alias)]
            rows.append({"name": company,
                         "ticker": tickers[0] if tickers else "",
                         "aliases": list(self.corpus.companies.get(company, []))})
        return rows

    def _heuristic(self, question):
        for pattern in (_NAME, _BEFORE_METRIC, _BEFORE_YEAR):
            match = pattern.search(question)
            if not match:
                continue
            candidate = self._clean(match.group(1) if pattern is not _NAME else match.group(0))
            if 2 <= len(candidate) <= 30 and candidate not in ("上半年", "下半年", "财报", "基本面"):
                return candidate
        return ""

    @staticmethod
    def _clean(value):
        text = value.strip(" 的，,:：？?！!。；;")
        text = _LEADING.sub("", text)
        text = _PERIOD_SUFFIX.sub("", text)
        text = _METRIC_SUFFIX.sub("", text)
        return text.strip(" 的，,:：？?！!。；;")
