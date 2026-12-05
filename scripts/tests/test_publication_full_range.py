"""AWF-284 fast default-shard wiring and negative-control assertions."""
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
import copy
import hashlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import validate_release_history as regression


class FullRangeHistoryWiringTests(unittest.TestCase):
    def setUp(self):
        self.range = ("a" * 40, "b" * 40, ["b" * 40])
        self.report = {
            "base_sha": self.range[0], "head_sha": self.range[1],
            "commits_scanned": self.range[2], "mapping_loaded": False,
            "mapping_sha256": None, "unscanned_count": 0, "unscanned": [],
            "coverage": dict.fromkeys(("current_files", "commit_messages", "every_patch", "strict_utf8"), True),
            "findings": [], "blocking_findings": 0, "status": "PASS",
        }

    def invoke(self, mode):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = regression.main(["--mode", mode])
        return code, output.getvalue(), error.getvalue()

    def test_green_entry_point_fails_when_shipped_scanner_raises(self):
        with patch.object(regression, "release_range", return_value=self.range), patch.object(
                regression.publication, "scan_repository", side_effect=RuntimeError("scanner sentinel")) as scan:
            code, output, error = self.invoke("green")
        self.assertEqual(1, code)
        self.assertEqual("", output)
        self.assertIn("scanner sentinel", error)
        scan.assert_called_once_with(ROOT, self.range[0], self.range[1])

    def test_red_entry_point_calls_scanner_and_restores_registry_on_exception(self):
        registry = regression.publication._HISTORICAL_SELF_REFERENCES
        before = dict(registry)
        def raising_scan(*args, **kwargs):
            removed = regression.publication._HISTORICAL_SELF_REFERENCES
            expected = dict(before)
            for path, detector, digest in regression.AUDITED_IDENTITIES:
                expected[path, detector] = expected[path, detector] - {digest}
            self.assertEqual(expected, removed)
            raise RuntimeError("red sentinel")
        with patch.object(regression, "release_range", return_value=self.range), patch.object(
                regression.publication, "scan_repository", side_effect=raising_scan) as scan:
            code, output, error = self.invoke("red")
        self.assertEqual(1, code)
        self.assertIn("red sentinel", error)
        scan.assert_called_once_with(ROOT, self.range[0], self.range[1])
        self.assertIs(registry, regression.publication._HISTORICAL_SELF_REFERENCES)
        self.assertEqual(before, registry)

    def test_green_entry_point_preserves_scanner_report(self):
        registry = regression.publication._HISTORICAL_SELF_REFERENCES
        with patch.object(regression, "release_range", return_value=self.range), patch.object(
                regression.publication, "scan_repository", return_value=self.report) as scan:
            code, output, error = self.invoke("green")
        self.assertEqual(0, code, error)
        self.assertEqual(self.report, json.loads(output)["scan_report"])
        scan.assert_called_once_with(ROOT, self.range[0], self.range[1])
        self.assertIs(registry, regression.publication._HISTORICAL_SELF_REFERENCES)

    def test_green_emits_zero_blocking_identity_evidence(self):
        before = copy.deepcopy(self.report)
        with patch.object(regression, "release_range", return_value=self.range), patch.object(
                regression.publication, "scan_repository", return_value=self.report):
            code, output, error = self.invoke("green")
        self.assertEqual(0, code, error)
        payload = json.loads(output)
        self.assertEqual({"scan_report", "identity_evidence"}, set(payload))
        self.assertEqual(before, payload["scan_report"])
        self.assertEqual({"blocking_findings": 0, "findings": []}, payload["identity_evidence"])
        self.assertEqual(before, self.report)

    def test_red_emits_exact_identities_from_scanner_findings_even_when_unexpected(self):
        lines = ["prefix matched-token suffix", "a second complete line"]
        report = copy.deepcopy(self.report)
        report.update(status="BLOCKED", blocking_findings=3)
        report["findings"] = [
            dict(commit=self.range[1], path="fixture.txt", detector_id=detector,
                 line=number, classification="BLOCKING", source=source,
                 change="added" if source == "patch" else None,
                 redacted_excerpt="sha256:" + hashlib.sha256(b"matched-token").hexdigest())
            for detector, number, source in (("probe.first", 1, "patch"),
                                            ("probe.first", 1, "current-file"),
                                            ("probe.second", 2, "current-file"))]
        report["findings"].append(dict(classification="AUDITED_SELF_REFERENCE"))
        before = copy.deepcopy(report)
        with patch.object(regression, "release_range", return_value=self.range), patch.object(
                regression.publication, "scan_repository", return_value=report) as scan, patch.object(
                regression, "git_text", return_value="\n".join(lines)):
            code, output, error = self.invoke("red")
        self.assertEqual(1, code)
        self.assertIn("Red blocking identities differ", error)
        payload = json.loads(output)
        self.assertEqual(before, payload["scan_report"])
        expected = [dict(path="fixture.txt", detector=detector,
                         full_line_sha256=hashlib.sha256(lines[number - 1].encode()).hexdigest())
                    for detector, number in (("probe.first", 1), ("probe.first", 1), ("probe.second", 2))]
        self.assertEqual({"blocking_findings": 3, "findings": expected}, payload["identity_evidence"])
        self.assertEqual(before, report)
        for line in lines:
            self.assertNotIn(line, output)
        scan.assert_called_once_with(ROOT, self.range[0], self.range[1])

    def test_red_entry_point_records_every_audited_occurrence(self):
        report, blobs = self.red_report()
        with patch.object(regression, "release_range", return_value=self.range), patch.object(
                regression.publication, "scan_repository", return_value=report), patch.object(
                regression, "git_text", side_effect=lambda root, command, spec: blobs[spec.split(":", 1)[1]]):
            code, output, error = self.invoke("red")
        self.assertEqual(0, code, error)
        payload = json.loads(output)
        self.assertEqual(report, payload["scan_report"])
        evidence = payload["identity_evidence"]
        self.assertEqual(44, evidence["blocking_findings"])
        self.assertEqual(Counter({identity: 2 for identity in regression.AUDITED_IDENTITIES}),
                         Counter((item["path"], item["detector"], item["full_line_sha256"])
                                 for item in evidence["findings"]))

    def red_report(self):
        report = copy.deepcopy(self.report)
        report["status"] = "BLOCKED"
        blobs = {}
        for path, detector, digest in regression.AUDITED_IDENTITIES:
            text = (ROOT / path).read_text(encoding="utf-8")
            blobs[path] = text
            lines = text.splitlines()
            matches = [i for i, line in enumerate(lines, 1)
                       if hashlib.sha256(line.encode()).hexdigest() == digest]
            self.assertEqual(1, len(matches), digest)
            for source in ("patch", "current-file"):
                report["findings"].append({
                    "commit": self.range[1], "path": path, "detector_id": detector,
                    "line": matches[0], "classification": "BLOCKING", "source": source,
                    "change": "added" if source == "patch" else None,
                })
        report["blocking_findings"] = len(report["findings"])
        return report, blobs

    def test_red_requires_exact_six_windows_and_thirty_eight_awf266_findings(self):
        report, blobs = self.red_report()
        self.assertEqual(Counter({"builtin.windows_absolute": 6, "builtin.unc_path": 38}),
                         Counter(item["detector_id"] for item in report["findings"]))
        with patch.object(regression, "git_text", side_effect=lambda root, command, spec: blobs[spec.split(":", 1)[1]]):
            regression.validate_scan(ROOT, report, self.range, red=True)

    def test_red_rejects_missing_extra_or_changed_full_line_identity(self):
        original, blobs = self.red_report()
        for mutation in ("missing", "extra", "line", "detector", "source"):
            report = copy.deepcopy(original)
            if mutation == "missing":
                report["findings"].pop()
            elif mutation == "extra":
                report["findings"].append(copy.deepcopy(report["findings"][0]))
            elif mutation == "line":
                report["findings"][0]["line"] = 1
            elif mutation == "detector":
                report["findings"][0]["detector_id"] = "unexpected"
            else:
                report["findings"][0]["source"] = "unexpected"
            report["blocking_findings"] = len(report["findings"])
            with self.subTest(mutation=mutation), patch.object(
                    regression, "git_text", side_effect=lambda root, command, spec: blobs[spec.split(":", 1)[1]]):
                with self.assertRaises(AssertionError):
                    regression.validate_scan(ROOT, report, self.range, red=True)

    def test_green_rejects_blocking_unscanned_mapping_or_partial_range(self):
        for field, value in (("status", "BLOCKED"), ("blocking_findings", 1),
                             ("unscanned_count", 1), ("mapping_loaded", True),
                             ("commits_scanned", [])):
            report = copy.deepcopy(self.report)
            report[field] = value
            with self.subTest(field=field), self.assertRaises(AssertionError):
                regression.validate_scan(ROOT, report, self.range)

    def test_explicit_opt_in_is_required(self):
        with redirect_stderr(io.StringIO()), patch.object(regression.publication, "scan_repository") as scan:
            with self.assertRaises(SystemExit) as raised:
                regression.main([])
        self.assertEqual(2, raised.exception.code)
        scan.assert_not_called()

    def test_release_range_uses_v195_and_all_commits_to_head(self):
        with patch.object(regression, "git_text", side_effect=["v1.9.2\nv1.9.5", self.range[0],
                                                              self.range[1], self.range[1]]) as git:
            self.assertEqual(self.range, regression.release_range(ROOT))
        self.assertEqual((ROOT, "rev-parse", "--verify", "refs/tags/v1.9.5^{commit}"), git.call_args_list[1].args)
        self.assertEqual((ROOT, "rev-parse", "--verify", "HEAD^{commit}"), git.call_args_list[2].args)
        self.assertEqual((ROOT, "rev-list", "--reverse", "--topo-order", self.range[0] + ".." + self.range[1]),
                         git.call_args_list[3].args)

    def test_missing_v195_names_earliest_local_release_tag(self):
        with redirect_stderr(io.StringIO()) as error, patch.object(
                regression, "git_text", side_effect=["v1.10.0\nv1.9.3\nv1.9.2", self.range[0],
                                                     self.range[1], self.range[1]]) as git:
            self.assertEqual(self.range, regression.release_range(ROOT))
        self.assertIn("v1.9.5 missing locally", error.getvalue())
        self.assertIn("v1.9.2", error.getvalue())
        self.assertEqual((ROOT, "rev-parse", "--verify", "refs/tags/v1.9.2^{commit}"), git.call_args_list[1].args)

    def test_fast_module_is_in_default_shards_but_slow_command_is_not(self):
        import run_windows_unittests as runner
        inventory = runner.inventory(ROOT)
        allocation = runner.allocate(inventory)
        fast = "scripts/tests/test_publication_full_range.py"
        self.assertEqual(1, sum(paths.count(fast) for paths in allocation["scripts/tests"].values()))
        self.assertFalse(any("scripts/validate_release_history.py" in paths
                             for suite in allocation.values() for paths in suite.values()))


if __name__ == "__main__":
    unittest.main()
