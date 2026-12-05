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

    def test_unenrolled_layouts_preserve_byte_identical_gate(self):
        config = deepcopy(self.config)
        config.pop('coding_standards_file')
        self.publish(config)
        self.gate.config.pop('coding_standards_file', None)
        self.gate.rebind()
        registry = self.gate.prepare_test_gate()
        def result():
            with patch.object(gates.uuid, 'uuid4', return_value=uuid.UUID(int=1)):
                return canonical(gates.evaluate(self.gate.config, definition(), self.gate.bundle,
                    self.gate.contracts, native.NOW, posting_collector_registry=registry,
                    accepted_policy_root=self.repo.root))
        baseline = result()
        commit = self.repo.run_git(self.repo.root, 'rev-parse', accepted.REF).decode()
        self.repo.run_git(self.repo.root, 'update-ref', 'refs/remotes/origin/develop', commit)
        for url in (config['github']['host'] + '/' + config['github']['repository'] + '.git',
                    'https://github.com/mirror/other.git',
                    'ssh://git@github.com/' + config['github']['repository'] + '.git'):
            for head in (accepted.REF, 'refs/remotes/origin/develop', None):
                with self.subTest(url=url, head=head):
                    self.repo.run_git(self.repo.root, 'remote', 'set-url', 'origin', url)
                    if head is None:
                        self.repo.run_git(self.repo.root, 'symbolic-ref', '--delete',
                            'refs/remotes/origin/HEAD')
                    else:
                        self.repo.run_git(self.repo.root, 'symbolic-ref',
                            'refs/remotes/origin/HEAD', head)
                    self.assertEqual(result(), baseline)

    def test_reviewed_base_enrollment_survives_missing_or_disagreeing_origin_head(self):
        for head in (None, 'refs/remotes/origin/develop'):
            for supplied in (None, 'ABSENT'):
                with self.subTest(head=head, supplied=supplied):
                    self.repo.run_git(self.repo.root, 'symbolic-ref',
                        'refs/remotes/origin/HEAD', accepted.REF)
                    if head is None:
                        self.repo.run_git(self.repo.root, 'symbolic-ref', '--delete',
                            'refs/remotes/origin/HEAD')
                    else:
                        # The alternate ref and working bytes both opt out.
                        disabled = deepcopy(self.config)
                        disabled.pop('coding_standards_file')
                        self.repo.write(accepted.CONFIG, canonical(disabled) +
                            (b'\n' if supplied is None else b'\n\n'))
                        commit = self.repo.commit(publish=False)
                        self.repo.run_git(self.repo.root, 'update-ref', head, commit)
                        self.repo.run_git(self.repo.root, 'symbolic-ref',
                            'refs/remotes/origin/HEAD', head)
                    if supplied is None:
                        self.gate.config['coding_standards_file'] = None
                    else:
                        self.gate.config.pop('coding_standards_file', None)
                    self.gate.rebind()
                    with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_EVIDENCE_MISSING'):
                        self.evaluate()

    def test_batch_gate_passes_current_standards_context_and_refuses_missing(self):
        import test_merge_train_batch_gate as batch
        from agentic.canonical import fingerprint
        candidate = self.gate.bundle['candidate']
        candidate['tested_merge_sha'] = candidate['head_sha']
        for check in self.gate.bundle['ci']['checks']:
            check['tested_commit_sha'] = candidate['head_sha']
        context = self.current_context()
        posting = self.gate.prepare_test_gate()
        provider = {key: candidate[key] for key in ('host', 'repository', 'repository_id')}
        generation = dict(format='awf-merge-train-generation-1', batch_id='standards-batch',
            target_branch=candidate['target_base_branch'], target_sha=candidate['target_base_sha'],
            generation=1, provider_identity=provider,
            sources=[dict(pr_number=candidate['pr_number'] + 1, head_sha='1'*40,
                tree_sha='2'*40, admission_evidence_sha256='3'*64)],
            authorization_scope='CONSTRUCTION_ONLY', may_publish=False, may_merge=False)
        generation['generation_id'] = fingerprint('merge_train_generation', generation)
        # Reuse the registered observation adapter, without its unrelated
        # Tier 3 history mutations. The normal gate remains the native fixture.
        observer = batch.BatchGateTests(methodName='runTest')
        observer.config, observer.provider = self.gate.config, provider
        observer.events, observer.corrupt = [], None
        options = dict(generation=generation, observer_id='batch-observer',
            observer_registry={'batch-observer': observer.registration()},
            posting_collector_registry=posting, accepted_policy_root=self.repo.root)
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_EVIDENCE_MISSING'):
            gates.evaluate_batch_final_gate(self.gate.config, definition(), self.gate.bundle,
                self.gate.contracts, native.NOW, **options)
        result = gates.evaluate_batch_final_gate(self.gate.config, definition(), self.gate.bundle,
            self.gate.contracts, native.NOW, standards_context=context, **options)
        self.assertEqual(result['conclusion'], 'READY_FOR_OWNER_AUTHORIZATION')


    def test_integration_queue_passes_current_context_and_refuses_missing(self):
        import test_integration_queue as queue
        from types import SimpleNamespace
        config = deepcopy(queue.PROJECT_CONFIG)
        config['coding_standards_file'] = accepted.STANDARD
        self.config = config
        self.repo.run_git(self.repo.root, 'remote', 'set-url', 'origin',
            config['github']['host'] + '/' + config['github']['repository'] + '.git')
        self.publish(config)
        def initial_gate(c, workflow, bundle, contracts, now, **options):
            self.gate = SimpleNamespace(config=c, bundle=bundle,
                rebind=lambda: gates.expected_binding(c, workflow, bundle))
            self.context = self.current_context()
            return gates.evaluate(c, workflow, bundle, contracts, now,
                standards_context=self.context, accepted_policy_root=self.repo.root, **options)
        self.enterContext(patch.object(queue, 'PROJECT_CONFIG', config))
        with patch.object(queue, 'evaluate', side_effect=initial_gate):
            (state, bundle, gate, request, authorization, delta, c, contracts,
             posting, delta_registry, mode_registry) = queue.trusted_readiness()
        options = dict(config=c, contracts=contracts, posting_collector_registry=posting,
            delta_review_observer_registry=delta_registry, mode_observer_registry=mode_registry,
            now=queue.GATE_NOW, accepted_policy_root=self.repo.root)
        args = (state, 7, bundle, gate, request, authorization, delta)
        missing = queue.integration_status(*args, **options)
        self.assertEqual(missing['status'], 'pending')
        self.assertIn('CODING_STANDARDS_EVIDENCE_MISSING', missing['reason'])
        ready = queue.integration_status(*args, standards_context=self.context, **options)
        self.assertEqual(ready['status'], 'success', ready)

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

    def test_real_retained_enrollment_refuses_unobserved_root_after_supplied_removal(self):
        context = self.current_context()
        self.gate.config.pop('coding_standards_file', None)
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_UNOBSERVED'):
            gates.final_gate_standards_context(self.gate.config, None, context)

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

    def test_float_lint_index_names_the_setting(self):
        self.config['validation']['lint_command_indexes'] = [0.0]
        report = self.inspect()
        self.assertEqual(report['status'], 'REJECTED')
        self.assertTrue(any(item['path'].startswith('$.validation.lint_command_indexes')
            for item in report['unresolved']), report['unresolved'])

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
