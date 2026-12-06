"""AWF-282: callees derive canonical I/O roots from their received arguments."""
from contextlib import redirect_stdout
import inspect
import io
import json
import shlex
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_only  # noqa: E402,F401
from agentic import cli, gates, handoff, runtime_commands  # noqa: E402


class ReceivedRootTests(unittest.TestCase):
    def selected_root(self):
        import tempfile
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name)
        (base / 'selected-parent').mkdir()
        (base / 'project').mkdir()
        return (base / 'selected-parent' / '..' / 'project').absolute()

    def test_evaluator_resolves_received_repository_once(self):
        selected = self.selected_root()
        canonical = selected.resolve()
        original = Path.resolve
        resolved = []

        def resolve(path, *args, **kwargs):
            resolved.append(path)
            return original(path, *args, **kwargs)

        with patch.object(Path, 'resolve', resolve), patch(
                'agentic.gates.validate_config'), patch(
                'agentic.shared_owner_policy._refuse_hidden_opt_out',
                side_effect=cli.ValidationError('observed policy root')) as policy:
            with self.assertRaisesRegex(cli.ValidationError, 'observed policy root'):
                gates.evaluate({}, {}, {}, None, '', repository=selected)
        self.assertEqual([selected], resolved)
        self.assertEqual(canonical, policy.call_args.args[1])

    def test_cli_evaluator_has_one_repository_argument(self):
        import tempfile
        import test_cli_intake_assignment as intake
        with tempfile.TemporaryDirectory() as folder:
            runtime, config, bundle, state, *_ = intake.CliIntakeAssignmentTests()._fixture(folder)
            with patch('agentic.cli.evaluate', return_value={'status': 'captured'}) as gate, \
                    redirect_stdout(io.StringIO()):
                code = cli.main(['--root', str(runtime), 'evaluate', str(bundle),
                                 '--config', str(config), '--assignment-state', str(state),
                                 '--now', intake.NOW])
        self.assertEqual(0, code)
        self.assertEqual(runtime.absolute(), gate.call_args.kwargs['repository'])
        self.assertNotIn('canonical_repository', gate.call_args.kwargs)

    def test_doctor_derives_main_spelling_from_received_root(self):
        from test_awf282_linked_root import InstalledLinkedRootTests
        plain = self.selected_root().resolve()
        selected = plain.parent / 'linked project'
        InstalledLinkedRootTests().directory_link(selected, plain)
        report = runtime_commands.command_catalog(selected)
        self.assertEqual(str(selected.resolve()), report['root'])
        self.assertEqual(str(selected.resolve()), report['canonical_root'])
        for command in report['commands']:
            self.assertIn('--root ' + runtime_commands.powershell_quote(selected.resolve()), command['command'])
        self.assertIn('--root ' + runtime_commands.powershell_quote(selected.resolve()), report['next_action'])

    def test_provision_recovery_keeps_canonical_root_spelling(self):
        selected = self.selected_root()
        canonical = selected.resolve()
        command = runtime_commands.provision_command(selected)
        self.assertIn('--root ' + runtime_commands.powershell_quote(canonical),
                      command.splitlines()[0])
        self.assertIn('--root ' + shlex.quote(str(canonical)), command.splitlines()[1])

    def test_handoff_uses_received_canonical_root_for_all_io(self):
        selected = self.selected_root()
        canonical = selected.resolve()
        with patch('agentic.handoff._accepted_config', return_value=None) as config, patch(
                'agentic.handoff._git', return_value=None) as git:
            snapshot = handoff.build_snapshot(selected, status={'project_state': 'CONFIGURED'})
        self.assertEqual(canonical, config.call_args.args[0])
        self.assertTrue(all(call.args[0] == canonical for call in git.call_args_list))
        self.assertEqual(str(selected), snapshot['repository']['path']['value'])
        self.assertEqual(str(canonical), snapshot['repository']['canonical_path']['value'])

    def test_cli_doctor_and_handoff_pass_only_selected_root(self):
        selected = self.selected_root()
        report = runtime_commands.command_catalog(selected)
        report['runtime'].update(interpreter_exists=True, entry_point_exists=True)
        with patch('agentic.runtime_commands.command_catalog', return_value=report) as catalog, patch(
                'agentic.cli.Contracts'), redirect_stdout(io.StringIO()):
            code = cli.main(['--root', str(selected), 'doctor', '--json'])
        self.assertEqual(0, code)
        self.assertEqual(((selected,), {}), catalog.call_args)
        with patch('agentic.handoff.build_snapshot', return_value={}) as snapshot, \
                redirect_stdout(io.StringIO()):
            code = cli.main(['--root', str(selected), 'handoff', '--json'])
        self.assertEqual(0, code)
        self.assertEqual(((selected,), {}), snapshot.call_args)

    def test_no_second_root_parameters(self):
        for function, parameter in ((gates.evaluate, 'canonical_repository'),
                                    (handoff.build_snapshot, 'display_root'),
                                    (runtime_commands.command_catalog, 'display_root'),
                                    (runtime_commands.provision_command, 'display_root')):
            with self.subTest(function=function.__name__):
                self.assertNotIn(parameter, inspect.signature(function).parameters)


if __name__ == '__main__':
    unittest.main()
