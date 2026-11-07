"""Session entity-memory tests for anaphoric follow-up questions."""
import tempfile
import unittest
from pathlib import Path

from finlens.memory import EntityMemory


class EntityMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.memory = EntityMemory(Path(self.temp.name) / "memory.sqlite3", {})
        self.company = "广西华锡有色金属股份有限公司"
        self.memory.remember(self.company, "web")

    def tearDown(self):
        self.temp.cleanup()

    def test_resolves_colloquial_company_pronouns(self):
        for question in ("那他的主要风险呢", "它的风险呢", "该公司风险", "那家公司呢"):
            self.assertEqual(self.memory.resolve_context(question, "web"),
                             (self.company, "session_memory"))

    def test_does_not_treat_qita_as_a_pronoun(self):
        self.assertEqual(self.memory.resolve_context("其他风险有哪些", "web"),
                         (None, "model_entity_extraction"))

    def test_no_memory_falls_back_to_model_extraction(self):
        self.assertEqual(self.memory.resolve_context("那他的主要风险呢", "unknown"),
                         (None, "model_entity_extraction"))


if __name__ == "__main__":
    unittest.main()
