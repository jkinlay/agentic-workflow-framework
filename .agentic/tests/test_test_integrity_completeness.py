"""AWF-260 complete findings or an explicit bounded refusal; addition scope."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from agentic import test_integrity as integrity
from agentic.contracts import Contracts

ROOT = Path(__file__).resolve().parents[2]
PLAIN = "def test_one():\n    assert True\n"
OPAQUE = "from somewhere import ImportedCase\n@wrapper\ndef test_one():\n    check = callback\n    check(True)\n    assert True\n"
ASSERT_ALIAS = "import pytest\nexpect = pytest.raises\ndef test_one():\n    expect(ValueError, int, 'bad')\n"
EXEMPT = "Unresolved assertion/skip callable: assertion alias outside local counting scope"


class TestIntegrityCompletenessTests(unittest.TestCase):
    def report(self, before, after):
        result = integrity.compare_snapshots(before, after, base_sha="1" * 40,
            head_sha="2" * 40, merge_base_sha="1" * 40)
        Contracts(ROOT / ".agentic/schemas").validate("test-integrity-report", result)
        self.assertFalse(result["execution_authority"])
        body = json.dumps(result, ensure_ascii=True, sort_keys=True, indent=2) + "\n"
        self.assertLessEqual(len(body.replace("\n", "\r\n").encode("ascii")), 65536)
        return result

    def refused(self, result, count):
        self.assertEqual("REFUSED_REPORT_TOO_LARGE", result["status"])
        self.assertEqual(count, result["entry_count"])
        self.assertIn(str(count), result["reason"])
        self.assertIn("too large to be complete", result["reason"])
        self.assertNotIn("entries", result)
        self.assertNotIn("empty", result)

    def test_450_reductions_are_all_kept_or_explicitly_refused(self):
        before = {"test_%04d.py" % i: OPAQUE for i in range(450)}
        after = {path: source.replace("    assert True\n", "    pass\n")
                 for path, source in before.items()}
        result = self.report(before, after)
        self.refused(result, 450)
        self.assertEqual(result, self.report(dict(reversed(list(before.items()))),
                                             dict(reversed(list(after.items())))))

    def test_1000_deletion_entries_are_all_kept_or_explicitly_refused(self):
        before = {"test_%04d.py" % i: PLAIN for i in range(500)}
        self.refused(self.report(before, {}), 1000)

    def test_fitting_entries_survive_limitation_truncation(self):
        before = {"test_%04d.py" % i: OPAQUE for i in range(100)}
        after = {path: source.replace("    assert True\n", "    pass\n")
                 for path, source in before.items()}
        result = self.report(before, after)
        self.assertEqual("PARTIAL", result["status"])
        self.assertEqual(100, len(result["entries"]))
        self.assertEqual(set(before), {row["path"] for row in result["entries"]})
        self.assertTrue(all(row["kind"] == "assertions_reduced" for row in result["entries"]))
        self.assertEqual(0, result["truncation"]["omitted"]["entries"])
        self.assertGreater(result["truncation"]["omitted"]["limitations"], 0)
        self.assertFalse(result["empty"])

    def test_skip_findings_also_refuse_instead_of_truncating(self):
        after = {"test_%04d.py" % i: "import pytest\n@pytest.mark.skip\n" + PLAIN
                 for i in range(450)}
        self.refused(self.report({}, after), 450)

    def test_added_file_exempts_only_assertion_alias_counting_uncertainty(self):
        result = self.report({}, {"test_new.py": ASSERT_ALIAS})
        self.assertEqual("COMPLETED", result["status"])
        self.assertEqual([], result["limitations"])
        self.assertEqual([], result["unchanged"]["limitations"])
        self.assertEqual(1, result["collection"]["after"])
        self.assertTrue(result["empty"])
        existing = self.report({"test_new.py": PLAIN}, {"test_new.py": ASSERT_ALIAS})
        self.assertEqual("PARTIAL", existing["status"])
        self.assertIn(EXEMPT, {row["reason"] for row in existing["limitations"]})

    def test_added_file_retains_skip_and_opaque_callable_uncertainty(self):
        for source in ("import pytest\nstop = pytest.skip\n" + PLAIN,
                       "def test_one(check):\n    check(True)\n",
                       "def test_one(self):\n    self = None\n    assert True\n",
                       "exec('hidden()')\n" + PLAIN,
                       "check, other = callback, 0\n" + PLAIN):
            with self.subTest(source=source):
                result = self.report({}, {"test_new.py": ASSERT_ALIAS + source})
                self.assertEqual("PARTIAL", result["status"])
                self.assertTrue(result["limitations"])
                self.assertNotIn(EXEMPT, {row["reason"] for row in result["limitations"]})
                self.assertEqual({"test_new.py"}, {row["path"] for row in result["limitations"]})
                self.assertEqual([], result["unchanged"]["limitations"])
                self.assertIsNone(result["collection"]["after"])

    def test_added_file_retains_discovery_uncertainty(self):
        for path, source in (("test_new.py", "@wrapper\n" + PLAIN),
                             ("test_new.py", "__test__ = False\n" + PLAIN),
                             ("test_new.py", "from elsewhere import ImportedCase\n" + PLAIN),
                             ("conftest.py", "collect_ignore = ['test_old.py']\n"),
                             ("test_new.py", "def test_one(:\n")):
            with self.subTest(path=path, source=source):
                result = self.report({}, {path: source})
                self.assertEqual("PARTIAL", result["status"])
                self.assertTrue(result["limitations"])
                self.assertEqual({path}, {row["path"] for row in result["limitations"]})

    def test_added_file_still_detects_explicit_skip(self):
        result = self.report({}, {"test_new.py": ASSERT_ALIAS + "\npytest.skip('reason')\n"})
        self.assertEqual(["skip_marker_added"], [row["kind"] for row in result["entries"]])
        self.assertFalse(result["empty"])

    def test_cli_serializes_refusal_without_completeness_claim(self):
        result = self.report({"test_%04d.py" % i: PLAIN for i in range(500)}, {})
        self.refused(result, 1000)
        spec = importlib.util.spec_from_file_location("awf260_complete_cli", ROOT / ".agentic/scripts/test_integrity.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        stream = io.StringIO()
        with mock.patch.object(module, "generate_report", return_value=result), contextlib.redirect_stdout(stream):
            self.assertEqual(0, module.main(["--base", "1" * 40, "--expected-head", "2" * 40]))
        self.assertEqual(result, json.loads(stream.getvalue()))


if __name__ == "__main__":
    unittest.main()
