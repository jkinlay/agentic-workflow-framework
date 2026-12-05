"""AWF-255: old or unidentifiable Git must never become merge evidence."""
import os
from pathlib import Path
import subprocess
import tempfile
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



class GitMinimumSliceTwoTests(unittest.TestCase):
    def test_prerelease_markers_with_separators_case_and_vendor_tails_refuse(self):
        from agentic.git_runtime import parse_git_version, require_git_version
        examples = ["-rc1+local", "-rc1~test", "-beta1"]
        for marker in ("rc", "beta", "alpha", "pre", "dev"):
            for spelling in (marker, marker.upper(), marker.title()):
                for separator in ("", ".", "-", "+", "~", "_", "/", " "):
                    for tail in ("", "+local", "~test"):
                        examples.append(separator + spelling + "1" + tail)
            examples.extend(("-" + marker, "." + marker + ".1", "-distro+" + marker + "1"))
        for suffix in examples:
            raw = ("git version 2.40.0" + suffix).encode("ascii")
            with self.subTest(suffix=suffix):
                self.assertIsNone(parse_git_version(raw))
                with self.assertRaisesRegex(ValidationError, "GIT_RUNTIME: detected unknown"):
                    require_git_version(lambda: subprocess.CompletedProcess([], 0, raw, b""))

    def test_full_releases_keep_vendor_and_packaging_suffixes(self):
        from agentic.git_runtime import parse_git_version
        for suffix in ("", ".windows.1", " (Apple Git-150.0.1)", "+distro", "-1ubuntu1",
                       "-1ubuntu1+local", "+distro~build1"):
            with self.subTest(suffix=suffix):
                self.assertEqual((2, 40, 0), parse_git_version("git version 2.40.0" + suffix))

    def _merge(self, kind):
        if kind == "closeout":
            return closeout.run_git(Path.cwd(), "merge-tree", "--write-tree", "base", "head")
        from agentic import provenance
        git = object.__new__(provenance._Git)
        git.root = Path.cwd()
        git._identity_ready = False
        return git.run("merge-tree", "--write-tree", "base", "head", binary=True)

    def test_repeated_operations_qualify_each_trusted_binary_once(self):
        for kind, runner in (("closeout", "agentic.closeout.subprocess.run"),
                             ("provenance", "agentic.provenance.run_bounded")):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(prefix="git-qualification-") as scratch:
                executable = Path(scratch) / "git.exe"
                executable.write_bytes(b"trusted executable identity")
                def result(command, **kwargs):
                    raw = b"git version 2.40.0" if command[-1] == "--version" else b"a" * 40 + b"\n"
                    return subprocess.CompletedProcess(command, 0, raw, b"")
                with patch("agentic.providers.github_status.host_executable", return_value=str(executable)), patch(
                        runner, side_effect=result) as run:
                    for _ in range(7):
                        self.assertEqual(0, self._merge(kind).returncode)
                    self.assertEqual(1, sum(call.args[0][-1] == "--version" for call in run.call_args_list))
                    self.assertEqual(8, run.call_count)

    def test_qualification_is_shared_across_merge_runners(self):
        with tempfile.TemporaryDirectory(prefix="git-qualification-") as scratch:
            executable = Path(scratch) / "git.exe"
            executable.write_bytes(b"trusted executable identity")
            versions = []
            def result(command, **kwargs):
                if command[-1] == "--version":
                    versions.append(command[0])
                    return subprocess.CompletedProcess(command, 0, b"git version 2.40.0", b"")
                return subprocess.CompletedProcess(command, 0, b"a" * 40 + b"\n", b"")
            with patch("agentic.providers.github_status.host_executable", return_value=str(executable)), patch(
                    "agentic.closeout.subprocess.run", side_effect=result), patch(
                    "agentic.provenance.run_bounded", side_effect=result):
                for kind in ("closeout", "provenance", "closeout", "provenance"):
                    self.assertEqual(0, self._merge(kind).returncode)
            self.assertEqual([str(executable)], versions)

    def test_replacement_at_same_path_is_qualified_again(self):
        for kind, runner in (("closeout", "agentic.closeout.subprocess.run"),
                             ("provenance", "agentic.provenance.run_bounded")):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(prefix="git-qualification-") as scratch:
                executable = Path(scratch) / "git.exe"
                executable.write_bytes(b"original trusted binary")
                versions = iter((b"git version 2.40.0", b"git version 2.39.5"))
                def result(command, **kwargs):
                    raw = next(versions) if command[-1] == "--version" else b"a" * 40 + b"\n"
                    return subprocess.CompletedProcess(command, 0, raw, b"")
                with patch("agentic.providers.github_status.host_executable", return_value=str(executable)), patch(
                        runner, side_effect=result) as run:
                    self.assertEqual(0, self._merge(kind).returncode)
                    executable.write_bytes(b"replacement trusted binary")
                    with self.assertRaisesRegex(ValidationError, "detected 2.39.5"):
                        self._merge(kind)
                    self.assertEqual(2, sum(call.args[0][-1] == "--version" for call in run.call_args_list))
                    self.assertEqual(3, run.call_count)

    def test_failures_are_not_cached(self):
        for kind, runner in (("closeout", "agentic.closeout.subprocess.run"),
                             ("provenance", "agentic.provenance.run_bounded")):
            for failed in (subprocess.CompletedProcess([], 0, b"git version 2.39.5", b""),
                           subprocess.CompletedProcess([], 0, b"garbled", b""),
                           subprocess.CompletedProcess([], 129, b"git version 2.40.0", b""),
                           PermissionError(), subprocess.TimeoutExpired("git", 60)):
                with self.subTest(kind=kind, failure=repr(failed)), tempfile.TemporaryDirectory(
                        prefix="git-qualification-") as scratch:
                    executable = Path(scratch) / "git.exe"
                    executable.write_bytes(b"trusted executable identity")
                    with patch("agentic.providers.github_status.host_executable", return_value=str(executable)), patch(
                            runner, side_effect=[failed, subprocess.CompletedProcess(
                                [], 0, b"git version 2.40.0", b""), subprocess.CompletedProcess(
                                    [], 0, b"a" * 40 + b"\n", b"")]) as run:
                        with self.assertRaisesRegex(ValidationError, "GIT_RUNTIME"):
                            self._merge(kind)
                        self.assertEqual(0, self._merge(kind).returncode)
                        self.assertEqual(3, run.call_count)


    def test_different_executable_paths_do_not_share_qualification(self):
        from agentic.git_runtime import require_git_version
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory(prefix="git-qualification-") as scratch:
            binaries = [Path(scratch) / name for name in ("git-one.exe", "git-two.exe")]
            for executable in binaries:
                executable.write_bytes(b"identical bytes")
            run = Mock(return_value=subprocess.CompletedProcess([], 0, b"git version 2.40.0", b""))
            for executable in binaries + binaries:
                self.assertEqual((2, 40, 0), require_git_version(run, executable=str(executable)))
            self.assertEqual(2, run.call_count)

    def test_identity_unavailable_does_not_cache_success(self):
        from agentic.git_runtime import require_git_version
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory(prefix="git-qualification-") as scratch:
            executable = Path(scratch) / "absent-git.exe"
            run = Mock(return_value=subprocess.CompletedProcess([], 0, b"git version 2.40.0", b""))
            for _ in range(3):
                self.assertEqual((2, 40, 0), require_git_version(run, executable=str(executable)))
            self.assertEqual(3, run.call_count)

    def test_binary_changed_during_probe_cannot_be_qualified(self):
        from agentic.git_runtime import require_git_version
        with tempfile.TemporaryDirectory(prefix="git-qualification-") as scratch:
            executable = Path(scratch) / "git.exe"
            executable.write_bytes(b"original trusted binary")
            def changed():
                executable.write_bytes(b"replacement executable")
                return subprocess.CompletedProcess([], 0, b"git version 2.40.0", b"")
            with self.assertRaisesRegex(ValidationError, "GIT_RUNTIME.*identity changed"):
                require_git_version(changed, executable=str(executable))
            with self.assertRaisesRegex(ValidationError, "detected 2.39.5"):
                require_git_version(lambda: subprocess.CompletedProcess(
                    [], 0, b"git version 2.39.5", b""), executable=str(executable))


if __name__ == "__main__":
    unittest.main()
