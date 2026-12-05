"""AWF-298: installed-fixture failures retain the publisher rejection contract."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('awf298_publisher', ROOT / 'scripts/publish_release.py')
publisher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publisher)
import installed_self_test_fixture as fixture
import release_self_test

# Synthetic diagnostics must never be interpolated into the public rejection.
PRIVATE = 'private-fixture-diagnostic-' + 'x' * 4096


class InstalledFixtureRejectionTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(prefix='awf298-')))
        self.stack.enter_context(patch.object(publisher, 'source_report', return_value={
            'problems': [], 'commit': 'a' * 40}))
        self.git = self.stack.enter_context(patch.object(publisher, 'git', return_value='1'))
        self.stack.enter_context(patch.object(publisher, 'materialize_commit', return_value=ROOT))
        self.stack.enter_context(patch.object(publisher, 'verify_windows_check', return_value={}))
        self.stack.enter_context(patch.object(publisher, 'build_assets', return_value=([], {})))
        self.stack.enter_context(patch.object(publisher, 'validation_checkout',
                                             side_effect=lambda *a: nullcontext(ROOT)))
        self.self_test = self.stack.enter_context(patch.object(release_self_test, 'run_self_test',
                                                              return_value={}))
        self.reconcile = self.stack.enter_context(patch.object(release_self_test,
                                                              'reconcile_installed_acceptance'))
        # All release mutation surfaces remain spies, never real commands.
        self.mutations = [self.stack.enter_context(patch.object(publisher, name)) for name in
                          ('git_run', 'push_release_tag', 'run', 'origin_repository',
                           'run_publication_scan', 'stage_release_assets', 'verify_draft_assets')]

    def reject(self, step):
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            code = publisher.main([
                '--repository', str(ROOT), '--commit', 'a' * 40,
                '--output-dir', str(self.root / 'output'),
                '--clean-windows-check', str(self.root / 'windows.json'),
                '--expected-clean-windows-check-sha256', 'b' * 64])
        self.assertEqual(2, code)
        self.assertEqual('', stdout.getvalue())
        self.assertEqual({
            'status': 'REJECTED',
            'reason': f'Installed self-test fixture preparation failed at {step}; details redacted.'
        }, json.loads(stderr.getvalue()))
        self.assertLess(len(stderr.getvalue()), 256)
        self.assertNotIn(PRIVATE, stderr.getvalue())
        self.assertNotIn(str(self.root), stderr.getvalue())
        self.assertNotIn('Traceback', stderr.getvalue())
        self.assertEqual(1, self.self_test.call_count)
        self.assertEqual(3600, self.self_test.call_args.kwargs['timeout'])
        self.reconcile.assert_not_called()
        self.git.assert_called_once()
        for mutation in self.mutations:
            mutation.assert_not_called()

    def reject_both_steps(self, failure):
        for step in ('prepare_project', 'assert_unborn_head'):
            with self.subTest(step=step), \
                    patch.object(fixture, 'prepare_project', return_value=Path('fixture-python')) as prepare, \
                    patch.object(fixture, 'assert_unborn_head') as unborn:
                (prepare if step == 'prepare_project' else unborn).side_effect = failure()
                self.reject(step)
                if step == 'prepare_project':
                    unborn.assert_not_called()
            self.self_test.reset_mock()
            self.git.reset_mock()

    def test_called_process_error_is_rejected_without_command_or_output(self):
        self.reject_both_steps(lambda: subprocess.CalledProcessError(
            1, [PRIVATE], output=PRIVATE.encode(), stderr=PRIVATE.encode()))

    def test_timeout_is_rejected_without_command_or_partial_output(self):
        self.reject_both_steps(lambda: subprocess.TimeoutExpired(
            [PRIVATE], 1200, output=PRIVATE.encode(), stderr=PRIVATE.encode()))

    def test_fixture_assertions_are_rejected_without_assertion_detail(self):
        self.reject_both_steps(lambda: AssertionError(PRIVATE))

    def test_filesystem_and_launch_errors_are_rejected_without_paths(self):
        self.reject_both_steps(lambda: PermissionError(13, PRIVATE, PRIVATE))

    def test_invalid_fixture_data_is_rejected_without_detail(self):
        self.reject_both_steps(lambda: ValueError(PRIVATE))

    def test_installer_validation_errors_are_rejected_without_detail(self):
        self.reject_both_steps(lambda: publisher.ValidationError(PRIVATE))

    def test_missing_fixture_data_is_rejected_without_detail(self):
        self.reject_both_steps(lambda: KeyError(PRIVATE))

    def test_other_subprocess_errors_are_rejected_without_detail(self):
        self.reject_both_steps(lambda: subprocess.SubprocessError(PRIVATE))

    def test_temporary_directory_failure_is_rejected_without_paths(self):
        original = tempfile.TemporaryDirectory

        def temporary(*args, **kwargs):
            if kwargs.get('prefix') == 'awf-release-installed-':
                raise OSError(13, PRIVATE, PRIVATE)
            return original(*args, **kwargs)

        with patch.object(publisher.tempfile, 'TemporaryDirectory', side_effect=temporary), \
                patch.object(fixture, 'prepare_project') as prepare:
            self.reject('temporary directory')
        prepare.assert_not_called()

    @contextmanager
    def failing_cleanup(self):
        try:
            yield str(self.root / 'installed-fixture')
        finally:
            raise PermissionError(13, PRIVATE, str(self.root / 'private-cleanup'))

    def temporary_with_failing_cleanup(self, *args, **kwargs):
        if kwargs.get('prefix') == 'awf-release-installed-':
            return self.failing_cleanup()
        return self.original_temporary(*args, **kwargs)

    def test_preparation_rejection_survives_cleanup_failure_without_paths(self):
        self.original_temporary = tempfile.TemporaryDirectory
        with patch.object(publisher.tempfile, 'TemporaryDirectory',
                          side_effect=self.temporary_with_failing_cleanup):
            self.reject_both_steps(lambda: subprocess.CalledProcessError(
                1, [PRIVATE], output=PRIVATE.encode(), stderr=PRIVATE.encode()))

    def test_non_oserror_cleanup_after_failed_preparation_propagates(self):
        original = tempfile.TemporaryDirectory
        for step in ('prepare_project', 'assert_unborn_head'):
            failure = RuntimeError(PRIVATE)

            @contextmanager
            def failing_cleanup():
                try:
                    yield str(self.root / 'installed-fixture')
                finally:
                    raise failure

            def temporary(*args, **kwargs):
                if kwargs.get('prefix') == 'awf-release-installed-':
                    return failing_cleanup()
                return original(*args, **kwargs)

            with self.subTest(step=step), \
                    patch.object(publisher.tempfile, 'TemporaryDirectory', side_effect=temporary), \
                    patch.object(fixture, 'prepare_project', return_value=Path('fixture-python')) as prepare, \
                    patch.object(fixture, 'assert_unborn_head') as unborn, \
                    redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
                (prepare if step == 'prepare_project' else unborn).side_effect = ValueError(PRIVATE)
                with self.assertRaises(RuntimeError) as raised:
                    publisher.main([
                        '--repository', str(ROOT), '--commit', 'a' * 40,
                        '--output-dir', str(self.root / 'output'),
                        '--clean-windows-check', str(self.root / 'windows.json'),
                        '--expected-clean-windows-check-sha256', 'b' * 64])
                self.assertIs(failure, raised.exception)
                self.assertEqual('', stdout.getvalue())
                self.assertEqual('', stderr.getvalue())
                self.assertEqual(1, self.self_test.call_count)
                self.reconcile.assert_not_called()
                for mutation in self.mutations:
                    mutation.assert_not_called()
            self.self_test.reset_mock()
            self.git.reset_mock()

    def test_cleanup_failure_after_successful_preparation_is_unchanged(self):
        self.original_temporary = tempfile.TemporaryDirectory
        with patch.object(publisher.tempfile, 'TemporaryDirectory',
                          side_effect=self.temporary_with_failing_cleanup), \
                patch.object(fixture, 'prepare_project', return_value=Path('fixture-python')), \
                patch.object(fixture, 'assert_unborn_head'), \
                self.assertRaises(PermissionError) as raised:
            publisher.default_validations(ROOT, self.root, {})
        self.assertEqual(str(self.root / 'private-cleanup'), raised.exception.filename)
        self.assertEqual(2, self.self_test.call_count)
        self.reconcile.assert_not_called()

    def test_real_fixture_pip_failure_is_rejected_before_git_initialization(self):
        original = fixture.prepare_project
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs))
            if 'pip' in command:
                raise subprocess.CalledProcessError(1, command, PRIVATE.encode(), PRIVATE.encode())
            return subprocess.CompletedProcess(command, 0)

        def prepare(root, project, **kwargs):
            return original(root, project, run=run, env=kwargs['env'], installer=lambda *a, **k: None)

        with patch.object(fixture, 'prepare_project', side_effect=prepare), \
                patch.object(fixture, 'assert_unborn_head') as unborn:
            self.reject('prepare_project')
        self.assertEqual(2, len(calls))
        self.assertIn('venv', calls[0][0])
        self.assertIn('--require-hashes', calls[1][0])
        self.assertEqual([600, 1200], [options['timeout'] for _, options in calls])
        self.assertTrue(all(options['check'] for _, options in calls))
        unborn.assert_not_called()

    def test_real_unborn_head_assertion_still_rejects_a_committed_fixture(self):
        original = fixture.assert_unborn_head
        runner = Mock(return_value=subprocess.CompletedProcess(['git'], 0, stdout='a' * 40, stderr=''))

        def unborn(project, **kwargs):
            return original(project, run=runner, env=kwargs['env'])

        with patch.object(fixture, 'prepare_project', return_value=Path('fixture-python')), \
                patch.object(fixture, 'assert_unborn_head', side_effect=unborn):
            self.reject('assert_unborn_head')
        self.assertEqual(fixture.INSTALL_TIMEOUT_SECONDS, runner.call_args.kwargs['timeout'])
        self.assertFalse(runner.call_args.kwargs['check'])

    def test_process_control_exceptions_are_not_converted(self):
        with patch.object(fixture, 'prepare_project', side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            publisher.default_validations(ROOT, self.root, {})


if __name__ == '__main__':
    unittest.main()
