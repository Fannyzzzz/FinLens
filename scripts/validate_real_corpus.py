"""Human-checked acceptance values from the downloaded exchange PDFs.

These values are test gold only; the ingestion parser never reads this script.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from finlens.tools import Corpus

GOLD = {
    ("宁德时代", "2026H1", "revenue"): ("276916580", "千元", 7),
    ("宁德时代", "2026H1", "net_profit"): ("43284002", "千元", 7),
    ("宁德时代", "2026H1", "operating_cashflow"): ("60216851", "千元", 7),
    ("宁德时代", "2026H1", "liabilities"): ("724925558", "千元", 74),
    ("比亚迪", "2026H1", "revenue"): ("344815421000.00", "元", 7),
    ("比亚迪", "2026H1", "net_profit"): ("12325408000.00", "元", 7),
    ("比亚迪", "2026H1", "operating_cashflow"): ("37334744000.00", "元", 7),
    ("比亚迪", "2026H1", "liabilities"): ("667907609", "千元", 66),
    ("宁德时代", "2026Q3", "revenue"): ("165220844", "千元", 1),
    ("宁德时代", "2026Q3", "net_profit"): ("21246061", "千元", 1),
    ("宁德时代", "2026Q3", "liabilities"): ("759956800", "千元", 8),
}


def validate(corpus_path, report_path):
    corpus = Corpus(corpus_path)
    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    actual = {}
    for doc in corpus.documents:
        for fact in doc.facts:
            key = (doc.company, fact.period, fact.metric)
            actual[key] = (fact.value, fact.unit, doc.page)
            assert fact.evidence_text and fact.evidence_locator == doc.locator and doc.chunk_type == "table", key
    for key, expected in GOLD.items():
        assert actual.get(key) == expected, (key, actual.get(key), expected)
    assert ("宁德时代", "2026Q3", "operating_cashflow") not in actual
    assert any(p["source_id"] == "catl-2026-q3" and p["metric"] == "operating_cashflow" and
               p["reason"] == "current_period_column_is_blank" for p in report["pending"])
    assert report["risk_count"] >= 9
    risks = {(doc.company, doc.page): doc.risks for doc in corpus.documents if doc.risks}
    assert len(risks[("宁德时代", 28)]) == 4
    assert len(risks[("比亚迪", 36)]) == 5
    assert any("原材料价格波动" in quote for quote in risks[("宁德时代", 28)])
    for row in report["sources"]:
        assert hashlib.sha256(Path(row["snapshot"]).read_bytes()).hexdigest() == row["sha256"]
    return {"checked_gold_facts": len(GOLD), "extracted_facts": len(actual),
            "risks": report["risk_count"], "pending": len(report["pending"]),
            "snapshots": len(report["sources"])}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=Path("runs/real/corpus.json"))
    parser.add_argument("--report", type=Path, default=Path("runs/real/ingest_report.json"))
    args = parser.parse_args()
    print(json.dumps(validate(args.data, args.report), ensure_ascii=False, indent=2))
