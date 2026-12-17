"""Report periods as quarter intervals.

A period is a (year, start_quarter, end_quarter) range. Every natural-language
expression maps onto one range, so no new vocabulary needs a new format:

    2026Q3      单季        2026Q1-Q2  = 上半年
    2026Q1-Q3   = 前三季度   2026Q3-Q4  = 下半年
    2026Q1-Q4   = 全年       2026Q2-Q3  = 第二三季度

Aliases (H1/FY/M9) are display forms only; internally everything is a range.
When a requested range is absent from the corpus, callers should offer
``available_alternatives`` instead of silently mixing periods.
"""
import re
from dataclasses import dataclass, field

CN_DIGIT = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
            "七": 7, "八": 8, "九": 9, "十": 10, "1": 1, "2": 2, "3": 3, "4": 4}
CN_COUNT = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
            "七": 7, "八": 8, "九": 9, "十": 10}
RELATIVE_YEAR = {"去年": -1, "上年": -1, "今年": 0, "本年": 0, "前年": -2}
RANGE_RE = re.compile(r"^20(\d{2})(?:Q([1-4])(?:-Q([1-4]))?|(H[12]|FY))$", re.I)


def canonical(year, start, end):
    """Build a canonical period string using the legacy format for compat.

    Q1-Q2 → H1, Q3-Q4 → H2, Q1-Q4 → FY, single quarter → QN.
    """
    lo, hi = min(start, end), max(start, end)
    if lo == hi:
        return "%dQ%d" % (year, lo)
    if (lo, hi) == (1, 2):
        return "%dH1" % year
    if (lo, hi) == (3, 4):
        return "%dH2" % year
    if (lo, hi) == (1, 4):
        return "%dFY" % year
    return "%dQ%d-Q%d" % (year, lo, hi)


def parse_range(period):
    """('2026Q1-Q3') -> (2026, 1, 3); '2026H1' -> (2026, 1, 2); '2025H2' -> (2025, 3, 4); '2025FY' -> (2025, 1, 4)."""
    if not isinstance(period, str):
        return None
    match = RANGE_RE.match(period.strip().upper())
    if not match:
        return None
    year = 2000 + int(match.group(1))
    if match.group(4):
        special = match.group(4).upper()
        if special == "H1":
            return year, 1, 2
        if special == "H2":
            return year, 3, 4
        if special == "FY":
            return year, 1, 4
    start = int(match.group(2))
    end = int(match.group(3)) if match.group(3) else start
    return year, min(start, end), max(start, end)


def is_period(text):
    return parse_range(text) is not None


def period_order(period):
    """Sort key: (year, end_month, tiebreak) — later and longer sorts higher.

    Handles both legacy format (2026H1/Q3/FY) and range format (2026Q1-Q3).
    """
    match = re.match(r"20(\d{2})(H[12]|Q[1-4]|FY|Q[1-4]-Q[1-4])", period or "", re.I)
    if not match:
        return (0, 0, 0)
    year = 2000 + int(match.group(1))
    suffix = match.group(2).upper()
    end_month = {"Q1": 3, "Q2": 6, "Q3": 9, "Q4": 12,
                 "H1": 6, "H2": 12, "FY": 12}.get(suffix.split("-")[-1], 12)
    tiebreak = {"FY": 3, "H2": 2, "Q4": 2}.get(suffix.split("-")[-1], 1)
    if "-" in suffix:
        tiebreak = 2
    return (year, end_month, tiebreak)


def period_label(period):
    """Human label for answers and traces."""
    parsed = parse_range(period)
    if not parsed:
        return period
    year, start, end = parsed
    if start == end:
        return "%dQ%d" % (year, start)
    if (start, end) == (1, 2):
        return "%d年上半年" % year
    if (start, end) == (3, 4):
        return "%d年下半年" % year
    if (start, end) == (1, 3):
        return "%d年前三季度" % year
    if (start, end) == (1, 4):
        return "%d年全年" % year
    return "%dQ%d-Q%d" % (year, start, end)


@dataclass
class PeriodResolution:
    primary: str = ""
    extra: list = field(default_factory=list)
    expression: str = ""
    kind: str = ""

    @property
    def found(self):
        return bool(self.primary or self.extra or self.kind == "latest")

    def to_dict(self):
        return {"primary": self.primary, "extra": self.extra,
                "expression": self.expression, "kind": self.kind}


def _count(token):
    if not token:
        return 0
    return CN_COUNT.get(token, 0)


def _quarter_hint(text):
    """Map a segment like '第二第三季度' / '二三季度' / '第二季度' onto (start, end)."""
    digits = re.findall(r"[一二三四1-4]", text)
    if not digits:
        return None
    quarters = [CN_DIGIT[d] for d in digits]
    return min(quarters), max(quarters)


def _resolve_tail(text, year, anchor_year=None):
    """Resolve a period tail (after a year/relative-year token) into a range."""
    tail = text.strip()
    if not tail:
        return canonical(year, 1, 4)          # 只说“去年”→ 全年

    # 前N个季度 / 前半年 / 前N季
    match = re.search(r"前\s*([一二两三四1-4])?\s*(?:个)?\s*(?:季度|季)", tail)
    if match:
        count = _count(match.group(1)) or 2
        return canonical(year, 1, min(4, max(1, count)))
    # 后N个季度
    match = re.search(r"后\s*([一二两三四1-4])?\s*(?:个)?\s*(?:季度|季)", tail)
    if match:
        count = _count(match.group(1)) or 2
        start = max(1, 5 - count)
        return canonical(year, start, 4)
    # 报告名简写：一季报 / 三季报 / 年报 / 中报 / 半年报
    for shorthand, period_suffix in (("一季报", "Q1"), ("三季报", "Q1-Q3"),
                                     ("中报", "Q1-Q2"), ("半年报", "Q1-Q2"),
                                     ("年报", "Q1-Q4")):
        if shorthand in tail:
            return canonical(year, 1, 4) if period_suffix == "Q1-Q4" else \
                canonical(year, 1, 3) if period_suffix == "Q1-Q3" else \
                canonical(year, 1, 2) if period_suffix == "Q1-Q2" else \
                canonical(year, int(period_suffix[-1]), int(period_suffix[-1]))

    # 前三季度 / 九个月 / 年初至今（累计）
    if re.search(r"(前三季度|前三季|九个月|年初至今|累计)", tail):
        return canonical(year, 1, 3)
    # 上半年 / 下半年 / 半年度
    if re.search(r"(上半年|前半年|半年度|中报|半年报)", tail):
        return canonical(year, 1, 2)
    if re.search(r"下半年", tail):
        return canonical(year, 3, 4)
    if re.search(r"(全年|年度|年报)", tail):
        return canonical(year, 1, 4)
    # 第X第Y季度 / X、Y季度 / 第X到第Y季度
    if re.search(r"(第|季度|季)", tail):
        hint = _quarter_hint(tail)
        if hint:
            return canonical(year, hint[0], hint[1])
    # 单季 Q3
    match = re.search(r"Q\s*([1-4])", tail, re.I)
    if match:
        return canonical(year, int(match.group(1)), int(match.group(1)))
    match = re.search(r"H\s*([12])", tail, re.I)
    if match:
        start = 1 if match.group(1) == "1" else 3
        return canonical(year, start, start + 1)
    return ""


def parse_period(question, anchor_year=None, known_periods=None):
    """Parse any period expression; 并列/对比期间（"第一季度和第三季度"）返回 primary+extra。"""
    text = (question or "").replace(" ", "").replace("\u3000", "")

    # 跨年对比："2025和2026年第三季度"
    m = re.search(r"(20\d{2})\s*[和与、及]\s*(20\d{2})\s*年?\s*(第\s*[一二三四1-4]\s*季度|Q\s*[1-4])", text, re.I)
    if m:
        tail = m.group(3)
        p1 = _resolve_tail(tail, int(m.group(1)))
        p2 = _resolve_tail(tail, int(m.group(2)))
        if p1 and p2 and p1 != p2:
            return PeriodResolution(primary=p1, extra=[p2], expression=m.group(0), kind="comparison")

    # 并列期间："第一季度和第三季度" / "一季报和三季报"（每段都必须解析出期间才采用并列语义）
    parts = re.split(r"[和与、及]", text)
    if len(parts) >= 2:
        resolved = []
        for part in parts:
            sub = _parse_single(part, anchor_year=anchor_year, known_periods=known_periods)
            if sub and sub.primary and sub.primary not in resolved:
                resolved.append(sub.primary)
        if len(resolved) >= 2:
            return PeriodResolution(primary=resolved[0], extra=resolved[1:],
                                    expression=text, kind="comparison")
    return _parse_single(text, anchor_year=anchor_year, known_periods=known_periods)


def _parse_single(text, anchor_year=None, known_periods=None):
    """Parse ONE period expression (no conjunction). Returns PeriodResolution."""
    text = (text or "").replace(" ", "").replace("\u3000", "")
    known = sorted(set(known_periods or []))

    # -1) 显式格式：2026H1 / 2026Q3 / 2025FY（最高优先级）
    match = re.search(r"(20\d{2})\s*(?:H([12])|Q([1-4])|FY)", text, re.I)
    if match:
        year = match.group(1)
        if match.group(2):
            return PeriodResolution(primary="%sH%s" % (year, match.group(2)),
                                    expression=match.group(0), kind="explicit")
        if match.group(3):
            return PeriodResolution(primary="%sQ%s" % (year, match.group(3)),
                                    expression=match.group(0), kind="explicit")
        return PeriodResolution(primary="%sFY" % year,
                                expression=match.group(0), kind="explicit")

    # 0) 已是规范区间：2026Q1-Q3 / 2026Q3
    match = re.search(r"20\d{2}\s*Q[1-4](?:\s*-\s*Q[1-4])?", text, re.I)
    if match:
        raw = match.group(0).replace(" ", "").upper()
        parsed = parse_range(raw if "-" in raw else raw)
        if parsed:
            year, start, end = parsed
            return PeriodResolution(primary=canonical(year, start, end),
                                    expression=match.group(0), kind="explicit")

    # 1) 年份 + 期间尾巴（"2026年前三季度" / "2026年第二第三季度" / "2026年度"）
    match = re.search(
        r"(20\d{2})\s*年?\s*(前\s*[一二两三四1-4]?\s*(?:个)?\s*(?:季度|季)"
        r"|后\s*[一二两三四1-4]?\s*(?:个)?\s*(?:季度|季)"
        r"|前三季度|前三季|九个月|年初至今|累计"
        r"|上半年|前半年|下半年|半年度|中报|半年报|全年|年度|年报"
        r"|一季报|三季报"
        r"|第\s*[一二三四1-4]\s*(?:、|到|至)?\s*第?\s*[一二三四1-4]?\s*季度"
        r"|[一二三四1-4]?\s*季度)",
        text)
    if match:
        tail = match.group(0)[len(match.group(1)):].strip()
        resolved = _resolve_tail(tail, int(match.group(1)))
        if resolved:
            return PeriodResolution(primary=resolved, expression=match.group(0), kind="explicit")

    # 1.5) 裸年份 + "年"（如 "2025年的主要财务数据" / "2025年营收"，未接月/季度/半年）-> YYYYFY
    match = re.search(
        r"(20\d{2})\s*年(?!\s*(?:\d{1,2}\s*月|第?[一二三四1-4]季度|前|后|上|下|半|中|一季|三季|[QH][1-4]))",
        text,
        re.I,
    )
    if match:
        return PeriodResolution(primary="%sFY" % match.group(1), expression=match.group(0), kind="explicit")

    # 2) 相对年份 + 尾巴（"去年前三季度" / "今年下半年" / "去年"）
    match = re.search(
        r"(去年|上年|今年|本年|前年)\s*(前\s*[一二两三四1-4]?\s*(?:个)?\s*(?:季度|季)"
        r"|后\s*[一二两三四1-4]?\s*(?:个)?\s*(?:季度|季)"
        r"|前三季度|前三季|九个月|年初至今"
        r"|上半年|前半年|下半年|半年度|中报|年报|全年"
        r"|第?\s*[一二三四1-4]\s*(?:、|到|至)?\s*第?\s*[一二三四1-4]?\s*季度"
        r"|Q\s*[1-4]|H\s*[12])?",
        text, re.I)
    if match and anchor_year:
        year = anchor_year + RELATIVE_YEAR[match.group(1)]
        tail = match.group(0)[len(match.group(1)):].strip()
        resolved = _resolve_tail(tail, year, anchor_year)
        if resolved:
            return PeriodResolution(primary=resolved, expression=match.group(0), kind="relative")

    # 3) 不带年份的"前三季度/上半年/下半年/全年/一季报/三季报/半年报"
    match = re.search(r"(前三季度|前三季|九个月|年初至今|上半年|下半年|全年|一季报|三季报|半年报)", text)
    if match and anchor_year:
        resolved = _resolve_tail(match.group(1), anchor_year)
        if resolved:
            return PeriodResolution(primary=resolved, expression=match.group(0), kind="relative")

    # 3.5) 无年份的季度组合：第二第三季度 / 前两个季度 / 后三个季度 / 第1到第2季度
    match = re.search(
        r"(前\s*[一二两三四1-4]?\s*(?:个)?\s*(?:季度|季)"
        r"|后\s*[一二两三四1-4]?\s*(?:个)?\s*(?:季度|季)"
        r"|第\s*[一二三四1-4]\s*(?:、|到|至)?\s*第?\s*[一二三四1-4]?\s*季度"
        r"|[一二三四1-4]\s*、\s*[一二三四1-4]\s*季度)",
        text)
    if match and anchor_year:
        resolved = _resolve_tail(match.group(0), anchor_year, anchor_year)
        if resolved:
            return PeriodResolution(primary=resolved, expression=match.group(0), kind="relative")

    # 3.6) 相对季度：上个季度 / 上季度 / 本季度 / 上上季度（从已知的最新单季推算）
    match = re.search(r"(上个季度|上季度|本季度|上上季度)", text)
    if match and anchor_year:
        quarters = [p for p in (known_periods or [])
                    if re.fullmatch(r"20\d{2}Q[1-4]", p)]
        if quarters:
            latest = max(quarters)
            year, quarter = int(latest[:4]), int(latest[-1])
            back = {"上个季度": 1, "上季度": 1, "本季度": 0, "上上季度": 2}[match.group(1)]
            total = year * 4 + (quarter - 1) - back
            return PeriodResolution(primary="%dQ%d" % (total // 4, total % 4 + 1),
                                    expression=match.group(0), kind="relative")

    # 4) 多期间窗口：近三个季度 / 近两年
    match = re.search(r"(?:近|最近)\s*([一二两三四五六七八九十1-9]?)\s*(年|期|个季度|季度|季)", text)
    if match and known and "最近一期" not in text:
        count = _count(match.group(1)) or 3
        if count >= 2:
            ordered = _recent(known, count, match.group(2))
            if len(ordered) >= 2:
                return PeriodResolution(primary=ordered[0], extra=ordered[1:],
                                        expression=match.group(0), kind="multi")

    # 5) 最新
    if re.search(r"(最新|最近一期|当前|最近|近期)", text):
        latest = max(known, key=period_order) if known else ""
        return PeriodResolution(primary=latest, expression="最新", kind="latest")

    return PeriodResolution()


def _recent(known, count, unit):
    if unit == "年":
        years = {}
        for period in known:
            match = re.match(r"20(\d{2})", period)
            if match:
                years.setdefault(2000 + int(match.group(1)), period)
        return [years[y] for y in sorted(years, reverse=True)[:count]]
    return sorted(known, key=period_order, reverse=True)[:count]


def available_alternatives(known_periods, limit=5):
    """Friendly list of periods that actually exist, for clarify messages."""
    ordered = sorted(known_periods or [], key=period_order, reverse=True)
    return [period_label(p) for p in ordered[:limit]]


def suggest_periods(requested, known_periods, limit=4):
    """Periods closest to the requested one that the corpus can answer."""
    known = sorted(set(known_periods or []), key=period_order, reverse=True)
    if not known:
        return []
    requested_range = parse_range(requested) if requested else None
    if not requested_range:
        return [period_label(p) for p in known[:limit]]
    year, start, end = requested_range
    covered = [p for p in known if parse_range(p) and parse_range(p)[0] == year]
    return [period_label(p) for p in (covered or known)[:limit]]


def infer_periods_in_text(text: str) -> list:
    """Extract all explicit period codes mentioned in a title/snippet/paragraph."""
    if not text:
        return []
    found = []

    def _add(code: str) -> None:
        if code and code not in found:
            found.append(code)

    compact = re.sub(r"\s+", "", text)
    for m in re.finditer(r"(20\d{2})(Q[1-4]-Q[1-4]|Q[1-4]|H[12]|FY)", compact, re.I):
        parsed = parse_range(m.group(0).upper())
        if parsed:
            _add(canonical(*parsed))

    for m in re.finditer(
        r"(20\d{2})年?(前三季度|一季报|第一季度|半年度报告|半年报|中报|上半年|下半年|第三季度报告|三季报|第三季度|年度报告|年报|全年)",
        compact,
    ):
        y = int(m.group(1))
        kw = m.group(2)
        if kw in ("一季报", "第一季度"):
            _add(f"{y}Q1")
        elif kw in ("半年度报告", "半年报", "中报", "上半年"):
            _add(f"{y}H1")
        elif kw == "下半年":
            _add(f"{y}H2")
        elif kw == "前三季度":
            _add(f"{y}Q1-Q3")
        elif kw in ("第三季度报告", "三季报", "第三季度"):
            _add(f"{y}Q3")
            if "报告" in kw or "季报" in kw:
                _add(f"{y}Q1-Q3")
        elif kw in ("年度报告", "年报", "全年"):
            _add(f"{y}FY")
    return found


def period_is_covered_by(target_period: str, evidence_periods) -> bool:
    """Return True if `evidence_periods` directly matches `target_period` or provides
    a valid same-year cumulative/prefix component for multi-hop decomposition.
    """
    t_range = parse_range(target_period)
    if not t_range:
        return True
    ty, ts, te = t_range
    norm_ev = [p for p in (evidence_periods or []) if parse_range(p)]
    if not norm_ev:
        return False
    if target_period.upper() in {p.upper() for p in norm_ev}:
        return True
    # Full-year FY cannot be derived from partial H1/Q1-Q3 alone unless H2 is also present
    if (ts, te) == (1, 4):
        has_h1 = f"{ty}H1" in norm_ev
        has_h2 = f"{ty}H2" in norm_ev
        return has_h1 and has_h2
    for ep in norm_ev:
        ey, es, ee = parse_range(ep)
        if ey != ty:
            continue
        # Enclosing cumulative filing (e.g. Q1-Q3 encloses Q3; FY encloses H2; H1 encloses Q2)
        if es <= ts and ee >= te:
            return True
        # Prefix component needed for subtraction (e.g. H1 for Q3 or H2; Q1 for Q2)
        if ts > 1 and es == 1 and ee == ts - 1:
            return True
    return False
