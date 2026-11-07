"""Run-history index tests: answer copies, trace mapping and snapshot paths."""
import json
import tempfile
import unittest
from pathlib import Path

from finlens.history import format_entry, read, record
from finlens.schema import Answer


def _answer(trace_path, text="2026H1 营业收入：1亿元。[官方财报][web-a]"):
    return Answer(
        text=text,
        company="示例公司",
        route="react",
        status="ok",
        trace_path=str(trace_path),
        conflicts=[],
        sources=[
            {
                "id": "web-a",
                "locator": "https://example.com/report.pdf#page=6",
                "snapshot_sha256": "abc123",
                "snapshot_path": "/tmp/web_snapshots/abc123.pdf",
            }
        ],
        metrics={"latency_ms": 12, "model_calls": 2, "tool_calls": 1},
    )


class HistoryTests(unittest.TestCase):
    def test_record_writes_answer_copy_and_snapshot_mapping(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trace = root / "traces" / "run1.json"
            trace.parent.mkdir()
            trace.write_text(json.dumps({
                "events": [{
                    "kind": "SearchProvider",
                    "provider": "bocha",
                    "fetched_sources": [{
                        "document_id": "web-a",
                        "url": "https://example.com/report.pdf#page=6",
                        "snapshot_path": "/tmp/web_snapshots/abc123.pdf",
                        "sha256": "abc123",
                        "content_type": "application/pdf",
                        "extracted_facts": 2,
                    }],
                }],
            }), encoding="utf-8")

            history = root / "history.jsonl"
            entry = record(history, "查示例公司营收", _answer(trace), "live-web", "demo",
                           command="scripts/live_ask_web.sh '查示例公司营收'")

            self.assertTrue((root / "answers" / "run1.md").exists())
            self.assertEqual(entry["snapshot_count"], 1)
            stored = read(history)
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0]["question"], "查示例公司营收")
            self.assertEqual(stored[0]["snapshots"][0]["snapshot_path"], "/tmp/web_snapshots/abc123.pdf")
            rendered = format_entry(stored[0], 1)
            self.assertIn("web-a -> /tmp/web_snapshots/abc123.pdf", rendered)
            self.assertIn("scripts/live_ask_web.sh", rendered)

    def test_record_sanitizes_lone_surrogates(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trace = root / "traces" / "run2.json"
            trace.parent.mkdir()
            trace.write_text("{}", encoding="utf-8")
            history = root / "history.jsonl"

            entry = record(history, "查示例\udce6公司", _answer(trace, text="答案\udce6"), "live-web", "demo")

            self.assertNotIn("\udce6", entry["question"])
            self.assertNotIn("\udce6", (root / "answers" / "run2.md").read_text(encoding="utf-8"))
            self.assertNotIn("\udce6", read(history)[0]["question"])


if __name__ == "__main__":
    unittest.main()
