"""Single-entry CLI tests; no real model is created."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from finlens.cli import main
from tests.support import fixture_corpus


class CliTests(unittest.TestCase):
    def test_dev_search_and_history_run_without_model(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main([
                    "dev", "search", "营业收入", "--company", "宁德时代",
                    "--data", str(fixture_corpus()), "--top-k", "2",
                ]), 0)
            payload = json.loads(output.getvalue())
            self.assertEqual(payload["mode"], "bm25")
            self.assertTrue(payload["results"])
            self.assertEqual(payload["results"][0]["origin"], "local")
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["dev", "history",
                                       "--history", str(root / "history.jsonl")]), 0)
            self.assertIn("暂无历史记录", output.getvalue())

    def test_dev_forget_clears_session_without_model(self):
        with tempfile.TemporaryDirectory() as temporary:
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["dev", "forget", "--state-dir", temporary]), 0)
            self.assertIn("已清除", output.getvalue())

    def test_missing_credentials_returns_clear_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch("finlens.cli.CompatibleChatModel",
                       side_effect=ValueError("live mode requires credentials")):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
                    code = main(["查宁德时代营收", "--data", str(fixture_corpus()),
                                 "--credentials", str(Path(temporary) / "missing.txt")])
        self.assertEqual(code, 2)
        self.assertIn("api_key.txt", errors.getvalue())

    def test_help_is_the_single_entry(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--help"]), 0)
        self.assertIn("finlens", output.getvalue())
        self.assertIn("question", output.getvalue())

    def test_legacy_dev_command_is_still_accepted(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["search", "营业收入", "--company", "宁德时代",
                                   "--data", str(fixture_corpus())]), 0)
        self.assertIn("bm25", output.getvalue())


if __name__ == "__main__":
    unittest.main()
