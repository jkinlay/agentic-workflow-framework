"""W8 regressions: measured rough rates, observational starts and JSON wiring."""
from copy import deepcopy
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch

import source_only
from agentic import ValidationError
from agentic.canonical import sha256
from agentic.reporting.usage_creation import CreationCoordinator
from agentic.reporting.usage_live import UsageServices, RunUsageStore
from agentic.reporting.usage_store import ForecastStore
from test_awf316_usage_metadata import SCOPE, START, estimate, member, sample
from test_awf316_forecast_store import verified
from test_awf316_existing_reports import OPERATING
from test_reference_controller_adapter import _base_config, FakeRunner, FakeClock, _dispatch_payload

ROOT = Path(__file__).resolve().parents[2]


def creation_host(config, runner=None):
    """Offline process/HTTP host behind the real pinned CLI adapter loader."""
    from test_reference_controller_adapter import FakeHttp
    class Http(FakeHttp):
        def respond(self, method, url, *, body):
            if method == 'POST' and url.endswith('/rest/api/3/issue'):
                self.created_fields = json.loads(body)['fields']
                # Forecast preparation must already be durable before provider
                # mutation; this asserts ordering at the actual HTTP boundary.
                if config['test_reporting_on']:
                    store = ForecastStore(config['usage']['forecasts'])
                    if store.preparation('create-1') is None:
                        raise AssertionError('forecast prepared after POST')
                return 201, json.dumps(dict(id='100', key='EX-42'))
            if url.endswith('/issue/EX-42?fields=project,created'):
                return 200, json.dumps(dict(id='100', key='EX-42', fields=dict(
                    project=dict(id='project-1'), created=START)))
            if url.endswith('/issue/EX-42?fields=assignee,project,updated'):
                return 200, json.dumps(dict(id='100', key='EX-42', fields=dict(
                    project=dict(id='project-1', key='EX'), updated=START,
                    assignee=dict(accountId='fixture-person', displayName='Jira Display'))))
            if url.endswith('/issue/EX-42?fields=project,parent,labels,components,issuetype,summary'):
                return 200, json.dumps(dict(id='100', key='EX-42', fields=dict(
                    project=dict(id='project-1', key='EX'), labels=self.created_fields.get('labels', []),
                    components=self.created_fields.get('components', []), parent=self.created_fields.get('parent'),
                    issuetype=dict(name='Task', hierarchyLevel=0), summary='Synthetic ticket')))
            if '/issue/EX-10?' in url:
                return 200, json.dumps(dict(id='10', key='EX-10', fields=dict(
                    project=dict(id='project-1', key='EX'), labels=[], components=[],
                    issuetype=dict(name='Epic', hierarchyLevel=1), summary='Synthetic epic')))
            return super().respond(method, url, body=body)
    namespace = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))
    return namespace['build_adapters']({**config, '_runner': runner or FakeRunner(), '_clock': FakeClock(START),
                                       '_http_transport': Http()})


def cycle_host(config):
    from test_awf242_controller_wiring import ObservedBudgetHost
    from test_reference_controller_adapter import _ticket
    from test_continuous_controller_planning import planning_fixture_inputs, planning_resource_inputs
    from agentic.continuous_controller import ContinuousControllerStore
    item = dict(_ticket('OPERATING_CONFIG.yaml'), ticket='EX-42')
    class Host(ObservedBudgetHost):
        def observe_budget_admission(self, binding, selected):
            observed = super().observe_budget_admission(binding, selected)
            # Match the shipped subprocess host's allocated execution identity.
            observed['request']['agent_id'] = binding['session_id']
            return observed
    host = Host(inventory=[item])
    adapters = creation_host(config, host)
    binding = dict(project_id=config['github']['project_id'], repository_id='101', scope_sha256='a' * 64)
    helper = ContinuousControllerStore(Path(config['codex']['run_record_directory']).parent / 'helper.sqlite3', ['A'])
    governance = json.loads(Path(config['observations']['accepted_project_config']['path']).read_text())
    inputs = planning_fixture_inputs([item], helper, 1, binding=binding, now=START)
    inputs.update(planning_resource_inputs(1))
    for key, value in inputs.items():
        if callable(value):
            adapters[key] = value
    adapters['reporting_providers'] = {'slack': {}}
    return adapters


class W8Tests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='awf316-w8-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.operating = deepcopy(OPERATING)
        self.operating['reporting'] = dict(mode='slack')

    def coordinator(self):
        return CreationCoordinator(ForecastStore(self.root / 'forecasts.sqlite3'),
            verify_cohort=verified, verify_creation=verified, generic_fallback=True)

    def test_live_rates_zero_one_five_nine_ten(self):
        from fractions import Fraction
        for count in (0, 1, 5, 9, 10):
            with self.subTest(samples=count):
                samples = [sample(i) for i in range(count)]
                forecast = self.coordinator().preview(estimate=estimate(), membership=member(),
                    made_at=START, samples=samples)['forecast']
                if count:
                    expected = Fraction(sum(s['actual_tokens'] for s in samples) * 3600,
                                        sum(s['effort_seconds'] for s in samples))
                    self.assertEqual(dict(numerator=expected.numerator, denominator=expected.denominator),
                                     forecast['rate_tokens_per_hour'])
                    self.assertIn(str(count) + ' finished comparable measured tickets', forecast['basis'])
                    self.assertNotIn('generic', forecast['basis'])
                    self.assertEqual(count, forecast['sample_count'])
                else:
                    self.assertIn('generic', forecast['basis'])
                    self.assertEqual(0, forecast['sample_count'])
                self.assertEqual('MEASURED' if count == 10 else 'ROUGH', forecast['method'])

    def test_observer_failure_launches_once_and_retry_uses_durable_observation(self):
        config = _base_config(self.root)
        runner = FakeRunner()
        services = UsageServices(RunUsageStore(self.root / 'usage-runs.sqlite3'), self.coordinator(),
            observe_run_context=Mock(side_effect=OSError('unavailable')), verify_run_context=verified,
            clock=lambda: START, jira_enabled=False, ledger=self.root / 'ledger',
            enrollments=self.root / 'enrollments', observe_report_records=lambda: {})
        adapters = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))['build_adapters'](
            {**config, '_runner': runner, '_clock': FakeClock(START), '_usage_services': services})
        adapters['configure_usage'](self.operating)
        payload = _dispatch_payload('w8-context-failure')
        adapters['dispatch_ticket'](payload)
        record = json.loads((Path(config['codex']['run_record_directory']) / (payload['dispatch_id'] + '.json')).read_text())
        self.assertEqual('UNATTRIBUTED', record['usage_start']['status'])
        self.assertEqual(record['launch_nonce'], record['usage_start']['run_id'])
        with self.assertRaisesRegex(ValidationError, 'Dispatch already has a durable run record; reconcile by observation'):
            adapters['dispatch_ticket'](payload)
        self.assertEqual(1, len(runner.launches))

    def test_factory_rejects_equivalent_store_paths_before_observation(self):
        from agentic.reporting.usage_factory import build_usage_services
        observer = Mock(return_value={k: SCOPE[k] for k in ('project_id', 'repository_id', 'tenant_id')})
        source = Mock(side_effect=AssertionError('source read'))
        usage = dict(ledger=str(self.root / 'ledger'), enrollments=str(self.root / 'enrollments'),
            forecasts=str(self.root / 'unused' / '..' / 'ledger'), runs=str(self.root / 'runs'),
            records={}, contexts={})
        with self.assertRaisesRegex(ValidationError, 'USAGE_STORE_COLLISION'):
            build_usage_services(usage, self.operating, clock=lambda: START,
                worktree_roots=(), identity=observer, source=source)
        observer.assert_not_called()
        source.assert_not_called()
        self.assertEqual([], list(self.root.iterdir()))

    def test_production_factory_off_and_missing_stores_do_not_read(self):
        from agentic.reporting.usage_factory import build_usage_services
        source = Mock(side_effect=AssertionError('dormant source read'))
        for operating, usage in ((dict(reporting=dict(mode='off')), {'runs': 'invalid'}),
                                 (self.operating, {}), (self.operating, None)):
            self.assertIsNone(build_usage_services(usage, operating, clock=lambda: START,
                worktree_roots=(), identity={}, source=source))
        source.assert_not_called()

    def test_off_sqlite_options_read_nothing_and_preserve_head_output(self):
        entry = runpy.run_path(str(ROOT / '.agentic/scripts/token_report.py'))['main']
        output = io.StringIO()
        with patch('agentic.reporting.usage_entry._file', side_effect=AssertionError('OFF read')), redirect_stdout(output):
            self.assertEqual(0, entry(['--metadata-store', str(self.root / 'missing-metadata'),
                '--attribution-store', str(self.root / 'missing-runs')], default_root=self.root))
        self.assertEqual('ACCOUNTING_OFF | no sources read; collection unchanged\n', output.getvalue())
        self.assertEqual([], list(self.root.iterdir()))

    def test_json_adapter_factory_and_cli_sqlite_report(self):
        from awf316_fixtures import databases, bundle, run
        from agentic.reporting.usage_contracts import record_digest
        config = _base_config(self.root)
        accepted = json.loads(Path(config['observations']['accepted_project_config']['path']).read_text())
        config['github']['project_id'] = accepted['project']['id']
        scope = dict(SCOPE, project_id=accepted['project']['id'], repository_id='101', tenant_id='cloud-1', ticket_id='EX-42', issue_id='100')
        row = run(key='EX-42')
        row['project_id'] = scope['project_id']
        request = json.loads(row['request'])
        request['_budget_binding']['project_id'] = scope['project_id']
        row['request'] = json.dumps(request)
        ledger, enrollments = databases(self.root, rows=[row])
        coverage = bundle()
        coverage['scope'] = {k: scope[k] for k in coverage['scope']}
        coverage['tickets'][0]['ticket_id'] = scope['ticket_id']
        records = self.root / 'records.json'
        records.write_text(json.dumps(coverage), encoding='utf-8')
        contexts = self.root / 'contexts.json'
        contexts.write_text(json.dumps({scope['ticket_id']: dict(scope=scope, membership=member(), observed_at=START)}), encoding='utf-8')
        config['usage'] = dict(ledger=str(ledger), enrollments=str(enrollments),
            forecasts=str(self.root / 'forecasts.sqlite3'), runs=str(self.root / 'usage-runs.sqlite3'),
            records=dict(path=str(records), sha256=sha256(records.read_bytes())),
            contexts=dict(path=str(contexts), sha256=sha256(contexts.read_bytes())))
        # The factory consumes JSON, with only the existing host process/clock
        # replaced. No UsageServices instance or executable provider is injected.
        config = json.loads(json.dumps(config))
        namespace = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))
        adapters = namespace['build_adapters']({**config, '_runner': FakeRunner(), '_clock': FakeClock(START)})
        services = adapters['configure_usage'](self.operating)
        self.assertIsInstance(services, UsageServices)
        services.start(dict(run_id='r1', ticket=scope['ticket_id']))
        prepared = services.creation.prepare(estimate=estimate(scope=scope), membership=member(), made_at=START)
        receipt = dict(kind='ticket_created', version=1, creation_id=scope['creation_id'],
            preparation_digest=record_digest(prepared), scope=scope, created_at=START,
            observed_at=START, evidence_id='fixture-creation')
        # Creation verification remains an executable adapter responsibility.
        services.creation.verify_creation = verified
        services.creation.bind(receipt)
        before = {p: p.read_bytes() for p in self.root.iterdir() if p.is_file()}
        entry = runpy.run_path(str(ROOT / '.agentic/scripts/token_report.py'))['main']
        output = io.StringIO()
        with redirect_stdout(output):
            result = entry(['--accounting', 'on', '--ledger', str(ledger), '--enrollments', str(enrollments),
                '--records', str(records), '--metadata-store', config['usage']['forecasts'],
                '--attribution-store', config['usage']['runs'], '--format', 'json'], default_root=Path(config['codex']['worktree_root']))
        self.assertEqual(0, result)
        report = json.loads(output.getvalue())
        self.assertEqual(100, report['projects'][0]['usage']['actual_tokens'])
        self.assertEqual('ROUGH', report['tickets'][0]['forecast_history']['revisions'][0]['method'])
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(0, entry(['--accounting', 'on', '--ledger', str(ledger), '--enrollments', str(enrollments),
                '--records', str(records), '--metadata-store', config['usage']['forecasts'],
                '--attribution-store', config['usage']['runs']], default_root=Path(config['codex']['worktree_root'])))
        self.assertIn('sample count: 0', output.getvalue())
        self.assertIn('illustrative generic rates', output.getvalue())
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.iterdir() if p.is_file()})

    def test_shipped_controller_creation_prepares_before_post_and_off_is_identical(self):
        import os
        from types import SimpleNamespace
        config = _base_config(self.root)
        accepted_path = Path(config['observations']['accepted_project_config']['path'])
        accepted = json.loads(accepted_path.read_text())
        accepted['jira']['scope'].update(allow_entire_project=False, included_epics=[],
            labels_any=['awf-created'], components_any=[], selector_mode='all')
        accepted_path.write_text(json.dumps(accepted), encoding='utf-8')
        config['observations']['accepted_project_config']['sha256'] = sha256(accepted_path.read_bytes())
        config['github']['project_id'] = accepted['project']['id']
        scope = dict(SCOPE, project_id=accepted['project']['id'], repository_id='101', tenant_id='cloud-1')
        config['usage'] = {k: str(self.root / (k + '.sqlite3')) for k in ('ledger', 'enrollments', 'forecasts', 'runs')}
        config['usage'].update(records=dict(path=str(self.root / 'absent-records'), sha256='a' * 64),
                               contexts=dict(path=str(self.root / 'absent-contexts'), sha256='b' * 64))
        wrapper = self.root / 'reviewed-host.py'
        wrapper.write_text('from test_awf316_w8 import creation_host as build_adapters\n', encoding='utf-8')
        request = self.root / 'creation.json'
        request.write_text(json.dumps(dict(operation_id='create-1', fields=dict(project=dict(id='project-1'),
            issuetype=dict(name='Task'), summary='Synthetic ticket', labels=['awf-created']), preparation=dict(estimate=estimate(scope=scope),
            membership=member(), made_at=START))), encoding='utf-8')
        cli = runpy.run_path(str(ROOT / '.agentic/scripts/continuous_controller.py'))['main']
        arguments = ['--state', str(self.root / 'controller.sqlite3'), '--stream', 'A', '--worktree-root',
            config['codex']['worktree_root'], '--project-config', str(accepted_path), '--adapter-module', str(wrapper),
            '--adapter-sha256', sha256(wrapper.read_bytes()), '--adapter-config', str(self.root / 'adapter.json'),
            'ticket-create', '--request', str(request), '--repository-root', str(ROOT)]
        outputs = []
        # First OFF creates the ticket but no usage state. A second independent
        # operation with reporting ON creates its forecast via the same CLI.
        for enabled in (False, True):
            config['test_reporting_on'] = enabled
            (self.root / 'adapter.json').write_text(json.dumps(config), encoding='utf-8')
            operating = deepcopy(self.operating)
            if not enabled:
                operating['reporting']['mode'] = 'off'
            if enabled:
                # Retain the first provider journal untouched; use a separate
                # controller run-record directory for this independent project.
                config['codex']['run_record_directory'] = str(self.root / 'runs-on')
                (self.root / 'adapter.json').write_text(json.dumps(config), encoding='utf-8')
            output = io.StringIO()
            with patch('agentic.operating.read_operating', return_value=SimpleNamespace(config=operating, provenance={})), \
                    patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}), redirect_stdout(output):
                if not enabled:
                    original = request.read_bytes()
                    outside = json.loads(original)
                    outside['fields']['labels'] = []
                    request.write_text(json.dumps(outside), encoding='utf-8')
                    with self.assertRaisesRegex(ValidationError, 'Ticket creation scope is not admitted'):
                        cli(arguments)
                    self.assertEqual([], list(Path(config['codex']['run_record_directory']).glob('ticket-create-*.json')))
                    request.write_bytes(original)
                self.assertEqual(0, cli(arguments))
            outputs.append(output.getvalue())
            if not enabled:
                self.assertFalse(any(Path(config['usage'][k]).exists() for k in ('ledger', 'enrollments', 'forecasts', 'runs')))
            else:
                snapshot = ForecastStore(config['usage']['forecasts']).snapshot()
                self.assertEqual(1, len(snapshot['forecasts']))
                self.assertEqual('EX-42', snapshot['forecasts'][0]['scope']['ticket_id'])
                # Idempotent retry never prepares or posts another ticket.
                with patch('agentic.operating.read_operating', return_value=SimpleNamespace(config=operating, provenance={})), \
                        patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}), redirect_stdout(io.StringIO()):
                    self.assertEqual(0, cli(arguments))
                self.assertEqual(snapshot, ForecastStore(config['usage']['forecasts']).snapshot())
        self.assertEqual(outputs[0], outputs[1])

    def test_creation_honors_epic_component_all_and_any_scope_without_broadening(self):
        import os
        cases = [
            (['EX-10'], [], [], 'all', dict(parent=dict(key='EX-10')), True),
            ([], [], ['7'], 'all', dict(components=[dict(id='7')]), True),
            (['EX-10'], ['awf-created'], ['7'], 'all', dict(parent=dict(key='EX-10'),
                labels=['awf-created'], components=[dict(id='7')]), True),
            (['EX-10'], ['awf-created'], ['7'], 'all', dict(parent=dict(key='EX-10'), labels=['awf-created']), False),
            (['EX-10'], ['awf-created'], ['7'], 'any', dict(labels=['awf-created']), True),
            ([], [], ['7'], 'all', dict(components=[dict(id='8')]), False),
        ]
        for index, (epics, labels, components, mode, extra, admitted) in enumerate(cases):
            with self.subTest(case=index):
                root = self.root / str(index)
                root.mkdir()
                config = _base_config(root)
                config.update(usage={}, test_reporting_on=False)
                accepted_path = Path(config['observations']['accepted_project_config']['path'])
                accepted = json.loads(accepted_path.read_text())
                accepted['jira']['scope'].update(allow_entire_project=False, included_epics=epics,
                    labels_any=labels, components_any=components, selector_mode=mode)
                accepted_path.write_text(json.dumps(accepted), encoding='utf-8')
                config['observations']['accepted_project_config']['sha256'] = sha256(accepted_path.read_bytes())
                adapters = creation_host(config)
                request = dict(operation_id='scope-case', preparation=None, fields=dict(
                    project=dict(id='project-1'), issuetype=dict(name='Task'), summary='Synthetic ticket', **extra))
                with patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}):
                    if admitted:
                        self.assertEqual(dict(id='100', key='EX-42'), adapters['create_ticket'](request))
                    else:
                        with self.assertRaisesRegex(ValidationError, 'Ticket creation scope is not admitted'):
                            adapters['create_ticket'](request)
                        self.assertEqual([], list(Path(config['codex']['run_record_directory']).glob('ticket-create-*.json')))

    def test_cli_cycle_creation_and_report_share_live_stores(self):
        import os
        from datetime import datetime, timezone
        from agentic import operating as op
        from agentic.budgeting import fresh_settings
        from agentic.model_routing import policy_from_config, select_route
        from test_awf242_controller_wiring import ObservedBudgetHost
        from test_model_routing import capabilities
        from settings_pr_fixtures import publish_fixture_settings, fixture_repository
        config = _base_config(self.root)
        accepted_path = Path(config['observations']['accepted_project_config']['path'])
        governance = json.loads(accepted_path.read_text())
        governance['jira']['scope']['allow_entire_project'] = True
        governance['controller'].update(dispatch_enabled=True, auto_dispatch=True,
            auto_request_critic=True, auto_resume_amendments=True)
        governance['github'].update(expected_actor_id=1001, expected_actor_login='smoke-user', auth_profile='smoke')
        governance['merge_gate']['trusted_owner_ids'] = [1002]
        config['github']['project_id'] = governance['project']['id']
        accepted_path.write_text(json.dumps(governance), encoding='utf-8')
        config['observations']['accepted_project_config']['sha256'] = sha256(accepted_path.read_bytes())
        operating = op.default_operating(governance['execution']['model_routing'])
        operating['budgeting'] = dict(fresh_settings(), accounting_enabled=True)
        operating['reporting'] = dict(mode='slack', bindings=[dict(project=governance['project']['id'],
            repository='101', scope_revision='a' * 64, platform='slack',
            destination='approved-slack', revision='1', secret_ref='env:REPORT_TOKEN')])
        repository = self.root / 'controller-project'
        publish_fixture_settings(self, repository, governance, operating)
        selected = select_route(policy_from_config(governance), ObservedBudgetHost().observe_budget_admission(
            dict(ticket_id='EX-42', role='worker'), None)['request'], capabilities(),
            operating=op.read_operating(repository, governance), governance=governance)
        config['codex']['roles']['writer'].update(model=selected['model'], reasoning_effort=selected['reasoning_effort'])
        scope = dict(SCOPE, project_id=governance['project']['id'], repository_id='101', tenant_id='cloud-1', ticket_id='EX-42', issue_id='100')
        coverage = dict(version=1, scope={k: scope[k] for k in ('project_id', 'repository_id', 'tenant_id')},
            tickets=[dict(ticket_id='EX-42', epic_id='E-1', completed=False)], coverage_start=START, coverage_gaps=[])
        records, contexts = self.root / 'records.json', self.root / 'contexts.json'
        records.write_text(json.dumps(coverage), encoding='utf-8')
        contexts.write_text(json.dumps({'EX-42': dict(scope=scope, membership=member(), observed_at=START)}), encoding='utf-8')
        config['usage'] = dict(ledger=str(self.root / 'routing.sqlite3'), enrollments=str(self.root / 'routing.enrollment.sqlite'),
            forecasts=str(self.root / 'forecasts.sqlite3'), runs=str(self.root / 'usage-runs.sqlite3'),
            records=dict(path=str(records), sha256=sha256(records.read_bytes())),
            contexts=dict(path=str(contexts), sha256=sha256(contexts.read_bytes())))
        config['test_reporting_on'] = True
        adapter_config = self.root / 'adapter.json'
        adapter_config.write_text(json.dumps(config), encoding='utf-8')
        wrapper = self.root / 'reviewed-host.py'
        wrapper.write_text('from test_awf316_w8 import cycle_host as build_adapters\n', encoding='utf-8')
        common = ['--state', str(self.root / 'controller.sqlite3'), '--stream', 'A', '--worktree-root', config['codex']['worktree_root'],
            '--project-config', str(accepted_path), '--adapter-module', str(wrapper), '--adapter-sha256', sha256(wrapper.read_bytes()),
            '--adapter-config', str(adapter_config), '--budget-ledger', config['usage']['ledger']]
        request = self.root / 'creation.json'
        request.write_text(json.dumps(dict(operation_id='create-1', fields=dict(project=dict(id='project-1'),
            issuetype=dict(name='Task'), summary='Synthetic ticket'), preparation=dict(estimate=estimate(scope=scope),
            membership=member(), made_at=START))), encoding='utf-8')
        cli = runpy.run_path(str(ROOT / '.agentic/scripts/continuous_controller.py'))['main']
        binding = self.root / 'binding.json'
        binding.write_text(json.dumps(dict(project_id=scope['project_id'], repository_id='101', scope_sha256='a' * 64)), encoding='utf-8')
        observed = fixture_repository(repository)
        class LedgerClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromisoformat(START.replace('Z', '+00:00')).astimezone(tz or timezone.utc)
        cycle_output = io.StringIO()
        with patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}), \
                patch('agentic.protected_settings.refresh_default_policy', return_value=dict(status='UNCHANGED')), \
                patch('agentic.model_routing.datetime', LedgerClock):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(0, cli(common + ['ticket-create', '--request', str(request), '--repository-root', str(repository)], default_root=repository))
            with redirect_stdout(cycle_output):
                self.assertEqual(0, cli(common + ['cycle', '--inventory-binding', str(binding), '--repository-root', str(repository),
                    '--repository-head-sha', observed['repository_head_sha'], '--repository-tree-sha', observed['repository_tree_sha'], '--now', START], default_root=repository))
        result = json.loads(cycle_output.getvalue())
        self.assertEqual(1, len(result['dispatch_receipts']), result['errors'])
        attrs = RunUsageStore(config['usage']['runs']).snapshot()
        self.assertEqual(1, len(attrs))
        self.assertEqual('EX-42', attrs[0]['scope']['ticket_id'])
        from agentic.reporting.observations import usage_snapshot
        snapshot = usage_snapshot(ledger=config['usage']['ledger'], enrollments=config['usage']['enrollments'],
            metadata=config['usage']['forecasts'], attribution_store=config['usage']['runs'], operating=operating,
            records=coverage, worktree_roots=(repository,))
        self.assertEqual('AVAILABLE', snapshot['status'], snapshot)
        report_cli = runpy.run_path(str(ROOT / '.agentic/scripts/token_report.py'))['main']
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(0, report_cli(['--accounting', 'on', '--ledger', config['usage']['ledger'], '--enrollments', config['usage']['enrollments'],
                '--records', str(records), '--metadata-store', config['usage']['forecasts'], '--attribution-store', config['usage']['runs'],
                '--format', 'json'], default_root=repository))
        report = json.loads(output.getvalue())
        self.assertEqual(100, report['projects'][0]['usage']['actual_tokens'])
        self.assertEqual('ROUGH', report['tickets'][0]['forecast_history']['revisions'][0]['method'])
        self.assertTrue(any(p.get('display_name') == 'Jira Display' and p['usage']['actual_tokens'] == 100
                            for p in report['persons']))


if __name__ == '__main__':
    unittest.main()
