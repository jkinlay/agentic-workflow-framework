"""AWF-295: committed recovery follows the owner path without restoring backup."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/tests'))
import test_upgrade_195_recovery as recovery


class CommittedOwnerRecoveryTests(unittest.TestCase):
    def test_committed_endpoint_owner_steps_two_five_six_seven_eight(self):
        document = (ROOT / 'docs/runbook/19-runbook-journal-recovery.md').read_text(encoding='utf-8')
        step2 = next(line for line in document.splitlines() if line.startswith('2. '))
        self.assertLess(step2.index('ROLLED_BACK/COMMITTED/COMMITTED_CLEANUP_PENDING: skip quarantine'),
                        step2.index('verify marker pending_journal_sha256'))
        self.assertIn('keep pre-command copies; go to step 5', step2)
        step6 = next(line for line in document.splitlines() if line.startswith('6. '))
        self.assertIn('immediately before moving, re-run step-2 runtime-hash against `runtime.previous_sha256`', step6)
        self.assertIn('requiring 0/`matches:true`', step6)
        self.assertIn('never restore over committed runtime', step6)

        # Import the authentic baseline/runtime helpers without inheriting its tests.
        recovery.PublishedRecoveryTests.setUpClass()
        self.addCleanup(recovery.PublishedRecoveryTests.doClassCleanups)
        fixture = recovery.PublishedRecoveryTests()
        installer = recovery.installer
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            project, archive = base / 'project', base / 'owner-archive'
            shutil.copytree(fixture.baseline, project)
            archive.mkdir()
            fixture.provision_fixture_runtime(project)
            result = installer.install(fixture.target, project, fixture.pin, mode='upgrade',
                                       configure=True, discover=False, defer_runtime=True)

            def builder(transaction):
                transaction.stage.mkdir()
                transaction.record_runtime_creation()
                venv.EnvBuilder(with_pip=False).create(transaction.stage)
                packages = ('Lib/site-packages' if os.name == 'nt' else
                            f'lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages')
                shutil.copytree(transaction.runtime_root / packages, transaction.stage / packages,
                                dirs_exist_ok=True)
                transaction.record_staged_runtime()
                os.replace(transaction.runtime_root, transaction.backup)
                os.replace(transaction.stage, transaction.runtime_root)
                return {}

            with patch.object(installer, '_cleanup_committed_runtime',
                              side_effect=recovery.SimulatedTermination('commit_cleanup')):
                with self.assertRaises(recovery.SimulatedTermination):
                    installer.complete_runtime_transaction(project, result['_runtime_transaction_id'], builder)
            journal = json.loads((project / installer.JOURNAL).read_bytes())
            self.assertEqual('commit_cleanup', journal['phase'])
            runtime = journal['runtime']
            self.assertIsNotNone(runtime['previous_sha256'])
            self.assertIsNotNone(runtime['new_sha256'])
            self.assertNotEqual(runtime['previous_sha256'], runtime['new_sha256'])

            # Step 2 copies survive the one-time command retiring journal/marker.
            copies = {}
            for relative in (installer.JOURNAL, installer.MARKER):
                copies[relative] = (project / relative).read_bytes()
                (archive / Path(relative).name).write_bytes(copies[relative])
            initial = fixture.owner_command('qualify_upgrade.py', 'runtime-hash',
                '--path', project / runtime['backup'], '--expected-sha256', runtime['previous_sha256'])
            self.assertTrue(initial['matches'])
            self.assertEqual(runtime['previous_sha256'], initial['sha256'])
            recovered = fixture.owner_command('bootstrap_project.py', '--dest', project, '--recover')
            self.assertEqual('COMMITTED', recovered['status'])
            self.assertEqual('COMMITTED_CLEANUP_PENDING', recovered['transaction_cleanup'])
            for relative, raw in copies.items():
                self.assertFalse((project / relative).exists())
                self.assertEqual(raw, (archive / Path(relative).name).read_bytes())
            self.assertEqual(runtime['new_sha256'], installer._runtime_tree_sha256(project / runtime['path']))

            # Step 5 inventories remaining diagnostics; no rollback/quarantine path.
            retained = installer.retained_directory_status(project)
            self.assertIn(runtime['backup'], retained['retained_directories'])
            self.assertEqual(recovered['retained_directories'], retained['retained_directories'])
            file_backups = project / '.agentic-backup' / journal['transaction_id']
            self.assertFalse(file_backups.exists() and any(p.is_file() for p in file_backups.rglob('*')),
                             'this committed fixture has no file-backup rows to authenticate')

            # Step 6 re-authenticates immediately before same-filesystem movement.
            checked = fixture.owner_command('qualify_upgrade.py', 'runtime-hash',
                '--path', project / runtime['backup'], '--expected-sha256', runtime['previous_sha256'])
            self.assertTrue(checked['matches'])
            self.assertEqual(runtime['previous_sha256'], checked['sha256'])
            (project / runtime['backup']).rename(archive / 'authenticated-previous-runtime')
            self.assertEqual(runtime['previous_sha256'],
                             installer._runtime_tree_sha256(archive / 'authenticated-previous-runtime'))
            self.assertEqual(runtime['new_sha256'], installer._runtime_tree_sha256(project / runtime['path']))

            # Step 7 retains each resolution and moves only the resolved index.
            resolutions = {path: ('authenticated previous runtime quarantined' if path == runtime['backup']
                                  else 'deliberately retained directory')
                           for path in retained['retained_directories']}
            self.assertEqual(set(retained['retained_directories']), set(resolutions))
            shutil.copytree(project / '.agentic-install', archive / 'resolved-install-evidence')
            (archive / 'resolutions.json').write_bytes(installer.json_bytes(resolutions))
            (project / installer.RETAINED_JOURNAL).rename(archive / 'resolved-retained-journal.json')
            self.assertEqual({'status': 'NO_PENDING_INSTALL'}, fixture.owner_command(
                'bootstrap_project.py', '--dest', project, '--recover'))

            # Step 8 uses the committed canonical interpreter for all three CLIs.
            python = project / runtime['path'] / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
            for command in ('verify-installation', 'validate-config', 'status'):
                observed = subprocess.run([str(python), '-B', '-I',
                    str(project / '.agentic/scripts/workflow.py'), '--root', str(project), command],
                    capture_output=True, text=True, env=recovery.child_env(), timeout=60)
                self.assertEqual(0, observed.returncode, observed.stdout + observed.stderr)
                if command == 'verify-installation':
                    self.assertTrue(json.loads(observed.stdout)['integrity_valid'])
                elif command == 'validate-config':
                    self.assertEqual('ACCEPTED', json.loads(observed.stdout)['status'])
                else:
                    self.assertIn('CONFIGURED', observed.stdout)
            self.assertEqual(runtime['new_sha256'], installer._runtime_tree_sha256(project / runtime['path']))


if __name__ == '__main__':
    unittest.main()
