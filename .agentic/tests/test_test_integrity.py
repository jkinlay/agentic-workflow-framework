"""AWF-260 standalone integrity flags; synthetic snapshots, no Git writes."""
from __future__ import annotations
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from agentic import ValidationError
from agentic.contracts import Contracts
from agentic.test_integrity import compare_snapshots, generate_report, require_head

ROOT = Path(__file__).resolve().parents[2]
BASE, HEAD = "1" * 40, "2" * 40
TEST = "def test_one():\n    assert True\n    assert 1 == 1\n"


class TestIntegrityTests(unittest.TestCase):
    def report(self, before=None, after=None):
        return compare_snapshots(before or {}, after or {}, base_sha=BASE,
                                 head_sha=HEAD, merge_base_sha=BASE)

    def kinds(self, report):
        return [row["kind"] for row in report["entries"]]

    def test_deleted_file_and_function_locations(self):
        result = self.report({"tests/test_one.py": TEST})
        self.assertEqual(["test_file_deleted", "test_removed"], self.kinds(result))
        self.assertEqual([1, 1], [row["line"] for row in result["entries"]])
        self.assertTrue(all(row["revision"] == "merge_base" for row in result["entries"]))
        self.assertEqual(-1, result["collection"]["delta"])

    def test_removed_function(self):
        result = self.report({"test_a.py": TEST}, {"test_a.py": "value = 1\n"})
        self.assertEqual(["test_removed"], self.kinds(result))
        self.assertEqual("test_one", result["entries"][0]["symbol"])

    def test_removed_assertion_and_unittest_methods(self):
        old = "import unittest as ut\nclass Case(ut.TestCase):\n    def test_a(self):\n        self.assertTrue(True)\n        assert True\n"
        new = old.replace("        assert True\n", "")
        result = self.report({"test_a.py": old}, {"test_a.py": new})
        row, = result["entries"]
        self.assertEqual(("assertions_reduced", "Case.test_a", 2, 1, 3),
                         (row["kind"], row["symbol"], row["before"], row["after"], row["line"]))

    def test_added_skip_xfail_conditional_and_alias_markers(self):
        for decorator in ("@pytest.mark.skip(reason='example')", "@pytest.mark.xfail",
                          "@pytest.mark.skipif(True, reason='example')",
                          "@unittest.skipUnless(True, 'example')", "@unittest.expectedFailure"):
            with self.subTest(decorator=decorator):
                old = "import pytest\nimport unittest\n" + TEST
                new = "import pytest\nimport unittest\n" + decorator + "\n" + TEST
                result = self.report({"test_a.py": old}, {"test_a.py": new})
                self.assertEqual(["skip_marker_added"], self.kinds(result))
                self.assertEqual(3, result["entries"][0]["line"])
        source = "from pytest import mark as m\npytestmark = m.skipif(True, reason='example')\n" + TEST
        self.assertEqual(["skip_marker_added"], self.kinds(self.report(
            {"test_a.py": TEST}, {"test_a.py": source})))

    def test_skip_relocation_unchanged_but_condition_change_is_added(self):
        old = "import pytest\n@pytest.mark.skipif(False, reason='example')\n" + TEST
        moved = "\n\n" + old
        self.assertEqual([], self.report({"test_a.py": old}, {"test_a.py": moved})["entries"])
        result = self.report({"test_a.py": old}, {"test_a.py": old.replace("False", "True")})
        self.assertEqual(["skip_marker_added"], self.kinds(result))

    def test_pure_rename_also_reports_removed_test(self):
        result = self.report({"test_old.py": TEST}, {"test_new.py": TEST})
        self.assertIn("test_file_renamed", self.kinds(result))
        self.assertIn("test_removed", self.kinds(result))
        row = next(row for row in result["entries"] if row["kind"] == "test_file_renamed")
        self.assertEqual(("test_new.py", "test_old.py"), (row["path"], row["old_path"]))

    def test_assertions_moved_into_helper_remain_flags(self):
        new = "def check():\n    assert True\n    assert 1 == 1\ndef test_one():\n    check()\n"
        result = self.report({"test_a.py": TEST}, {"test_a.py": new})
        self.assertEqual(["assertions_reduced"], self.kinds(result))
        self.assertEqual(0, result["entries"][0]["after"])

    def test_empty_is_explicit_and_deterministic(self):
        result = self.report({"test_a.py": TEST}, {"test_a.py": TEST})
        self.assertEqual("COMPLETED", result["status"])
        self.assertTrue(result["empty"])
        self.assertEqual([], result["entries"])
        self.assertEqual(0, result["collection"]["delta"])
        self.assertFalse(result["execution_authority"])
        self.assertEqual(result, self.report({"test_a.py": TEST}, {"test_a.py": TEST}))

    def test_unsupported_framework_never_silently_passes(self):
        result = self.report({}, {"package.json": '{"devDependencies":{"vitest":"*"}}',
                                  "tests/test_flow.robot": "*** Test Cases ***\nExample\n"})
        self.assertEqual("PARTIAL", result["status"])
        self.assertFalse(result["empty"])
        self.assertEqual({"vitest", "robot"}, {row["framework"] for row in result["unsupported"]})
        self.assertTrue(all(row["reason"] and row["line"] for row in result["unsupported"]))
        self.assertIsNone(result["collection"]["delta"])

    def test_parametrization_hooks_and_parse_errors_are_not_collected_counts(self):
        for source in ("import pytest\n@pytest.mark.parametrize('x', [1, 2])\ndef test_a(x):\n    assert x\n",
                       "def load_tests(a, b, c):\n    return b\n" + TEST,
                       "def test_b(:\n"):
            with self.subTest(source=source):
                result = self.report({}, {"test_a.py": source})
                self.assertIsNone(result["collection"]["delta"])
                self.assertTrue(result["limitations"])

    def test_binding_refuses_other_head_and_invalid_oid(self):
        result = self.report()
        require_head(result, HEAD)
        with self.assertRaisesRegex(ValidationError, "HEAD_MISMATCH"):
            require_head(result, BASE)
        with self.assertRaises(ValidationError):
            compare_snapshots({}, {}, base_sha="main", head_sha=HEAD, merge_base_sha=BASE)

    def test_schema_stable_closed_and_generated(self):
        result = self.report({"test_a.py": TEST}, {})
        contracts = Contracts(ROOT / ".agentic/schemas")
        contracts.validate("test-integrity-report", result)
        with self.assertRaises(ValidationError):
            contracts.validate("test-integrity-report", dict(result, verdict="PASS"))

    def test_order_independent_and_assertions_not_counted_inside_nested_helper(self):
        a = {"test_z.py": TEST, "test_a.py": TEST}
        b = {"test_a.py": "def test_one():\n    def helper():\n        assert True\n    helper()\n"}
        first = self.report(a, b)
        self.assertEqual(first, self.report(dict(reversed(list(a.items()))), b))
        row = next(row for row in first["entries"] if row["kind"] == "assertions_reduced")
        self.assertEqual(0, row["after"])

    def test_git_reader_uses_exact_resolved_head_and_merge_base(self):
        with mock.patch("agentic.test_integrity._Git") as factory:
            git = factory.return_value
            git.resolve.side_effect = [BASE, HEAD]
            git.merge_base.return_value = BASE
            git.rename_pairs.return_value = []
            git.snapshot.side_effect = [{"test_a.py": TEST}, {}]
            result = generate_report(ROOT, base=BASE, head=HEAD, expected_head=HEAD)
            self.assertEqual(HEAD, result["head_sha"])
            self.assertEqual([mock.call(BASE), mock.call(HEAD)], git.snapshot.call_args_list)
        with mock.patch("agentic.test_integrity._Git") as factory:
            factory.return_value.resolve.side_effect = [BASE, HEAD]
            with self.assertRaisesRegex(ValidationError, "HEAD_MISMATCH"):
                generate_report(ROOT, base=BASE, head=HEAD, expected_head=BASE)
            factory.return_value.snapshot.assert_not_called()

    def test_edited_rename_from_git_and_renames_outside_discovery(self):
        report = compare_snapshots({"test_old.py": TEST}, {"helpers.py": TEST + "# moved\n"},
            base_sha=BASE, head_sha=HEAD, merge_base_sha=BASE,
            renames=[("test_old.py", "helpers.py")])
        self.assertIn("test_file_renamed", self.kinds(report))
        self.assertIn("test_removed", self.kinds(report))
        self.assertEqual(-1, report["collection"]["delta"])

    def test_pytest_default_prefix_and_unresolved_inheritance(self):
        result = self.report({}, {"test_a.py": "def testing_helper():\n    pass\n"})
        self.assertEqual(0, result["collection"]["after"])
        result = self.report({}, {"test_a.py": "class Case(UnknownBase):\n    def test_a(self):\n        assert True\n"})
        self.assertIsNone(result["collection"]["after"])
        self.assertTrue(result["limitations"])

    def test_git_batch_objects_and_rename_parser(self):
        from agentic.test_integrity import _Git
        git = _Git(ROOT)
        blob = TEST.encode()
        oid = "3" * 40
        listing = f"100644 blob {oid} {len(blob)}\ttest_a.py\0".encode()
        batch = f"{oid} blob {len(blob)}\n".encode() + blob + b"\n"
        with mock.patch.object(git, "run", side_effect=[listing, batch]):
            self.assertEqual({"test_a.py": blob}, git.snapshot(HEAD))
        with mock.patch.object(git, "run", return_value=b"R099\0test_a.py\0test_b.py\0"):
            self.assertEqual([("test_a.py", "test_b.py")], git.rename_pairs(BASE, HEAD))
        with mock.patch.object(git, "run", side_effect=[listing, batch[:-1]]):
            with self.assertRaisesRegex(ValidationError, "BLOB_TRUNCATED"):
                git.snapshot(HEAD)

    def test_fixture_blobs_are_data_not_detected_frameworks(self):
        result = self.report({}, {"tests/fixtures/blobs/abcdef": "data", "tests/fixtures/example.json": "{}"})
        self.assertEqual([], result["unsupported"])
        self.assertEqual("COMPLETED", result["status"])

    def test_conditional_definitions_removed_are_flagged_with_unknown_collection(self):
        old = "if enabled:\n    def test_dynamic():\n        assert True\n"
        result = self.report({"test_a.py": old}, {"test_a.py": "value = 1\n"})
        self.assertEqual(["test_removed"], self.kinds(result))
        self.assertEqual(2, result["entries"][0]["line"])
        self.assertIsNone(result["collection"]["before"])
        self.assertEqual(0, result["collection"]["after"])
        self.assertIsNone(result["collection"]["delta"])

    def test_unittest_file_pattern_does_not_collect_plain_functions(self):
        result = self.report({}, {"testplain.py": TEST})
        self.assertEqual(0, result["collection"]["after"])

    def test_source_bounds_are_explicit_refusals_not_empty_reports(self):
        from agentic import test_integrity
        with mock.patch.object(test_integrity, "MAX_FILES", 0):
            with self.assertRaisesRegex(ValidationError, "FILE_LIMIT"):
                self.report({"test_a.py": TEST})
        with self.assertRaisesRegex(ValidationError, "PATH"):
            self.report({"../test_a.py": TEST})

    def test_standalone_cli_json_and_error_exits(self):
        spec = importlib.util.spec_from_file_location("awf260_entry", ROOT / ".agentic/scripts/test_integrity.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        stream = io.StringIO()
        with mock.patch.object(module, "generate_report", return_value=self.report()), contextlib.redirect_stdout(stream):
            self.assertEqual(0, module.main(["--root", str(ROOT), "--base", BASE, "--expected-head", HEAD]))
        self.assertEqual("COMPLETED", json.loads(stream.getvalue())["status"])
        with mock.patch.object(module, "generate_report", side_effect=ValidationError("HEAD_MISMATCH")), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(2, module.main(["--base", BASE, "--expected-head", HEAD]))


if __name__ == "__main__":
    unittest.main()
