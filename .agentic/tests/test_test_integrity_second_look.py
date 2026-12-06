"""AWF-260 second-look regressions; snapshots are never imported or executed."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from agentic.contracts import Contracts
from agentic.test_integrity import compare_snapshots

ROOT = Path(__file__).resolve().parents[2]
PATH = "tests/test_example.py"
PLAIN = "def test_one():\n    assert True\n"


class TestIntegritySecondLookTests(unittest.TestCase):
    def report(self, old, new):
        result = compare_snapshots({PATH: old}, {PATH: new}, base_sha="1" * 40,
                                   head_sha="2" * 40, merge_base_sha="1" * 40)
        Contracts(ROOT / ".agentic/schemas").validate("test-integrity-report", result)
        self.assertFalse(result["execution_authority"])
        return result

    def test_pytest_raises_calls_and_context_managers_count_once(self):
        for imports, expression in (
                ("import pytest\n", "pytest.raises(ValueError, int, 'bad')"),
                ("import pytest\n", "with pytest.raises(ValueError):\n        int('bad')"),
                ("import pytest as pt\n", "with pt.raises(ValueError) as exc:\n        int('bad')"),
                ("from pytest import raises as expect\n", "expect(ValueError, int, 'bad')"),
                ("import pytest\n", "expect = pytest.raises\n    expect(ValueError, int, 'bad')")):
            with self.subTest(expression=expression):
                old = imports + "def test_one():\n    " + expression + "\n    assert True\n"
                result = self.report(old, imports + PLAIN)
                row, = result["entries"]
                self.assertEqual(("assertions_reduced", 2, 1, "test_one", PATH, 2),
                                 (row["kind"], row["before"], row["after"],
                                  row["symbol"], row["path"], row["line"]))

    def test_bound_assertion_method_aliases_and_chains(self):
        for body in ("check = self.assertEqual\n        check(1, 1)",
                     "check = self.assertRaises\n        with check(ValueError):\n            int('bad')",
                     "check = self.assertTrue\n        verify = check\n        verify(True)",
                     "check: object = self.assertTrue\n        check(True)"):
            with self.subTest(body=body):
                prefix = "import unittest\nclass Case(unittest.TestCase):\n    def test_one(self):\n"
                result = self.report(prefix + "        " + body + "\n        assert True\n",
                                     prefix + "        assert True\n")
                row, = result["entries"]
                self.assertEqual(("assertions_reduced", "Case.test_one", 2, 1),
                                 (row["kind"], row["symbol"], row["before"], row["after"]))

    def test_rebound_alias_and_nested_helper_do_not_inflate_counts(self):
        source = ("import unittest\nclass Case(unittest.TestCase):\n    def test_one(self):\n"
                  "        check = self.assertTrue\n        check = lambda value: value\n"
                  "        check(True)\n        def helper():\n            self.assertTrue(True)\n")
        result = self.report(source, source.replace("        check(True)\n", ""))
        self.assertEqual([], result["entries"])

    def test_self_skip_in_test_setup_and_class_setup_with_branches(self):
        for name, argument in (("test_one", "self"), ("setUp", "self"), ("setUpClass", "cls")):
            with self.subTest(name=name):
                prefix = "import unittest\nclass Case(unittest.TestCase):\n"
                old = prefix + "    def " + name + "(" + argument + "):\n        pass\n"
                new = prefix + "    def " + name + "(" + argument + "):\n        if condition:\n            " + argument + ".skipTest('example')\n"
                result = self.report(old, new)
                row, = result["entries"]
                self.assertEqual(("skip_marker_added", PATH, 5, "Case." + name),
                                 (row["kind"], row["path"], row["line"], row["symbol"]))

    def test_pytest_skip_xfail_importorskip_calls_and_import_aliases(self):
        for name in ("skip", "xfail", "importorskip"):
            for imports, call in (("import pytest as pt\n", "pt." + name),
                                  ("from pytest import " + name + " as stop\n", "stop")):
                with self.subTest(name=name, imports=imports):
                    old = imports + PLAIN
                    new = imports + "if condition:\n    " + call + "('example')\n" + PLAIN
                    row, = self.report(old, new)["entries"]
                    self.assertEqual(("skip_marker_added", PATH, 3),
                                     (row["kind"], row["path"], row["line"]))

    def test_skip_relocation_does_not_create_duplicate_flags(self):
        for source in ("import pytest\npytest.importorskip('example')\n" + PLAIN,
                       "import unittest\nclass Case(unittest.TestCase):\n    def setUp(self):\n        self.skipTest('example')\n"):
            with self.subTest(source=source):
                result = self.report(source, "\n" + source)
                self.assertEqual([], result["entries"])

    def test_module_class_and_function_collection_switches_never_silently_complete(self):
        cases = (
            (PLAIN, "__test__ = False\n" + PLAIN, 1),
            ("class TestCase:\n    def test_one(self):\n        assert True\n",
             "class TestCase:\n    __test__ = False\n    def test_one(self):\n        assert True\n", 2),
            (PLAIN, PLAIN + "test_one.__test__ = False\n", 3),
            ("class TestCase:\n    def test_one(self):\n        assert True\n",
             "class TestCase:\n    def test_one(self):\n        assert True\nTestCase.__test__ = False\n", 4),
            (PLAIN, "__test__: bool = False\n" + PLAIN, 1),
            (PLAIN, PLAIN + "setattr(test_one, '__test__', False)\n", 3),
            (PLAIN, "if condition:\n    __test__ = False\n" + PLAIN, 2),
            (PLAIN, "__test__ = enabled\n" + PLAIN, 1))
        for old, new, line in cases:
            with self.subTest(new=new):
                result = self.report(old, new)
                self.assertFalse(result["empty"])
                self.assertEqual("PARTIAL", result["status"])
                self.assertIsNone(result["collection"]["delta"])
                self.assertTrue(any(row["path"] == PATH and row["line"] == line and
                                    row["revision"] == "head" and "__test__" in row["reason"]
                                    for row in result["limitations"]))

    def test_similar_collection_switches_have_located_limitations(self):
        for switch in ("__unittest_skip__", "collect_ignore", "collect_ignore_glob", "pytest_plugins"):
            with self.subTest(switch=switch):
                result = self.report(PLAIN, switch + " = ['example']\n" + PLAIN)
                self.assertEqual("PARTIAL", result["status"])
                self.assertFalse(result["empty"])
                self.assertTrue(any(row["line"] == 1 and switch in row["reason"]
                                    for row in result["limitations"]))

    def test_reduced_load_tests_suite_is_partial_with_reason(self):
        source = "import unittest\n" + PLAIN + "def load_tests(loader, tests, pattern):\n    return unittest.TestSuite()\n"
        result = self.report(PLAIN, source)
        self.assertEqual("PARTIAL", result["status"])
        self.assertFalse(result["empty"])
        self.assertIsNone(result["collection"]["delta"])
        self.assertTrue(any(row["line"] == 4 and row["reason"] for row in result["limitations"]))

    def test_results_are_deterministic_and_advisory(self):
        new = "__test__ = False\n" + PLAIN
        self.assertEqual(self.report(PLAIN, new), self.report(PLAIN, new))


if __name__ == "__main__":
    unittest.main()
