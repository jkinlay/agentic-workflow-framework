"""AWF-255: old or unidentifiable Git must never become merge evidence."""
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import source_only
from agentic import ValidationError, closeout


class GitMinimumTests(unittest.TestCase):
    def test_old_git_is_refused_before_merge_tree(self):
        for version in (b"git version 2.34.1\n", b"git version 2.39.5\n",
                        b"git version 2.39.3 (Apple Git-146.1)\n"):
            with self.subTest(version=version), patch(
                    "agentic.providers.github_status.host_executable", return_value="trusted-git"), patch(
                    "agentic.closeout.subprocess.run", return_value=subprocess.CompletedProcess(
                        [], 0, version, b"")) as run:
                with self.assertRaisesRegex(ValidationError, r"detected 2\.(34|39)\.[0-9]+.*required 2\.40\.0.*[Uu]pgrade"):
                    closeout.run_git(Path.cwd(), "merge-tree", "--write-tree", "base", "head")
                self.assertEqual(1, run.call_count)
                self.assertEqual("--version", run.call_args.args[0][-1])

    def test_failed_probe_is_not_a_conflict_or_tree(self):
        probe = closeout.MergeProbe(Path.cwd())
        probe.probe = Path.cwd()
        for status in (2, 128, 129):
            with self.subTest(status=status), patch("agentic.closeout.run_git", return_value=
                    subprocess.CompletedProcess([], status, b"a" * 40 + b"\n", b"unknown option")):
                with self.assertRaisesRegex(ValidationError, r"merge-tree.*(unsupported|execution).*exit"):
                    probe.merge_tree("b" * 40, "c" * 40, merge_base="d" * 40)


    def test_release_version_boundaries_and_vendor_suffixes(self):
        from agentic.git_runtime import parse_git_version
        cases = {
            b"git version 2.39.0\n": (2, 39, 0),
            b"git version 2.39.99": (2, 39, 99),
            b"git version 2.40.0\n": (2, 40, 0),
            b"git version 2.40.1": (2, 40, 1),
            b"git version 2.47.1.windows.1\r\n": (2, 47, 1),
            b"git version 2.39.3 (Apple Git-146)\n": (2, 39, 3),
            b"git version 2.40.0 (Apple Git-150)": (2, 40, 0),
            b"git version 2.39.3 (Apple Git-146.1)": (2, 39, 3),
            b"git version 2.40.0 (Apple Git-150.0.1)": (2, 40, 0),
            b"git version 2.40.0.vendor.1": (2, 40, 0),
            b"git version 2.40.0-1ubuntu1": (2, 40, 0),
            b"git version 3.0.0": (3, 0, 0),
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(expected, parse_git_version(raw))

    def test_unidentifiable_and_prerelease_versions_refuse(self):
        from agentic.git_runtime import parse_git_version, require_git_version
        for raw in (None, b"", b"2.40.0", b"git version 2.40", b"git version x.y.z",
                    b"git version 2.40.0\nnoise", b"git version 2.40.0\x00",
                    b"git version 2.40.0-rc0", b"git version 2.40.0.rc1",
                    b"git version 2.40.0\xff", b"git version " + b"9" * 5000):
            with self.subTest(raw=repr(raw)[:80]):
                self.assertIsNone(parse_git_version(raw))
                with self.assertRaisesRegex(ValidationError, r"detected unknown; required 2\.40\.0.*Upgrade"):
                    require_git_version(lambda: subprocess.CompletedProcess([], 0, raw, b""))

    def test_missing_failed_or_timed_out_version_probe_refuses(self):
        from agentic.git_runtime import require_git_version
        for status in (1, 128, 129):
            with self.subTest(status=status), self.assertRaisesRegex(
                    ValidationError, r"detected unknown; required 2\.40\.0.*failed.*Upgrade"):
                require_git_version(lambda: subprocess.CompletedProcess([], status, b"git version 2.49.0", b""))
        for error in (FileNotFoundError(), PermissionError(), subprocess.TimeoutExpired("git", 120)):
            with self.subTest(error=type(error).__name__), self.assertRaisesRegex(
                    ValidationError, r"detected unknown; required 2\.40\.0.*execution failed.*Upgrade"):
                require_git_version(lambda: (_ for _ in ()).throw(error))

    def test_supported_probe_uses_same_trusted_executable_and_isolation(self):
        for version in (b"git version 2.40.0", b"git version 2.47.1.windows.1",
                        b"git version 2.40.0 (Apple Git-150)",
                        b"git version 2.40.0 (Apple Git-150.0.1)"):
            with self.subTest(version=version), patch.dict(os.environ, {
                    "GIT_DIR": "untrusted", "GIT_WORK_TREE": "untrusted",
                    "GIT_OBJECT_DIRECTORY": "untrusted"}), patch(
                    "agentic.providers.github_status.host_executable", return_value="trusted-git") as trust, patch(
                    "agentic.closeout.subprocess.run", side_effect=[
                        subprocess.CompletedProcess([], 0, version, b""),
                        subprocess.CompletedProcess([], 0, b"a" * 40 + b"\n", b"")]) as run:
                self.assertEqual(0, closeout.run_git(Path.cwd(), "merge-tree", "--write-tree", "base", "head").returncode)
                trust.assert_called_once_with("git", Path.cwd())
                self.assertEqual(2, run.call_count)
                for call in run.call_args_list:
                    command = call.args[0]
                    self.assertEqual("trusted-git", command[0])
                    self.assertIn("--no-replace-objects", command)
                    self.assertEqual(120, call.kwargs["timeout"])
                    self.assertEqual(subprocess.DEVNULL, call.kwargs["stdin"])
                    env = call.kwargs["env"]
                    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY"):
                        self.assertNotIn(key, env)
                    self.assertEqual("1", env["GIT_NO_REPLACE_OBJECTS"])
                    self.assertEqual(os.devnull, env["GIT_CONFIG_GLOBAL"])
                self.assertEqual(run.call_args_list[0].kwargs["env"], run.call_args_list[1].kwargs["env"])

    def test_checkout_or_shell_git_is_never_version_probed(self):
        for executable in (Path.cwd() / "git.exe", Path.cwd().parent / "git.cmd"):
            with self.subTest(executable=executable.name), patch(
                    "agentic.providers.github_status.shutil.which", return_value=str(executable)), patch(
                    "agentic.closeout.subprocess.run") as run:
                with self.assertRaisesRegex(ValidationError, "Host executable cannot"):
                    closeout.run_git(Path.cwd(), "merge-tree", "--write-tree", "base", "head")
                run.assert_not_called()

    def test_conflict_and_invalid_success_never_return_a_tree(self):
        probe = closeout.MergeProbe(Path.cwd())
        probe.probe = Path.cwd()
        with patch("agentic.closeout.run_git", return_value=subprocess.CompletedProcess(
                [], 1, b"a" * 40 + b"\n", b"")):
            with self.assertRaisesRegex(ValidationError, "merge conflict; reviewed-tree equality is unverified"):
                probe.merge_tree("b" * 40, "c" * 40)
        for status, raw in ((0, b""), (0, b"not-a-tree\n"), (1, b"")):
            with self.subTest(status=status, raw=raw), patch("agentic.closeout.run_git", return_value=
                    subprocess.CompletedProcess([], status, raw, b"")):
                with self.assertRaisesRegex(ValidationError, "reviewed-tree equality is unverified"):
                    probe.merge_tree("b" * 40, "c" * 40)
        with patch("agentic.closeout.run_git", return_value=subprocess.CompletedProcess(
                [], 0, b"a" * 40 + b"\n", b"")):
            self.assertEqual("a" * 40, probe.merge_tree("b" * 40, "c" * 40))

    def test_provenance_checks_the_same_trusted_binary_before_merge(self):
        from agentic import provenance
        git = object.__new__(provenance._Git)
        git.root = Path.cwd()
        git._identity_ready = False
        with patch("agentic.providers.github_status.host_executable", return_value="trusted-git"), patch(
                "agentic.provenance.run_bounded", return_value=subprocess.CompletedProcess(
                    [], 0, b"git version 2.39.5", b"")) as run:
            with self.assertRaisesRegex(ValidationError, r"detected 2\.39\.5; required 2\.40\.0.*Upgrade"):
                git.run("merge-tree", "--write-tree", "base", "head", binary=True, allow_failure=True)
            run.assert_called_once()
            self.assertEqual(["trusted-git", "--version"], run.call_args.args[0])
        with patch("agentic.providers.github_status.host_executable", return_value="trusted-git"), patch(
                "agentic.provenance.run_bounded", side_effect=[
                    subprocess.CompletedProcess([], 0, b"git version 2.40.0", b""),
                    subprocess.CompletedProcess([], 0, b"a" * 40 + b"\0", b"")]) as run:
            self.assertEqual(0, git.run("merge-tree", "--write-tree", "base", "head", binary=True).returncode)
            self.assertEqual(2, run.call_count)
            for call in run.call_args_list:
                self.assertEqual("trusted-git", call.args[0][0])
                self.assertEqual(60, call.kwargs["timeout"])
                self.assertEqual(provenance._GIT_OUTPUT_LIMIT, call.kwargs["stdout_limit"])
                self.assertEqual(provenance._GIT_OUTPUT_LIMIT, call.kwargs["stderr_limit"])
                self.assertEqual("1", call.kwargs["env"]["GIT_NO_REPLACE_OBJECTS"])


if __name__ == "__main__":
    unittest.main()
