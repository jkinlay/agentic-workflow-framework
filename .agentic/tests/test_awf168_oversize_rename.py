"""AWF-168: committed Git renames cannot carry a baseline size allowance."""
import hashlib
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_awf154_large_file_allowances as fixtures
import test_awf34_configured_allowance_closure as closure


RENAMED = "artifacts/renamed.dat"


class OversizeAllowanceRenameTests(unittest.TestCase):
    # Reuse real Git/configuration operations, without rediscovering their tests.
    setUp = fixtures.LargeFileAllowanceTests.setUp
    write = fixtures.LargeFileAllowanceTests.write
    commit = fixtures.LargeFileAllowanceTests.commit
    write_config = fixtures.LargeFileAllowanceTests.write_config
    establish = fixtures.LargeFileAllowanceTests.establish
    scan = fixtures.LargeFileAllowanceTests.scan
    assert_receipt_binding = closure.ConfiguredAllowanceClosureTests.assert_receipt_binding
    assert_baseline_evidence = closure.ConfiguredAllowanceClosureTests.assert_baseline_evidence

    def configured_control(self, content=fixtures.LARGE_CONTENT):
        self.assertGreater(len(content), fixtures.TEXT_LIMIT)
        self.entry = fixtures.allowance(content=content)
        self.establish([self.entry], {fixtures.ARTIFACT: content})
        result = self.scan()
        self.assertEqual("PASS", result["status"], result)
        self.assertEqual([], result["unscanned"])
        self.assertEqual(0, result["blocking_findings"])
        self.assert_receipt_binding(result)
        self.assert_baseline_evidence(result, [self.entry])

    def rename_and_commit(self, before, after, *, content=None):
        parent = fixtures.git(self.repo, "rev-parse", "HEAD")
        fixtures.git(self.repo, "mv", "--", before, after)
        if content is not None:
            self.write(after, content)
        commit = self.commit("rename artifact")
        # This is the same rename detection used by the publication scanner.
        fields = fixtures.git(
            self.repo, "diff-tree", "-r", "--no-commit-id", "--name-status", "-M",
            parent, commit,
        ).split("\t")
        self.assertEqual([before, after], fields[1:])
        self.assertTrue(fields[0].startswith("R"), fields)
        self.assertFalse((self.repo / before).exists())
        self.assertTrue((self.repo / after).is_file())
        self.assertEqual("", fixtures.git(self.repo, "status", "--porcelain"))
        return parent, commit, int(fields[0][1:])

    def assert_blocked_receipt(self, result, evidence):
        self.assertEqual("BLOCKED", result["status"], result)
        self.assert_receipt_binding(result)
        self.assert_baseline_evidence(result, [self.entry])
        self.assertEqual(len(evidence), result["unscanned_count"])
        self.assertEqual(evidence, {
            (item["commit"], item["path"], item["source"], item["reason"], item["parent"])
            for item in result["unscanned"]
        })
        self.assertFalse(any(item["path"] == RENAMED
                             and item["source"] == "large-file-allowance"
                             for item in result["findings"]))

    def test_identical_bytes_committed_rename_blocks_new_path(self):
        self.configured_control()
        parent, renamed, similarity = self.rename_and_commit(fixtures.ARTIFACT, RENAMED)
        self.assertEqual(100, similarity)
        self.assertEqual(self.entry["sha256"],
                         hashlib.sha256((self.repo / RENAMED).read_bytes()).hexdigest())

        result = self.scan()

        self.assertIn(renamed, result["commits_scanned"])
        self.assert_blocked_receipt(result, {
            (renamed, RENAMED, "patch", "oversize", parent),
            (renamed, RENAMED, "current-file", "oversize", None),
        })

    def test_partial_similarity_committed_rename_blocks_new_path(self):
        lines = [f"baseline artifact line {index:04d}\n".encode("ascii") for index in range(800)]
        original = b"".join(lines)
        changed = b"".join(lines[:700]) + b"changed artifact line\n" * 100
        self.configured_control(original)
        self.assertGreater(len(changed), fixtures.TEXT_LIMIT)
        self.assertNotEqual(self.entry["sha256"], hashlib.sha256(changed).hexdigest())
        parent, renamed, similarity = self.rename_and_commit(
            fixtures.ARTIFACT, RENAMED, content=changed)
        self.assertGreaterEqual(similarity, 50)
        self.assertLess(similarity, 100)

        result = self.scan()

        self.assertIn(renamed, result["commits_scanned"])
        self.assert_blocked_receipt(result, {
            (renamed, RENAMED, "patch", "oversize", parent),
            (renamed, RENAMED, "current-file", "oversize", None),
        })

    def test_rename_back_restores_allowed_tip_but_retains_blocking_history(self):
        self.configured_control()
        parent, renamed, similarity = self.rename_and_commit(fixtures.ARTIFACT, RENAMED)
        self.assertEqual(100, similarity)
        self.assert_blocked_receipt(self.scan(), {
            (renamed, RENAMED, "patch", "oversize", parent),
            (renamed, RENAMED, "current-file", "oversize", None),
        })
        return_parent, restored, similarity = self.rename_and_commit(RENAMED, fixtures.ARTIFACT)
        self.assertEqual(100, similarity)
        self.assertEqual(renamed, return_parent)
        self.assertEqual(self.entry["sha256"], hashlib.sha256(
            (self.repo / fixtures.ARTIFACT).read_bytes()).hexdigest())

        result = self.scan()

        self.assertEqual([renamed, restored], result["commits_scanned"][-2:])
        # The tip is allowed again; the out-and-back history remains unscanned.
        self.assert_blocked_receipt(result, {
            (renamed, RENAMED, "patch", "oversize", parent),
            (restored, RENAMED, "patch", "oversize", renamed),
        })


if __name__ == "__main__":
    unittest.main()
