"""AWF-260 conservative alias limitations; analyzed source is never executed."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from agentic.contracts import Contracts
from agentic.test_integrity import compare_snapshots

ROOT = Path(__file__).resolve().parents[2]
PATH = "tests/test_aliases.py"
PREFIX = "import unittest\nclass Case(unittest.TestCase):\n    def test_one(self):\n"
PLAIN = "def test_one():\n    assert True\n"


class TestIntegrityPartialAliasTests(unittest.TestCase):
    def report(self, old, new):
        result = compare_snapshots({PATH: old}, {PATH: new}, base_sha="1" * 40,
                                   head_sha="2" * 40, merge_base_sha="1" * 40)
        Contracts(ROOT / ".agentic/schemas").validate("test-integrity-report", result)
        self.assertFalse(result["execution_authority"])
        self.assertEqual(result, compare_snapshots(
            {PATH: old}, {PATH: new}, base_sha="1" * 40,
            head_sha="2" * 40, merge_base_sha="1" * 40))
        return result

    def partial(self, result, line, revision="head"):
        self.assertEqual("PARTIAL", result["status"])
        self.assertFalse(result["empty"])
        self.assertIsNone(result["collection"]["delta"])
        self.assertTrue(any(row["path"] == PATH and row["line"] == line
                            and row["revision"] == revision and row["reason"]
                            for row in result["limitations"]), result["limitations"])

    def test_tuple_assertion_alias_removal_is_not_empty_completed(self):
        source = PREFIX + "        check, other = self.assertTrue, 0\n        check(True)\n"
        result = self.report(source, source.replace("        check(True)\n", ""))
        self.partial(result, 4)

    def test_unrelated_receiver_rebinding_never_hides_direct_removal(self):
        for receiver in ("self", "cls"):
            with self.subTest(receiver=receiver):
                source = PREFIX.replace("(self)", "(" + receiver + ")") + (
                    "        if False:\n            " + receiver + " = None\n"
                    "        " + receiver + ".assertTrue(True)\n")
                result = self.report(source, source.replace(
                    "        " + receiver + ".assertTrue(True)\n", "        pass\n"))
                self.partial(result, 5)
                row, = result["entries"]
                self.assertEqual(("assertions_reduced", 1, 0),
                                 (row["kind"], row["before"], row["after"]))

    def test_conditional_skip_call_through_earlier_alias_is_flagged(self):
        for method in ("test_one", "setUp", "setUpClass"):
            with self.subTest(method=method):
                prefix = PREFIX.replace("test_one", method)
                source = prefix + "        stop = self.skipTest\n        pass\n"
                changed = source.replace("        pass\n",
                    "        if enabled:\n            stop('reason')\n")
                result = self.report(source, changed)
                self.assertTrue(any(row["kind"] == "skip_marker_added"
                                    and row["line"] == 6 for row in result["entries"])
                                or result["status"] == "PARTIAL")
                self.assertFalse(result["empty"])

    def test_unresolved_binding_matrix_has_location_even_without_entries(self):
        cases = (
            "check, other = self.assertTrue, 0",
            "check, *other = self.assertTrue, 0, 1",
            "[check, other] = [self.assertTrue, 0]",
            "check = self.assertTrue if enabled else helper",
            "check = enabled and self.assertTrue",
            "check = getattr(self, 'assertTrue')",
            "check = globals()['check']",
            "check = locals()['check']",
            "self = None",
            "cls = None",
            "exec('check = self.assertTrue')",
            "self.check = self.assertTrue",
            "checks['check'] = self.assertTrue",
            "check = lambda: self.assertTrue(True)",
            "check = (self.assertTrue,)[0]",
        )
        for statement in cases:
            with self.subTest(statement=statement):
                new = PREFIX + "        " + statement + "\n        assert True\n"
                self.partial(self.report(PREFIX + "        assert True\n", new), 4)

    def test_conditional_and_augmented_alias_binding_are_partial(self):
        cases = (
            ("if enabled:\n            check = self.assertTrue", 5),
            ("check = self.assertTrue\n        check += helper", 5),
            ("check = self.assertTrue\n        if enabled:\n            check = helper", 6),
            ("check = self.assertTrue\n        for check in helpers:\n            pass", 5),
            ("check = self.assertTrue\n        del check", 5),
        )
        for body, line in cases:
            with self.subTest(body=body):
                self.partial(self.report(PREFIX + "        assert True\n",
                    PREFIX + "        " + body + "\n        assert True\n"), line)

    def test_calls_through_opaque_variables_and_parameters_are_partial(self):
        for body in ("check = factory()\n        check(True)",
                     "check = helpers[0]\n        check(True)",
                     "check = callback\n        check(True)",
                     "self.check(True)", "factory()(True)"):
            with self.subTest(body=body):
                changed = PREFIX + "        " + body + "\n        assert True\n"
                result = self.report(PREFIX + "        assert True\n", changed)
                self.assertEqual("PARTIAL", result["status"])
                self.assertFalse(result["empty"])
                self.assertTrue(all(row["path"] == PATH and row["line"] >= 4
                                    for row in result["limitations"]))
        source = "def test_one(check):\n    check(True)\n    assert True\n"
        self.partial(self.report(PLAIN, source), 2)

    def test_dynamic_decorators_and_exec_in_module_and_class_are_partial(self):
        cases = (
            ("@wrapper\ndef helper():\n    pass\n" + PLAIN, 1),
            ("exec('check = hidden')\n" + PLAIN, 1),
            ("check, other = hidden, 0\n" + PLAIN, 1),
            ("class TestCase:\n    check, other = hidden, 0\n"
             "    def test_one(self):\n        assert True\n", 2),
            ("class TestCase:\n    check = getattr(source, 'assertTrue')\n"
             "    def test_one(self):\n        assert True\n", 2),
        )
        for source, line in cases:
            with self.subTest(source=source):
                self.partial(self.report(PLAIN, source), line)

    def test_unchanged_unresolved_binding_in_changed_scope_is_partial(self):
        source = PREFIX + "        check, other = self.assertTrue, 0\n        value = 1\n"
        result = self.report(source, source.replace("value = 1", "value = 2"))
        self.partial(result, 4)
        self.partial(result, 4, "merge_base")
        self.assertEqual([], result["entries"])

    def test_partial_does_not_discard_resolved_assertion_counts(self):
        source = PREFIX + ("        check, other = self.assertTrue, 0\n"
                           "        verify = self.assertTrue\n        verify(True)\n"
                           "        self.assertEqual(1, 1)\n        assert True\n")
        result = self.report(source, source.replace("        verify(True)\n", ""))
        self.partial(result, 4)
        row, = result["entries"]
        self.assertEqual(("assertions_reduced", 3, 2),
                         (row["kind"], row["before"], row["after"]))

    def test_module_and_class_skip_aliases_are_resolved_or_partial(self):
        for old, new, line in (
            ("import pytest\nstop = pytest.skip\n" + PLAIN,
             "import pytest\nstop = pytest.skip\nif enabled:\n    stop('reason')\n" + PLAIN, 4),
            ("import unittest\nclass Case(unittest.TestCase):\n"
             "    stop = unittest.skip\n    def test_one(self):\n        assert True\n",
             "import unittest\nclass Case(unittest.TestCase):\n"
             "    stop = unittest.skip\n    @stop('reason')\n"
             "    def test_one(self):\n        assert True\n", 4)):
            with self.subTest(new=new):
                result = self.report(old, new)
                self.assertTrue(any(row["kind"] == "skip_marker_added" and row["line"] == line
                                    for row in result["entries"])
                                or result["status"] == "PARTIAL")
                self.assertFalse(result["empty"])

    def test_unknown_values_without_calls_are_still_partial(self):
        for statement in ("check = callback", "check = provider.factory()",
                          "check: object", "check = factory()"):
            with self.subTest(statement=statement):
                self.partial(self.report(PREFIX + "        assert True\n",
                    PREFIX + "        " + statement + "\n        assert True\n"), 4)

    def test_default_arguments_and_comprehensions_are_located(self):
        source = ("import unittest\nclass Case(unittest.TestCase):\n"
                  "    def test_one(self, check=unittest.TestCase.assertTrue):\n"
                  "        assert True\n")
        result = self.report(PLAIN, source)
        self.partial(result, 3)
        source = PREFIX + "        checks = [check for check in callbacks]\n        assert True\n"
        self.partial(self.report(PLAIN, source), 4)

    def test_untouched_files_do_not_add_alias_limitations(self):
        opaque = PREFIX + "        check, other = self.assertTrue, 0\n"
        result = compare_snapshots(
            {PATH: opaque, "test_plain.py": PLAIN},
            {PATH: opaque, "test_plain.py": PLAIN + "# changed\n"},
            base_sha="1" * 40, head_sha="2" * 40, merge_base_sha="1" * 40)
        self.assertEqual("COMPLETED", result["status"])
        self.assertTrue(result["empty"])
        self.assertEqual([], result["limitations"])

    def test_receiver_import_definition_and_pattern_bindings_are_partial(self):
        for body in ("import namespace as self", "def self():\n            pass",
                     "class cls:\n            pass",
                     "match self.assertTrue:\n            case check:\n                pass"):
            with self.subTest(body=body):
                self.partial(self.report(PREFIX + "        assert True\n",
                    PREFIX + "        " + body + "\n        assert True\n"), 4)

    def test_implicit_receiver_binding_does_not_hide_direct_assertion_removal(self):
        for body in ("import namespace as self", "def self():\n            pass"):
            with self.subTest(body=body):
                source = PREFIX + "        " + body + "\n        self.assertTrue(True)\n"
                result = self.report(source, source.replace(
                    "        self.assertTrue(True)\n", "        pass\n"))
                self.partial(result, 4)
                row, = result["entries"]
                self.assertEqual(("assertions_reduced", 1, 0),
                                 (row["kind"], row["before"], row["after"]))

    def test_module_and_class_assertion_aliases_are_partial(self):
        for source, line in (
                ("import pytest\nexpect = pytest.raises\n"
                 "def test_one():\n    expect(ValueError, int, 'bad')\n", 2),
                ("import pytest\nclass TestCase:\n    expect = pytest.raises\n"
                 "    def test_one(self):\n        self.expect(ValueError, int, 'bad')\n", 3)):
            with self.subTest(source=source):
                self.partial(self.report(PLAIN, source), line)

    def test_simple_resolved_assertion_alias_retains_completed_counts(self):
        source = PREFIX + "        check = self.assertTrue\n        check(True)\n"
        result = self.report(source, source.replace("        check(True)\n", "        pass\n"))
        self.assertEqual("COMPLETED", result["status"])
        row, = result["entries"]
        self.assertEqual(("assertions_reduced", 1, 0),
                         (row["kind"], row["before"], row["after"]))


if __name__ == "__main__":
    unittest.main()
