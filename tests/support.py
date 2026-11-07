"""Shared test helpers.

Deterministic tests script model decisions and inject tool faults; they never
call a real model. Real-model tests live in test_live_model.py and skip when no
local credential is configured.
"""
import json
import os
import unittest
from pathlib import Path

from finlens.credentials import load_credentials

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CREDENTIALS_PATH = PROJECT_ROOT / "api_key.txt"
REAL_CORPUS_PATH = PROJECT_ROOT / "runs" / "real" / "corpus.json"
TEST_CORPUS_PATH = PROJECT_ROOT / "tests" / "fixtures" / "real_corpus.json"
DEFAULT_TEST_MODEL = "deepseek-v4.1-flash-economy"


def action(company, tool="local_financials", query="营业收入 净利润",
           thought="根据问题或错误调整查询"):
    return json.dumps({
        "thought": thought,
        "action": {"tool": tool, "arguments": {"company": company, "query": query}},
    }, ensure_ascii=False)


def finish(claim_ids=None, risk_ids=None, completeness="complete",
           reason="完成证据核验", out_of_scope=False):
    payload = {
        "claim_ids": list(claim_ids or []),
        "risk_ids": list(risk_ids or []),
        "completeness": completeness,
        "reason": reason,
    }
    if out_of_scope:
        payload["out_of_scope"] = True
    return json.dumps({"thought": "整理已验证证据", "finish": payload}, ensure_ascii=False)


def fixture_corpus():
    return TEST_CORPUS_PATH if TEST_CORPUS_PATH.is_file() else REAL_CORPUS_PATH


def live_model():
    """Return a real chat model or skip when no local credential is configured."""
    if os.environ.get("FINLENS_SKIP_REAL_TESTS") == "1":
        raise unittest.SkipTest("FINLENS_SKIP_REAL_TESTS=1")
    if not all(os.environ.get(name) for name in
               ("FINLENS_API_KEY", "FINLENS_API_BASE", "FINLENS_MODEL")):
        if not CREDENTIALS_PATH.is_file():
            raise unittest.SkipTest(
                "real-model tests require FINLENS_API_KEY/FINLENS_API_BASE/"
                "FINLENS_MODEL or a local api_key.txt")
        load_credentials(CREDENTIALS_PATH)
    if not os.environ.get("FINLENS_MODEL"):
        os.environ["FINLENS_MODEL"] = DEFAULT_TEST_MODEL
    from finlens.model import CompatibleChatModel
    return CompatibleChatModel()


def require_real_corpus(testcase):
    if not REAL_CORPUS_PATH.is_file():
        testcase.skipTest("real snapshot corpus is not included")
    return REAL_CORPUS_PATH
