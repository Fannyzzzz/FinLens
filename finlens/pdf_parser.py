"""Docling (TableFormer + DoclingDocument tree) financial PDF parser & hybrid chunker:
1. Native PDF glyph extraction + IBM TableFormer deep table structure recovery (borderless 3-line & merged tables)
2. Document section hierarchy breadcrumb tracking (H1 > H2 > Statement)
3. Parent-child multi-row header path flattening (e.g. `2025年12月31日_合并`) + fixed-column alignment
4. Cross-page logical table stitching + Whole-Table-First / accounting-section semantic chunking
5. Fast PyMuPDF core-statement page prefilter for online 250+ page filings -> subset DocumentStream into Docling
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import fitz

from .config import PROJECT_ROOT
from .periods import canonical, parse_range
from .schema import ChunkRecord

# Quiet verbose third-party layout/tableformer logs during CLI Q&A
logging.getLogger("docling").setLevel(logging.WARNING)

_META_CACHE_LOCK = threading.Lock()
_CONVERTER_LOCK = threading.Lock()
_DOCLING_CONVERTERS: Dict[str, Any] = {}

DEFAULT_DOCLING_MODELS_DIR = PROJECT_ROOT / ".finlens" / "docling-models"

_UNIT_RE = re.compile(
    r"(?:金额|货币)?单位(?:为)?\s*[：:]?\s*(?:人民币)?\s*(百万元|千元|万元|亿元|元)"
    r"|[（(]\s*(?:人民币)?\s*(百万元|千元|万元|亿元|元)\s*[）)]"
    r"|人民币\s*(百万元|千元|万元|亿元)"
)
_CURRENCY_DECL_RE = re.compile(
    r"(?:币种|货币单位|金额单位(?:为)?)\s*[：:]?\s*(人民币|美元|港元|港币|CNY|RMB|USD|HKD)"
)
_STATEMENT_HEADINGS = (
    "主要会计数据和财务指标",
    "主要会计数据及财务指标",
    "会计数据和财务指标摘要",
    "主要财务数据和指标",
    "主要财务数据",
    "非经常性损益项目和金额",
    "非经常性损益项目",
    "合并及公司资产负债表",
    "合并资产负债表",
    "母公司资产负债表",
    "合并及公司利润表",
    "合并利润表",
    "母公司利润表",
    "合并及公司现金流量表",
    "合并现金流量表",
    "母公司现金流量表",
    "合并所有者权益变动表",
    "母公司所有者权益变动表",
)
_CORE_FIN_PAGE_MARKERS = (
    "主要会计数据",
    "主要财务数据",
    "会计数据和财务指标",
    "财务概要",
    "合并资产负债表",
    "合并及公司资产负债表",
    "合并财务状况表",
    "合并利润表",
    "合并及公司利润表",
    "合并综合收益表",
    "合并现金流量表",
    "合并及公司现金流量表",
)
_NUMBER_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])-?\d[\d,]*(?:\.\d+)?%?(?![A-Za-z0-9_])")
_PURE_NUM_CELL_RE = re.compile(
    r"^(?:[-+]?\d[\d,]*(?:\.\d+)?%?|\(\d[\d,]*(?:\.\d+)?%?\)|--+|—+|不适用|N/A|-)$"
)
_HEADER_KEYWORDS = (
    "项目",
    "附注",
    "注释",
    "本报告期",
    "年初至报告期",
    "上年同期",
    "期末余额",
    "期初余额",
    "本期发生额",
    "上期发生额",
    "本期金额",
    "上期金额",
    "变动",
    "增减",
    "行业分类",
    "科目",
    "指标",
    "合并",
    "母公司",
)
_META_COL_NAMES = {"项目", "科目", "附注", "注释", "序号", "指标", "指标名称", "非经常性损益项目", "资产", "负债及股东权益", "负债和所有者权益"}
_ACCOUNTING_BREAK_PREFIXES = (
    "流动资产",
    "非流动资产",
    "流动负债",
    "非流动负债",
    "所有者权益",
    "股东权益",
    "经营活动产生的现金流量",
    "投资活动产生的现金流量",
    "筹资活动产生的现金流量",
    "一、",
    "二、",
    "三、",
    "四、",
    "五、",
    "六、",
    "（一）",
    "（二）",
    "（三）",
)
_CATEGORY_ONLY_LABELS = {
    "流动资产",
    "流动资产：",
    "非流动资产",
    "非流动资产：",
    "流动负债",
    "流动负债：",
    "非流动负债",
    "非流动负债：",
    "所有者权益",
    "所有者权益：",
    "所有者权益（或股东权益）",
    "所有者权益（或股东权益）：",
    "股东权益",
    "股东权益：",
    "经营活动产生的现金流量",
    "经营活动产生的现金流量：",
    "投资活动产生的现金流量",
    "投资活动产生的现金流量：",
    "筹资活动产生的现金流量",
    "筹资活动产生的现金流量：",
    "按经营持续性分类",
    "按经营持续性分类：",
    "按所有权归属分类",
    "按所有权归属分类：",
}
_DECORATIVE_BOILERPLATE = (
    "请务必阅读正文之后的免责声明",
    "证券研究报告·公司点评报告",
)
_SUBHEADING_START_RE = re.compile(r"^(?:[一二三四五六七八九十]+[、.．]|（[一二三四五六七八九十]+）|\d+\.\s*[^\d])")
_PAGE_NO_LINE_RE = re.compile(
    r"^[-—–]?\s*\d{1,4}(?:\s*/\s*\d{1,4})?\s*[-—–]?$|^第\s*\d{1,4}\s*页(?:\s*共\s*\d{1,4}\s*页)?$"
)
_CAPTION_SIGNAL_WORDS = (
    "单位",
    "币种",
    "合并",
    "母公司",
    "资产负债表",
    "利润表",
    "现金流量表",
    "权益变动表",
    "会计数据",
    "财务指标",
    "财务数据",
    "非经常性损益",
    "千元",
    "万元",
    "百万元",
    "亿元",
    "元",
    "美元",
    "港元",
    "港币",
    "人民币",
    "适用",
    "未经审计",
    "经审计",
    "注明",
)

# Whole-table-first dynamic chunking thresholds (~1,200-1,400 tokens ceiling)
MAX_WHOLE_TABLE_ROWS = 45
MAX_WHOLE_TABLE_CHARS = 2400
TARGET_SPLIT_MIN_ROWS = 12
TARGET_SPLIT_MIN_CHARS = 900
HARD_SPLIT_MAX_ROWS = 34
HARD_SPLIT_MAX_CHARS = 2100


@dataclass
class _ExtractedTable:
    page_num: int
    bbox: Tuple[float, float, float, float]
    page_height: float
    section_breadcrumb: str
    statement_title: str
    caption: str
    raw_headers: List[str]
    body_rows: List[List[str]]
    num_cols: int
    unit: str
    currency: str
    scope: str


@dataclass
class _LogicalTable:
    start_page: int
    end_page: int
    end_bbox: Tuple[float, float, float, float]
    end_page_height: float
    section_breadcrumb: str
    statement_title: str
    caption: str
    raw_headers: List[str]
    rows_with_page: List[Tuple[int, List[str]]] = field(default_factory=list)
    num_cols: int = 0
    unit: str = ""
    currency: str = "CNY"
    scope: str = "合并"


def get_docling_converter(models_dir: Optional[Path] = None, accurate: bool = True):
    """Return a thread-safe cached Docling DocumentConverter backed by local offline TableFormer weights."""
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import (
        AcceleratorDevice,
        AcceleratorOptions,
        PdfPipelineOptions,
        TableFormerMode,
    )
    from docling.document_converter import DocumentConverter, PdfFormatOption

    resolved_dir = Path(models_dir or DEFAULT_DOCLING_MODELS_DIR)
    cache_key = f"{resolved_dir}|{'acc' if accurate else 'fast'}"
    with _CONVERTER_LOCK:
        if cache_key in _DOCLING_CONVERTERS:
            return _DOCLING_CONVERTERS[cache_key]

        use_local = resolved_dir.is_dir() and any(resolved_dir.iterdir())
        if use_local:
            os.environ.setdefault("HF_HUB_OFFLINE", "1")

        opts = PdfPipelineOptions(
            artifacts_path=resolved_dir if use_local else None,
            do_ocr=False,
            do_table_structure=True,
            do_code_enrichment=False,
            do_formula_enrichment=False,
            do_picture_classification=False,
            do_picture_description=False,
            layout_batch_size=16,
            table_batch_size=8,
        )
        opts.table_structure_options.mode = (
            TableFormerMode.ACCURATE if accurate else TableFormerMode.FAST
        )
        opts.table_structure_options.do_cell_matching = True
        # Measured on Apple Silicon (M-series, 10 cores): TableFormer + layout ops are small-kernel heavy, so
        # CPU with ~half the cores beats MPS (19.6s vs 30.6s on a 12-page filing). Override with
        # FINLENS_DOCLING_DEVICE=mps|cuda|auto if desired.
        device_env = os.environ.get("FINLENS_DOCLING_DEVICE", "cpu").strip().lower()
        try:
            device = AcceleratorDevice(device_env)
        except ValueError:
            device = AcceleratorDevice.CPU
        default_threads = max(2, (os.cpu_count() or 4) // 2)
        opts.accelerator_options = AcceleratorOptions(
            num_threads=int(os.environ.get("FINLENS_DOCLING_THREADS", default_threads)),
            device=device,
        )
        converter = DocumentConverter(
            format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)}
        )
        _DOCLING_CONVERTERS[cache_key] = converter
        return converter


def _clean_cell(val: Optional[str]) -> str:
    if val is None:
        return ""
    text = re.sub(r"\s+", " ", str(val)).strip()
    # Tighten spaces inside parentheses and around CJK / date / percent glyphs
    text = re.sub(r"([（(])\s+", r"\1", text)
    text = re.sub(r"\s+([）)])", r"\1", text)
    text = re.sub(r"(?<=\d)\s+(?=[年月日%％])", "", text)
    text = re.sub(r"(?<=[年月])\s+(?=\d)", "", text)
    text = re.sub(r"(?<=\d)\s*[-–—~]\s*(?=\d)", "-", text)  # "1 -9月" -> "1-9月"
    text = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff（(）)%/:：])", "", text)
    text = re.sub(r"(?<=[\u4e00-\u9fff（(/：:])\s+(?=[\u4e00-\u9fff])", "", text)
    text = re.sub(r"(?<=[）)])\s+(?=[\u4e00-\u9fff])", "", text)  # "（一） 主要" -> "（一）主要"
    return text


def _has_numeric_value(text: str) -> bool:
    if not text:
        return False
    if text in ("--", "—", "——", "不适用", "N/A"):
        return True
    return bool(_NUMBER_TOKEN_RE.search(text))


def _is_pure_value_token(text: str) -> bool:
    s = (text or "").replace(" ", "")
    if not s:
        return False
    return bool(_PURE_NUM_CELL_RE.match(s))


def _row_looks_like_header(
    cells: Sequence[str], next_row: Optional[Sequence[str]] = None, row_idx: int = 0
) -> bool:
    nonempty = [c for c in cells if c]
    if not nonempty:
        return False
    joined = " ".join(nonempty)
    value_cells = nonempty[1:] if len(nonempty) > 1 else nonempty
    pure_vals = sum(1 for c in value_cells if _is_pure_value_token(c))
    if pure_vals >= 2:
        return False
    # Reject single long numeric row disguised with 1 number
    if any(re.search(r"\d{3},\d{3}", c) for c in value_cells):
        return False
    if any(k in joined for k in _HEADER_KEYWORDS):
        return True
    date_cols = sum(1 for c in nonempty if re.search(r"20\d{2}\s*年|\d{2}H[12]|\d{2}Q[1-4]", c))
    # Date-bearing data rows (e.g. "副总经理 | 2018年01月 | 否" or "第三届董事会...会议 | 2024年3月14日")
    # must not be mistaken for a period header: headers carry no value placeholders and no long prose cells.
    # Below the first row, a single date cell is a data value; real 2nd-row period headers span >= 2 columns.
    min_date_cols = 1 if row_idx == 0 else 2
    if date_cols >= min_date_cols and pure_vals == 0 and all(len(c) <= 24 for c in value_cells):
        return True
    # Generic rule for non-financial tables (e.g. 姓名 | 性别 | 年龄 | 职务): a row made only of short
    # digit-free labels (>= 2 cells) immediately followed by a row containing at least one numeric/date cell.
    if (
        next_row is not None
        and len(nonempty) >= 2
        and all(len(c) <= 14 and not _NUMBER_TOKEN_RE.search(c) for c in nonempty)
        and any(_NUMBER_TOKEN_RE.search(c) for c in next_row)
    ):
        return True
    return False


def _extract_unit(text: str) -> str:
    m = _UNIT_RE.search(text or "")
    if not m:
        return ""
    return m.group(1) or m.group(2) or m.group(3) or ""


def _extract_currency(text: str) -> str:
    m = _CURRENCY_DECL_RE.search(text or "")
    if not m:
        return ""
    tok = m.group(1).upper()
    if tok in ("美元", "USD"):
        return "USD"
    if tok in ("港元", "港币", "HKD"):
        return "HKD"
    return "CNY"


def _detect_scope(title: str, above_text: str, headers: Sequence[str] = ()) -> str:
    header_joined = " ".join(headers)
    if "合并" in header_joined:
        return "合并"
    combined = f"{title or ''} {above_text or ''}".replace("归属于母公司", "")
    if "母公司" in combined and "合并" not in (title or ""):
        return "母公司"
    return "合并"


def _infer_period_from_front_pages(pages_text: List[str], fallback_title: str = "") -> str:
    sample = fallback_title + "\n" + "\n".join(pages_text[:3])
    year_m = re.search(r"(20\d{2})\s*年", sample)
    if not year_m:
        year_m = re.search(r"(20\d{2})", sample)
    if not year_m:
        return ""
    year = int(year_m.group(1))
    patterns = (
        (r"半年度报告|中期报告|中报", (1, 2)),
        (r"第三季度报告|三季度报告|三季报", (3, 3)),
        (r"第一季度报告|一季度报告|一季报", (1, 1)),
        (r"第二季度报告|二季度报告|二季报", (2, 2)),
        (r"年度报告|年报", (1, 4)),
    )
    for pat, (q_start, q_end) in patterns:
        if re.search(pat, sample):
            return canonical(year, q_start, q_end)
    return ""


def _annotate_headers_and_periods(
    headers: List[str],
    report_period: str,
    table_title: str,
) -> Tuple[List[str], List[str]]:
    """Enrich flattened column headers with explicit period tags and compute covered_periods."""
    covered: List[str] = []
    if report_period:
        covered.append(report_period)
    parsed = parse_range(report_period) if report_period else None
    year = parsed[0] if parsed else None
    q_start = parsed[1] if parsed else None
    q_end = parsed[2] if parsed else None

    has_ytd_col = any("年初至报告期" in h for h in headers)
    enriched: List[str] = []
    for h in headers:
        label = h
        if year and q_start and q_end:
            if (
                ("本报告期" in h or (has_ytd_col and h in ("本期金额", "本期发生额")))
                and "增减" not in h
                and "变动" not in h
            ):
                if q_start == q_end:
                    tag = f"{year}Q{q_end}单季"
                elif (q_start, q_end) == (1, 2):
                    tag = f"{year}H1上半年"
                else:
                    tag = report_period
                if tag not in label:
                    label = f"{h}({tag})"
            elif "年初至报告期" in h and "增减" not in h and "变动" not in h:
                ytd = canonical(year, 1, q_end)
                if ytd not in covered:
                    covered.append(ytd)
                if ytd not in label:
                    label = f"{h}({ytd}累计)"
            elif h in ("本期发生额", "本期金额") and not has_ytd_col:
                stmt_period = canonical(year, 1, q_end)
                if stmt_period not in covered:
                    covered.append(stmt_period)
                label = f"{h}({stmt_period})"
            elif h in ("上期发生额", "上期金额", "上年同期"):
                prior = canonical(
                    year - 1,
                    1 if ("发生额" in h or ("金额" in h and not has_ytd_col)) else q_start,
                    q_end,
                )
                if prior not in covered:
                    covered.append(prior)
                label = f"{h}({prior})"
            elif h in ("期初余额", "年初余额", "上年末余额", "上年年末余额", "上年度末"):
                # Balance-sheet opening balance is always the prior fiscal year-end.
                prior_fy = canonical(year - 1, 1, 4)
                if prior_fy not in covered:
                    covered.append(prior_fy)
                label = f"{h}({prior_fy})"
            elif "上年同期" in h and "年初至报告期" not in h:
                prior_single = canonical(year - 1, q_start, q_end)
                if prior_single not in covered:
                    covered.append(prior_single)

        # Cumulative / year-to-date ranges: "2026年1-9月", "2026年前三季度（1-9月）", "2026年上半年", "2025年度"
        m_ym = re.search(r"(20\d{2})\s*年.*?1\s*[-–—~至到]\s*(3|6|9|12)\s*月", h)
        m_named = re.search(r"(20\d{2})\s*年\s*(前三个?季度|[上前]?半年|前三月|第([一二三四])季度|年度|全年)", h)
        if m_ym:
            y_val = int(m_ym.group(1))
            end_q = {3: 1, 6: 2, 9: 3, 12: 4}[int(m_ym.group(2))]
            p_code = canonical(y_val, 1, end_q)
            if p_code not in covered:
                covered.append(p_code)
        elif m_named:
            y_val = int(m_named.group(1))
            if m_named.group(3):  # "2026年第三季度" -> single quarter
                q = "一二三四".index(m_named.group(3)) + 1
                p_code = canonical(y_val, q, q)
            else:
                end_q = {
                    "前三季度": 3, "前三个季度": 3, "前三季": 3,
                    "上半年": 2, "前半年": 2, "半年": 2, "前三月": 1,
                    "年度": 4, "全年": 4,
                }[m_named.group(2)]
                p_code = canonical(y_val, 1, end_q)
            if p_code not in covered:
                covered.append(p_code)
        else:
            m_date = re.search(r"(20\d{2})\s*年\s*0?(3|6|9|12)\s*月\s*(?:30|31)\s*日", h)
            if m_date:
                y_val = int(m_date.group(1))
                mon = int(m_date.group(2))
                p_code = {3: f"{y_val}Q1", 6: f"{y_val}H1", 9: f"{y_val}Q3", 12: f"{y_val}FY"}[mon]
                if p_code not in covered:
                    covered.append(p_code)

            for m_yr in re.finditer(r"(20\d{2})\s*(?:[AFY]\b|年度|年(?!\s*\d+\s*月))", h):
                p_code = f"{m_yr.group(1)}FY"
                if p_code not in covered:
                    covered.append(p_code)

        for m_sp in re.finditer(r"(?<!\d)(2\d)(H[12]|Q[1-4])(?!\w)", h, re.I):
            y_val = 2000 + int(m_sp.group(1))
            suf = m_sp.group(2).upper()
            p_code = f"{y_val}{suf}"
            if p_code not in covered:
                covered.append(p_code)

        enriched.append(label)

    return enriched, covered


def _flatten_header_rows(header_rows: List[List[str]]) -> List[str]:
    """Flatten multi-row colspan/rowspan header grids into hierarchical `Parent_Child` column names."""
    if not header_rows:
        return []
    num_cols = len(header_rows[0])
    if len(header_rows) == 1:
        return [c or f"列{idx + 1}" for idx, c in enumerate(header_rows[0])]

    # Fix common TableFormer colspan overshoot onto col 1 ('附注') when row 0 has 4 dates for cols 2..5
    # e.g. Row 0: ['', '2025年12月31日', '2025年12月31日', '2024年12月31日', '2025年12月31日', '2024年12月31日']
    #      Row 1: ['负债及股东权益', '附注', '合并', '合并', '公司', '公司']
    flattened: List[str] = []
    for col_idx in range(num_cols):
        bottom = header_rows[-1][col_idx]
        if bottom in _META_COL_NAMES:
            flattened.append(bottom)
            continue
        parts: List[str] = []
        for r_idx, h_row in enumerate(header_rows):
            tok = h_row[col_idx]
            if not tok:
                continue
            if tok in _META_COL_NAMES and r_idx < len(header_rows) - 1 and bottom:
                continue
            if not parts or parts[-1] != tok:
                parts.append(tok)
        if not parts:
            flattened.append(f"列{col_idx + 1}")
        elif len(parts) == 1:
            flattened.append(parts[0])
        else:
            # Join standalone period/scope hierarchy with `_`, or concatenate wrapped half-phrases directly
            merged = parts[0]
            for nxt in parts[1:]:
                if nxt in ("合并", "母公司", "公司", "集团", "本集团", "本公司", "期末", "期初", "本期", "上期", "金额", "比例"):
                    merged = f"{merged}_{nxt}"
                elif re.search(r"20\d{2}|年度|报告期|月\d+日", merged) and not nxt.startswith(("增减", "变动", "幅度")):
                    merged = f"{merged}_{nxt}"
                else:
                    merged = f"{merged}{nxt}"
            flattened.append(merged)
    return flattened


def _extract_matrix_grid(raw_matrix: Sequence[Sequence[Optional[str]]]) -> Tuple[List[str], List[List[str]], int]:
    """Convert any 2D cell matrix (from Docling `TableFormer` or bordered `PyMuPDF` grid) into:
    - flattened parent-child `headers` (empty list if headless continuation table)
    - column-aligned, split-row-repaired `body_rows`
    - logical `num_cols`
    """
    if not raw_matrix:
        return [], [], 0

    raw_rows: List[List[str]] = [[_clean_cell(c) for c in row] for row in raw_matrix]
    raw_rows = [r for r in raw_rows if any(r)]
    if not raw_rows:
        return [], [], 0

    max_cols = max(len(r) for r in raw_rows)
    padded = [r + [""] * (max_cols - len(r)) for r in raw_rows]

    # Drop columns that are 100% empty across the entire table
    active_cols = [c_idx for c_idx in range(max_cols) if any(r[c_idx] for r in padded)]
    if not active_cols:
        return [], [], 0
    matrix = [[r[c_idx] for c_idx in active_cols] for r in padded]
    num_cols = len(active_cols)

    # Identify 0..3 leading header rows strictly guarded against numeric data rows
    header_count = 0
    for r_idx in range(min(3, len(matrix))):
        cand = matrix[r_idx]
        nxt = matrix[r_idx + 1] if r_idx + 1 < len(matrix) else None
        if _row_looks_like_header(cand, next_row=nxt, row_idx=r_idx):
            header_count = r_idx + 1
        else:
            break

    headers = _flatten_header_rows(matrix[:header_count]) if header_count > 0 else []
    raw_body = matrix[header_count:]

    # Repair split rows while keeping strict fixed-column alignment
    body_rows: List[List[str]] = []
    idx = 0
    while idx < len(raw_body):
        cur = list(raw_body[idx])
        first = cur[0]
        rest_empty = all(c == "" for c in cur[1:])

        # Case A: Label-only row (not a section divider) immediately followed by headless value row
        if (
            first
            and rest_empty
            and idx + 1 < len(raw_body)
            and raw_body[idx + 1][0] == ""
            and any(_has_numeric_value(x) for x in raw_body[idx + 1][1:])
            and first not in _CATEGORY_ONLY_LABELS
            and not first.endswith(("：", ":"))
            and not _SUBHEADING_START_RE.match(first)
        ):
            merged_row = [first] + list(raw_body[idx + 1][1:])
            body_rows.append(merged_row)
            idx += 2
            continue

        # Case B: Wrapped label suffix row after a populated data row
        if (
            first
            and rest_empty
            and body_rows
            and any(body_rows[-1][1:])
            and first not in _CATEGORY_ONLY_LABELS
            and not first.endswith(("：", ":"))
            and not _SUBHEADING_START_RE.match(first)
        ):
            prev_label = body_rows[-1][0]
            unclosed_paren = (
                prev_label.count("（") + prev_label.count("(")
                > prev_label.count("）") + prev_label.count(")")
            )
            closes_paren = (
                first.count("）") + first.count(")")
                > first.count("（") + first.count("(")
            )
            starts_paren = first.startswith(("（", "("))
            wrapped_tail = (
                len(prev_label) >= 10
                and len(first) <= 12
                and not first.startswith(("其中", "减：", "加：", "合计", "总计", "小计"))
                and not _has_numeric_value(first)
            )
            if unclosed_paren or closes_paren or starts_paren or wrapped_tail:
                body_rows[-1][0] = _clean_cell(prev_label + first)
                idx += 1
                continue

        # Deduplicate adjacent col_span echo in data rows ONLY if a non-numeric label was duplicated across all cols
        if len(set(c for c in cur if c)) == 1 and not _has_numeric_value(first):
            cur = [first] + [""] * (num_cols - 1)

        body_rows.append(cur)
        idx += 1

    return headers, body_rows, num_cols


def _extract_docling_grid(table_item) -> Tuple[List[str], List[List[str]], int]:
    grid = getattr(table_item.data, "grid", None)
    if not grid:
        return [], [], 0
    return _extract_matrix_grid([[c.text for c in row] for row in grid])


def _bboxes_overlap(b1: Tuple[float, float, float, float], b2: Tuple[float, float, float, float]) -> bool:
    x_overlap = max(0.0, min(b1[2], b2[2]) - max(b1[0], b2[0]))
    y_overlap = max(0.0, min(b1[3], b2[3]) - max(b1[1], b2[1]))
    return x_overlap > 10.0 and y_overlap > 6.0


def _above_table_text(page: fitz.Page, table_bbox: Tuple[float, float, float, float]) -> str:
    _, y0, _, _ = table_bbox
    clip = fitz.Rect(0, max(0.0, y0 - 110.0), page.rect.width, y0 + 2.0)
    return page.get_text("text", clip=clip).strip()


def _extract_table_caption(
    page: fitz.Page,
    table_bbox: Tuple[float, float, float, float],
    other_bboxes: Sequence[Tuple[float, float, float, float]] = (),
    lead_items: Sequence[str] = (),
) -> str:
    """Combine geometric short lines immediately above `table_bbox` + Docling reading-order lead lines."""
    _, y0, _, _ = table_bbox
    top_y = max(46.0, y0 - 86.0)
    for ob in other_bboxes:
        if ob is not table_bbox and ob[3] <= y0 + 4.0 and ob[3] > top_y:
            top_y = ob[3] + 2.0

    candidates: List[str] = []
    if y0 + 2.0 > top_y:
        clip = fitz.Rect(0, top_y, page.rect.width, y0 + 2.0)
        candidates.extend(page.get_text("text", clip=clip).splitlines())
    for ld in lead_items:
        candidates.append(ld)

    kept: List[str] = []
    for raw in candidates:
        s = _clean_cell(raw)
        # Same-baseline spans get glued by _clean_cell ("单位：元币种：人民币审计类型：未经审计") -> split on known labels
        s = re.sub(r"(?<=\S)(?=(?:币种|审计类型|审计意见类型|审计情况|编制单位|金额单位)\s*[：:])", " | ", s)
        if not s or len(s) <= 1:
            continue
        if _PAGE_NO_LINE_RE.match(s):
            continue
        if re.fullmatch(r"[-+]?\d[\d,]*(?:\.\d+)?%?", s):
            continue
        if any(b in s for b in _DECORATIVE_BOILERPLATE):
            continue
        if s.endswith(("报告全文", "年度报告", "半年度报告", "季度报告")) and "股份有限公司" in s and len(s) > 18:
            continue
        has_signal = any(k in s for k in _CAPTION_SIGNAL_WORDS)
        if s.endswith("。") and not any(k in s for k in ("单位", "币种", "注明", "口径", "审计")):
            continue
        if len(s) > 54 and not has_signal:
            continue
        if len(s) > 30 and s.endswith(("；", "，")) and not has_signal:
            continue
        if s not in kept:
            kept.append(s)

    if not kept:
        return ""
    return " | ".join(kept[-3:])[:150]


def _detect_statement_title(text: str, current_stmt: str = "") -> str:
    if not text:
        return current_stmt
    found = ""
    for line in text.splitlines():
        s = _clean_cell(line)
        for kw in _STATEMENT_HEADINGS:
            if kw in s and len(s) <= 48:
                found = kw
    return found or current_stmt


def _stitch_cross_page_tables(tables: Sequence[_ExtractedTable]) -> List[_LogicalTable]:
    """Merge multi-page split tables into unified `_LogicalTable` entities before chunking."""
    logical_tables: List[_LogicalTable] = []

    for tbl in tables:
        if not tbl.body_rows and not tbl.raw_headers:
            continue

        can_stitch = False
        if logical_tables:
            prev = logical_tables[-1]
            on_next_page = tbl.page_num == prev.end_page + 1
            prev_near_bottom = prev.end_bbox[3] > prev.end_page_height - 190.0
            curr_near_top = tbl.bbox[1] < 165.0
            cols_compatible = abs(tbl.num_cols - prev.num_cols) <= 1

            headless_cont = not tbl.raw_headers and prev.raw_headers and cols_compatible
            repeated_header_cont = (
                bool(tbl.raw_headers)
                and tbl.raw_headers == prev.raw_headers
                and (
                    "续" in tbl.caption
                    or (tbl.statement_title and tbl.statement_title == prev.statement_title)
                )
            )
            if on_next_page and prev_near_bottom and curr_near_top and (headless_cont or repeated_header_cont):
                can_stitch = True

        if can_stitch:
            prev = logical_tables[-1]
            target_cols = prev.num_cols
            for row in tbl.body_rows:
                aligned = (row + [""] * target_cols)[:target_cols]
                prev.rows_with_page.append((tbl.page_num, aligned))
            prev.end_page = tbl.page_num
            prev.end_bbox = tbl.bbox
            prev.end_page_height = tbl.page_height
            if not prev.unit and tbl.unit:
                prev.unit = tbl.unit
        else:
            if not tbl.body_rows:
                continue
            logical_tables.append(
                _LogicalTable(
                    start_page=tbl.page_num,
                    end_page=tbl.page_num,
                    end_bbox=tbl.bbox,
                    end_page_height=tbl.page_height,
                    section_breadcrumb=tbl.section_breadcrumb,
                    statement_title=tbl.statement_title,
                    caption=tbl.caption,
                    raw_headers=list(tbl.raw_headers),
                    rows_with_page=[(tbl.page_num, r) for r in tbl.body_rows],
                    num_cols=tbl.num_cols,
                    unit=tbl.unit,
                    currency=tbl.currency,
                    scope=tbl.scope,
                )
            )

    return logical_tables


def _format_row_md(cells: Sequence[str]) -> str:
    return " | ".join(c if c != "" else "-" for c in cells)


def _is_accounting_section_break(row: Sequence[str]) -> bool:
    first = (row[0] or "").strip()
    if not first:
        return False
    rest_empty = all(not c for c in row[1:])
    if first in _CATEGORY_ONLY_LABELS:
        return True
    if rest_empty and any(first.startswith(p) for p in _ACCOUNTING_BREAK_PREFIXES):
        return True
    return False


def _split_logical_table_semantically(
    rows_with_page: Sequence[Tuple[int, List[str]]],
) -> List[List[Tuple[int, List[str]]]]:
    """Whole-table-first dynamic splitter:
    - Keep the entire stitched table as 1 intact chunk whenever <= MAX_WHOLE_TABLE_ROWS and <= MAX_WHOLE_TABLE_CHARS.
    - Otherwise split preferentially on accounting category headers (e.g. 非流动资产 / 流动负债 / 股东权益)
      within token budget, never orphan-slicing 2-row stubs.
    """
    if not rows_with_page:
        return []
    rendered_lens = [len(_format_row_md(r)) + 1 for _, r in rows_with_page]
    total_chars = sum(rendered_lens)
    if len(rows_with_page) <= MAX_WHOLE_TABLE_ROWS and total_chars <= MAX_WHOLE_TABLE_CHARS:
        return [list(rows_with_page)]

    groups: List[List[Tuple[int, List[str]]]] = []
    cur_group: List[Tuple[int, List[str]]] = []
    cur_chars = 0

    for idx, item in enumerate(rows_with_page):
        _, row = item
        r_len = rendered_lens[idx]
        rem_rows = len(rows_with_page) - idx

        at_semantic_break = _is_accounting_section_break(row)
        soft_ready = len(cur_group) >= TARGET_SPLIT_MIN_ROWS or cur_chars >= TARGET_SPLIT_MIN_CHARS
        hard_limit = len(cur_group) >= HARD_SPLIT_MAX_ROWS or (cur_chars + r_len) > HARD_SPLIT_MAX_CHARS

        if cur_group and rem_rows >= 4 and ((at_semantic_break and soft_ready) or hard_limit):
            groups.append(cur_group)
            cur_group = []
            cur_chars = 0

        cur_group.append(item)
        cur_chars += r_len

    if cur_group:
        if groups and len(cur_group) <= 3:
            groups[-1].extend(cur_group)
        else:
            groups.append(cur_group)
    return groups


def _load_meta_cache(cache_path: Optional[Path]) -> Dict[str, Dict[str, str]]:
    if not cache_path or not Path(cache_path).is_file():
        return {}
    try:
        data = json.loads(Path(cache_path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_meta_cache_entry(cache_path: Path, sha256: str, entry: Dict[str, str]) -> None:
    cache_path = Path(cache_path)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with _META_CACHE_LOCK:
        current = _load_meta_cache(cache_path)
        current[sha256] = entry
        tmp_path = cache_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(cache_path)


def _normalize_llm_doc_meta(raw_obj: Dict[str, Any], fallback_period: str = "") -> Dict[str, str]:
    company = str(raw_obj.get("company") or "").strip()
    report_title = str(raw_obj.get("report_title") or "").strip()
    raw_period = str(raw_obj.get("report_period") or "").strip().upper()
    if parse_range(raw_period) is None:
        raw_period = fallback_period

    raw_cur = str(raw_obj.get("currency") or "CNY").strip().upper()
    if raw_cur in ("USD", "美元", "US$"):
        currency = "USD"
    elif raw_cur in ("HKD", "港元", "港币", "HK$"):
        currency = "HKD"
    else:
        currency = "CNY"

    raw_unit = str(raw_obj.get("default_unit") or "").strip()
    for prefix in ("人民币", "CNY", "RMB", "美元", "USD", "港元", "港币", "HKD"):
        if raw_unit.upper().startswith(prefix.upper()) and len(raw_unit) > len(prefix):
            raw_unit = raw_unit[len(prefix) :].strip()
    default_unit = raw_unit if raw_unit in ("元", "千元", "万元", "百万元", "亿元") else ""

    raw_kind = str(raw_obj.get("doc_kind") or "").strip().lower()
    doc_kind = "broker_report" if "broker" in raw_kind or "研报" in raw_kind else "official_filing"
    return {
        "company": company,
        "report_title": report_title,
        "report_period": raw_period,
        "currency": currency,
        "default_unit": default_unit,
        "doc_kind": doc_kind,
    }


def extract_pdf_doc_metadata_llm(
    pdf_path: Path,
    llm_client: Any = None,
    cache_path: Optional[Path] = None,
    force_refresh: bool = False,
) -> Dict[str, str]:
    """Extract document-level metadata `{company, report_title, report_period, currency, default_unit, doc_kind}`
    using 1 lightweight LLM call over cover pages + first financial statement header, cached by SHA-256.
    """
    pdf_path = Path(pdf_path)
    sha256 = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    if not force_refresh and cache_path:
        cached = _load_meta_cache(cache_path).get(sha256)
        if isinstance(cached, dict) and cached.get("currency"):
            return cached

    if llm_client is None:
        return {}

    doc = fitz.open(pdf_path)
    try:
        front_pages = [doc[i].get_text("text") for i in range(min(2, len(doc)))]
        front_sample = "\n--- PAGE BREAK ---\n".join(p.strip()[:800] for p in front_pages if p.strip())
        fallback_period = _infer_period_from_front_pages(
            [doc[i].get_text("text") for i in range(min(3, len(doc)))], pdf_path.stem
        )

        fin_sample = ""
        fin_page_no = 0
        scan_limit = min(len(doc), 160)
        stmt_markers = ("合并资产负债表", "合并及公司资产负债表", "合并利润表", "主要会计数据和财务指标", "主要财务数据")
        for idx in range(scan_limit):
            txt = doc[idx].get_text("text")
            if any(m in txt for m in stmt_markers) and any(
                u in txt for u in ("单位", "千元", "万元", "百万元", "亿元", "人民币", "元")
            ):
                fin_sample = txt.strip()[:1000]
                fin_page_no = idx + 1
                break
        if not fin_sample:
            for idx in range(min(len(doc), 30)):
                txt = doc[idx].get_text("text")
                if "营业收入" in txt or "营业总收入" in txt:
                    fin_sample = txt.strip()[:1000]
                    fin_page_no = idx + 1
                    break
    finally:
        doc.close()

    prompt = (
        "你是严谨的金融文档元数据标注助手。请根据下方提供的 PDF 封面页文本与首个核心财务报表页片段，"
        "提取整份文档的全局默认元数据，并只输出一个合法 JSON 对象（不要输出任何 Markdown 代码块以外的解释）。\n\n"
        "字段要求：\n"
        '- "company": 上市公司中文简称（例如 "宁德时代"、"比亚迪"、"美的集团"、"中芯国际"、"贵州茅台"）\n'
        '- "report_title": 报告正式标题（如 "宁德时代新能源科技股份有限公司2025年年度报告"）\n'
        '- "report_period": 规范报告期代码，只能用 YYYYQ1 / YYYYH1 / YYYYQ3 / YYYYFY 格式（如 "2025FY", "2026H1", "2026Q3"）\n'
        '- "currency": 核心财务报表记账本位币，只能填 "CNY" / "USD" / "HKD"。\n'
        "  【重要】：必须看财务报表表头的本位币（如人民币千元 -> CNY），绝不能因为致股东信或行业综述里提到“全球市场XX亿美元”就误判为 USD！\n"
        '- "default_unit": 核心财务报表的默认金额单位，只能填 "元" / "千元" / "万元" / "百万元" / "亿元" 或 ""（未统一注明时填空字符串）\n'
        '- "doc_kind": 官方定期财报/公告填 "official_filing"，券商研究报告填 "broker_report"\n\n'
        f"【文件名】: {pdf_path.name}\n"
        f"【前两页封面与导读片段】:\n{front_sample}\n\n"
        f"【首个财务数据页片段 (P{fin_page_no})】:\n{fin_sample or '(无单独报表页)'}\n"
    )

    resp = llm_client.chat(
        messages=[{"role": "user", "content": prompt}],
        tools=None,
        max_tokens=320,
    )
    text = (resp.content or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
    m_json = re.search(r"\{.*\}", text, flags=re.S)
    parsed_obj = json.loads(m_json.group(0) if m_json else text)
    normalized = _normalize_llm_doc_meta(parsed_obj, fallback_period=fallback_period)
    if cache_path:
        _save_meta_cache_entry(cache_path, sha256, normalized)
    return normalized


_SECTION_LINE_RE = re.compile(
    r"^\s*(?:第[一二三四五六七八九十]+节\s*.{1,35}|[一二三四五六七八九十]+[、.．]\s*[^\d\s].{1,45}|（[一二三四五六七八九十]+）\s*[^\d\s].{1,45}|\d+[、.．]\s*(?:合并|母公司).{2,25})\s*$"
)


def _page_likely_has_table(page: fitz.Page, text: str) -> bool:
    """Ultra-fast (<0.3ms) conservative check: returns False ONLY for pure linear prose pages
    (no table rulings and fewer than 2 multi-number lines), routing 100% of bordered, 3-line,
    and whitespace tables to Docling TableFormer while skipping hundreds of pure-prose governance pages.
    """
    if not text or len(text.strip()) < 20:
        return False
    multi_num_lines = 0
    for ln in text.splitlines():
        if len(_NUMBER_TOKEN_RE.findall(ln)) >= 2:
            multi_num_lines += 1
            if multi_num_lines >= 2:
                return True
    if any(m in text[:300] for m in _CORE_FIN_PAGE_MARKERS):
        return True
    drawings = page.get_drawings()
    if len(drawings) >= 6:
        return True
    return False


def _select_candidate_pages(doc: fitz.Document, max_pages: int, focus_query: str = "") -> Optional[List[int]]:
    """Fast 50ms PyMuPDF plain-text prefilter for large online PDFs (> max_pages) so we feed ONLY
    the ~12-16 highest-value core financial statement & query-relevant pages into Docling TableFormer.
    """
    total = len(doc)
    if max_pages <= 0 or total <= max_pages:
        return None

    q_terms = [t for t in re.findall(r"[\u4e00-\u9fff]{2,12}|20\d{2}", focus_query or "") if len(t) >= 2]
    selected: Set[int] = {0}
    core_pages: List[int] = []
    scored: List[Tuple[float, int]] = []

    for idx in range(total):
        txt = doc[idx].get_text("text")
        if not txt or len(txt.strip()) < 20:
            continue
        # Skip Table of Contents pages full of dotted leader lines ("......")
        if txt.count("...") >= 6 or txt.count("…") >= 6:
            continue

        top_head = "\n".join(txt.splitlines()[:10])
        is_core_stmt = (
            any(m in top_head for m in _CORE_FIN_PAGE_MARKERS)
            and "项目注释" not in top_head
            and "报表附注" not in top_head
            and (
                any(u in txt[:500] for u in ("单位", "千元", "百万元", "万元", "亿元", "人民币"))
                or bool(re.search(r"\d{2,3},\d{3}", txt))
            )
        )
        if is_core_stmt:
            core_pages.append(idx)
            continue

        score = 0.0
        if idx < 12 and re.search(r"\d{2,3},\d{3}", txt):
            score += 8.0
        for term in q_terms:
            if term in txt:
                score += 2.0 + min(3.0, txt.count(term) * 0.4)
        if re.search(r"\d{2,3},\d{3}", txt):
            score += 1.0
        if score > 0:
            scored.append((score, idx))

    # Add core statement pages + their immediate +1 continuation page first (strictly within budget).
    # If Chinese CAS balance sheet ("合并资产负债表"/"合并及公司资产负债表") is present, deprioritize
    # trailing IFRS appendix pages ("合并财务状况表"/"合并综合收益表") to avoid duplicate dual-standard tables.
    has_cas_bs = any(
        ("合并资产负债表" in doc[i].get_text("text")[:400] or "合并及公司资产负债表" in doc[i].get_text("text")[:400])
        for i in core_pages
    )
    filtered_core = [
        i for i in core_pages
        if not (has_cas_bs and any(k in doc[i].get_text("text")[:400] for k in ("合并财务状况表", "合并综合收益表")))
    ]
    for idx in filtered_core:
        if len(selected) >= max_pages:
            break
        selected.add(idx)
        if idx + 1 < total and len(selected) < max_pages:
            selected.add(idx + 1)

    scored.sort(key=lambda item: (-item[0], item[1]))
    for _, idx in scored:
        if len(selected) >= max_pages:
            break
        selected.add(idx)

    return sorted(selected)


def _chunk_narrative_paragraphs(
    paragraphs: Sequence[str],
    max_chars: int = 560,
    overlap_chars: int = 80,
) -> List[str]:
    """Pack paragraphs along natural paragraph boundaries before falling back to sliding window."""
    if not paragraphs:
        return []
    pieces: List[str] = []
    cur: List[str] = []
    cur_len = 0

    for para in paragraphs:
        p = para.strip()
        if not p:
            continue
        if len(p) > max_chars:
            if cur:
                pieces.append("\n".join(cur))
                cur, cur_len = [], 0
            step = max(120, max_chars - overlap_chars)
            for start in range(0, len(p), step):
                seg = p[start : start + max_chars].strip()
                if len(seg) >= 30 or not pieces:
                    pieces.append(seg)
                if start + max_chars >= len(p):
                    break
            continue

        if cur and cur_len + len(p) + 1 > max_chars:
            joined = "\n".join(cur)
            pieces.append(joined)
            # Carry trailing short paragraph as semantic overlap if brief
            if len(cur[-1]) <= overlap_chars * 2:
                cur = [cur[-1], p]
                cur_len = len(cur[0]) + len(p) + 1
            else:
                cur = [p]
                cur_len = len(p)
        else:
            cur.append(p)
            cur_len += len(p) + (1 if len(cur) > 1 else 0)

    if cur:
        tail = "\n".join(cur)
        if len(tail) < 35 and pieces:
            pieces[-1] = f"{pieces[-1]}\n{tail}"
        else:
            pieces.append(tail)
    return [x for x in pieces if len(x.strip()) >= 35]


def parse_pdf_to_chunks(
    pdf_path: Path,
    doc_id: str,
    company: str,
    report_title: str = "",
    report_period: str = "",
    published_at: str = "",
    source_url: str = "",
    table_rows_per_chunk: int = MAX_WHOLE_TABLE_ROWS,
    narrative_chunk_chars: int = 560,
    narrative_overlap_chars: int = 80,
    meta_cache_path: Optional[Path] = None,
    llm_client: Any = None,
    max_full_parse_pages: int = 0,
    focus_query: str = "",
    models_dir: Optional[Path] = None,
) -> List[ChunkRecord]:
    """Parse a financial PDF using Docling (`TableFormer` + `DoclingDocument` tree) into:
    - Cross-page stitched, whole-table-first / accounting-section `table` ChunkRecords with flattened headers
    - Paragraph-aligned `narrative` ChunkRecords with hierarchical section breadcrumbs
    """
    from docling.datamodel.base_models import DocumentStream
    from docling_core.types.doc import DocItemLabel, SectionHeaderItem, TableItem

    pdf_path = Path(pdf_path)
    raw_bytes = pdf_path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()

    llm_meta: Dict[str, str] = {}
    if meta_cache_path:
        llm_meta = _load_meta_cache(meta_cache_path).get(sha256) or {}
    if not llm_meta and llm_client is not None:
        try:
            llm_meta = extract_pdf_doc_metadata_llm(
                pdf_path=pdf_path, llm_client=llm_client, cache_path=meta_cache_path
            )
        except Exception:
            llm_meta = {}

    fitz_doc = fitz.open(stream=raw_bytes, filetype="pdf")
    try:
        total_pages = len(fitz_doc)
        if total_pages == 0:
            return []

        front_pages = [fitz_doc[i].get_text("text") for i in range(min(3, total_pages))]
        resolved_company = company or llm_meta.get("company") or "未知公司"
        title = report_title or llm_meta.get("report_title") or pdf_path.stem
        inferred_period = (
            report_period
            or llm_meta.get("report_period")
            or _infer_period_from_front_pages(front_pages, title)
        )
        base_locator = source_url or str(pdf_path.name)
        doc_default_unit = (
            llm_meta["default_unit"]
            if "default_unit" in llm_meta
            else _extract_unit("\n".join(front_pages[:2]))
        )
        doc_default_currency = (
            llm_meta["currency"]
            if llm_meta.get("currency")
            else (_extract_currency("\n".join(front_pages[:2])) or "CNY")
        )

        # Tiered page routing:
        # - Short filings (<= 25 pages: Q1/Q3/broker) & online prefiltered PDFs (`max_full_parse_pages > 0`):
        #   ALL table-candidate pages go through Docling TableFormer.
        # - Long 200+ page annual/interim reports (`max_full_parse_pages == 0`):
        #   1) Front summary pages + core financial statements (+ continuations) + ANY borderless 3-line table pages
        #      go through Docling TableFormer (`docling_0based`).
        #   2) Simple fully-bordered footnote pages go through fast PyMuPDF bordered-grid extraction (`bordered_0based`),
        #      feeding the exact same unified cross-page stitching & whole-table semantic chunking pipeline.
        #   3) Pure linear prose pages (`prose_only_set`) extract paragraphs directly in <0.2ms/page.
        all_page_texts = [fitz_doc[i].get_text("text") for i in range(total_pages)]
        selected_0based = _select_candidate_pages(fitz_doc, max_full_parse_pages, focus_query)
        active_0based = selected_0based if selected_0based is not None else list(range(total_pages))

        docling_set: Set[int] = set()
        bordered_set: Set[int] = set()
        prose_only_set: Set[int] = set()

        if selected_0based is not None or total_pages <= 25:
            for idx in active_0based:
                if _page_likely_has_table(fitz_doc[idx], all_page_texts[idx]):
                    docling_set.add(idx)
                else:
                    prose_only_set.add(idx)
        else:
            # First mark front summary pages + core financial statement pages (+2 continuations) for Docling
            core_docling_set: Set[int] = set()
            for idx in active_0based:
                txt = all_page_texts[idx]
                if not txt or len(txt.strip()) < 20 or txt.count("...") >= 6 or txt.count("…") >= 6:
                    continue
                top_head = "\n".join(txt.splitlines()[:10])
                is_core = (
                    any(m in top_head for m in _CORE_FIN_PAGE_MARKERS)
                    and "项目注释" not in top_head
                    and "报表附注" not in top_head
                )
                if is_core:
                    core_docling_set.add(idx)
                    if idx + 1 < total_pages:
                        core_docling_set.add(idx + 1)
                    if idx + 2 < total_pages:
                        core_docling_set.add(idx + 2)
                elif idx < 12 and _page_likely_has_table(fitz_doc[idx], txt):
                    core_docling_set.add(idx)

            for idx in active_0based:
                txt = all_page_texts[idx]
                if not _page_likely_has_table(fitz_doc[idx], txt):
                    prose_only_set.add(idx)
                elif idx in core_docling_set:
                    docling_set.add(idx)
                else:
                    # Check if PyMuPDF finds clean bordered tables; if 0 bordered tables -> borderless/3-line -> Docling!
                    ft = fitz_doc[idx].find_tables()
                    if ft.tables:
                        bordered_set.add(idx)
                    else:
                        multi_num = sum(1 for ln in txt.splitlines() if len(_NUMBER_TOKEN_RE.findall(ln)) >= 2)
                        if multi_num >= 4:
                            docling_set.add(idx)
                        else:
                            prose_only_set.add(idx)

        docling_0based = sorted(docling_set)

        section_stack: List[Tuple[int, str]] = []
        current_stmt_title = ""
        lead_buffer_by_page: Dict[int, List[str]] = {}
        page_table_bboxes: Dict[int, List[Tuple[float, float, float, float]]] = {}
        extracted_tables: List[_ExtractedTable] = []
        narrative_by_page: Dict[int, List[Tuple[str, List[str]]]] = {}

        # Pre-scan section headings per page so prose-only, bordered-footnote, and Docling pages share one timeline
        rolling_heading_by_page: Dict[int, str] = {}
        rolling_sec = "概览"
        for p_idx in range(total_pages):
            for ln in all_page_texts[p_idx].splitlines()[:20]:
                s = _clean_cell(ln)
                if _SECTION_LINE_RE.match(s) and not s.endswith("报告全文"):
                    rolling_sec = s[:55]
                st = _detect_statement_title(s, "")
                if st:
                    rolling_sec = st
            rolling_heading_by_page[p_idx + 1] = rolling_sec

        # Fast-path 1: Simple fully-bordered footnote pages -> unified `_ExtractedTable` + non-table prose
        for p_idx in sorted(bordered_set):
            real_page_num = p_idx + 1
            f_page = fitz_doc[p_idx]
            p_h = f_page.rect.height
            ft = f_page.find_tables()
            raw_bboxes = [tuple(t.bbox) for t in ft.tables]
            valid_bboxes: List[Tuple[float, float, float, float]] = []
            sec_label = rolling_heading_by_page.get(real_page_num, "概览")

            for t_i, tbl_obj in enumerate(ft.tables):
                bbox = raw_bboxes[t_i]
                raw_mat = tbl_obj.extract()
                headers, body_rows, num_cols = _extract_matrix_grid(raw_mat)
                if not headers and not body_rows:
                    continue
                flat_sample = " ".join(headers[:4]) + " " + " ".join(" ".join(r) for r in body_rows[:2])
                if (bbox[1] > p_h - 65 or bbox[3] < 68) and (
                    any(b in flat_sample for b in _DECORATIVE_BOILERPLATE)
                    or (len(body_rows) <= 1 and not headers)
                ):
                    continue
                valid_bboxes.append(bbox)
                caption = _extract_table_caption(f_page, bbox, raw_bboxes[:t_i])
                above = _above_table_text(f_page, bbox)
                stmt_t = _detect_statement_title(f"{caption}\n{above}", "")
                inline_s = " ".join(headers) + " " + " ".join(" ".join(r) for r in body_rows[:4])
                unit = _extract_unit(caption) or _extract_unit(above) or _extract_unit(inline_s) or doc_default_unit
                currency = _extract_currency(caption) or _extract_currency(above) or doc_default_currency
                scope = _detect_scope(stmt_t or sec_label, f"{caption} {above}", headers)
                extracted_tables.append(
                    _ExtractedTable(
                        page_num=real_page_num,
                        bbox=bbox,
                        page_height=p_h,
                        section_breadcrumb=stmt_t or sec_label,
                        statement_title=stmt_t,
                        caption=caption,
                        raw_headers=headers,
                        body_rows=body_rows,
                        num_cols=num_cols,
                        unit=unit,
                        currency=currency,
                        scope=scope,
                    )
                )

            paras: List[str] = []
            for blk in f_page.get_text("blocks"):
                if len(blk) < 7 or blk[6] != 0:
                    continue
                b_rect = (blk[0], blk[1], blk[2], blk[3])
                if any(_bboxes_overlap(b_rect, tb) for tb in valid_bboxes):
                    continue
                if (b_rect[1] < 52 or b_rect[3] > p_h - 52) and len(blk[4].strip()) < 80:
                    continue
                clean_p = _clean_cell(blk[4])
                if not clean_p or _PAGE_NO_LINE_RE.match(clean_p) or any(b in clean_p for b in _DECORATIVE_BOILERPLATE):
                    continue
                if clean_p.endswith("报告全文") and len(clean_p) > 16:
                    continue
                paras.append(clean_p)
            if paras:
                narrative_by_page.setdefault(real_page_num, []).append((sec_label, paras))

        # Fast-path 2: Pure linear prose pages (0 tables on page)
        for p_idx in sorted(prose_only_set):
            real_page_num = p_idx + 1
            f_page = fitz_doc[p_idx]
            p_h = f_page.rect.height
            paras: List[str] = []
            sec_label = rolling_heading_by_page.get(real_page_num, "概览")
            for blk in f_page.get_text("blocks"):
                if len(blk) < 7 or blk[6] != 0:
                    continue
                if (blk[1] < 52 or blk[3] > p_h - 52) and len(blk[4].strip()) < 80:
                    continue
                clean_p = _clean_cell(blk[4])
                if not clean_p or _PAGE_NO_LINE_RE.match(clean_p):
                    continue
                if any(b in clean_p for b in _DECORATIVE_BOILERPLATE):
                    continue
                if clean_p.endswith("报告全文") and len(clean_p) > 16:
                    continue
                if _SECTION_LINE_RE.match(clean_p):
                    sec_label = clean_p[:55]
                    continue
                paras.append(clean_p)
            if paras:
                narrative_by_page.setdefault(real_page_num, []).append((sec_label, paras))

        dl_doc = None
        page_map: Dict[int, int] = {}
        if docling_0based:
            converter = get_docling_converter(models_dir=models_dir, accurate=True)
            if len(docling_0based) < total_pages:
                sub_pdf = fitz.open()
                try:
                    for p_idx in docling_0based:
                        sub_pdf.insert_pdf(fitz_doc, from_page=p_idx, to_page=p_idx)
                    sub_bytes = sub_pdf.tobytes()
                finally:
                    sub_pdf.close()
                page_map = {sub_i + 1: orig_idx + 1 for sub_i, orig_idx in enumerate(docling_0based)}
                dl_source: Any = DocumentStream(name=pdf_path.name, stream=BytesIO(sub_bytes))
            else:
                page_map = {p: p for p in range(1, total_pages + 1)}
                dl_source = pdf_path

            conv_res = converter.convert(dl_source)
            dl_doc = conv_res.document

        def _current_breadcrumb(page_no: int) -> str:
            if not section_stack:
                return current_stmt_title or rolling_heading_by_page.get(page_no, "概览")
            parts = [t for _, t in section_stack[-3:]]
            if current_stmt_title and current_stmt_title not in " > ".join(parts):
                parts.append(current_stmt_title)
            return " > ".join(parts[-3:])

        dl_items = dl_doc.iterate_items() if dl_doc is not None else ()
        for item, tree_level in dl_items:
            label = getattr(item, "label", None)
            if label in (DocItemLabel.PAGE_HEADER, DocItemLabel.PAGE_FOOTER):
                continue

            prov = item.prov[0] if getattr(item, "prov", None) else None
            sub_page_no = prov.page_no if prov else 1
            real_page_num = page_map.get(sub_page_no, sub_page_no)
            fitz_page = fitz_doc[real_page_num - 1]
            page_h = fitz_page.rect.height

            if isinstance(item, TableItem) or label == DocItemLabel.TABLE:
                if prov and getattr(prov, "bbox", None) is not None:
                    tl_box = prov.bbox.to_top_left_origin(page_h)
                    bbox = (float(tl_box.l), float(tl_box.t), float(tl_box.r), float(tl_box.b))
                else:
                    bbox = (0.0, 60.0, float(fitz_page.rect.width), float(page_h - 60.0))

                headers, body_rows, num_cols = _extract_docling_grid(item)
                if not headers and not body_rows:
                    continue

                flat_sample = " ".join(headers[:4]) + " " + " ".join(" ".join(r) for r in body_rows[:2])
                if (bbox[1] > page_h - 65 or bbox[3] < 68) and (
                    any(b in flat_sample for b in _DECORATIVE_BOILERPLATE)
                    or (len(body_rows) <= 1 and not headers)
                ):
                    continue

                prev_bboxes = page_table_bboxes.setdefault(real_page_num, [])
                leads = lead_buffer_by_page.get(real_page_num, [])[-3:]
                caption = _extract_table_caption(fitz_page, bbox, prev_bboxes, leads)
                prev_bboxes.append(bbox)
                lead_buffer_by_page[real_page_num] = []

                above = _above_table_text(fitz_page, bbox)
                stmt_title = _detect_statement_title(f"{caption}\n{above}", current_stmt_title)
                if stmt_title:
                    current_stmt_title = stmt_title

                breadcrumb = _current_breadcrumb(real_page_num)
                inline_sample = " ".join(headers) + " " + " ".join(" ".join(r) for r in body_rows[:4])
                unit = (
                    _extract_unit(caption)
                    or _extract_unit(above)
                    or _extract_unit(inline_sample)
                    or doc_default_unit
                )
                currency = (
                    _extract_currency(caption)
                    or _extract_currency(above)
                    or doc_default_currency
                )
                scope = _detect_scope(stmt_title or breadcrumb, f"{caption} {above}", headers)

                extracted_tables.append(
                    _ExtractedTable(
                        page_num=real_page_num,
                        bbox=bbox,
                        page_height=page_h,
                        section_breadcrumb=breadcrumb,
                        statement_title=stmt_title,
                        caption=caption,
                        raw_headers=headers,
                        body_rows=body_rows,
                        num_cols=num_cols,
                        unit=unit,
                        currency=currency,
                        scope=scope,
                    )
                )
                continue

            raw_txt = getattr(item, "text", "")
            clean_txt = _clean_cell(raw_txt)
            if not clean_txt or len(clean_txt) <= 1 or _PAGE_NO_LINE_RE.match(clean_txt):
                continue
            if any(b in clean_txt for b in _DECORATIVE_BOILERPLATE):
                continue

            # Track short pre-table lead/unit notes on current page
            if len(clean_txt) <= 75:
                lead_buffer_by_page.setdefault(real_page_num, []).append(clean_txt)

            if isinstance(item, SectionHeaderItem) or label in (DocItemLabel.SECTION_HEADER, DocItemLabel.TITLE):
                if clean_txt.endswith(("报告全文",)) and len(clean_txt) > 16:
                    continue
                h_lvl = int(getattr(item, "level", tree_level) or 1)
                while section_stack and section_stack[-1][0] >= h_lvl:
                    section_stack.pop()
                section_stack.append((h_lvl, clean_txt[:55]))
                # Entering a new (non-statement) section must not inherit the previous statement's title,
                # e.g. "（四）销售情况 > 非经常性损益项目" was wrong.
                current_stmt_title = _detect_statement_title(clean_txt, "")
                continue

            # Skip standalone table unit declarations or audit signature lines from polluting prose chunks
            if len(clean_txt) <= 42 and (
                (_extract_unit(clean_txt) and "单位" in clean_txt)
                or clean_txt.startswith(("后附财务报表附注", "董事长", "法定代表人", "企业负责人"))
            ):
                continue

            breadcrumb = _current_breadcrumb(real_page_num)
            page_list = narrative_by_page.setdefault(real_page_num, [])
            if page_list and page_list[-1][0] == breadcrumb:
                page_list[-1][1].append(clean_txt)
            else:
                page_list.append((breadcrumb, [clean_txt]))

        # 1. Sort all extracted tables by (page, top-y), stitch cross-page tables, then whole-table-first semantic chunking
        chunks: List[ChunkRecord] = []
        extracted_tables.sort(key=lambda t: (t.page_num, t.bbox[1]))
        logical_tables = _stitch_cross_page_tables(extracted_tables)

        for t_seq, ltbl in enumerate(logical_tables, 1):
            enriched_headers, covered_periods = _annotate_headers_and_periods(
                ltbl.raw_headers, inferred_period, ltbl.statement_title or ltbl.section_breadcrumb
            )
            row_groups = _split_logical_table_semantically(ltbl.rows_with_page)

            for g_idx, grp in enumerate(row_groups, 1):
                grp_pages = sorted({p for p, _ in grp})
                p_first, p_last = grp_pages[0], grp_pages[-1]
                page_disp = f"P{p_first}-P{p_last}" if p_last > p_first else f"P{p_first}"
                md_rows = [_format_row_md(r) for _, r in grp]
                raw_table_md = "\n".join(md_rows)

                periods_label = (
                    f"{inferred_period}(覆盖:{','.join(covered_periods)})"
                    if covered_periods and covered_periods != [inferred_period]
                    else (inferred_period or "未标注")
                )
                caption_text = ltbl.caption
                if p_first > ltbl.start_page and caption_text and "续" not in caption_text:
                    caption_text = f"{caption_text} (跨页续表)"[:150]

                meta_line = (
                    f"[文档元数据] 公司: {resolved_company} | 报告: {title} | 报告期: {periods_label} "
                    f"| 章节: {ltbl.section_breadcrumb} | 口径: {ltbl.scope} | 币种: {ltbl.currency} "
                    f"| 单位: {ltbl.unit or '见表内标注'} | 页码: {page_disp}"
                )
                caption_line = f"[表头说明] {caption_text}\n" if caption_text else ""
                header_line = (
                    f"[表头] {' | '.join(enriched_headers)}"
                    if enriched_headers
                    else "[表头] (无显式列头)"
                )
                indexed_text = f"{meta_line}\n{caption_line}{header_line}\n[表格内容]\n{raw_table_md}"

                chunk_id = f"{doc_id}:p{p_first}:tbl{t_seq - 1}:g{g_idx}"
                chunks.append(
                    ChunkRecord(
                        chunk_id=chunk_id,
                        doc_id=doc_id,
                        company=resolved_company,
                        report_title=title,
                        report_period=inferred_period,
                        covered_periods=covered_periods or ([inferred_period] if inferred_period else []),
                        chunk_type="table",
                        section=ltbl.statement_title or ltbl.section_breadcrumb,
                        page=p_first,
                        scope=ltbl.scope,
                        currency=ltbl.currency,
                        unit=ltbl.unit,
                        column_headers=enriched_headers,
                        raw_content=raw_table_md,
                        indexed_text=indexed_text,
                        published_at=published_at,
                        source_url=f"{base_locator}#page={p_first}",
                        snapshot_sha256=sha256,
                    )
                )

        # 2. Emit paragraph-aligned narrative chunks in page order with section hierarchy breadcrumbs
        page_sec_counters: Dict[int, int] = {}
        for page_num in sorted(narrative_by_page.keys()):
            for breadcrumb, paras in narrative_by_page[page_num]:
                pieces = _chunk_narrative_paragraphs(
                    paras,
                    max_chars=narrative_chunk_chars,
                    overlap_chars=narrative_overlap_chars,
                )
                for piece in pieces:
                    s_idx = page_sec_counters.get(page_num, 0) + 1
                    page_sec_counters[page_num] = s_idx
                    meta_line = (
                        f"[文档元数据] 公司: {resolved_company} | 报告: {title} | 报告期: {inferred_period or '未标注'} "
                        f"| 章节: {breadcrumb} | 页码: P{page_num}"
                    )
                    indexed_text = f"{meta_line}\n[正文内容]\n{piece}"
                    chunks.append(
                        ChunkRecord(
                            chunk_id=f"{doc_id}:p{page_num}:sec{s_idx}",
                            doc_id=doc_id,
                            company=resolved_company,
                            report_title=title,
                            report_period=inferred_period,
                            covered_periods=[inferred_period] if inferred_period else [],
                            chunk_type="narrative",
                            section=breadcrumb,
                            page=page_num,
                            scope="合并",
                            currency=doc_default_currency,
                            unit=doc_default_unit,
                            column_headers=[],
                            raw_content=piece,
                            indexed_text=indexed_text,
                            published_at=published_at,
                            source_url=f"{base_locator}#page={page_num}",
                            snapshot_sha256=sha256,
                        )
                    )

        return chunks
    finally:
        fitz_doc.close()
