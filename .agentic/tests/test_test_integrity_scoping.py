"""AWF-260 changed-file scope, side parity and bounded advisory reports."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from agentic.contracts import Contracts
from agentic import test_integrity as integrity

ROOT = Path(__file__).resolve().parents[2]
PLAIN = "def test_one():\n    assert True\n"
OPAQUE = "from somewhere import ImportedCase\n@wrapper\ndef test_one():\n    check = callback\n    check(True)\n    assert True\n"


class TestIntegrityScopingTests(unittest.TestCase):
    def report(self, before, after):
        return integrity.compare_snapshots(before, after, base_sha="1" * 40,
            head_sha="2" * 40, merge_base_sha="1" * 40)

    def validate(self, report):
        Contracts(ROOT / ".agentic/schemas").validate("test-integrity-report", report)

    def test_unchanged_limitations_are_unlocated_counts_and_completed(self):
        sources = {"test_old.py": OPAQUE, "test_plain.py": PLAIN}
        result = self.report(sources, dict(sources, **{"test_plain.py": PLAIN + "# edit\n"}))
        self.assertEqual("COMPLETED", result["status"])
        self.assertTrue(result["empty"])
        self.assertEqual([], result["limitations"])
        rows = result["unchanged"]["limitations"]
        self.assertEqual(4, sum(row["count"] for row in rows))
        self.assertEqual({"merge_base", "head"}, {row["revision"] for row in rows})
        self.assertTrue(all(set(row) == {"reason", "revision", "count"} for row in rows))
        self.assertIsNone(result["collection"]["delta"])
        self.validate(result)

    def test_only_changed_files_have_details_and_remain_partial(self):
        result = self.report({"test_old.py": OPAQUE, "test_edit.py": OPAQUE},
                             {"test_old.py": OPAQUE, "test_edit.py": OPAQUE + "# edit\n"})
        self.assertEqual("PARTIAL", result["status"])
        self.assertFalse(result["empty"])
        self.assertEqual({"test_edit.py"}, {row["path"] for row in result["limitations"]})
        sides = {side: [(row["line"], row["reason"]) for row in result["limitations"]
                        if row["revision"] == side] for side in ("merge_base", "head")}
        self.assertEqual(sides["merge_base"], sides["head"])
        self.assertTrue(any("callable" in reason for _, reason in sides["head"]))
        self.validate(result)

    def test_content_equality_is_bytes_not_snapshot_representation(self):
        text = self.report({"test_old.py": OPAQUE}, {"test_old.py": OPAQUE})
        mixed = self.report({"test_old.py": OPAQUE.encode()}, {"test_old.py": OPAQUE})
        self.assertEqual(text, mixed)
        self.assertEqual("COMPLETED", mixed["status"])
        self.assertFalse(any("callable" in row["reason"] for row in mixed["limitations"]))

    def test_added_and_deleted_files_have_only_the_present_side(self):
        for before, after, side in (({}, {"test_new.py": OPAQUE}, "head"),
                                    ({"test_old.py": OPAQUE}, {}, "merge_base")):
            with self.subTest(side=side):
                result = self.report(before, after)
                self.assertEqual("PARTIAL", result["status"])
                self.assertEqual({side}, {row["revision"] for row in result["limitations"]})
                self.assertTrue(any("callable" in row["reason"] for row in result["limitations"]))
                self.assertEqual([], result["unchanged"]["limitations"])

    def test_unchanged_unsupported_is_summarized_but_changed_is_partial(self):
        source = {"tests/test_flow.robot": "*** Test Cases ***\nExample\n"}
        result = self.report(source, source)
        self.assertEqual("COMPLETED", result["status"])
        self.assertEqual([], result["unsupported"])
        self.assertEqual(2, sum(row["count"] for row in result["unchanged"]["unsupported"]))
        self.assertTrue(all(set(row) == {"reason", "revision", "count"}
                            for row in result["unchanged"]["unsupported"]))
        self.assertIsNone(result["collection"]["before"])
        changed = self.report(source, {"tests/test_flow.robot": source["tests/test_flow.robot"] + "Other\n"})
        self.assertEqual("PARTIAL", changed["status"])
        self.assertEqual(2, len(changed["unsupported"]))
        self.validate(result)

    def test_changed_configuration_and_switch_cannot_be_completed(self):
        for path, old, new in (("conftest.py", "", "collect_ignore = ['test_old.py']\n"),
                               ("pytest.ini", "", "[pytest]\npython_files = other_*.py\n"),
                               ("test_switch.py", PLAIN, "__test__ = False\n" + PLAIN)):
            with self.subTest(path=path):
                result = self.report({path: old}, {path: new})
                self.assertEqual("PARTIAL", result["status"])
                self.assertTrue(result["limitations"])
                self.assertEqual({path}, {row["path"] for row in result["limitations"]})

    def test_unchanged_parse_inheritance_and_switch_uncertainty_is_summary(self):
        source = {"test_bad.py": "def test_b(:\n",
                  "test_inherit.py": "class TestCase(Unknown):\n    def test_a(self):\n        assert True\n",
                  "test_switch.py": "__test__ = enabled\n" + PLAIN,
                  "conftest.py": "collect_ignore = ['test_old.py']\n"}
        result = self.report(source, source)
        self.assertEqual("COMPLETED", result["status"])
        self.assertEqual([], result["limitations"])
        self.assertGreater(sum(row["count"] for row in result["unchanged"]["limitations"]), 0)
        self.assertIsNone(result["collection"]["delta"])

    def test_large_changed_report_is_bounded_deterministic_and_complete_or_refused(self):
        before = {"test_%04d.py" % i: OPAQUE for i in range(450)}
        after = {path: source.replace("    assert True\n", "    pass\n") for path, source in before.items()}
        result = self.report(before, after)
        encoded = (json.dumps(result, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode()
        self.assertLessEqual(len(encoded), 65536)
        if result["status"] == "REFUSED_REPORT_TOO_LARGE":
            self.assertEqual(450, result["entry_count"])
            self.assertIn("450", result["reason"])
            self.assertNotIn("entries", result)
            self.assertNotIn("empty", result)
        else:
            self.assertEqual("PARTIAL", result["status"])
            self.assertFalse(result["empty"])
            self.assertIn("truncat", result["truncation"]["note"].lower())
            self.assertGreater(result["truncation"]["omitted"]["limitations"], 0)
            self.assertEqual(0, result["truncation"]["omitted"]["entries"])
            self.assertEqual(450, len(result["entries"]))
            self.assertEqual(4500, len(result["limitations"]) + result["truncation"]["omitted"]["limitations"])
        self.assertEqual(result, self.report(dict(reversed(list(before.items()))), after))
        self.validate(result)

    def test_truncating_changed_details_preserves_unchanged_counts(self):
        before = {"test_%04d.py" % i: OPAQUE for i in range(400)}
        after = dict(before)
        # Many distinct unresolved bindings produce oversized changed detail.
        after["test_added.py"] = "from somewhere import ImportedCase\n" + "".join(
            "check_%d = callback\n" % i for i in range(1600)) + PLAIN
        result = self.report(before, after)
        self.assertEqual("PARTIAL", result["status"])
        self.assertGreater(result["truncation"]["omitted"]["limitations"], 0)
        self.assertEqual(1600, sum(row["count"] for row in result["unchanged"]["limitations"]))
        self.assertEqual(0, result["truncation"]["omitted"]["unchanged_limitations"])
        self.validate(result)

    def test_deletion_entries_are_complete_or_refused_with_detection_total(self):
        before = {"test_%04d.py" % i: PLAIN for i in range(500)}
        result = self.report(before, {})
        if result["status"] == "REFUSED_REPORT_TOO_LARGE":
            self.assertEqual(1000, result["entry_count"])
            self.assertIn("1000", result["reason"])
            self.assertNotIn("entries", result)
            self.assertNotIn("empty", result)
        else:
            self.assertEqual("COMPLETED", result["status"])
            self.assertFalse(result["empty"])
            self.assertEqual(0, result["truncation"]["omitted"]["entries"])
            self.assertEqual(1000, len(result["entries"]))
        self.assertLessEqual(len((json.dumps(result, sort_keys=True, indent=2) + "\n").encode()), 65536)
        self.validate(result)

    def test_oversize_single_row_is_omitted_without_losing_partial(self):
        path = "tests/" + "x" * 70000 + "/test_case.py"
        result = self.report({}, {path: OPAQUE})
        self.assertEqual("PARTIAL", result["status"])
        self.assertFalse(result["empty"])
        self.assertEqual([], result["limitations"])
        self.assertGreater(result["truncation"]["omitted"]["limitations"], 0)
        self.assertLessEqual(len((json.dumps(result, sort_keys=True, indent=2) + "\n").encode()), 65536)

    def test_cli_size_bound_includes_output_newline(self):
        sources = {"test_%04d.py" % i: OPAQUE for i in range(400)}
        result = self.report({}, sources)
        spec = importlib.util.spec_from_file_location("awf260_scoped_cli", ROOT / ".agentic/scripts/test_integrity.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        stream = io.StringIO()
        with mock.patch.object(module, "generate_report", return_value=result), contextlib.redirect_stdout(stream):
            self.assertEqual(0, module.main(["--base", "1" * 40, "--expected-head", "2" * 40]))
        self.assertLessEqual(len(stream.getvalue().encode()), 65536)
        self.assertEqual(result, json.loads(stream.getvalue()))

    def test_additive_schema_still_accepts_legacy_reports(self):
        result = self.report({"test_a.py": PLAIN}, {})
        result.pop("unchanged", None)
        result.pop("truncation", None)
        self.validate(result)


if __name__ == "__main__":
    unittest.main()
