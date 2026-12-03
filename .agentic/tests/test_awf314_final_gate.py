"""R12: final admission observes accepted enrollment; lint metadata is usable."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_only  # noqa: E402,F401
from agentic import ValidationError, cli, configuration, gates
from agentic.canonical import canonical, sha256
from agentic.lifecycle import definition
import test_review_policy as native
import test_awf314_coding_standards_policy as accepted

ROOT = Path(__file__).resolve().parents[2]


class FinalAdmissionTests(unittest.TestCase):
    def setUp(self):
        native.Fixture.setUpClass()
        self.gate = native.Fixture(methodName='runTest')
        self.gate.setUp()
        self.addCleanup(self.gate.doCleanups)
        self.repo = accepted.ReaderTests(methodName='runTest')
        self.repo.setUp()
        self.addCleanup(self.repo.doCleanups)
        self.config = deepcopy(self.gate.config)
        self.config['coding_standards_file'] = accepted.STANDARD
        self.repo.run_git(self.repo.root, 'remote', 'set-url', 'origin',
            self.config['github']['host'] + '/' + self.config['github']['repository'] + '.git')
        self.publish(self.config)

    def publish(self, config):
        self.repo.write(accepted.CONFIG, canonical(config))
        self.repo.write(accepted.WORKFLOW, canonical(definition()))
        self.repo.commit()

    def evaluate(self, context=None, root_keyword='accepted_policy_root'):
        registry = self.gate.prepare_test_gate()
        return gates.evaluate(self.gate.config, definition(), self.gate.bundle,
            self.gate.contracts, native.NOW, posting_collector_registry=registry,
            standards_context=context, **{root_keyword: self.repo.root})

    def test_enabled_final_gate_refuses_all_supplied_path_variants(self):
        for path in (accepted.STANDARD, None, 'docs/renamed.md', 'ABSENT'):
            for root_keyword in ('accepted_policy_root', 'repository'):
                for context in (None, {}, {'policy': None}):
                    with self.subTest(path=path, root=root_keyword, context=context):
                        if path == 'ABSENT':
                            self.gate.config.pop('coding_standards_file', None)
                        else:
                            self.gate.config['coding_standards_file'] = path
                        self.gate.rebind()
                        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
                            self.evaluate(context, root_keyword)

    def test_not_enrolled_final_gate_preserves_legacy_result(self):
        for path in (None, 'ABSENT'):
            config = deepcopy(self.config)
            config.pop('coding_standards_file')
            if path is None:
                config['coding_standards_file'] = None
            self.publish(config)
            self.assertEqual(self.evaluate()['conclusion'], 'READY_FOR_OWNER_AUTHORIZATION')

    def current_context(self):
        from agentic.coding_standards_host import StandardsHost, require_current_admission
        from agentic.safeio import Tree
        from agentic.canonical import fingerprint
        from test_awf314_standards_review import fixture
        self.gate.config['coding_standards_file'] = accepted.STANDARD
        binding = self.gate.rebind()
        custody = self.repo.temp / ('custody-' + uuid.uuid4().hex)
        custody.mkdir()
        tree = Tree(custody)
        self.addCleanup(tree.close)
        def acknowledge(task):
            return {key: task[key] for key in ('run_id', 'role', 'phase', 'binding',
                'snapshot_sha256', 'read_content_sha256', 'delivery_receipt_sha256')}
        host = StandardsHost(tree=tree, repository_root=self.repo.root, config=self.config,
            root_registration_sha256='e'*64, limits=dict(max_bytes=32768,
                max_words=4000, max_path_chars=512),
            lint_enrollment=dict(commands=[], dependencies={}),
            acknowledge=acknowledge, clock=lambda: native.NOW)
        # Keep the registered host alive for the retained weak driver reference.
        self.host = host
        paths = [item['path'] for item in self.gate.bundle['pr']['file_manifest']]
        contexts = []
        records = [('worker', self.gate.bundle['worker']), ('critic', self.gate.bundle['critic'])]
        records += [('specialist', item) for item in self.gate.bundle['specialists']]
        for role, record in records:
            run_id = record['run_id']
            admission = host.prepare(role=role, run_id=run_id, binding=binding, paths=paths)
            template, _ = fixture(role, run_id, binding=binding, paths=paths,
                accepted_config=self.config, workflow=definition())
            report = template['records'][run_id]['report']
            read = json.loads(admission.read_json)
            report.update(snapshot_sha256=read['snapshot_sha256'],
                read_content_sha256=read['read_content_sha256'],
                read_evidence=['urn:awf:coding-standards-read:' + sha256(admission.read_json)],
                lint=[], lint_not_applicable_reason='No enrolled project lint commands.')
            contexts.append(host.complete(admission, report))
        context = dict(contexts[0], records={run: value for item in contexts
            for run, value in item['records'].items()})
        context['_revalidate_admission'] = lambda: [require_current_admission(item) for item in contexts]
        return context

    def test_current_host_reads_and_reports_allow_enabled_gate(self):
        context = self.current_context()
        self.assertEqual(self.evaluate(context)['conclusion'], 'READY_FOR_OWNER_AUTHORIZATION')

    def test_missing_or_mismatched_enabled_report_refuses(self):
        context = self.current_context()
        run_id = self.gate.bundle['critic']['run_id']
        for change in ('missing', 'mismatched'):
            bad = dict(context, records=deepcopy(context['records']))
            if change == 'missing':
                bad['records'][run_id].pop('report')
            else:
                bad['records'][run_id]['report']['read_content_sha256'] = 'f'*64
            with self.subTest(change=change), self.assertRaisesRegex(
                    ValidationError, 'CODING_STANDARDS_REVIEW_INVALID'):
                self.evaluate(bad)

    def test_stale_accepted_policy_refuses_retained_enabled_evidence(self):
        context = self.current_context()
        self.repo.write(accepted.STANDARD, b'Updated accepted rules.\n')
        self.repo.commit()
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_POLICY_CHANGED'):
            self.evaluate(context)

    def test_cli_evaluate_refuses_enabled_default_even_with_supplied_null(self):
        self.gate.config['coding_standards_file'] = None
        self.gate.rebind()
        supplied = self.repo.temp / 'supplied.json'
        bundle = self.repo.temp / 'bundle.json'
        supplied.write_bytes(canonical(self.gate.config))
        bundle.write_bytes(canonical(self.gate.bundle))
        out, err = io.StringIO(), io.StringIO()
        with patch.object(cli, 'verify_installed', return_value='a'*64), \
                patch.object(cli, 'Contracts', return_value=self.gate.contracts), \
                patch.object(cli, '_load_cli_intake_assignment', return_value=(self.gate.config, None)), \
                redirect_stdout(out), redirect_stderr(err):
            result = cli.main(['--root', str(self.repo.root), 'evaluate',
                '--config', str(supplied), str(bundle), '--now', native.NOW,
                '--assignment-state', str(self.repo.temp / 'assignment.json')])
        self.assertEqual(result, 2)
        self.assertIn('CODING_STANDARDS_', err.getvalue() + out.getvalue())


class LintConfigurationTests(unittest.TestCase):
    def setUp(self):
        native.Fixture.setUpClass()
        self.config = deepcopy(native.Fixture.config0)
        self.contracts = native.Fixture.contracts

    def inspect(self):
        return configuration.inspect_config(self.config, definition(), self.contracts)

    def test_valid_lint_enrollment_runs_changed_files_and_reports(self):
        from agentic.coding_standards_policy import resolve_policy
        from agentic.coding_standards_host import StandardsHost
        from agentic.safeio import Tree
        repo = accepted.ReaderTests(methodName='runTest')
        repo.setUp()
        self.addCleanup(repo.doCleanups)
        self.config.update(coding_standards_file=accepted.STANDARD)
        command = 'python -B project_lint.py changed.py'
        runner_raw = b'import pathlib, sys\nassert pathlib.Path(sys.argv[1]).read_text() == "valid\\n"\nprint("checked " + sys.argv[1])\n'
        self.config['validation']['commands'] = [command]
        self.config['validation']['lint_command_indexes'] = [0]
        self.assertEqual(self.inspect()['status'], 'ACCEPTED')
        repo.run_git(repo.root, 'remote', 'set-url', 'origin',
            self.config['github']['host'] + '/' + self.config['github']['repository'] + '.git')
        repo.write(accepted.CONFIG, canonical(self.config))
        repo.write(accepted.WORKFLOW, canonical(definition()))
        repo.write('project_lint.py', runner_raw)
        repo.write('changed.py', b'valid\n')
        repo.commit()
        policy = resolve_policy(repo.root, self.config)
        custody = repo.temp / 'custody'
        custody.mkdir()
        with Tree(custody) as tree:
            host = StandardsHost(tree=tree, repository_root=repo.root, config=self.config,
                root_registration_sha256='e'*64, limits={'max_bytes': 32768,
                'max_words': 4000, 'max_path_chars': 512, 'max_dynamic_input_bytes': 1048576},
                lint_enrollment={'commands': [{'command_index': 0,
                    'command_sha256': sha256(command.encode()), 'covered_paths': ['changed.py']}],
                    'dependencies': {'project_lint.py': sha256(runner_raw)}},
                acknowledge=lambda task: {}, clock=lambda: native.NOW)
            enrollment, commands = host._lint(policy, ['changed.py'])
        # Fixture adapter preserves the accepted argv and pinned runner. It
        # executes the project's rule against changed input without a shell.
        argv = commands[0].split()
        self.assertEqual(argv.pop(0), 'python')
        result = subprocess.run([sys.executable, *argv], cwd=repo.root,
            capture_output=True, text=True, check=False)
        self.assertEqual(commands, [command])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), 'checked changed.py')
        from test_awf314_standards_review import fixture
        binding = dict(project_id=self.config['project']['id'],
            repository_id=self.config['github']['repository_id'], issue_id='EX-1',
            requirements_hash='a'*64, contract_hash='b'*64, policy_hash='c'*64,
            candidate_id='d'*64)
        context, binding = fixture('worker', paths=['changed.py'], binding=binding,
            accepted_config=self.config, workflow=definition())
        context['lint_enrollment'] = enrollment
        from agentic.canonical import fingerprint
        context['snapshot']['lint_declarations_sha256'] = fingerprint('coding-standards-lint', enrollment)
        read = context['records'][next(iter(context['records']))]['read']
        report = context['records'][read['run_id']]['report']
        read['snapshot_sha256'] = report['snapshot_sha256'] = fingerprint('coding-standards', context['snapshot'])
        report['read_evidence'] = ['urn:awf:coding-standards-read:' + sha256(canonical(read))]
        report['lint'][0].update(exit_code=result.returncode,
            status='PASS' if result.returncode == 0 else 'FAIL',
            validation_evidence=['urn:sha256:' + sha256(result.stdout.encode())])
        gates.validate_standards_review(context, role='worker', binding=binding,
            run_id=read['run_id'], paths=['changed.py'])
        repo.write('changed.py', b'invalid\n')
        failed = subprocess.run([sys.executable, *argv], cwd=repo.root,
            capture_output=True, text=True, check=False)
        self.assertNotEqual(failed.returncode, 0)
        report['lint'][0].update(exit_code=failed.returncode, status='FAIL')
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_REVIEW_INVALID'):
            gates.validate_standards_review(context, role='worker', binding=binding,
                run_id=read['run_id'], paths=['changed.py'])

    def test_invalid_lint_indexes_are_refused(self):
        for indexes in ([len(self.config['validation']['commands'])], [-1], [256], [0, 0],
                        [True], ['0'], list(range(33))):
            with self.subTest(indexes=indexes):
                self.config['validation']['lint_command_indexes'] = indexes
                report = self.inspect()
                self.assertEqual(report['status'], 'REJECTED')
                self.assertTrue(any(item['path'].startswith('$.validation.lint_command_indexes')
                    for item in report['unresolved']))

    @source_only.skip_unless_source_repo(source_only.SOURCE_ONLY_REASON,
        '.agentic/templates/source-config/PROJECT_CONFIG.yaml')
    def test_defaults_still_omit_lint_enrollment(self):
        for relative in ('.agentic/templates/source-config/PROJECT_CONFIG.yaml',
                         '.agentic/examples/PROJECT_CONFIG.yaml',
                         '.agentic/examples/unconfigured-project.yaml'):
            from agentic.canonical import load
            self.assertNotIn('lint_command_indexes', load(ROOT / relative)['validation'])
        before = canonical(self.config)
        self.assertEqual(self.inspect()['status'], 'ACCEPTED')
        self.assertEqual(canonical(self.config), before)


if __name__ == '__main__':
    unittest.main()
