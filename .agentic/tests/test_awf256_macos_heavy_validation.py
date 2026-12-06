"""AWF-256: native macOS heavy validation must refuse before dispatch."""
from contextlib import ExitStack
import importlib.util
import io
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".agentic/lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentic import ValidationError
from agentic import heavy_validation as heavy
import test_heavy_validation as fixture

CODE = "HEAVY_VALIDATION_UNSUPPORTED_HOST"
MESSAGE = (CODE + ": Native macOS heavy validation is unsupported; "
           "run heavy validation on Windows or Linux.")
NATIVE_DARWIN = sys.platform == "darwin"


def cli_module():
    spec = importlib.util.spec_from_file_location(
        "awf256_heavy_cli", ROOT / ".agentic/scripts/run_heavy_validation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MacOSHeavyValidationTests(unittest.TestCase):
    def assert_refused_before_dispatch(self, *, empty=False, simulate=True):
        raw = fixture.plan([] if empty else [fixture.partition("required-check")])
        with ExitStack() as stack:
            if simulate:
                stack.enter_context(mock.patch.object(heavy.sys, "platform", "darwin"))
                stack.enter_context(mock.patch.object(
                    heavy, "_supports_sealed_memfd", return_value=False))
            execute = stack.enter_context(mock.patch.object(
                heavy, "_execute", side_effect=AssertionError("workload dispatch reached")))
            popen = stack.enter_context(mock.patch.object(heavy.subprocess, "Popen"))
            # Supply actual source bytes to the synthetic fixture without Git
            # children; changing sys.platform must not change Git discovery.
            stack.enter_context(mock.patch.object(
                heavy, "_reviewed_git_archive_sha256",
                side_effect=lambda plan, relative: fixture.file_digest(ROOT / relative)))
            stack.enter_context(mock.patch.object(
                fixture, "git_archive_file",
                side_effect=lambda root, head, relative: (ROOT / relative).read_bytes()))
            try:
                result = fixture.run(raw, fixture.config(enabled=False))
            except ValidationError as error:
                self.assertEqual(MESSAGE, str(error))
            else:
                self.fail("proceeded toward workload dispatch: "
                          f"calls={execute.call_count}, status={result['status']}")
            execute.assert_not_called()
            popen.assert_not_called()

    def test_simulated_darwin_without_memfd_refuses_before_workload_dispatch(self):
        self.assert_refused_before_dispatch()

    def test_empty_workload_is_unsupported_instead_of_pass(self):
        self.assert_refused_before_dispatch(empty=True)

    def test_public_runner_refuses_before_input_or_checkout_validation(self):
        with mock.patch.object(heavy.sys, "platform", "darwin"), \
                mock.patch.object(heavy, "_validate_plan") as validate:
            with self.assertRaisesRegex(ValidationError, CODE):
                heavy.run_validation(
                    plan_raw=b"", expected_plan_sha256="", review_raw=b"",
                    expected_review_sha256="", config_raw=b"",
                    expected_config_sha256="", expected_candidate={}, execution_root=ROOT)
            validate.assert_not_called()

    def test_executable_acquisition_refuses_even_if_memfd_is_advertised(self):
        with mock.patch.object(heavy.sys, "platform", "darwin"), \
                mock.patch.object(heavy, "_supports_sealed_memfd", return_value=True), \
                mock.patch.object(heavy, "resolve_without_alias") as resolve:
            with self.assertRaisesRegex(ValidationError, CODE):
                with heavy._immutable_executable({}):
                    self.fail("unsupported executable artifact was yielded")
            resolve.assert_not_called()

    def test_cli_reports_rejected_without_receipt_or_qualification(self):
        cli = cli_module()
        argv = ["--expected-config-sha256", "0" * 64, "--plan", "unused-plan",
                "--expected-plan-sha256", "0" * 64, "--review", "unused-review",
                "--expected-review-sha256", "0" * 64, "--repository-id", "101",
                "--base-sha", "a" * 40, "--head-sha", "b" * 40,
                "--tree-sha", "c" * 40, "--result-log", "unused-result",
                "--result-receipt", "unused-receipt", "--receipt-key-file", "unused-key",
                "--github-repository", "example/project", "--github-pr", "1",
                "--github-review-id", "2"]
        stderr = io.StringIO()
        with mock.patch.object(heavy.sys, "platform", "darwin"), \
                mock.patch.object(cli, "pinned_bytes", side_effect=AssertionError(
                    "unsupported host read execution inputs")) as read, \
                mock.patch.object(cli, "GitHubReviewAuthenticator") as auth, \
                mock.patch.object(cli, "write_result_log") as receipt, \
                mock.patch.object(cli, "run_validation") as run, \
                mock.patch.object(sys, "stderr", stderr):
            self.assertEqual(2, cli.main(argv))
        rejected = json.loads(stderr.getvalue())
        self.assertEqual("REJECTED", rejected["status"])
        self.assertEqual(MESSAGE, rejected["reason"])
        self.assertFalse(rejected["all_partitions_terminal"])
        self.assertIsNone(rejected["durable_log"])
        for operation in (read, auth, receipt, run):
            operation.assert_not_called()

    def test_windows_and_linux_host_admission_remains_available(self):
        for platform in ("win32", "linux"):
            with self.subTest(platform=platform), mock.patch.object(
                    heavy.sys, "platform", platform):
                self.assertIsNone(heavy.require_supported_host())

    @unittest.skipUnless(
        NATIVE_DARWIN,
        "AWF-256 native macOS host qualification requires real sys.platform == 'darwin'; "
        "platform simulation cannot qualify a macOS host")
    def test_native_macos_integration_refuses_before_any_workload_child(self):
        self.assert_refused_before_dispatch(simulate=False)
