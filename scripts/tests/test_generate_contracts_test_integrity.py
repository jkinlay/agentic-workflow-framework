"""Source-only generator parity for AWF-260's shipped report schema."""
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]


class TestIntegritySchemaGenerationTests(unittest.TestCase):
    def test_generated_schema_bytes_match_catalog(self):
        spec = importlib.util.spec_from_file_location("awf260_contracts", ROOT / "scripts/generate_contracts.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.render_catalog()["test-integrity-report"],
                         (ROOT / ".agentic/schemas/test-integrity-report.schema.json").read_bytes())


if __name__ == "__main__":
    unittest.main()
