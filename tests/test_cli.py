"""CLI tests that do not instantiate or call a model.

The live CLI path is covered by tests/test_live_model.py with a real model.
"""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from finlens.cli import main


class CliTests(unittest.TestCase):
    def test_search_and_empty_history_commands_run_without_model(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            corpus = Path(__file__).resolve().parents[1] / "finlens" / "data" / "corpus.json"
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main([
                    "search", "营业收入", "--company", "星河新能源",
                    "--data", str(corpus), "--retrieval", "bm25", "--top-k", "2",
                ]), 0)
            payload = json.loads(output.getvalue())
            self.assertEqual(payload["mode"], "bm25")
            self.assertTrue(payload["results"])
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["history", "--history", str(root / "history.jsonl")]), 0)
            self.assertIn("暂无历史记录", output.getvalue())

    def test_demo_mode_rejects_model_credentials_before_model_creation(self):
        with tempfile.TemporaryDirectory() as temporary:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
                code = main([
                    "ask", "查示例公司营收", "--mode", "demo",
                    "--credentials", str(Path(temporary) / "missing.txt"),
                ])
        self.assertEqual(code, 2)
        self.assertIn("--credentials requires explicit --mode live", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
