"""Reproducible primary-source snapshots and conservative text-PDF extraction.

No model or search API is used here. Only rows with a recognized financial-statement
header, current-period column and unit are promoted to structured facts.
"""
import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import tempfile
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse, urlunparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

from .schema import Document, Fact

_METRIC_LABELS = {
    "revenue": re.compile(r"^\s*营业收入(?:（|\s|$)"),
    "net_profit": re.compile(r"^\s*归属于上市公司股东的净利润(?:（|\s|$)"),
    "operating_cashflow": re.compile(r"^\s*经营活动产生的现金流量净额(?:（|\s|$)"),
}
_NUM = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?(?![\w.])")
_UNIT = re.compile(r"[（(]\s*(千元|万元|亿元|元)\s*[）)]|单位(?:为)?[：:]\s*(千元|万元|亿元|元)")
_SECTION = re.compile(r"^\s*(?:第[一二三四五六七八九十]+节\s*)?[一二三四五六七八九十]+[、．.]\s*[^\d].{3,60}$")


def _run_pdf(path):
    try:
        proc = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", str(path), "-"],
                              check=True, capture_output=True, timeout=90)
    except FileNotFoundError:
        raise RuntimeError("pdftotext is required for text-PDF ingestion") from None
    except subprocess.CalledProcessError:
        raise ValueError("PDF text extraction failed") from None
    pages = proc.stdout.decode("utf-8", errors="replace").split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    if not pages or sum(len(p.strip()) for p in pages) < 300:
        raise ValueError("PDF has insufficient extractable text; OCR is not supported")
    return pages


class _SafeRedirect(HTTPRedirectHandler):
    """Reject redirects to non-HTTPS or private hosts while fetching citations."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_public_https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _validate_public_https(url):
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("citation_url_must_be_public_https")
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("citation_host_not_public")
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addresses = [ipaddress.ip_address(row[4][0]) for row in
                         socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)]
        except OSError:
            raise ValueError("citation_host_dns_failed") from None
    if not addresses or any(not address.is_global for address in addresses):
        raise ValueError("citation_host_not_public")


def _period_from_pdf(pages, title):
    text = "\n".join(pages[:4])
    year_match = re.search(r"20\d{2}", title + "\n" + text)
    if not year_match:
        return None
    year = year_match.group(0)
    if "第三季度报告" in text or "第三季度报告" in title:
        return year + "Q3"
    if "半年度报告" in text or "半年度报告" in title:
        return year + "H1"
    if "年度报告" in text or "年度报告" in title:
        return year + "FY"
    return None


def _pdf_publication_date(pages):
    front = "\n".join(pages[:2])
    match = re.search(r"(?:发布日期|公告日期|披露日期|发布时间)\s*[：:]?\s*(20\d{2})[-年](\d{1,2})[-月](\d{1,2})日?", front)
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3))).isoformat()
    except ValueError:
        return None


def _html_publication_date(raw, text):
    patterns = (
        rb'<meta[^>]+(?:property|name)=["\'](?:article:published_time|datePublished|pubdate|publishdate)["\'][^>]+content=["\']([^"\']+)',
        rb'<time[^>]+datetime=["\']([^"\']+)',
        rb'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:article:published_time|datePublished|pubdate|publishdate)["\']',
    )
    for pattern in patterns:
        match = re.search(pattern, raw, re.I)
        if match:
            candidate = match.group(1).decode("utf-8", "ignore")[:40]
            found = re.search(r"20\d{2}[-/]\d{1,2}[-/]\d{1,2}", candidate)
            if found:
                try:
                    return date.fromisoformat(found.group(0).replace("/", "-")).isoformat()
                except ValueError:
                    pass
    visible = re.search(r"(?:日期|发布时间|发布日期)\s*[：:]\s*(20\d{2})[-/](\d{1,2})[-/](\d{1,2})", text)
    if visible:
        try:
            return date(int(visible.group(1)), int(visible.group(2)), int(visible.group(3))).isoformat()
        except ValueError:
            pass
    return None


def _html_financial_facts(source_id, company, locator, text, period):
    """Promote only explicit metric/value/unit/period statements with nearby labels."""
    if not period:
        return [], [{"metric": "financial_claims", "reason": "comparable_period_not_explicit"}]
    labels = {
        "revenue": r"(?:营业收入|营收)",
        "net_profit": r"(?:归属于上市公司股东的净利润|归母净利润|归属母公司股东净利润|净利润)",
    }
    facts, pending = [], []
    year, suffix = period[:4], period[4:]
    if suffix == "H1":
        period_context = re.compile(year + r"\s*年?\s*(?:上半年|半年度|H1)", re.I)
    else:
        quarter = suffix[1:]
        quarter_name = {"1": "第一季度|一季度", "2": "第二季度|二季度", "3": "第三季度|三季度", "4": "第四季度|四季度"}[quarter]
        period_context = re.compile("(?:" + year + "|" + year[2:] + r")\s*年?\s*(?:" +
                                    quarter_name + r"|Q" + quarter + r")", re.I)
    for metric, label in labels.items():
        pattern = re.compile(label + r"[^。；;\n]{0,80}?([0-9][0-9,]*(?:\.[0-9]+)?)\s*(亿元|万元|千元|元)")
        matches = list(pattern.finditer(text))
        # A report may mention YTD and quarterly values beside one another. Only
        # accept a value whose local sentence explicitly carries the exact period.
        match = next((candidate for candidate in matches
                      if period_context.search(text[max(0, candidate.start() - 180):candidate.start()])), None)
        if not match:
            pending.append({"metric": metric, "reason": "value_not_explicitly_tied_to_requested_period"
                            if matches else "label_value_unit_not_found"})
            continue
        quote = match.group(0).strip()
        facts.append(Fact(id=source_id + ":" + metric, metric=metric,
                          value=_parse_number(match.group(1)), unit=match.group(2), period=period,
                          evidence_text=quote, evidence_locator=locator))
    return facts, pending


_RISK_BOILERPLATE = (
    "仅供投资者参考", "仅供参考", "不构成投资建议", "不对您构成任何投资建议", "风险自担",
    "未经书面授权", "版权所有", "Copyright ©", "本网站提供之资料", "不保证该信息",
    "未经过本网站证实", "网站免责", "免责声明", "AI自动分析生成", "不代表",
    "如有出入请以", "指定上市公司信息披露平台", "我要纠错", "投诉水文", "下载APP",
    "相关文章", "软媒旗下", "郑重声明", "与本站立场无关", "公告标题", "公告类型",
    "公告日期", "数据来源", "扫一扫", "东方财富Choice",
    # Trading-risk boilerplate from price-anomaly notices is not a durable
    # business risk and should not become the answer to “主要风险”.
    "公司股票交易价格", "股票交易异常波动", "二级市场交易风险",
    "敬请广大投资者注意投资风险", "审慎决策", "理性投资", "董事会声明", "特此公告",
)
_RISK_SIGNALS = ("风险", "若", "如果", "可能", "导致", "波动", "不确定性", "损失",
                 "不及预期", "下滑", "风险敞口")


def _clip_excerpt(text, limit):
    """Clip only between sentences, so a risk statement is not cut mid-idea."""
    if len(text) <= limit:
        return text
    cut = max(text.rfind(mark, 0, limit) for mark in "。；！？")
    if cut >= limit * 0.6:
        return text[:cut + 1]
    return text[:limit].rstrip() + "…"


def _html_risks(text):
    """Extract labelled risk statements; reject disclaimers, navigation and footers."""
    match = re.search(
        r"风险提示\s*[：:]?\s*(.+?)(?=数据推荐|最新投资评级|目标涨幅排名|客户服务热线|"
        r"董事会声明|特此公告|公司郑重提醒|$)",
        text, re.S)
    if not match:
        return []
    risk_text = " ".join(match.group(1).split())
    risks = []
    for item in re.split(r"[；;。]", risk_text):
        item = item.strip(" ：:;；，,。")
        if len(item) < 4:
            continue
        if any(marker.casefold() in item.casefold() for marker in _RISK_BOILERPLATE):
            continue
        # A real risk statement carries a consequence/uncertainty expression;
        # site menus such as “重大合同 投资相关 股权激励” do not.
        if not any(signal in item for signal in _RISK_SIGNALS):
            continue
        risks.append("风险提示：" + _clip_excerpt(item, 300))
        if len(risks) >= 6:
            break
    return risks


def fetch_search_citation(citation, company, retrieved_at=None, snapshot_dir=None):
    """Fetch one citation and make a source document; bounded and fail-closed."""
    url = citation.get("url", "")
    parsed_url = urlparse(url)
    # Search results occasionally publish legacy HTTP links; upgrade before any request.
    if parsed_url.scheme == "http":
        url = urlunparse(parsed_url._replace(scheme="https"))
    _validate_public_https(url)
    retrieved_at = retrieved_at or datetime.now(timezone.utc).date().isoformat()
    request = Request(url, headers={"User-Agent": "FinLens/0.1 (source evidence retrieval)",
                                    "Accept": "text/html,application/pdf;q=0.9,*/*;q=0.1"})
    opener = build_opener(_SafeRedirect())
    with opener.open(request, timeout=12) as response:
        final_url = response.geturl()
        _validate_public_https(final_url)
        raw = response.read(8_000_001)
        content_type = response.headers.get_content_type().lower()
        charset = response.headers.get_content_charset() or "utf-8"
    if len(raw) > 8_000_000:
        raise ValueError("citation_content_exceeds_8mb")
    digest = hashlib.sha256(raw).hexdigest()
    identity = hashlib.sha256((final_url + digest).encode()).hexdigest()[:16]
    source_id = "web-" + identity
    title = str(citation.get("title") or "网页原文")[:300]
    snapshot_path = None
    if snapshot_dir is not None:
        extension = ".pdf" if raw.startswith(b"%PDF-") or content_type == "application/pdf" else ".html"
        snapshot_path = Path(snapshot_dir) / (digest + extension)
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        if not snapshot_path.exists():
            temporary = snapshot_path.with_suffix(snapshot_path.suffix + ".part")
            descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(raw)
            temporary.replace(snapshot_path)

    if raw.startswith(b"%PDF-") or content_type == "application/pdf" or urlparse(final_url).path.lower().endswith(".pdf"):
        with tempfile.NamedTemporaryFile(suffix=".pdf") as temp:
            temp.write(raw)
            temp.flush()
            pages = _run_pdf(temp.name)
        period = _period_from_pdf(pages, title)
        pairs, pending = _summary_facts(source_id, company, period, final_url, pages) if period else ([], [
            {"metric": "financial_summary", "reason": "report_period_not_explicit", "locator": final_url}])
        facts = [fact for _, fact in pairs]
        risks_by_page = _risk_excerpts(pages)
        risks = [risk for _, rows in sorted(risks_by_page.items()) for risk in rows][:10]
        page_indexes = sorted({index for index, _ in pairs} | set(risks_by_page))
        excerpts = [pages[index][:6000] for index in page_indexes]
        page_text = "\n".join(excerpts) if excerpts else "\n".join(pages[:3])[:6000]
        published = _pdf_publication_date(pages)
        source_kind = "official_filing" if published else "official_filing_retrieved"
        published = published or retrieved_at
        pending = [{**issue, "locator": issue.get("locator", final_url)} for issue in pending]
        evidence_locator = facts[0].evidence_locator if facts else final_url
        doc = Document(id=source_id, company=company, source="news", title=title,
                       text=page_text, published_at=published, locator=evidence_locator,
                       facts=facts, risks=risks, synthetic=False, source_kind=source_kind, snapshot_sha256=digest,
                       snapshot_path=str(snapshot_path.resolve()) if snapshot_path else "",
                       pending=pending, chunk_type="financial_table" if facts else "search_result",
                       origin="web")
        return doc, {"sha256": digest, "snapshot_path": str(snapshot_path.resolve()) if snapshot_path else None,
                     "content_type": "application/pdf", "period": period,
                     "extracted_facts": len(facts), "extracted_risks": len(risks), "pending": pending}

    if content_type not in ("text/html", "application/xhtml+xml"):
        raise ValueError("unsupported_citation_content_type")
    try:
        raw_text = raw.decode(charset, errors="replace")
    except LookupError:
        raw_text = raw.decode("utf-8", errors="replace")
    parser = _TextHTML()
    parser.feed(raw_text)
    text = "\n".join(parser.main or parser.body)
    if len(text) < 80:
        raise ValueError("citation_html_has_insufficient_text")
    page_title = " ".join(parser.h1 or parser.title)[:300] or title
    published = _html_publication_date(raw, text)
    period = None
    period_text = page_title + "\n" + text[:3000]
    match = re.search(r"(20\d{2})\s*年?\s*(?:上半年|半年度)", period_text)
    if match:
        period = match.group(1) + "H1"
    else:
        match = re.search(r"(20\d{2})\s*年?\s*(?:前三季度|第三季度|三季度|三季报)|((?:20)?\d{2})\s*Q3", period_text, re.I)
        if match:
            year = match.group(1) or match.group(2)
            period = (year if len(year) == 4 else "20" + year) + "Q3"
    facts, pending = _html_financial_facts(source_id, company, final_url, text, period)
    if not published:
        published = retrieved_at
    is_report = "/vReport_Show/" in urlparse(final_url).path
    risks = _html_risks(text)
    if is_report and "投资建议" in text:
        start = text.find("投资建议")
        risk_start = text.find("风险提示", start)
        text = text[:start] + ("\n" + text[risk_start:] if risk_start >= 0 else "")
    doc = Document(id=source_id, company=company, source="report" if is_report else "news", title=page_title,
                   text=text[:30000], published_at=published, locator=final_url, facts=facts, risks=risks,
                   synthetic=False, source_kind=("web_report" if is_report else "web_article")
                   if _html_publication_date(raw, text) else "search_lead",
                   snapshot_sha256=digest, snapshot_path=str(snapshot_path.resolve()) if snapshot_path else "",
                   pending=[{**item, "locator": final_url} for item in pending],
                   chunk_type="article", origin="web")
    return doc, {"sha256": digest, "snapshot_path": str(snapshot_path.resolve()) if snapshot_path else None,
                 "content_type": content_type, "period": period,
                 "extracted_facts": len(facts), "pending": doc.pending}


def _unit(text):
    match = _UNIT.search(text)
    return (match.group(1) or match.group(2)) if match else None


def _parse_number(token):
    return str(token.replace(",", ""))


def _summary_facts(source_id, company, period, url, pages):
    facts, pending = [], []
    summary = None
    for index, page in enumerate(pages[:16]):
        if ("主要会计数据和财务指标" in page or "主要财务数据" in page) and "营业收入" in page and "本报告期" in page:  
            summary = index
            break
    if summary is None:
        return facts, [{"metric": "financial_summary", "reason": "summary_table_not_found", "locator": url}]
    lines = pages[summary].splitlines()
    for metric, label in _METRIC_LABELS.items():
        matched = next((i for i, line in enumerate(lines) if label.match(line)), None)
        # Some issuers wrap the "attributable net profit" label around the
        # current-period amount (e.g. the label's final "净利润" appears after
        # the number row). Anchor on the specific heading, then keep the same
        # nearby number/unit checks below.
        if matched is None and metric == "net_profit":
            for i, line in enumerate(lines):
                if "归属于上市公司股东的" in line and any(
                        "净利润" in later for later in lines[i:i + 4]):
                    matched = i
                    break
        locator = url + "#page=" + str(summary + 1)
        if matched is None:
            pending.append({"metric": metric, "reason": "row_not_found", "locator": locator})
            continue
        # A wrapped metric label can put its numbers on the next line and its
        # unit on the line after that. Do not read the following metric's row.
        row_lines = [lines[matched]]
        for next_line in lines[matched + 1:matched + 3]:
            if any(other.match(next_line) for other in _METRIC_LABELS.values()):
                break
            row_lines.append(next_line)
        row = "\n".join(row_lines)
        label_match = label.match(lines[matched])
        after_label = lines[matched][label_match.end():] if label_match else lines[matched]
        first_value_line = after_label if _NUM.search(after_label) or re.match(r"\s*--", after_label) else (row_lines[1] if len(row_lines) > 1 else "")
        if re.match(r"\s*--(?:\s|$)", first_value_line):
            pending.append({"metric": metric, "reason": "current_period_column_is_blank", "locator": locator,
                            "quote": row[:300]})
            continue
        numbers = _NUM.findall(first_value_line)
        unit = _unit(row) or _unit("\n".join(lines[max(0, matched - 25):matched]))
        # Need current and comparison value, otherwise column alignment is ambiguous.
        if len(numbers) < 2 or not unit:
            pending.append({"metric": metric, "reason": "unit_or_comparison_column_missing", "locator": locator,
                            "quote": row[:300]})
            continue
        facts.append(Fact(id=source_id + ":" + metric, metric=metric,
                          value=_parse_number(numbers[0]), unit=unit, period=period,
                          evidence_text=row.strip()[:600], evidence_locator=locator))
    return [(summary, f) for f in facts], pending


def _liability_fact(source_id, period, url, pages):
    heading = None
    for i, page in enumerate(pages):
        if re.search(r"(?:^|\n)\s*(?:1[、.]\s*)?合并资产负债表", page):
            heading = i
            break
    if heading is None:
        return None, {"metric": "liabilities", "reason": "consolidated_balance_sheet_not_found", "locator": url}
    heading_text = pages[heading]
    unit = _unit(heading_text[heading_text.find("合并资产负债表"):heading_text.find("合并资产负债表") + 350])
    if not unit:
        unit = _unit(heading_text[:700])
    for i in range(heading, min(heading + 7, len(pages))):
        for line in pages[i].splitlines():
            match = re.match(r"^\s*负债合计\s+(.+)$", line)
            if match:
                numbers = _NUM.findall(match.group(1))
                locator = url + "#page=" + str(i + 1)
                if not unit or len(numbers) < 2:
                    return None, {"metric": "liabilities", "reason": "unit_or_comparison_column_missing",
                                  "locator": locator, "quote": line.strip()[:300]}
                return (i, Fact(id=source_id + ":liabilities", metric="liabilities",
                                value=_parse_number(numbers[0]), unit=unit, period=period,
                                evidence_text=line.strip()[:600], evidence_locator=locator)), None
    return None, {"metric": "liabilities", "reason": "row_not_found", "locator": url + "#page=" + str(heading + 1)}


def _risk_excerpts(pages):
    """Take labelled issuer risk statements, never infer realized losses."""
    result = {}
    pattern = re.compile(r"^\s*(?:\d+[、.]|（[一二三四五六七八九十]+）)\s*([^\n。]{3,50}风险)\s*$")
    heading_pattern = re.compile(r"公司面临的风险和应对措施|可能面对的风险")
    heading = next((i for i, page in enumerate(pages)
                    if heading_pattern.search(page) and any(pattern.match(line) for line in page.splitlines())), None)
    if heading is None:
        return result
    for page_index in range(heading, min(heading + 3, len(pages))):
        lines = pages[page_index].splitlines()
        for i, line in enumerate(lines):
            match = pattern.match(line)
            if not match:
                continue
            title = match.group(1).strip()
            # End at the next heading or mitigation. Keep the complete risk
            # paragraph: the consequence often sits in the second sentence,
            # and truncating it hides the actual answer.
            body = []
            for following in lines[i + 1:i + 20]:
                if pattern.match(following) or "应对举措" in following or "应对措施" in following:
                    break
                value = following.strip()
                if value and not re.fullmatch(r"\d+\s*/\s*\d+", value):
                    body.append(value)
            joined = "".join(body).split("应对举措", 1)[0].split("应对措施", 1)[0]
            joined = re.sub(r"^风险[：:]\s*", "", joined.strip())
            excerpt = title + ("：" + _clip_excerpt(joined, 400) if joined else "")
            result.setdefault(page_index, []).append(excerpt)
    return result


class _TextHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip = 0
        self.tag_stack = []
        self.title, self.h1, self.main, self.body = [], [], [], []

    def handle_starttag(self, tag, attrs):
        self.tag_stack.append(tag)
        if tag in ("script", "style", "nav", "footer", "header", "noscript"):
            self.skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "nav", "footer", "header", "noscript") and self.skip:
            self.skip -= 1
        if tag in self.tag_stack:
            for i in range(len(self.tag_stack) - 1, -1, -1):
                if self.tag_stack[i] == tag:
                    del self.tag_stack[i:]
                    break

    def handle_data(self, data):
        value = " ".join(data.split())
        if not value or self.skip:
            return
        if "title" in self.tag_stack:
            self.title.append(value)
        if "h1" in self.tag_stack:
            self.h1.append(value)
        if "article" in self.tag_stack or "main" in self.tag_stack:
            self.main.append(value)
        elif "body" in self.tag_stack:
            self.body.append(value)


def _section(page, previous):
    if "合并资产负债表" in page:
        return "合并资产负债表"
    if "主要会计数据和财务指标" in page:
        return "主要会计数据和财务指标"
    if "主要财务数据" in page:
        return "主要财务数据"
    for line in page.splitlines()[:30]:
        value = line.strip()
        if _SECTION.match(value):
            return value[:90]
    return previous


def _page_sections(page, previous):
    """Split page text at visible Chinese section headings and retain page IDs."""
    lines = page.splitlines()
    boundaries = [(i, line.strip()[:90]) for i, line in enumerate(lines)
                  if _SECTION.match(line.strip()) or re.match(r"^\s*(?:\d+[、.]\s*)?合并资产负债表\s*$", line)]
    if not boundaries:
        section = _section(page, previous)
        return [(section, page.strip())], section
    chunks = []
    if boundaries[0][0] > 0 and "".join(lines[:boundaries[0][0]]).strip():
        chunks.append((previous or boundaries[0][1], "\n".join(lines[:boundaries[0][0]]).strip()))
    for n, (start, title) in enumerate(boundaries):
        end = boundaries[n + 1][0] if n + 1 < len(boundaries) else len(lines)
        body = "\n".join(lines[start:end]).strip()
        if body:
            chunks.append((title, body))
    return chunks, boundaries[-1][1]


def ingest_source(entry, snapshot):
    path = Path(snapshot)
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    source_id, company, url = entry["id"], entry["company"], entry["url"]
    date.fromisoformat(entry["published_at"]) # 获取pdf原数据
    if entry["kind"] == "pdf":  # pdf文件
        pages = _run_pdf(path) # pdftotext -layout 抽文本并按 \f 分页
        pairs, pending = _summary_facts(source_id, company, entry["period"], url, pages) # 在前 16 页找“主要会计数据和财务指标/主要财务数据”
        liability, pending_liability = _liability_fact(source_id, entry["period"], url, pages) # 在前 7 页找“合并资产负债表”
        if liability:
            pairs.append(liability) 
        if pending_liability:
            pending.append(pending_liability) 
        risks_by_page = _risk_excerpts(pages)
        by_page = {}
        for page_index, fact in pairs:
            by_page.setdefault(page_index, []).append(fact)
        docs, section = [], ""
        for i, page in enumerate(pages):
            if not page.strip():
                continue
            loc = url + "#page=" + str(i + 1)
            chunks, section = _page_sections(page, section)
            for chunk_index, (chapter, text) in enumerate(chunks, 1):
                has_risk_section = any(heading in text for heading in
                                       ("公司面临的风险", "可能面对的风险"))
                attached_risks = risks_by_page.get(i, []) if has_risk_section else []
                attached_pending = [p for p in pending if p.get("locator") == loc and
                                    (p.get("metric") == "operating_cashflow" and "经营活动产生的现金流量净额" in text or
                                     p.get("metric") != "operating_cashflow" and chunk_index == 1)]
                docs.append(Document(id=source_id + ":p" + str(i + 1) + ":s" + str(chunk_index),
                                     company=company, source="local",
                                     title=entry["title"] + "｜第" + str(i + 1) + "页｜" + chapter,
                                     text=text, published_at=entry["published_at"], locator=loc,
                                     risks=attached_risks, synthetic=False, section=chapter,
                                     page=i + 1, source_kind="exchange_filing", snapshot_sha256=digest,
                                     snapshot_path=str(path.resolve()),
                                     pending=attached_pending, chunk_type="section"))
            for table_name, table_facts in (("主要财务数据表", [f for f in by_page.get(i, []) if f.metric != "liabilities"]),
                                            ("合并资产负债表", [f for f in by_page.get(i, []) if f.metric == "liabilities"])):
                if not table_facts:
                    continue
                header = next((line.strip() for line in page.splitlines() if "本报告期" in line or
                               "2026年6月30日" in line), "")
                table_text = "\n".join([header] + [f.evidence_text for f in table_facts]).strip()
                docs.append(Document(id=source_id + ":p" + str(i + 1) + ":table:" +
                                     ("balance" if table_name == "合并资产负债表" else "summary"),
                                     company=company, source="local",
                                     title=entry["title"] + "｜第" + str(i + 1) + "页｜" + table_name,
                                     text=table_text, published_at=entry["published_at"], locator=loc,
                                     facts=table_facts, synthetic=False, section=table_name,
                                     page=i + 1, source_kind="exchange_filing", snapshot_sha256=digest,
                                     snapshot_path=str(path.resolve()),
                                     chunk_type="table"))
        return docs, pending, {"pages": len(pages), "facts": len(pairs),
                               "risks": sum(len(v) for v in risks_by_page.values()), "sha256": digest}
    if entry["kind"] == "html":
        date_text = raw.decode("utf-8", errors="replace")
        published = entry["published_at"]
        if published not in date_text and published.replace("-", "/") not in date_text:
            raise ValueError("HTML publication date is not visible in the source snapshot")
        parser = _TextHTML()
        parser.feed(date_text)
        title = " ".join(parser.h1 or parser.title)[:300] or entry["title"]
        content = "\n".join(parser.main or parser.body)
        if len(content) < 100:
            raise ValueError("HTML article has insufficient extractable text")
        doc = Document(id=source_id, company=company, source="news", title=title, text=content[:30000],
                       published_at=entry["published_at"], locator=url, synthetic=False,
                       section="官方新闻", source_kind="official_news", snapshot_sha256=digest,
                       snapshot_path=str(path.resolve()),
                       pending=[{"metric": "financial_claims", "reason": "news_text_not_promoted_without_verified_numeric_context",
                                 "locator": url}], chunk_type="article")
        return [doc], list(doc.pending), {"pages": 1, "facts": 0, "risks": 0, "sha256": digest}
    raise ValueError("unsupported source kind")


def build_corpus(manifest_path, snapshot_dir, output_path, report_path, fetch=False, refresh=False):
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    if refresh and not fetch:
        raise ValueError("--refresh requires --fetch")
    snapshot_dir, output_path, report_path = Path(snapshot_dir), Path(output_path), Path(report_path)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    documents, sources, pending = [], [], []
    for entry in manifest["sources"]:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", entry["id"]):
            raise ValueError("source id must be lowercase alphanumeric/hyphen")
        if entry["company"] not in manifest["companies"]:
            raise ValueError("source company must be in manifest companies")
        if date.fromisoformat(entry["published_at"]) > date.fromisoformat(manifest["as_of"]):
            raise ValueError("source publication date exceeds manifest as_of")
        url = entry["url"]
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("source URLs must be HTTPS")
        extension = ".pdf" if entry["kind"] == "pdf" else ".html"
        snapshot = snapshot_dir / (entry["id"] + extension)
        if (refresh or not snapshot.exists()) and fetch:
            if refresh and snapshot.exists():
                previous = snapshot.read_bytes()
                archive = snapshot_dir / "history" / (entry["id"] + "-" +
                    hashlib.sha256(previous).hexdigest()[:16] + extension)
                archive.parent.mkdir(parents=True, exist_ok=True)
                if not archive.exists():
                    archive.write_bytes(previous)
            request = Request(url, headers={"User-Agent": "FinLens/0.1 (source snapshot for research)"})
            with urlopen(request, timeout=30) as response:
                payload = response.read(20_000_001)
            if len(payload) > 20_000_000:
                raise ValueError("source snapshot exceeds 20 MB")
            temporary = snapshot.with_suffix(snapshot.suffix + ".part")
            temporary.write_bytes(payload)
            temporary.replace(snapshot)
        if not snapshot.exists():
            raise FileNotFoundError("missing snapshot " + str(snapshot) + "; rerun with --fetch")
        docs, issues, stats = ingest_source(entry, snapshot)
        documents.extend(docs)
        pending.extend({"source_id": entry["id"], **issue} for issue in issues)
        sources.append({"id": entry["id"], "company": entry["company"], "url": url,
                        "published_at": entry["published_at"], "snapshot": str(snapshot.resolve()), **stats})
    payload = {"as_of": manifest["as_of"], "companies": manifest["companies"],
               "documents": [doc.to_dict() for doc in documents]}
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    report = {"as_of": manifest["as_of"], "sources": sources, "document_count": len(documents),
              "fact_count": sum(len(d.facts) for d in documents),
              "risk_count": sum(len(d.risks) for d in documents), "pending": pending,
              "corpus": str(output_path.resolve())}
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
