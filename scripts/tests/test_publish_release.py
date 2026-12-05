"""Release publication, reproducibility, clean-source, and local-remote proofs."""
from __future__ import annotations

import hashlib
from contextlib import nullcontext, redirect_stderr, redirect_stdout
import io
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("awf_publish_release", ROOT / "scripts/publish_release.py")
publisher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publisher)
from agentic import publication


def command(args, cwd, env=None):
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=300)
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return result.stdout.strip()


class PublishReleaseCliTests(unittest.TestCase):
    def test_shard_failure_returns_rejected_json_and_exit_two(self):
        from release_self_test import ShardFailure
        with patch.object(publisher, 'publish', side_effect=ShardFailure('shard 3: timed out')), \
                redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            code = publisher.main(['--commit', 'a' * 40, '--output-dir', 'unused-output',
                                   '--clean-windows-check', 'unused-check.json',
                                   '--expected-clean-windows-check-sha256', 'b' * 64])
        self.assertEqual(2, code)
        self.assertEqual('', stdout.getvalue())
        self.assertEqual({'status': 'REJECTED', 'reason': 'shard 3: timed out'}, json.loads(stderr.getvalue()))


class PublishReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="awf-publish-release-")
        cls.base = Path(cls.temporary.name)
        cls.repository = cls.base / "source"
        shutil.copytree(ROOT, cls.repository,
                        ignore=shutil.ignore_patterns(".git", ".tmp", ".tmp-tests", "__pycache__", "*.pyc"))
        command([sys.executable, "-B", str(cls.repository / "scripts/build_release.py"), "--manifest-only"], cls.repository)
        cls.git_env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                       "GIT_AUTHOR_DATE": "2026-09-24T00:00:00+00:00",
                       "GIT_COMMITTER_DATE": "2026-09-24T00:00:00+00:00"}
        command(["git", "init", "-b", "main"], cls.repository, cls.git_env)
        command(["git", "config", "user.name", "Synthetic Release Test"], cls.repository, cls.git_env)
        command(["git", "config", "user.email", "release@example.invalid"], cls.repository, cls.git_env)
        command(["git", "config", "core.autocrlf", "false"], cls.repository, cls.git_env)
        command(["git", "config", "core.filemode", "false"], cls.repository, cls.git_env)
        command(["git", "add", "."], cls.repository, cls.git_env)
        # Mode fidelity must come from Git, not content: make a non-shebang
        # executable while leaving Python shebang files non-executable.
        command(["git", "update-index", "--chmod=+x", "LICENSE"], cls.repository, cls.git_env)
        command(["git", "-c", "commit.gpgsign=false", "commit", "-m", "Synthetic release fixture"],
                cls.repository, cls.git_env)
        cls.commit = command(["git", "rev-parse", "HEAD"], cls.repository, cls.git_env)
        command(["git", "tag", "v1.9.3", cls.commit], cls.repository, cls.git_env)
        cls.epoch = int(command(["git", "show", "-s", "--format=%ct", cls.commit], cls.repository, cls.git_env))
        cls.windows_check = cls.base / "windows-check.json"
        cls.windows_check.write_text(json.dumps({
            "format": "awf-clean-windows-portable-check-1", "status": "PASS", "version": "1.9.6",
            "source_commit": cls.commit,
            "checks": {"portable_build": "PASS", "host_skill_install": "PASS", "host_skill_verify": "PASS"},
        }, sort_keys=True), encoding="utf-8")
        cls.windows_pin = hashlib.sha256(cls.windows_check.read_bytes()).hexdigest()

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    @staticmethod
    def fake_validation(source, output, env):
        return {"self_test": {"run": 1, "failures": 0, "errors": 0},
                "release_hygiene": {"status": "PASS"},
                "portable_suites": {"portable_core": 1, "portable_host": 1}}

    @staticmethod
    def scan_report(base, head, *, status="PASS", findings=None, unscanned=None):
        findings = [] if findings is None else findings
        unscanned = [] if unscanned is None else unscanned
        blocking = sum(item["classification"] == "BLOCKING" for item in findings)
        pre_existing = sum(item["classification"] == "PRE_EXISTING" for item in findings)
        return {"schema_version": 3, "status": status, "base_sha": base, "head_sha": head,
                "pr_body_sha256": None, "additional_pr_body_sha256": [], "comment_sha256": [],
                "mapping_sha256": None, "project_config_sha256": None, "mapping_loaded": False,
                "mapping_location": ".agentic-state/publication-deny.json", "commits_scanned": [],
                "findings": findings, "total_findings": len(findings),
                "blocking_findings": blocking, "pre_existing_findings": pre_existing,
                "unscanned": unscanned, "unscanned_count": len(unscanned),
                "coverage": {"current_files": True, "commit_messages": True,
                             "every_patch": True,
                             "generated_reports": "when committed or passed as provider text",
                             "captured_command_output": "when committed or passed as provider text",
                             "strict_utf8": True, "pr_bodies": False, "pr_comments": False},
                "execution_authority": False}

    @classmethod
    def fake_scan_command(cls, command_line, *, cwd):
        base = command_line[command_line.index("--base") + 1]
        head = command_line[command_line.index("--head") + 1]
        report = cls.scan_report(base, head)
        if "--pr-body" in command_line:
            report["pr_body_sha256"] = publisher.sha256(command_line[command_line.index("--pr-body") + 1])
            report["coverage"]["pr_bodies"] = True
        raw = (json.dumps(report, sort_keys=True) + "\n").encode("utf-8")
        return SimpleNamespace(returncode=0, stdout=raw, stderr=b"")

    def build(self, name):
        source = self.base / (name + "-source")
        modes = self.base / (name + "-git-modes.json")
        temporary = self.base / (name + "-tmp")
        temporary.mkdir()
        publisher.materialize_commit(self.repository, self.commit, source, mode_manifest=modes)
        previous = {key: os.environ.get(key) for key in ("TMP", "TEMP")}
        os.environ.update(TMP=str(temporary), TEMP=str(temporary))
        try:
            return publisher.build_assets(source, self.base / name, self.epoch, modes)
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_ac10_two_builds_are_byte_identical_and_metadata_is_normalized(self):
        first, first_proof = self.build("first-build")
        second, second_proof = self.build("second-build")
        first_hashes = {path.name: publisher.sha256(path) for path in first}
        second_hashes = {path.name: publisher.sha256(path) for path in second}
        self.assertEqual(first_hashes, second_hashes)
        print("AC10_ASSET_SHA256=" + json.dumps(first_hashes, sort_keys=True))
        self.assertEqual(first_proof["manifest_sha256"], second_proof["manifest_sha256"])
        metadata = None
        for path in first:
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(archive.namelist(), sorted(archive.namelist()))
                current = [(entry.date_time, entry.create_system, entry.external_attr,
                            entry.compress_type, entry.extra, entry.comment) for entry in archive.infolist()]
                self.assertTrue(current)
                self.assertTrue(all(item[3] == zipfile.ZIP_STORED for item in current))
                expected_modes = [entry.external_attr >> 16 for entry in archive.infolist()]
                self.assertTrue(all(mode in {0o100644, 0o100755} for mode in expected_modes))
                self.assertTrue(all(item[1] == 3 for item in current))
                self.assertIn(0o100644, expected_modes)
                self.assertTrue(all(item[4:] == (b"", b"") for item in current))
                if metadata is None:
                    metadata = current[0][0]
                self.assertTrue(all(item[0] == metadata for item in current))
                if path.name.startswith("agentic-workflow-template-v"):
                    raw_modes = {entry.path: int(entry.mode, 8)
                                 for entry in publisher._tree_entries(self.repository, self.commit)}
                    prefix = archive.infolist()[0].filename.split("/", 1)[0] + "/"
                    observed = {entry.filename.removeprefix(prefix): entry.external_attr >> 16
                                for entry in archive.infolist()}
                    self.assertEqual(observed, {name: raw_modes[name] for name in observed})
                    self.assertEqual(observed["LICENSE"], 0o100755)
                    self.assertEqual(observed["scripts/build_release.py"], 0o100644)
                if path.name.startswith("AWF-v"):
                    launcher = next(entry for entry in archive.infolist()
                                    if entry.filename.endswith("/install_awf.py"))
                    self.assertTrue(archive.read(launcher).startswith(b"#!"))
                    self.assertEqual(launcher.external_attr >> 16, 0o100644)

    def test_dry_run_records_hashes_and_makes_no_remote_change(self):
        result = publisher.publish(self.repository, self.commit, self.base / "dry-run-output",
                                   self.windows_check, self.windows_pin, dry_run=True,
                                   validation_runner=self.fake_validation,
                                   scan_command_runner=self.fake_scan_command)
        self.assertEqual("DRY_RUN", result["status"])
        for name, digest in result["record"]["assets"].items():
            self.assertIn(name, result["tag_message"])
            self.assertIn(digest, result["tag_message"])
            self.assertIn(digest, result["release_body"])
        self.assertFalse(result["remote_changes"])
        scan = result["publication_scan"]
        self.assertEqual({"status": "PASS", "base_sha": self.commit,
                          "head_sha": self.commit,
                          "sha256": result["record"]["publication_scan"]["sha256"]}, scan)
        self.assertEqual(scan, result["record"]["publication_scan"])
        report_path = self.base / "dry-run-output" / "publication-scan.json"
        self.assertEqual(scan["sha256"], hashlib.sha256(report_path.read_bytes()).hexdigest())
        self.assertIn(scan["sha256"], result["tag_message"])
        self.assertIn(scan["sha256"], result["release_body"])
        self.assertEqual("", command(["git", "tag", "--list", "v1.9.6"], self.repository))

    def test_blocked_publication_scan_stops_before_release_mutation(self):
        calls = []

        def blocked(command_line, *, cwd):
            calls.append(command_line)
            base = command_line[command_line.index("--base") + 1]
            head = command_line[command_line.index("--head") + 1]
            finding = {"commit": head, "path": "message", "line": 1, "source": "message",
                       "change": None, "detector_id": "builtin.synthetic",
                       "classification": "BLOCKING",
                       "redacted_excerpt": "sha256:" + "0" * 64}
            report = self.scan_report(base, head, status="BLOCKED", findings=[finding])
            return SimpleNamespace(returncode=2,
                                   stdout=(json.dumps(report) + "\n").encode("utf-8"), stderr=b"")

        with patch.object(publisher, "origin_repository") as origin, \
                self.assertRaisesRegex(publisher.ReleaseError,
                                            "publication scan BLOCKED.*1 blocking"):
            publisher.publish(self.repository, self.commit, self.base / "blocked-scan-output",
                              self.windows_check, self.windows_pin,
                              validation_runner=self.fake_validation,
                              scan_command_runner=blocked)
        self.assertEqual(1, len(calls))
        origin.assert_not_called()
        self.assertEqual("", command(["git", "tag", "--list", "v1.9.6"], self.repository))

    def test_publication_scan_error_stops_before_release_mutation(self):
        tags_before = command(["git", "tag", "--list", "v1.9.6"], self.repository)

        def failed(_command_line, *, cwd):
            return SimpleNamespace(returncode=1, stdout=b"", stderr=b"synthetic scan failure")

        with patch.object(publisher, "origin_repository") as origin, \
                self.assertRaisesRegex(publisher.ReleaseError,
                                            "publication scan command failed.*exit 1"):
            publisher.publish(self.repository, self.commit, self.base / "failed-scan-output",
                              self.windows_check, self.windows_pin,
                              validation_runner=self.fake_validation,
                              scan_command_runner=failed)
        origin.assert_not_called()
        self.assertEqual(tags_before,
                         command(["git", "tag", "--list", "v1.9.6"], self.repository))

    def test_tag_push_uses_only_the_explicit_gh_credential_helper(self):
        isolated = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        gh = "/tools/with spaces/gh"
        origin_url = "https://embedded-secret@github.com/jkinlay/awf-fixture.git"
        with patch.object(publisher, "isolated_git_env", return_value=isolated) as isolated_git_env, \
                patch.object(publisher, "_repository_http_extra_header_keys", return_value=[]), \
                patch.object(publisher, "run", return_value=SimpleNamespace(stdout="")) as run:
            publisher.push_release_tag(self.repository, "v1.9.4", gh=gh, origin_url=origin_url)

        isolated_git_env.assert_called_once_with()
        run.assert_called_once_with(
            ["git", *publisher.RAW_GIT_ARGUMENTS,
             "-c", "credential.helper=",
             "-c", "remote.origin.pushurl=",
             "-c", "remote.origin.pushurl=https://github.com/jkinlay/awf-fixture.git",
             "-c", "http.extraHeader=",
             "-c", "http.https://github.com/jkinlay/awf-fixture.git.extraHeader=",
             "-c", "credential.https://github.com/jkinlay/awf-fixture.git.helper=",
             "-c", ("credential.https://github.com/jkinlay/awf-fixture.git.helper="
                    f"!{publisher.shlex.quote(gh)} auth git-credential"),
             "push", "origin", "refs/tags/v1.9.4"],
            cwd=self.repository, env=isolated, text=True, input_data=None)
        self.assertNotIn("embedded-secret", repr(run.call_args))

    def test_non_push_git_commands_remain_isolated(self):
        isolated = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        with patch.object(publisher, "isolated_git_env", return_value=isolated), \
                patch.object(publisher, "_repository_http_extra_header_keys", return_value=[]), \
                patch.object(publisher, "run", return_value=SimpleNamespace(stdout="")) as run:
            publisher.git_run(self.repository, "status", "--porcelain=v1")
            publisher.push_release_tag(
                self.repository, "v1.9.4", gh="gh",
                origin_url="https://github.com/jkinlay/awf-fixture.git")

        status_call, push_call = run.call_args_list
        self.assertEqual(isolated, status_call.kwargs["env"])
        self.assertEqual(isolated, push_call.kwargs["env"])
        self.assertNotIn("credential.helper=", status_call.args[0])
        self.assertEqual(
            ["-c", "credential.helper=",
             "-c", "remote.origin.pushurl=",
             "-c", "remote.origin.pushurl=https://github.com/jkinlay/awf-fixture.git",
             "-c", "http.extraHeader=",
             "-c", "http.https://github.com/jkinlay/awf-fixture.git.extraHeader=",
             "-c", "credential.https://github.com/jkinlay/awf-fixture.git.helper=",
             "-c", ("credential.https://github.com/jkinlay/awf-fixture.git.helper="
                    "!gh auth git-credential")],
            push_call.args[0][4:18])

    def test_push_and_recovery_clear_path_specific_local_http_headers(self):
        scope = "https://github.com/jkinlay/awf-fixture.git"
        request_url = scope + "/info/refs"
        header_keys = [f"http.{request_url}.extraHeader"]
        for index, key in enumerate(header_keys):
            command(["git", "config", key, f"Authorization: Bearer LOCAL_SECRET_{index}"],
                    self.repository, self.git_env)
        self.addCleanup(
            lambda: [subprocess.run(["git", "config", "--unset-all", key], cwd=self.repository,
                                    env=self.git_env, capture_output=True) for key in header_keys])

        local_header_keys = publisher._repository_http_extra_header_keys(self.repository)
        push_arguments, _scope = publisher._push_credential_arguments(
            scope, "gh", local_header_keys=local_header_keys)

        def matching_header(arguments):
            result = subprocess.run(
                ["git", *publisher.RAW_GIT_ARGUMENTS, *arguments,
                 "config", "--get-urlmatch", "http.extraHeader", request_url],
                cwd=self.repository, env=publisher.isolated_git_env(), capture_output=True,
                text=True, timeout=300)
            self.assertIn(result.returncode, {0, 1}, result.stdout + result.stderr)
            return result.stdout.strip()

        self.assertEqual("", matching_header(push_arguments))

        real_git_run = publisher.git_run

        def fail_push(repository, *arguments, **kwargs):
            if "push" in arguments:
                raise publisher.ReleaseError("failed")
            return real_git_run(repository, *arguments, **kwargs)

        with patch.object(publisher, "git_run", side_effect=fail_push):
            with self.assertRaises(publisher.ReleaseError) as raised:
                publisher.push_release_tag(
                    self.repository, "v1.9.4", gh="gh", origin_url=scope)
        recovery = str(raised.exception).rsplit("\n", 1)[1]
        recovery_arguments = publisher.shlex.split(recovery)[1:]
        self.assertEqual(["push", "origin", "refs/tags/v1.9.4"], recovery_arguments[-3:])
        self.assertEqual("", matching_header(recovery_arguments[:-3]))

    def test_included_local_path_header_is_inventoried_and_cannot_reach_push(self):
        scope = "https://github.com/o/r.git"
        request_url = scope + "/info/refs"
        header_key = f"http.{request_url}.extraHeader"
        included_config = self.base / "included-local-headers.gitconfig"
        included_config.write_text(
            f"[http \"{request_url}\"]\n\textraHeader = Authorization: Bearer INCLUDED_SECRET\n",
            encoding="utf-8")
        command(["git", "config", "--local", "include.path", str(included_config)],
                self.repository, self.git_env)
        self.addCleanup(
            subprocess.run, ["git", "config", "--local", "--unset-all", "include.path"],
            cwd=self.repository, env=self.git_env, capture_output=True)

        local_header_keys = publisher._repository_http_extra_header_keys(self.repository)
        self.assertIn(header_key.casefold(), {key.casefold() for key in local_header_keys})
        real_run = publisher.run
        inspected_push = []

        def inspect_push(command_line, *, cwd, env=None, text=True, input_data=None,
                         failure_message=None):
            if command_line[0] == "git" and "push" in command_line:
                push_index = command_line.index("push")
                lookup = real_run(
                    command_line[:push_index]
                    + ["config", "--get-urlmatch", "http.extraHeader", request_url],
                    cwd=cwd, env=env, text=True)
                self.assertEqual("", lookup.stdout.strip())
                self.assertNotIn("INCLUDED_SECRET", lookup.stdout + lookup.stderr)
                inspected_push.append(command_line)
                return SimpleNamespace(stdout="")
            return real_run(command_line, cwd=cwd, env=env, text=text,
                            input_data=input_data, failure_message=failure_message)

        with patch.object(publisher, "run", side_effect=inspect_push):
            publisher.push_release_tag(
                self.repository, "v1.9.4", gh="gh", origin_url=scope)
        self.assertEqual(1, len(inspected_push))

    def test_rejected_local_header_is_checked_before_local_tag_creation(self):
        remote = "https://github.com/o/r.git"
        rejected_key = "http.https://user@github.com/o/r.git.extraHeader"
        subprocess.run(["git", "remote", "remove", "origin"], cwd=self.repository,
                       env=self.git_env, capture_output=True)
        subprocess.run(["git", "tag", "-d", "v1.9.6"], cwd=self.repository,
                       env=self.git_env, capture_output=True)
        command(["git", "remote", "add", "origin", remote], self.repository, self.git_env)
        command(["git", "config", "--local", rejected_key,
                 "Authorization: Bearer REJECTED_SECRET"], self.repository, self.git_env)
        self.addCleanup(subprocess.run, ["git", "config", "--local", "--unset-all", rejected_key],
                        cwd=self.repository, env=self.git_env, capture_output=True)
        self.addCleanup(subprocess.run, ["git", "remote", "remove", "origin"],
                        cwd=self.repository, env=self.git_env, capture_output=True)
        self.addCleanup(subprocess.run, ["git", "tag", "-d", "v1.9.6"],
                        cwd=self.repository, env=self.git_env, capture_output=True)

        with self.assertRaises(publisher.ReleaseError) as raised:
            publisher.publish(
                self.repository, self.commit, self.base / "rejected-header-preflight",
                self.windows_check, self.windows_pin,
                validation_runner=self.fake_validation, gh="gh",
                scan_command_runner=self.fake_scan_command)

        self.assertEqual("", command(["git", "tag", "--list", "v1.9.6"],
                                     self.repository, self.git_env))
        message = str(raised.exception)
        self.assertIn(rejected_key.casefold(), message.casefold())
        self.assertIn('scope="local"', message)
        self.assertIn("Remove every listed key", message)
        self.assertIn("retry the release", message)
        self.assertNotIn("REJECTED_SECRET", message)

    def _awf26_r5_001_isolated_repository(self, name):
        fixture = self.base / name
        home = fixture / "home"
        xdg = fixture / "xdg"
        repository = fixture / "repository"
        home.mkdir(parents=True)
        xdg.mkdir()
        global_config = fixture / "global.gitconfig"
        global_config.write_text("", encoding="utf-8")
        environment = {
            **os.environ,
            "HOME": str(home),
            "USERPROFILE": str(home),
            "XDG_CONFIG_HOME": str(xdg),
            "GIT_CONFIG_GLOBAL": str(global_config),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_SYSTEM": os.devnull,
        }
        command(["git", "clone", "--no-local", str(self.repository), str(repository)],
                self.base, environment)
        command(["git", "config", "user.name", "Synthetic Release Test"], repository, environment)
        command(["git", "config", "user.email", "release@example.invalid"], repository, environment)
        remote = "https://github.com/o/r.git"
        command(["git", "remote", "set-url", "origin", remote], repository, environment)
        push_environment = publisher.isolated_git_env(base=environment)
        push_environment.update({
            "HOME": str(home),
            "USERPROFILE": str(home),
            "XDG_CONFIG_HOME": str(xdg),
            "GIT_CONFIG_GLOBAL": str(global_config),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_SYSTEM": os.devnull,
        })
        return repository, remote, global_config, environment, push_environment

    def _awf26_r5_001_tag_rejection(self, repository, remote, push_environment):
        with patch.object(publisher, "isolated_git_env", return_value=push_environment):
            with self.assertRaises(publisher.ReleaseError) as raised:
                publisher._release_tag_push_plan(
                    repository, "v1.9.4", gh="gh", origin_url=remote)
                publisher.git_run(
                    repository, "-c", "tag.gpgSign=false", "tag", "-a", "v1.9.4",
                    self.commit, "-m", "Synthetic release tag")
        self.assertEqual("", command(["git", "tag", "--list", "v1.9.4"],
                                     repository, push_environment))
        message = str(raised.exception)
        self.assertIn("http.extraHeader", message)
        self.assertIn("remove", message.casefold())
        self.assertNotIn("WORKTREE_SECRET", message)
        self.assertNotIn("GLOBAL_SECRET", message)
        return message

    def test_AWF26_R5_001_worktree_extra_header_refuses_before_local_tag(self):
        repository, remote, _global_config, environment, push_environment = \
            self._awf26_r5_001_isolated_repository("awf26-r5-001-worktree")
        command(["git", "config", "extensions.worktreeConfig", "true"], repository, environment)
        command(["git", "config", "--worktree", f"http.{remote}.extraHeader",
                 "Authorization: Bearer WORKTREE_SECRET"], repository, environment)

        message = self._awf26_r5_001_tag_rejection(repository, remote, push_environment)
        self.assertIn("worktree", message.casefold())

    def test_AWF26_R5_001_global_extra_header_refuses_before_local_tag(self):
        repository, remote, global_config, environment, push_environment = \
            self._awf26_r5_001_isolated_repository("awf26-r5-001-global")
        command(["git", "config", "--file", str(global_config),
                 f"http.{remote}.extraHeader",
                 "Authorization: Bearer GLOBAL_SECRET"], repository, environment)

        message = self._awf26_r5_001_tag_rejection(repository, remote, push_environment)
        self.assertIn("global", message.casefold())

    def test_AWF26_R5_001_clean_push_environment_passes_preflight(self):
        repository, remote, _global_config, _environment, push_environment = \
            self._awf26_r5_001_isolated_repository("awf26-r5-001-clean")
        with patch.object(publisher, "isolated_git_env", return_value=push_environment):
            plan = publisher._release_tag_push_plan(
                repository, "v1.9.4", gh="gh", origin_url=remote)
        self.assertEqual(["push", "origin", "refs/tags/v1.9.4"],
                         publisher.shlex.split(plan.recovery)[-3:])
        self.assertEqual("", command(["git", "tag", "--list", "v1.9.4"],
                                     repository, push_environment))

    def _awf26_r6_001_refusal(self, repository, remote, push_environment):
        error = None
        with patch.object(publisher, "isolated_git_env", return_value=push_environment):
            try:
                publisher._release_tag_push_plan(
                    repository, "v1.9.4", gh="gh", origin_url=remote)
                publisher.git_run(
                    repository, "-c", "tag.gpgSign=false", "tag", "-a", "v1.9.4",
                    self.commit, "-m", "Synthetic release tag",
                    environment=push_environment)
            except publisher.ReleaseError as exc:
                error = exc
        self.assertEqual("", command(["git", "tag", "--list", "v1.9.4"],
                                     repository, push_environment))
        self.assertIsNotNone(error)
        message = str(error)
        self.assertIn("remove", message.casefold())
        self.assertIn("no release tag was created", message.casefold())
        return message

    def test_AWF26_R6_001_worktree_path_extra_header_is_refused_before_tag(self):
        repository, remote, _global_config, environment, push_environment = \
            self._awf26_r5_001_isolated_repository("awf26-r6-001-worktree")
        key = f"http.{remote}/info/refs.extraHeader"
        command(["git", "config", "extensions.worktreeConfig", "true"],
                repository, environment)
        command(["git", "config", "--worktree", key,
                 "Authorization: Bearer WORKTREE_R6_SECRET"], repository, environment)

        message = self._awf26_r6_001_refusal(repository, remote, push_environment)
        self.assertIn(key.casefold(), message.casefold())
        self.assertIn("worktree", message.casefold())
        self.assertIn("config.worktree", message.casefold())

    def test_AWF26_R6_001_unrelated_url_local_extra_header_is_refused_before_tag(self):
        repository, remote, _global_config, environment, push_environment = \
            self._awf26_r5_001_isolated_repository("awf26-r6-001-local-unrelated")
        key = "http.https://example.invalid/.extraHeader"
        command(["git", "config", "--local", key,
                 "Authorization: Bearer LOCAL_R6_SECRET"], repository, environment)

        message = self._awf26_r6_001_refusal(repository, remote, push_environment)
        self.assertIn(key.casefold(), message.casefold())
        self.assertIn("local", message.casefold())
        self.assertIn("config", message.casefold())

    def test_AWF26_R6_001_global_extra_header_is_refused_before_tag(self):
        repository, remote, global_config, environment, push_environment = \
            self._awf26_r5_001_isolated_repository("awf26-r6-001-global")
        key = "http.https://global.invalid/.extraHeader"
        command(["git", "config", "--file", str(global_config), key,
                 "Authorization: Bearer GLOBAL_R6_SECRET"], repository, environment)

        message = self._awf26_r6_001_refusal(repository, remote, push_environment)
        self.assertIn(key.casefold(), message.casefold())
        self.assertIn("global", message.casefold())
        self.assertIn(global_config.name.casefold(), message.casefold())

    def test_AWF26_R6_001_environment_extra_header_is_refused_before_tag(self):
        repository, remote, _global_config, _environment, push_environment = \
            self._awf26_r5_001_isolated_repository("awf26-r6-001-environment")
        key = "http.https://environment.invalid/.extraHeader"
        push_environment.update({
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": key,
            "GIT_CONFIG_VALUE_0": "Authorization: Bearer ENVIRONMENT_R6_SECRET",
        })

        message = self._awf26_r6_001_refusal(repository, remote, push_environment)
        self.assertIn(key.casefold(), message.casefold())
        self.assertIn("command", message.casefold())

    def test_AWF26_R6_001_clean_config_passes_blanket_preflight(self):
        repository, remote, _global_config, _environment, push_environment = \
            self._awf26_r5_001_isolated_repository("awf26-r6-001-clean")
        with patch.object(publisher, "isolated_git_env", return_value=push_environment):
            plan = publisher._release_tag_push_plan(
                repository, "v1.9.4", gh="gh", origin_url=remote)
        self.assertEqual(push_environment, plan.environment)
        self.assertEqual("", command(["git", "tag", "--list", "v1.9.4"],
                                     repository, push_environment))

    def test_AWF26_R6_001_error_never_contains_header_value(self):
        repository, remote, _global_config, environment, push_environment = \
            self._awf26_r5_001_isolated_repository("awf26-r6-001-value-redaction")
        key = "http.https://redaction.invalid/.extraHeader"
        secret = "Authorization: Bearer HEADER_VALUE_MUST_STAY_SECRET"
        command(["git", "config", "--local", key, secret], repository, environment)

        message = self._awf26_r6_001_refusal(repository, remote, push_environment)
        self.assertIn(key.casefold(), message.casefold())
        self.assertNotIn(secret, message)
        self.assertNotIn("HEADER_VALUE_MUST_STAY_SECRET", message)

    def test_tag_push_failure_explains_that_release_creation_does_not_follow(self):
        secret = "ghs_must_not_reach_release_output"
        with patch.object(publisher, "_repository_http_extra_header_keys", return_value=[]), \
                patch.object(publisher, "git_run",
                          side_effect=publisher.ReleaseError("push failed: " + secret)):
            with self.assertRaises(publisher.ReleaseError) as raised:
                publisher.push_release_tag(
                    self.repository, "v1.9.4", gh="gh",
                    origin_url="https://github.com/jkinlay/awf-fixture.git")
        message = str(raised.exception)
        self.assertEqual(
            "Release tag push failed for refs/tags/v1.9.4. The local annotated tag remains at "
            "refs/tags/v1.9.4; the remote tag status is unknown and no GitHub release was created. "
            "Run `gh auth status`; after fixing authentication, retry exactly:\n"
            "git -c credential.helper= "
            "-c remote.origin.pushurl= "
            "-c remote.origin.pushurl=https://github.com/jkinlay/awf-fixture.git "
            "-c http.extraHeader= "
            "-c http.https://github.com/jkinlay/awf-fixture.git.extraHeader= "
            "-c credential.https://github.com/jkinlay/awf-fixture.git.helper= "
            "-c 'credential.https://github.com/jkinlay/awf-fixture.git.helper="
            "!gh auth git-credential' "
            "push origin refs/tags/v1.9.4",
            message)
        self.assertNotIn(secret, message)

    def test_tag_push_timeout_uses_the_same_redacted_recovery_error(self):
        secret = "ghs_timeout_capture_must_not_reach_release_output"
        timeout = subprocess.TimeoutExpired(
            ["git", "push"], 3600, output="transport " + secret, stderr="credential " + secret)
        with patch.object(publisher, "_repository_http_extra_header_keys", return_value=[]), \
                patch.object(publisher, "git_run", side_effect=timeout):
            with self.assertRaises(publisher.ReleaseError) as raised:
                publisher.push_release_tag(
                    self.repository, "v1.9.4", gh="gh",
                    origin_url="https://github.com/jkinlay/awf-fixture.git")
        message = str(raised.exception)
        self.assertIn("local annotated tag remains at refs/tags/v1.9.4", message)
        self.assertIn("remote tag status is unknown", message)
        self.assertIn("no GitHub release was created", message)
        self.assertIn("http.https://github.com/jkinlay/awf-fixture.git.extraHeader=", message)
        self.assertIn("credential.https://github.com/jkinlay/awf-fixture.git.helper=", message)
        self.assertNotIn(secret, message)

    def test_awf26_failed_publish_scopes_helper_preserves_config_and_skips_release(self):
        remote = "https://embedded-secret@github.com/jkinlay/awf-fixture.git"
        safe_remote = "https://github.com/jkinlay/awf-fixture.git"
        subprocess.run(["git", "remote", "remove", "origin"], cwd=self.repository,
                       capture_output=True)
        command(["git", "remote", "add", "origin", remote], self.repository, self.git_env)
        repository_helper_log = self.base / "awf26-repository-helper-called.txt"
        repository_helper = self.make_fake_repository_helper(
            self.base / "awf26-repository-helper", repository_helper_log)
        scoped_keys = [f"credential.{remote}.helper", f"credential.{safe_remote}.helper"]
        for scoped_key in scoped_keys:
            command(["git", "config", scoped_key,
                     f"!{publisher.shlex.quote(str(repository_helper))}"], self.repository, self.git_env)
            self.addCleanup(subprocess.run, ["git", "config", "--unset-all", scoped_key],
                            cwd=self.repository, capture_output=True)
        request_url = safe_remote + "/info/refs"
        self.addCleanup(subprocess.run, ["git", "remote", "remove", "origin"],
                        cwd=self.repository, capture_output=True)
        self.addCleanup(subprocess.run, ["git", "tag", "-d", "v1.9.6"],
                        cwd=self.repository, capture_output=True)
        repository_config = self.repository / ".git/config"
        repository_config_before = repository_config.read_bytes()
        ambient_config = self.base / "awf26-ambient-global.gitconfig"
        ambient_config.write_text("[credential]\n\thelper = ambient-fixture\n", encoding="utf-8")
        ambient_config_before = ambient_config.read_bytes()
        fake_bin = self.base / "awf26-fake-gh"
        fake_bin.mkdir()
        fake_gh_store = self.base / "awf26-fake-gh-store"
        fake_gh_store.mkdir()
        fake_gh_log = self.base / "awf26-fake-gh.jsonl"
        fake_gh = str(self.make_fake_gh(fake_bin, fake_gh_store, fake_gh_log))
        helper_secret = "ghs_fake_helper_secret"
        transport_secret = "ghs_fake_push_secret"
        calls = []
        real_run = publisher.run

        def fake_git_and_gh(command_line, *, cwd, env=None, text=True, input_data=None,
                            failure_message=None):
            command_line = [str(item) for item in command_line]
            calls.append((command_line, dict(env) if env is not None else None))
            if command_line[0] == "git" and "push" in command_line:
                push_index = command_line.index("push")
                effective_remote = real_run(
                    command_line[:push_index] + ["remote", "get-url", "--push", "--all", "origin"],
                    cwd=cwd, env=env, text=True)
                self.assertEqual(safe_remote, effective_remote.stdout.strip())
                header_lookup = real_run(
                    command_line[:push_index]
                    + ["config", "--get-urlmatch", "http.extraHeader", request_url],
                    cwd=cwd, env=env, text=True)
                self.assertEqual("", header_lookup.stdout.strip())
                credential_lookup = command_line[:push_index] + ["credential", "fill"]
                lookup = real_run(
                    credential_lookup, cwd=cwd, env=env, text=True,
                    input_data="protocol=https\nhost=github.com\npath=jkinlay/awf-fixture.git\n\n")
                self.assertIn("username=awf-fake-gh", lookup.stdout)
                self.assertIn("password=" + helper_secret, lookup.stdout)
                raise publisher.ReleaseError(
                    "fatal: unable to access "
                    f"'https://x-access-token:{transport_secret}@github.com/jkinlay/awf-fixture.git/'")
            if command_line[0] == fake_gh:
                self.fail("gh release create must not run after a failed tag push")
            return real_run(command_line, cwd=cwd, env=env, text=text, input_data=input_data,
                            failure_message=failure_message)

        with patch.object(publisher, "run", side_effect=fake_git_and_gh), \
                patch.dict(os.environ, {
                    "GIT_CONFIG_GLOBAL": str(ambient_config),
                    "AWF_FAKE_GH_LOG": str(fake_gh_log),
                    "AWF_FAKE_GH_STORE": str(fake_gh_store),
                    "AWF_FAKE_GH_PASSWORD": helper_secret,
                }), \
                self.assertRaises(publisher.ReleaseError) as raised:
            publisher.publish(self.repository, self.commit, self.base / "awf26-failed-publish",
                              self.windows_check, self.windows_pin,
                              validation_runner=self.fake_validation, gh=fake_gh,
                              scan_command_runner=self.fake_scan_command)

        git_calls = [(line, env) for line, env in calls if line[0] == "git"]
        push_calls = [(line, env) for line, env in git_calls if "push" in line]
        self.assertEqual(1, len(push_calls))
        push, push_env = push_calls[0]
        helper_key = "credential.https://github.com/jkinlay/awf-fixture.git.helper"
        header_key = "http.https://github.com/jkinlay/awf-fixture.git.extraHeader"
        helper = f"{helper_key}=!{publisher.shlex.quote(fake_gh)} auth git-credential"
        push_index = push.index("push")
        self.assertEqual(
            ["-c", "credential.helper=", "-c", "remote.origin.pushurl=",
             "-c", f"remote.origin.pushurl={safe_remote}",
             "-c", "http.extraHeader=",
             "-c", f"{header_key}=",
             "-c", f"{helper_key}=", "-c", helper],
            push[push_index - 14:push_index])
        tag_oid = command(["git", "rev-parse", "refs/tags/v1.9.6"], self.repository, self.git_env)
        self.assertEqual(["push", "origin", tag_oid + ":refs/tags/v1.9.6"], push[push_index:])
        for line, env in git_calls:
            with self.subTest(command=line):
                self.assertEqual(os.devnull, env["GIT_CONFIG_GLOBAL"])
                self.assertEqual("1", env["GIT_CONFIG_NOSYSTEM"])
                self.assertEqual("0", env["GIT_TERMINAL_PROMPT"])
                if line is not push:
                    self.assertFalse(any("credential.helper" in argument for argument in line))
        self.assertEqual(repository_config_before, repository_config.read_bytes())
        self.assertEqual(ambient_config_before, ambient_config.read_bytes())
        self.assertEqual("v1.9.6", command(["git", "tag", "--list", "v1.9.6"], self.repository))
        message = str(raised.exception)
        self.assertIn("local annotated tag remains at refs/tags/v1.9.6", message)
        self.assertIn("no GitHub release was created", message)
        self.assertIn(
            "git -c credential.helper= "
            "-c remote.origin.pushurl= "
            "-c remote.origin.pushurl=https://github.com/jkinlay/awf-fixture.git "
            "-c http.extraHeader= "
            "-c http.https://github.com/jkinlay/awf-fixture.git.extraHeader= "
            "-c credential.https://github.com/jkinlay/awf-fixture.git.helper= "
            "-c 'credential.https://github.com/jkinlay/awf-fixture.git.helper="
            "!gh auth git-credential' "
            f"push origin {tag_oid}:refs/tags/v1.9.6", message)
        self.assertNotIn(helper_secret, message)
        self.assertNotIn(transport_secret, message)
        self.assertNotIn("embedded-secret", message)
        self.assertNotIn("x-access-token", message)
        self.assertFalse(repository_helper_log.exists())
        credential_calls = [json.loads(line) for line in fake_gh_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([["auth", "git-credential", "get"]], credential_calls)
        self.assertFalse([line for line, _env in calls if line[0] == fake_gh])

    def worktree_paths(self):
        listing = command(["git", "worktree", "list", "--porcelain"], self.repository, self.git_env)
        return [line[len("worktree "):] for line in listing.splitlines() if line.startswith("worktree ")]

    def test_validation_runs_real_git_dependent_tests_in_a_removed_checkout_of_the_commit(self):
        # Regression: validation ran in the Git-less projection, so self-test
        # cases needing HEAD, attributes or ls-tree failed with "not a git
        # repository".  Run real cases of that kind through publish's own path.
        before = self.worktree_paths()
        seen = {}

        def real_git_validation(source, output, env):
            seen["source"] = Path(source)
            seen["head"] = command(["git", "rev-parse", "HEAD"], source)
            seen["status"] = command(["git", "status", "--porcelain", "--untracked-files=all"], source)
            result = subprocess.run(
                [sys.executable, "-B", "-m", "unittest",
                 "test_upgrade_matrix.UpgradeMatrixTests.test_fixture_blobs_are_stored_byte_exactly_by_git",
                 "test_publication.PublicationScanTests.test_alias_renderer_and_shipped_ignore_rule"],
                cwd=Path(source) / ".agentic/tests", env=env, capture_output=True, text=True, timeout=600)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn("Ran 2 tests", result.stderr)
            return self.fake_validation(source, output, env)

        result = publisher.publish(self.repository, self.commit, self.base / "git-validation-output",
                                   self.windows_check, self.windows_pin, dry_run=True,
                                   validation_runner=real_git_validation,
                                   scan_command_runner=self.fake_scan_command)
        self.assertEqual("DRY_RUN", result["status"])
        self.assertEqual(self.commit, seen["head"])
        self.assertEqual("", seen["status"])
        self.assertFalse(seen["source"].exists())
        self.assertEqual(before, self.worktree_paths())

        def failing_validation(source, output, env):
            seen["failed_source"] = Path(source)
            raise publisher.ReleaseError("synthetic validation failure")

        with self.assertRaisesRegex(publisher.ReleaseError, "synthetic validation failure"):
            publisher.publish(self.repository, self.commit, self.base / "git-validation-failure-output",
                              self.windows_check, self.windows_pin, dry_run=True,
                              validation_runner=failing_validation,
                              scan_command_runner=self.fake_scan_command)
        self.assertFalse(seen["failed_source"].exists())
        self.assertEqual(before, self.worktree_paths())

    def test_validation_checkout_preserves_local_and_global_autocrlf(self):
        home = self.base / "autocrlf-home"
        home.mkdir(exist_ok=True)
        global_config = home / "global.gitconfig"
        global_config.write_text("[core]\n\tautocrlf = true\n", encoding="utf-8", newline="\n")
        global_before = global_config.read_bytes()
        try:
            for value in ("false", "input"):
                with self.subTest(value=value):
                    command(["git", "config", "--local", "core.autocrlf", value],
                            self.repository, self.git_env)
                    destination = self.base / f"autocrlf-{value}-validation"
                    with patch.dict(os.environ, {"HOME": str(home),
                                                 "GIT_CONFIG_GLOBAL": str(global_config)}):
                        with publisher.validation_checkout(self.repository, self.commit, destination):
                            self.assertEqual(self.commit, command(["git", "rev-parse", "HEAD"], destination,
                                                                  self.git_env))
                            expected = publisher.git_run(
                                self.repository, "show", f"{self.commit}:MANIFEST.json", text=False).stdout
                            self.assertEqual(expected, (destination / "MANIFEST.json").read_bytes())
                    self.assertFalse(destination.exists())
                    self.assertEqual(value, command(["git", "config", "--local", "--get",
                                                     "core.autocrlf"], self.repository, self.git_env))
                    self.assertEqual(global_before, global_config.read_bytes())
        finally:
            command(["git", "config", "--local", "core.autocrlf", "false"],
                    self.repository, self.git_env)

    def test_k6_reports_untracked_tracked_and_version_disagreement_together(self):
        readme = self.repository / "README.md"
        original = readme.read_bytes()
        untracked = self.repository / "synthetic-untracked.txt"
        try:
            readme.write_text(readme.read_text(encoding="utf-8").replace("Release 1.9.6", "Release 9.9.9", 1), encoding="utf-8")
            untracked.write_text("fixture", encoding="utf-8")
            report = publisher.source_report(self.repository, self.commit)
            joined = "\n".join(report["problems"])
            self.assertIn("tracked modification", joined)
            self.assertIn("untracked file", joined)
            self.assertIn("version disagreement", joined)
        finally:
            readme.write_bytes(original)
            untracked.unlink()

    def test_k6_reports_every_stale_generated_file(self):
        source = self.base / "stale-generated-source"
        publisher.materialize_commit(self.repository, self.commit, source)
        schema = source / ".agentic/schemas/run-disposition-request.schema.json"
        example = source / ".agentic/examples/project-status.json"
        schema.write_text("{}\n", encoding="utf-8")
        example.write_text("{}\n", encoding="utf-8")
        problems = publisher.generated_file_problems(source)
        self.assertIn("stale generated file: .agentic/schemas/run-disposition-request.schema.json", problems)
        self.assertIn("stale generated file: .agentic/examples/project-status.json", problems)

    def test_g001_replacement_objects_cannot_substitute_release_bytes_or_identity(self):
        repository = self.base / "replacement-object-source"
        repository.mkdir()
        command(["git", "init", "-b", "main"], repository, self.git_env)
        command(["git", "config", "user.name", "Original Publisher"], repository, self.git_env)
        command(["git", "config", "user.email", "original@example.invalid"], repository, self.git_env)
        command(["git", "config", "core.autocrlf", "false"], repository, self.git_env)
        released = repository / "released.txt"
        released.write_bytes(b"reviewed release bytes\n")
        command(["git", "add", "released.txt"], repository, self.git_env)
        command(["git", "-c", "commit.gpgsign=false", "commit", "-m", "Reviewed release identity"],
                repository, self.git_env)
        reviewed = command(["git", "rev-parse", "HEAD"], repository, self.git_env)

        command(["git", "config", "user.name", "Replacement Publisher"], repository, self.git_env)
        command(["git", "config", "user.email", "replacement@example.invalid"], repository, self.git_env)
        released.write_bytes(b"substituted release bytes\n")
        command(["git", "add", "released.txt"], repository, self.git_env)
        command(["git", "-c", "commit.gpgsign=false", "commit", "-m", "Replacement release identity"],
                repository, self.git_env)
        replacement = command(["git", "rev-parse", "HEAD"], repository, self.git_env)
        command(["git", "replace", reviewed, replacement], repository, self.git_env)
        command(["git", "update-ref", "refs/heads/main", reviewed], repository, self.git_env)

        self.assertEqual("Replacement release identity",
                         command(["git", "show", "-s", "--format=%s", reviewed], repository, self.git_env))
        self.assertEqual("substituted release bytes",
                         command(["git", "show", f"{reviewed}:released.txt"], repository, self.git_env))
        identity = publisher.git(
            repository, "show", "-s", "--format=%H%x00%an%x00%ae%x00%s", reviewed).strip().split("\0")
        self.assertEqual([reviewed, "Original Publisher", "original@example.invalid",
                          "Reviewed release identity"], identity)
        materialized = self.base / "replacement-object-materialized"
        publisher.materialize_commit(repository, reviewed, materialized)
        self.assertEqual(b"reviewed release bytes\n", (materialized / "released.txt").read_bytes())

    def test_g001_inherited_git_redirection_cannot_substitute_repository(self):
        decoy = self.base / "git-env-decoy"
        decoy.mkdir()
        command(["git", "init", "-b", "main"], decoy, self.git_env)
        command(["git", "config", "user.name", "Decoy"], decoy, self.git_env)
        command(["git", "config", "user.email", "decoy@example.invalid"], decoy, self.git_env)
        (decoy / "decoy.txt").write_text("decoy\n", encoding="utf-8")
        command(["git", "add", "."], decoy, self.git_env)
        command(["git", "-c", "commit.gpgsign=false", "commit", "-m", "decoy"], decoy, self.git_env)
        inherited = {
            "GIT_DIR": str(decoy / ".git"), "git_work_tree": str(decoy),
            "GIT_OBJECT_DIRECTORY": str(decoy / ".git/objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(decoy / ".git/objects"),
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.useReplaceRefs",
            "GIT_CONFIG_VALUE_0": "true",
        }
        with patch.dict(os.environ, inherited, clear=False):
            self.assertEqual(self.commit, publisher.git(self.repository, "rev-parse", "HEAD").strip())
            self.assertIn("VERSION", {entry.path for entry in publisher._tree_entries(self.repository, self.commit)})

    def test_b001_raced_directory_alias_and_hardlink_fail_before_escape_or_overwrite(self):
        entries = publisher._tree_entries(self.repository, self.commit)
        alias_entry = next(entry for entry in entries if "/" in entry.path)
        top = alias_entry.path.split("/", 1)[0]
        alias_entries = [entry for entry in entries if entry.path == alias_entry.path]
        alias_blobs = publisher._tree_blobs(self.repository, alias_entries)
        destination = self.base / "raced-alias-materialized"
        escape = self.base / "raced-alias-escape"
        escape.mkdir()

        def alias_hook(kind, root, relative):
            if kind != "directory" or relative != top:
                return
            alias = root / top
            if os.name == "nt":
                result = subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(escape)],
                                        capture_output=True, text=True, timeout=30)
                if result.returncode:
                    raise OSError("exclusive root prevented raced junction creation")
            else:
                os.symlink(escape, alias, target_is_directory=True)

        with patch.object(publisher.safe_materialize, "RACE_HOOK", alias_hook):
            with self.assertRaises(OSError):
                publisher.safe_materialize.materialize(destination, alias_entries, alias_blobs)
        self.assertEqual([], list(escape.iterdir()))

        victim = self.base / "hardlink-victim.txt"
        original = b"victim must not change\n"
        victim.write_bytes(original)
        flat = next(entry for entry in entries if "/" not in entry.path)
        flat_entries = [flat]
        flat_blobs = publisher._tree_blobs(self.repository, flat_entries)
        destination = self.base / "raced-hardlink-materialized"

        def hardlink_hook(kind, root, relative):
            if kind == "file" and relative == flat.path:
                os.link(victim, root / relative)

        with patch.object(publisher.safe_materialize, "RACE_HOOK", hardlink_hook):
            with self.assertRaises(OSError):
                publisher.safe_materialize.materialize(destination, flat_entries, flat_blobs)
        self.assertEqual(original, victim.read_bytes())

    def test_b001_materialize_commit_preserves_concurrent_destination_winner(self):
        destination = self.base / "concurrent-winner-materialized"
        sentinel = destination / "owner-data.txt"
        original_tree_entries = publisher._tree_entries

        def concurrent_winner(repository, commit):
            destination.mkdir()
            sentinel.write_bytes(b"created by the concurrent winner\n")
            return original_tree_entries(repository, commit)

        with patch.object(publisher, "_tree_entries", side_effect=concurrent_winner):
            with self.assertRaises(publisher.ReleaseError):
                publisher.materialize_commit(self.repository, self.commit, destination)

        self.assertEqual(b"created by the concurrent winner\n", sentinel.read_bytes())

    def test_b001_materialization_ignores_export_attributes_and_verifies_raw_tree(self):
        repository = self.base / "raw-tree-source"
        repository.mkdir()
        command(["git", "init", "-b", "main"], repository, self.git_env)
        command(["git", "config", "user.name", "Raw Tree Publisher"], repository, self.git_env)
        command(["git", "config", "user.email", "raw-tree@example.invalid"], repository, self.git_env)
        (repository / ".gitattributes").write_text("omitted.txt export-ignore\n", encoding="utf-8")
        (repository / "omitted.txt").write_bytes(b"must remain in the tagged tree projection\n")
        (repository / "ordinary.txt").write_bytes(b"ordinary\n")
        (repository / "run.sh").write_bytes(b"#!/bin/sh\nexit 0\n")
        command(["git", "add", "."], repository, self.git_env)
        command(["git", "update-index", "--chmod=+x", "run.sh"], repository, self.git_env)
        command(["git", "-c", "commit.gpgsign=false", "commit", "-m", "Raw release tree"],
                repository, self.git_env)
        commit = command(["git", "rev-parse", "HEAD"], repository, self.git_env)
        entries = publisher._tree_entries(repository, commit)
        blobs = publisher._tree_blobs(repository, entries)
        source = self.base / "raw-tree-materialized"
        publisher.materialize_commit(repository, commit, source)
        self.assertEqual({".gitattributes", "omitted.txt", "ordinary.txt", "run.sh"},
                         {path.relative_to(source).as_posix() for path in source.rglob("*") if path.is_file()})
        self.assertEqual("100755", next(entry.mode for entry in entries if entry.path == "run.sh"))
        self.assertEqual(b"must remain in the tagged tree projection\n", (source / "omitted.txt").read_bytes())

        (source / "extra.txt").write_bytes(b"extra\n")
        with self.assertRaisesRegex(publisher.ReleaseError, "inventory"):
            publisher._verify_materialized_tree(source, entries, blobs)
        (source / "extra.txt").unlink()
        original = (source / "ordinary.txt").read_bytes()
        (source / "ordinary.txt").write_bytes(b"changed\n")
        with self.assertRaisesRegex(publisher.ReleaseError, "bytes"):
            publisher._verify_materialized_tree(source, entries, blobs)
        (source / "ordinary.txt").write_bytes(original)
        if os.name != "nt":
            (source / "run.sh").chmod(0o644)
            with self.assertRaisesRegex(publisher.ReleaseError, "mode"):
                publisher._verify_materialized_tree(source, entries, blobs)

    def test_b001_unsafe_modes_and_aliases_fail_before_materialization(self):
        oid = "a" * 40
        cases = {
            "symlink": (f"120000 blob {oid}\tlink\0".encode(), "non-regular"),
            "case files": ((f"100644 blob {oid}\tName.txt\0"
                            f"100644 blob {oid}\tname.txt\0").encode(), "case-folding"),
            "case directories": ((f"100644 blob {oid}\tFoo/a.txt\0"
                                  f"100644 blob {oid}\tfoo/b.txt\0").encode(), "case-folding"),
            "reserved": (f"100644 blob {oid}\tdir/CON.txt\0".encode(), "nonportable"),
            "trailing dot": (f"100644 blob {oid}\talias.\0".encode(), "nonportable"),
        }
        for label, (tree, message) in cases.items():
            destination = self.base / ("unsafe-" + label.replace(" ", "-"))
            def fake_git_run(_repository, *arguments, **_kwargs):
                if arguments[0] == "rev-parse":
                    return SimpleNamespace(stdout=oid + "\n")
                self.assertEqual(arguments[0], "ls-tree")
                return SimpleNamespace(stdout=tree)
            with self.subTest(label=label), patch.object(publisher, "git_run", side_effect=fake_git_run):
                with self.assertRaisesRegex(publisher.ReleaseError, message):
                    publisher.materialize_commit(self.repository, self.commit, destination)
                self.assertFalse(destination.exists())

    def make_fake_gh(self, directory, storage, log):
        script = directory / "fake_gh.py"
        script.write_text("""import json, os, pathlib, shutil, sys
args=sys.argv[1:]
with pathlib.Path(os.environ['AWF_FAKE_GH_LOG']).open('a', encoding='utf-8') as out:
    out.write(json.dumps(args)+'\\n')
store=pathlib.Path(os.environ['AWF_FAKE_GH_STORE'])
store.mkdir(exist_ok=True)
if args[:2] == ['release','create']:
    notes=args[args.index('--notes-file')+1]
    (store/'release-body.txt').write_bytes(sys.stdin.buffer.read() if notes == '-' else pathlib.Path(notes).read_bytes())
    for value in args[3:]:
        path=pathlib.Path(value)
        if path.suffix == '.zip' and path.is_file(): shutil.copyfile(path, store/path.name)
elif args[:2] == ['release','download']:
    target=pathlib.Path(args[args.index('--dir')+1]); target.mkdir(exist_ok=True)
    for path in store.glob('*.zip'): shutil.copyfile(path, target/path.name)
elif args[:2] == ['auth','git-credential'] and args[2:] == ['get']:
    sys.stdin.read()
    print('username=awf-fake-gh')
    print('password='+os.environ['AWF_FAKE_GH_PASSWORD'])
else: raise SystemExit(2)
""", encoding="utf-8")
        if os.name == "nt":
            executable = directory / "gh.cmd"
            executable.write_text('@"' + sys.executable + '" "%~dp0fake_gh.py" %*\n', encoding="utf-8")
        else:
            executable = directory / "gh"
            executable.write_text("#!/bin/sh\nexec \"" + sys.executable + "\" \"$(dirname \"$0\")/fake_gh.py\" \"$@\"\n", encoding="utf-8")
            executable.chmod(0o755)
        return executable

    def make_fake_repository_helper(self, directory, log):
        directory.mkdir()
        script = directory / "repository_helper.py"
        script.write_text("""import pathlib, sys
pathlib.Path(sys.argv[1]).write_text('repository helper was invoked\\n', encoding='utf-8')
sys.stdin.read()
print('username=repository-helper')
print('password=repository-secret')
""", encoding="utf-8")
        if os.name == "nt":
            executable = directory / "repository-helper.cmd"
            executable.write_text(
                '@"' + sys.executable + '" "%~dp0repository_helper.py" "' + str(log) + '" %*\n',
                encoding="utf-8")
        else:
            executable = directory / "repository-helper"
            executable.write_text(
                "#!/bin/sh\nexec " + publisher.shlex.quote(sys.executable) + " "
                + publisher.shlex.quote(str(script)) + " " + publisher.shlex.quote(str(log)) + " \"$@\"\n",
                encoding="utf-8")
            executable.chmod(0o755)
        return executable

    def test_local_bare_remote_fake_gh_and_verify_changed_byte(self):
        bare = self.base / "remote.git"
        command(["git", "init", "--bare", str(bare)], self.base)
        command(["git", "remote", "add", "origin", str(bare)], self.repository)
        command(["git", "push", "-u", "origin", "main"], self.repository)
        # A local bare origin has no HOST/OWNER/REPO; stand in for the resolver so
        # the fake gh can assert the value is always passed (resolver tested below).
        resolver = patch.object(publisher, "origin_repository", return_value="github.com/jkinlay/awf-fixture")
        push_url = patch.object(publisher, "origin_push_url", return_value=str(bare))
        parser = patch.object(
            publisher, "_parse_repository_url", return_value="github.com/jkinlay/awf-fixture")
        resolver.start(); self.addCleanup(resolver.stop)
        push_url.start(); self.addCleanup(push_url.stop)
        parser.start(); self.addCleanup(parser.stop)
        fake_bin = self.base / "fake-bin"; fake_bin.mkdir()
        store = self.base / "fake-release"; store.mkdir()
        log = self.base / "fake-gh.jsonl"
        executable = self.make_fake_gh(fake_bin, store, log)
        env = os.environ.copy()
        env.update(PATH=str(fake_bin) + os.pathsep + env.get("PATH", ""),
                   AWF_FAKE_GH_LOG=str(log), AWF_FAKE_GH_STORE=str(store),
                   GH_REPO="attacker/elsewhere")
        old = os.environ.copy()
        os.environ.update(env)
        try:
            result = publisher.publish(self.repository, self.commit, self.base / "published-output",
                                       self.windows_check, self.windows_pin,
                                       validation_runner=self.fake_validation, gh=str(executable),
                                       scan_command_runner=self.fake_scan_command)
            self.assertEqual("DRAFT_CREATED", result["status"])
            stored = publisher.git_run(self.repository, "cat-file", "tag", "v1.9.6", text=False).stdout
            header, _separator, message = stored.partition(b"\n\n")
            self.assertEqual(result["tag_message"].encode("utf-8"), message)
            self.assertIn(b"object " + self.commit.encode("ascii"), header.splitlines())
            self.assertEqual(result["release_body"].encode("utf-8"), (store / "release-body.txt").read_bytes())
            verified = publisher.verify_tag(self.repository, "v1.9.6", self.base / "verify-output",
                                            gh=str(executable))
            self.assertEqual("PASS", verified["status"])
            extra = store / "unexpected-extra.zip"
            extra.write_bytes(b"unrecorded release asset")
            with self.assertRaisesRegex(publisher.ReleaseError, "published release assets differ"):
                publisher.verify_tag(self.repository, "v1.9.6", self.base / "verify-extra-output",
                                     gh=str(executable))
            extra.unlink()
            changed = next(store.glob("*.zip"))
            changed.write_bytes(changed.read_bytes() + b"changed")
            with self.assertRaisesRegex(publisher.ReleaseError, "published release assets differ"):
                publisher.verify_tag(self.repository, "v1.9.6", self.base / "verify-fail-output",
                                     gh=str(executable))
        finally:
            os.environ.clear(); os.environ.update(old)
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(call[:2] == ["release", "create"] and "--draft" in call for call in calls))
        self.assertTrue(any(call[:2] == ["release", "download"] for call in calls))
        # Ambient GH_REPO must never choose the release repository.
        for call in calls:
            self.assertIn("--repo", call)
            self.assertEqual("github.com/jkinlay/awf-fixture", call[call.index("--repo") + 1])

    def test_origin_repository_binds_gh_to_the_tagged_origin(self):
        def configure(fetch, *pushes):
            subprocess.run(["git", "remote", "remove", "origin"], cwd=self.repository, capture_output=True)
            command(["git", "remote", "add", "origin", fetch], self.repository)
            for index, url in enumerate(pushes):
                command(["git", "remote", "set-url", "--push"] + (["--add"] if index else []) + ["origin", url],
                        self.repository)
        cases = {
            "https://github.com/jkinlay/agentic-workflow-framework.git": "github.com/jkinlay/agentic-workflow-framework",
            "https://token@github.com/jkinlay/agentic-workflow-framework": "github.com/jkinlay/agentic-workflow-framework",
            "git@github.com:jkinlay/agentic-workflow-framework.git": "github.com/jkinlay/agentic-workflow-framework",
            "ssh://git@ghe.example.com:2222/team/awf.git": "ghe.example.com/team/awf",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                configure(url)
                self.assertEqual(expected, publisher.origin_repository(self.repository))
        same = "https://github.com/jkinlay/agentic-workflow-framework.git"
        configure(same, "git@github.com:jkinlay/agentic-workflow-framework.git")
        self.assertEqual("github.com/jkinlay/agentic-workflow-framework", publisher.origin_repository(self.repository))
        rejected = {
            "not a recognised": (str(self.base / "remote.git"),),
            "different repositories": (same, "https://github.com/attacker/elsewhere.git"),
            "exactly one": (same, same, "https://github.com/attacker/elsewhere.git"),
        }
        for message, urls in rejected.items():
            with self.subTest(message=message):
                configure(*urls)
                with self.assertRaisesRegex(publisher.ReleaseError, message):
                    publisher.origin_repository(self.repository)
        for url in ("file:///tmp/remote.git", "https://github.com/onlyowner"):
            with self.subTest(url=url):
                configure(url)
                with self.assertRaisesRegex(publisher.ReleaseError, "not a recognised"):
                    publisher.origin_repository(self.repository)

    def test_rejected_origin_fails_before_creating_a_tag(self):
        fake_bin = self.base / "fake-bin-reject"; fake_bin.mkdir()
        store = self.base / "fake-release-reject"; store.mkdir()
        log = self.base / "fake-gh-reject.jsonl"
        executable = self.make_fake_gh(fake_bin, store, log)
        same = "https://github.com/jkinlay/agentic-workflow-framework.git"
        def tag_list():
            return subprocess.run(["git", "for-each-ref", "refs/tags", "--format=%(refname) %(objectname)"],
                                  cwd=self.repository, capture_output=True, text=True, check=True).stdout
        before = tag_list()
        for message, pushes in {"different repositories": ("https://github.com/attacker/elsewhere.git",),
                                "exactly one": (same, "https://github.com/attacker/elsewhere.git")}.items():
            with self.subTest(message=message):
                subprocess.run(["git", "remote", "remove", "origin"], cwd=self.repository, capture_output=True)
                command(["git", "remote", "add", "origin", same], self.repository)
                for index, url in enumerate(pushes):
                    command(["git", "remote", "set-url", "--push"] + (["--add"] if index else []) + ["origin", url],
                            self.repository)
                with self.assertRaisesRegex(publisher.ReleaseError, message):
                    publisher.publish(self.repository, self.commit, self.base / f"reject-{len(pushes)}",
                                      self.windows_check, self.windows_pin,
                                      validation_runner=self.fake_validation, gh=str(executable),
                                      scan_command_runner=self.fake_scan_command)
                self.assertEqual(before, tag_list())
        self.assertFalse(log.exists() and log.read_text(encoding="utf-8").strip())


class ReleasePublicationGuidanceTests(unittest.TestCase):
    def test_installed_retry_uses_the_checked_object_refspec(self):
        text = (ROOT / ".agentic/docs/32-RELEASE-PUBLISHING.md").read_text(encoding="utf-8")
        self.assertIn("push origin <object-id>:refs/tags/vX.Y.Z", text)
        self.assertNotIn("push origin refs/tags/vX.Y.Z", text)

    def test_installed_guidance_covers_consumer_bytes_and_owner_recovery(self):
        text = (ROOT / ".agentic/docs/32-RELEASE-PUBLISHING.md").read_text(encoding="utf-8")
        for phrase in ("frozen tag and body", "stdin", "verified staging copies", "draft readback",
                       "local tag", "pushed tag", "partial draft", "delete", "inspect", "retry",
                       "POSIX", "Linux and Windows", "On macOS both fail closed at materialization", "same-user process", "DRAFT_CREATED", "unpublished"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)
        self.assertLessEqual(len(text.split()), 800)


class QualifiedTagReadbackTests(unittest.TestCase):
    def test_shadow_ref_cannot_substitute_a_different_tag_object(self):
        with tempfile.TemporaryDirectory(prefix="awf-tag-shadow-") as raw:
            repository = Path(raw)
            command(["git", "init", "--bare"], repository)

            def git_bytes(*args, data=None):
                return publisher.git_run(repository, *args, text=False, input_data=data).stdout

            tree = git_bytes("hash-object", "-w", "-t", "tree", "--stdin", data=b"").strip()
            commit = git_bytes("hash-object", "-w", "-t", "commit", "--stdin", data=(
                b"tree " + tree + b"\nauthor Synthetic <test@example.invalid> 1234567890 +0000\n"
                b"committer Synthetic <test@example.invalid> 1234567890 +0000\n\nfixture\n")).strip().decode()
            message = b"synthetic release message\n"
            objects = []
            for tagger in (b"AWF Release <release@awf.invalid>", b"Mallory <test@example.invalid>"):
                objects.append(git_bytes("mktag", data=(
                    b"object " + commit.encode() + b"\ntype commit\ntag v9.9.9\ntagger "
                    + tagger + b" 1234567890 +0000\n\n" + message)).strip().decode())
            own, shadow = objects
            git_bytes("update-ref", "refs/tags/v9.9.9", own)
            git_bytes("update-ref", "refs/v9.9.9", shadow)
            self.assertNotEqual(own, shadow)
            # Native Git proves the unqualified read selects Mallory's object.
            self.assertIn(b"tagger Mallory ", git_bytes("cat-file", "tag", "v9.9.9"))
            self.assertEqual(own, publisher.checked_tag_object(repository, "v9.9.9", commit, message))

    def test_scan_base_resolves_the_qualified_tag_ref(self):
        with patch.object(publisher, "git", side_effect=["v1.9.5\n", "a" * 40]) as git:
            self.assertEqual(("v1.9.5", "a" * 40),
                             publisher.publication_scan_base(ROOT, "b" * 40, "1.9.6"))
        self.assertEqual((ROOT, "rev-parse", "--verify", "refs/tags/v1.9.5^{commit}"),
                         git.call_args.args)

    def test_release_verification_resolves_the_qualified_tag_ref(self):
        with tempfile.TemporaryDirectory(prefix="awf-verify-tag-") as raw, \
                patch.object(publisher, "tag_record", return_value={"commit": "a" * 40}), \
                patch.object(publisher, "git", return_value="b" * 40) as git, \
                self.assertRaisesRegex(publisher.ReleaseError, "tag target differs"):
            repository = (Path(raw) / "repository").resolve()
            publisher.verify_tag(repository, "v1.9.6", Path(raw) / "output")
        self.assertEqual((repository, "rev-list", "-n", "1", "refs/tags/v1.9.6"),
                         git.call_args.args)


class PublicationBoundaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="awf-278-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repository = self.root / "repository"
        self.repository.mkdir()
        self.output = self.root / "output"
        self.commit = "a" * 40
        self.events = []
        self.scans = []
        self.validation = {"wall_seconds": 1.25}
        self.at_origin = lambda: None
        self.at_tag = lambda: None
        self.at_push = lambda: None
        self.before_tag_read = lambda: None
        self.before_body_read = lambda: None
        self.before_asset_read = lambda paths: None
        self.tag_object_edit = lambda raw: raw
        self.download_edit = lambda paths: None
        self.original_push = publisher.push_release_tag
        self.scan_edit = lambda report, path: None
        # The fake repository has empty history and the same deny mapping for
        # provider-file scans and the complete stored-tag scan.
        mapping = {"version": 1, "aliases": {}, "deny_literals": ["AWF278_" + "DENIED"]}
        for name, replacement in (
            ("_tree", lambda *a: {}),
            ("load_mapping", lambda *a: (mapping, None, None)),
        ):
            patcher = patch.object(publication, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.windows = self.root / "windows.json"
        self.windows.write_text(json.dumps({
            "format": "awf-clean-windows-portable-check-1", "status": "PASS", "version": "1.9.6",
            "source_commit": self.commit,
            "checks": {"portable_build": "PASS", "host_skill_install": "PASS", "host_skill_verify": "PASS"},
        }), encoding="utf-8")
        for name, replacement in (
            ("source_report", lambda *a: {"problems": [], "commit": self.commit}),
            ("materialize_commit", lambda *a, **k: ROOT),
            ("build_assets", self.build_assets),
            ("validation_checkout", lambda *a: nullcontext(ROOT)),
            ("publication_scan_base", lambda *a: ("v1.9.5", self.commit)),
            ("git", lambda *a: "1234567890\n"),
            ("git_run", self.fake_git_run),
            ("origin_repository", self.origin),
            ("origin_push_url", lambda *a: "https://example.invalid/owner/repository.git"),
            ("_release_tag_push_plan", lambda *a, **k: object()),
            ("push_release_tag", self.push),
            ("run", self.fake_gh),
        ):
            patcher = patch.object(publisher, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def build_assets(self, source, output, *args):
        output.mkdir()
        self.asset = output / "synthetic.zip"
        self.asset.write_bytes(b"synthetic release asset\n")
        return [self.asset], {"manifest_sha256": "b" * 64}

    def origin(self, *args):
        self.at_origin()
        return "example.invalid/owner/repository"

    def fake_git_run(self, repository, *args, **kwargs):
        if args[:2] == ("cat-file", "tag"):
            return SimpleNamespace(stdout=self.tag_object_edit(
                b"object " + self.commit.encode() + b"\ntype commit\ntag v1.9.6\n"
                b"tagger AWF Release <release@awf.invalid> 1234567890 +0000\n\n" + self.tag_bytes))
        self.assertIn("tag", args)
        self.events.append("local-tag")
        self.before_tag_read()
        argument = args[args.index("-F") + 1]
        self.tag_bytes = kwargs["input_data"] if argument == "-" else Path(argument).read_bytes()
        if argument == "-":
            self.assertFalse(kwargs["text"])
            self.assertIn("--cleanup=verbatim", args)
        self.at_tag()
        return SimpleNamespace(stdout="")

    def push(self, *args, **kwargs):
        self.events.append("tag-push")
        self.pushed_object = kwargs.get("object_id")
        self.at_push()

    def fake_gh(self, args, **kwargs):
        if args[:3] == ["fake-gh", "release", "download"]:
            self.events.append("asset-readback")
            target = Path(args[args.index("--dir") + 1])
            paths = []
            for path, raw in zip(self.upload_paths, self.upload_bytes):
                copy = target / path.name
                copy.write_bytes(raw)
                paths.append(copy)
            self.download_edit(paths)
            return SimpleNamespace(stdout="")
        self.assertEqual(["fake-gh", "release", "create"], args[:3])
        self.events.append("release-create")
        self.before_body_read()
        argument = args[args.index("--notes-file") + 1]
        self.body_bytes = kwargs["input_data"] if argument == "-" else Path(argument).read_bytes()
        if argument == "-":
            self.assertFalse(kwargs["text"])
        self.upload_paths = [Path(value) for value in args[4:args.index("--repo")]]
        self.before_asset_read(self.upload_paths)
        self.upload_bytes = [path.read_bytes() for path in self.upload_paths]
        return SimpleNamespace(stdout="")

    def scan(self, args, *, cwd):
        base = args[args.index("--base") + 1]
        head = args[args.index("--head") + 1]
        paths = [Path(args[args.index("--pr-body") + 1])] if "--pr-body" in args else []

        def fake_git(root, *arguments, **kwargs):
            self.assertIn(arguments[0], {"rev-parse", "merge-base", "rev-list", "ls-tree"})
            raw = (head + "\n").encode() if arguments[0] == "rev-parse" else b""
            return SimpleNamespace(stdout=raw, returncode=0)

        # Run the shipped provider-file reader and detectors; only Git history is fake.
        mapping = {"version": 1, "aliases": {}, "deny_literals": ["AWF278_" + "DENIED"]}
        with patch.object(publication, "_git", side_effect=fake_git), \
                patch.object(publication, "load_mapping", return_value=(mapping, None, None)):
            report = publication.scan_repository(cwd, base, head, pr_body_paths=paths)
        self.scans.append((paths[0].name if paths else "history", report))
        self.scan_edit(report, paths[0] if paths else None)
        return SimpleNamespace(returncode=0 if report["status"] == "PASS" else 2,
                               stdout=(json.dumps(report) + "\n").encode(), stderr=b"")

    def publish(self, *, dry_run=False):
        return publisher.publish(self.repository, self.commit, self.output, self.windows,
                                 publisher.sha256(self.windows), dry_run=dry_run,
                                 validation_runner=lambda *a: dict(self.validation),
                                 gh="fake-gh", scan_command_runner=self.scan)

    def text_file(self, name):
        paths = list(self.output.rglob(name))
        if paths:
            paths[0].write_bytes(paths[0].read_bytes() + b"altered after scanning\n")

    def test_validation_deny_literal_refused_before_any_mutation(self):
        self.validation["diagnostic"] = "AWF278_" + "DENIED"
        with self.assertRaisesRegex(publisher.ReleaseError, "publication scan BLOCKED"):
            self.publish()
        self.assertEqual([], self.events)

    def test_validation_private_path_refused_before_any_mutation(self):
        self.validation["diagnostic"] = "/" + "home/synthetic/private-result"
        with self.assertRaisesRegex(publisher.ReleaseError, "publication scan BLOCKED"):
            self.publish()
        self.assertEqual([], self.events)

    def test_release_body_is_scanned_even_when_tag_text_passes(self):
        with patch.object(publisher, "changelog_notes", return_value="AWF278_" + "DENIED"), \
                self.assertRaisesRegex(publisher.ReleaseError, "publication scan BLOCKED"):
            self.publish()
        self.assertEqual(["history", "tag-message.txt", "release-body.md"],
                         [name for name, _ in self.scans])
        self.assertEqual(["PASS", "PASS", "BLOCKED"], [report["status"] for _, report in self.scans])
        self.assertEqual([], self.events)

    def test_changed_text_after_scan_refused_before_any_mutation(self):
        for name in ("tag-message.txt", "release-body.md"):
            with self.subTest(name=name):
                self.output = self.root / name.replace(".", "-")
                self.at_origin = lambda: self.text_file(name)
                with self.assertRaisesRegex(publisher.ReleaseError, "changed|mismatch"):
                    self.publish()
                self.assertEqual([], self.events)

    def test_asset_replaced_after_record_hash_refused_before_any_mutation(self):
        self.at_origin = lambda: self.asset.write_bytes(b"replaced after hashing\n")
        with self.assertRaisesRegex(publisher.ReleaseError, "asset.*changed|asset.*mismatch"):
            self.publish()
        self.assertEqual([], self.events)

    def test_scan_receipt_must_bind_frozen_text_digest(self):
        for defect in ("digest", "coverage", "exit", "blocked-count", "unscanned", "additional-body"):
            with self.subTest(defect=defect):
                self.output = self.root / defect
                def edit(report, path):
                    if path is None:
                        return
                    if defect == "digest":
                        report["pr_body_sha256"] = "0" * 64
                    elif defect == "coverage":
                        report["coverage"]["pr_bodies"] = False
                    elif defect == "blocked-count":
                        report["blocking_findings"] = 1
                    elif defect == "unscanned":
                        report["unscanned_count"] = 1
                    elif defect == "additional-body":
                        report["additional_pr_body_sha256"] = ["f" * 64]
                self.scan_edit = edit
                scanner = self.scan
                def fail_exit(args, **kwargs):
                    result = scanner(args, **kwargs)
                    if defect == "exit" and "--pr-body" in args:
                        result.returncode = 1
                    return result
                with patch.object(self, "scan", side_effect=fail_exit), \
                        self.assertRaises(publisher.ReleaseError):
                    self.publish()
                self.assertEqual([], self.events)

    def test_text_changed_during_scanning_is_refused(self):
        def edit(report, path):
            if path is not None:
                path.write_bytes(path.read_bytes() + b"changed during scan\n")
        self.scan_edit = edit
        with self.assertRaisesRegex(publisher.ReleaseError, "changed|mismatch"):
            self.publish()
        self.assertEqual([], self.events)

    def test_dry_run_freezes_scans_and_returns_separate_receipts(self):
        result = self.publish(dry_run=True)
        self.assertEqual(["history", "tag-message.txt", "release-body.md"],
                         [name for name, _ in self.scans])
        self.assertEqual([], self.events)
        self.assertFalse(result["remote_changes"])
        self.assertEqual({"tag_message", "release_body"}, set(result["provider_text_scans"]))
        for label, name in (("tag_message", "tag-message.txt"), ("release_body", "release-body.md")):
            receipt = result["provider_text_scans"][label]
            raw = next(self.output.rglob(name)).read_bytes()
            self.assertEqual(result[label].encode("utf-8"), raw)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), receipt["pr_body_sha256"])
            report = self.output / (label.replace("_", "-") + "-scan.json")
            self.assertEqual(hashlib.sha256(report.read_bytes()).hexdigest(), receipt["sha256"])
            self.assertNotIn("provider_text_scans", result["record"])

    def test_live_run_scans_fresh_values_and_uploads_verified_copies(self):
        dry = self.publish(dry_run=True)
        self.output = self.root / "live-output"
        self.validation["wall_seconds"] = 2.5
        live = self.publish()
        self.assertEqual(["local-tag", "tag-push", "release-create", "asset-readback"], self.events)
        self.assertNotEqual(dry["provider_text_scans"], live["provider_text_scans"])
        self.assertEqual(live["tag_message"].encode(), self.tag_bytes)
        self.assertEqual(live["release_body"].encode(), self.body_bytes)
        self.assertNotEqual(self.asset, self.upload_paths[0])
        self.assertEqual([self.asset.read_bytes()], self.upload_bytes)
        self.assertEqual(live["record"]["assets"][self.asset.name],
                         hashlib.sha256(self.upload_bytes[0]).hexdigest())

    def test_recheck_after_local_tag_prevents_remote_change(self):
        for name in ("tag-message.txt", "release-body.md", "synthetic.zip"):
            with self.subTest(name=name):
                self.output = self.root / ("after-tag-" + name)
                self.events.clear()
                self.at_tag = lambda: self.text_file(name)
                with self.assertRaisesRegex(publisher.ReleaseError, "changed|mismatch"):
                    self.publish()
                self.assertEqual(["local-tag"], self.events)

    def test_recheck_after_local_tag_names_existing_tag_and_owner_remedy(self):
        self.at_tag = lambda: self.text_file("release-body.md")
        with self.assertRaisesRegex(publisher.ReleaseError,
                                    "(?:changed|mismatch).*local tag remains at refs/tags/v1.9.6.*owner.*inspect.*remove.*retry.*No tag was pushed"):
            self.publish()
        self.assertEqual(["local-tag"], self.events)

    def test_recheck_after_push_names_pushed_tag_and_owner_remedy(self):
        self.at_push = lambda: self.text_file("release-body.md")
        with self.assertRaisesRegex(publisher.ReleaseError,
                                    "(?:changed|mismatch).*pushed tag remains at refs/tags/v1.9.6.*owner.*inspect.*retry.*No draft was created"):
            self.publish()
        self.assertEqual(["local-tag", "tag-push"], self.events)

    def test_create_failure_names_pushed_tag_possible_draft_and_owner_remedy(self):
        for failure in (publisher.ReleaseError("synthetic create failure"),
                        OSError("synthetic launch failure"),
                        subprocess.TimeoutExpired("fake-gh", 1)):
            with self.subTest(failure=type(failure).__name__):
                self.output = self.root / type(failure).__name__
                self.events.clear()
                def fail_create():
                    raise failure
                self.before_body_read = fail_create
                with self.assertRaisesRegex(publisher.ReleaseError,
                                            "pushed tag remains at refs/tags/v1.9.6.*partial draft.*owner.*delete.*inspect.*retry"):
                    self.publish()
                self.assertEqual(["local-tag", "tag-push", "release-create"], self.events)

    def test_create_permission_error_retains_original_detail_and_owner_remedy(self):
        failure = PermissionError(13, "synthetic access denied", "synthetic-upload.zip")

        def fail_create():
            raise failure

        self.before_body_read = fail_create
        with self.assertRaisesRegex(PermissionError,
                                    "pushed tag remains at refs/tags/v1.9.6.*partial draft.*owner.*delete.*inspect.*retry") as caught:
            self.publish()
        self.assertIs(failure, caught.exception.__cause__)
        self.assertEqual(13, caught.exception.__cause__.errno)
        self.assertEqual("synthetic access denied", caught.exception.__cause__.strerror)
        self.assertEqual("synthetic-upload.zip", caught.exception.__cause__.filename)
        self.assertEqual(["local-tag", "tag-push", "release-create"], self.events)

    def test_readback_directory_collision_names_draft_and_owner_remedy(self):
        original_materialize = publisher.materialize_commit
        def materialize(repository, commit, destination, **kwargs):
            # Collide with the readback directory in the private temporary root.
            (destination.parent / "uploaded-assets").mkdir()
            return original_materialize(repository, commit, destination, **kwargs)
        with patch.object(publisher, "materialize_commit", side_effect=materialize), \
                self.assertRaisesRegex(publisher.ReleaseError, "draft.*unpublished.*owner.*delete.*inspect.*retry"):
            self.publish()
        self.assertEqual(["local-tag", "tag-push", "release-create"], self.events)

    def test_staged_asset_replacement_is_refused_before_remote_mutation(self):
        self.at_tag = lambda: next(self.output.rglob("upload-assets*/**/synthetic.zip")).write_bytes(b"staged replacement\n")
        with self.assertRaises((publisher.ReleaseError, PermissionError)):
            self.publish()
        self.assertEqual(["local-tag"], self.events)

    def test_removed_frozen_file_is_refused_before_mutation(self):
        self.at_origin = lambda: next(self.output.rglob("release-body.md")).unlink()
        with self.assertRaisesRegex(publisher.ReleaseError, "changed|unavailable"):
            self.publish()
        self.assertEqual([], self.events)

    def test_recheck_immediately_before_create_refuses_changed_body_or_upload(self):
        for name in ("release-body.md", "synthetic.zip"):
            with self.subTest(name=name):
                self.output = self.root / ("after-push-" + name)
                self.events.clear()
                self.at_push = lambda: self.text_file(name)
                with self.assertRaisesRegex(publisher.ReleaseError, "changed|mismatch"):
                    self.publish()
                self.assertEqual(["local-tag", "tag-push"], self.events)

    def test_tag_file_swap_at_consumer_cannot_change_scanned_input(self):
        saved = {}
        def swap():
            path = next(self.output.rglob("tag-message.txt"))
            saved["path"], saved["raw"] = path, path.read_bytes()
            path.write_bytes(b"AWF278_" + b"DENIED\n")
        self.before_tag_read = swap
        self.at_tag = lambda: saved["path"].write_bytes(saved["raw"])
        result = self.publish()
        self.assertEqual(result["tag_message"].encode(), self.tag_bytes)
        self.assertEqual(result["provider_text_scans"]["tag_message"]["pr_body_sha256"],
                         hashlib.sha256(self.tag_bytes).hexdigest())

    def test_body_file_swap_at_consumer_cannot_change_scanned_input(self):
        self.before_body_read = lambda: next(self.output.rglob("release-body.md")).write_bytes(
            b"AWF278_" + b"DENIED\n")
        result = self.publish()
        self.assertEqual(result["release_body"].encode(), self.body_bytes)
        self.assertEqual(result["provider_text_scans"]["release_body"]["pr_body_sha256"],
                         hashlib.sha256(self.body_bytes).hexdigest())

    def test_tag_readback_mismatch_refuses_push_and_names_owner_remedy(self):
        for defect in ("message", "target", "malformed"):
            with self.subTest(defect=defect):
                self.output = self.root / ("tag-object-" + defect)
                self.events.clear()
                self.tag_object_edit = lambda raw: (
                    raw + b"altered\n" if defect == "message" else
                    raw.replace(self.commit.encode(), b"f" * 40, 1) if defect == "target" else b"invalid")
                with self.assertRaisesRegex(publisher.ReleaseError, "local tag remains.*owner"):
                    self.publish()
                self.assertEqual(["local-tag"], self.events)

    def test_push_is_bound_to_checked_tag_object(self):
        self.publish()
        raw = self.fake_git_run(self.repository, "cat-file", "tag", "v1.9.6").stdout
        expected = hashlib.sha1(b"tag " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        self.assertEqual(expected, self.pushed_object)

    def test_upload_read_boundary_replacement_is_refused_or_detected(self):
        def replace(paths):
            path = paths[0]
            replacement = path.with_suffix(".replacement")
            replacement.write_bytes(b"replaced before upload read\n")
            replacement.replace(path)
        self.before_asset_read = replace
        if os.name == "nt":
            with self.assertRaises(PermissionError):
                self.publish()
            self.assertFalse(hasattr(self, "upload_bytes"))
        else:
            with self.assertRaisesRegex(publisher.ReleaseError, "draft.*owner.*delete"):
                self.publish()
            self.assertIn("asset-readback", self.events)

    def test_upload_read_boundary_in_place_write_is_refused_or_detected(self):
        def modify(paths):
            if os.name != "nt":
                paths[0].chmod(0o600)  # A same-user POSIX process can undo read-only mode.
            paths[0].write_bytes(b"changed before upload read\n")
        self.before_asset_read = modify
        with self.assertRaises((PermissionError, publisher.ReleaseError)):
            self.publish()

    def test_nonmandatory_lock_model_detects_same_user_replacement_in_draft(self):
        # Exercise the POSIX readback defence on Windows too. This model removes
        # mandatory sharing protection; the platform-specific test above runs
        # the actual descriptor/mode policy on its native platform.
        def replace(paths):
            paths[0].chmod(0o600)
            replacement = paths[0].with_suffix(".replacement")
            replacement.write_bytes(b"same-user replacement before provider read\n")
            replacement.replace(paths[0])
        self.before_asset_read = replace
        with patch.object(publisher, "hold_upload_assets", return_value=nullcontext()), \
                self.assertRaisesRegex(publisher.ReleaseError, "draft.*owner.*delete"):
            self.publish()
        self.assertEqual(["local-tag", "tag-push", "release-create", "asset-readback"], self.events)

    def test_download_mismatch_never_reports_draft_created(self):
        self.download_edit = lambda paths: paths[0].write_bytes(b"provider mismatch\n")
        with self.assertRaisesRegex(publisher.ReleaseError, "draft.*owner.*delete"):
            self.publish()

    def test_missing_or_extra_downloaded_assets_refused(self):
        for defect in ("missing", "extra", "failure"):
            with self.subTest(defect=defect):
                self.output = self.root / ("download-" + defect)
                def change(paths):
                    if defect == "missing":
                        paths[0].unlink()
                    elif defect == "extra":
                        (paths[0].parent / "extra.zip").write_bytes(b"unrecorded asset")
                    else:
                        raise OSError("synthetic download failure")
                self.download_edit = change
                with self.assertRaisesRegex(publisher.ReleaseError, "draft.*owner.*delete"):
                    self.publish()

    def test_push_uses_object_id_even_if_local_ref_changes(self):
        oid = "f" * 40
        plan = publisher.ReleaseTagPushPlan((), "git push origin refs/tags/v1.9.6", {})
        # No ref is resolved by push_release_tag: the checked object is the
        # refspec source even if another local writer has moved the tag ref.
        with patch.object(publisher, "git_run", return_value=SimpleNamespace(stdout="")) as run:
            # setUp replaces this function; call the retained implementation.
            self.original_push(self.repository, "v1.9.6", gh="fake-gh", origin_url="unused", plan=plan, object_id=oid)
        self.assertEqual(("push", "origin", oid + ":refs/tags/v1.9.6"), run.call_args.args[1:])


if __name__ == "__main__":
    unittest.main()
