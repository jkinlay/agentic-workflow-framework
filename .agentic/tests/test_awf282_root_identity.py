"""AWF-282: composed CLI root swaps fail before callee I/O."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_only  # noqa: E402,F401
from agentic import cli, runtime_commands  # noqa: E402


class RootIdentityTests(unittest.TestCase):
    def swapped_cli(self, command):
        import test_cli_intake_assignment as intake
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            if command == 'evaluate':
                target, config, bundle, state, *_ = intake.CliIntakeAssignmentTests()._fixture(folder)
                arguments = ['evaluate', str(bundle), '--config', str(config),
                             '--assignment-state', str(state), '--now', intake.NOW]
                marker = 'agentic.shared_owner_policy._refuse_hidden_opt_out'
            else:
                target = base / 'A'
                target.mkdir()
                arguments = [command, '--json']
                marker = ('agentic.runtime_commands.runtime_backup_warnings'
                          if command == 'doctor' else 'agentic.handoff._accepted_config')
            other = base / 'B'
            other.mkdir()
            selected = base / 'received'
            original = Path.resolve
            resolutions = []

            def resolve(path, *args, **kwargs):
                if path == selected:
                    resolutions.append(path)
                    return target if len(resolutions) == 1 else other
                return original(path, *args, **kwargs)

            out, err = io.StringIO(), io.StringIO()
            with patch.object(Path, 'resolve', resolve), patch(marker, return_value=[] if command == 'doctor' else None) as io_marker, patch(
                    'agentic.gates.validate_config'), patch(
                    'agentic.jira_owner_visibility.jira_owner_warnings', return_value=[]), patch(
                    'agentic.shared_owner_policy.shared_owner_warnings', return_value=[]), patch(
                    'agentic.cli.Contracts'), redirect_stdout(out), redirect_stderr(err):
                code = cli.main(['--root', str(selected), *arguments])
            self.assertEqual(2, code, out.getvalue() + err.getvalue())
            self.assertEqual('', out.getvalue())
            refusal = json.loads(err.getvalue())
            self.assertIn('UNSAFE_PATH: received root identity changed', refusal['reason'])
            self.assertIs(False, refusal['execution_authority'])
            io_marker.assert_not_called()
            self.assertEqual(2, len(resolutions))

    def test_doctor_refuses_A_then_B_before_catalog_io(self):
        self.swapped_cli('doctor')

    def test_handoff_refuses_A_then_B_before_snapshot_io(self):
        self.swapped_cli('handoff')

    def test_evaluate_refuses_A_then_B_before_policy_io(self):
        self.swapped_cli('evaluate')

    def test_same_path_with_changed_directory_identity_is_refused(self):
        from agentic import gates, handoff, safeio
        with tempfile.TemporaryDirectory() as folder:
            selected = safeio.pin_received_root(Path(folder))
            for function, marker in (
                    (runtime_commands.command_catalog, 'agentic.runtime_commands.runtime_backup_warnings'),
                    (handoff.build_snapshot, 'agentic.handoff._accepted_config'),
                    (lambda root: gates.evaluate({}, {}, {}, None, '', repository=root),
                     'agentic.gates.validate_config')):
                with self.subTest(function=function.__name__), patch(
                        'agentic.safeio._root_directory_identity', return_value=('different', 'directory')), patch(
                        marker) as io_marker:
                    with self.assertRaisesRegex(cli.ValidationError, 'UNSAFE_PATH: received root identity changed'):
                        function(selected)
                    io_marker.assert_not_called()

    def test_unavailable_received_root_is_refused_before_io(self):
        from agentic import safeio
        with tempfile.TemporaryDirectory() as folder:
            selected = safeio.pin_received_root(Path(folder))
            with patch.object(Path, 'resolve', side_effect=FileNotFoundError), patch(
                    'agentic.runtime_commands.runtime_backup_warnings') as io_marker:
                with self.assertRaisesRegex(cli.ValidationError, 'UNSAFE_PATH: received root identity changed'):
                    runtime_commands.command_catalog(selected)
                io_marker.assert_not_called()

    def test_plain_doctor_omits_extension_for_closed_legacy_schema(self):
        root = Path(__file__).resolve().parents[2]
        report = runtime_commands.command_catalog(root)
        self.assertNotIn('canonical_root', report)
        schema = json.loads((root / '.agentic/schemas/doctor-output.schema.json').read_text())
        schema['properties'].pop('canonical_root', None)
        import jsonschema
        jsonschema.validate(report, schema)


if __name__ == '__main__':
    unittest.main()
