"""AWF-316 W7 production ports, using offline trusted-host doubles."""
from copy import deepcopy
import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch
import source_only
from agentic import ValidationError
from agentic.reporting.usage_live import UsageServices, RunUsageStore, configure_usage_services
from agentic.reporting.usage_creation import CreationCoordinator
from agentic.reporting.usage_store import ForecastStore
from agentic.reporting.usage_contracts import record_digest
from test_awf316_usage_metadata import SCOPE, START, LATER, estimate, member, sample
from test_awf316_forecast_store import verified
from test_reference_controller_adapter import _base_config, FakeClock, FakeRunner, FakeHttp
ROOT = Path(__file__).resolve().parents[2]

class LiveWiringTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='w7-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runs = RunUsageStore(self.root / 'runs.sqlite3')
        self.forecasts = ForecastStore(self.root / 'forecasts.sqlite3')
        self.context = dict(scope=deepcopy(SCOPE), membership=member(), observed_at=START)
        self.services = UsageServices(self.runs, CreationCoordinator(self.forecasts,
            verify_cohort=verified, verify_creation=verified, generic_fallback=True),
            observe_run_context=lambda request: deepcopy(self.context), verify_run_context=verified,
            clock=lambda: START, jira_enabled=False)

    def test_freeze_once_reassignment_and_sprint_rollover_only_affect_later_run(self):
        first = self.services.start(dict(run_id='r1', ticket=SCOPE['ticket_id']))
        self.context['membership']['epic_id'] = 'E-later'
        self.context['membership']['sprint_id'] = 'S-later'
        self.context['membership']['sprint_status'] = 'KNOWN'
        self.context['membership']['sprint_plan_digest'] = 'b' * 64
        self.assertEqual(first, self.services.start(dict(run_id='r1', ticket=SCOPE['ticket_id'])))
        second = self.services.start(dict(run_id='r2', ticket=SCOPE['ticket_id']))
        self.assertNotEqual(first['membership']['epic_id'], second['membership']['epic_id'])
        self.assertNotEqual(first['membership']['sprint_id'], second['membership']['sprint_id'])
        self.assertEqual('UNKNOWN', second['membership']['assignee']['status'])
        self.assertEqual(2, len(self.runs.snapshot()))

    def test_off_or_absent_stores_never_calls_factory(self):
        factory = Mock(side_effect=AssertionError('dormant'))
        self.assertIsNone(configure_usage_services({'reporting': {'mode': 'off'}}, factory))
        self.assertIsNone(configure_usage_services({'reporting': {'mode': 'slack'}}, None))
        factory.assert_not_called()

    def test_start_keeps_real_source_time_and_refuses_future_context(self):
        self.context['observed_at'] = LATER
        with self.assertRaises(ValidationError):
            self.services.start(dict(run_id='r1', ticket=SCOPE['ticket_id']))
        self.assertFalse(self.runs.path.exists())

    def test_slow_assignee_read_does_not_block_or_reuse_stale_sprint_context(self):
        late = '2026-11-01T10:00:31Z'
        self.services.clock = lambda: late
        self.services.jira_enabled = True
        self.services.verify_assignee = verified
        for observed in (False, True):
            self.services.observe_assignee = lambda request, **kwargs: (
                dict(status='OBSERVED', request=request, observed_at=late, assignee=member()['assignee'])
                if observed else dict(status='UNKNOWN', reason='JIRA_UNAVAILABLE', observed_at=None))
            run_id = 'slow-known' if observed else 'slow-unknown'
            result = self.services.start(dict(run_id=run_id, ticket=SCOPE['ticket_id']))
            self.assertEqual('KNOWN' if observed else 'UNKNOWN', result['membership']['assignee']['status'])
            self.assertIsNone(result['membership']['epic_id'])
            self.assertEqual('UNKNOWN', result['membership']['sprint_status'])
            self.assertIsNone(result['membership']['sprint_id'])
            self.assertIsNone(result['membership']['sprint_plan_digest'])
            self.assertEqual(START, self.runs.get(run_id)['sources']['context']['observed_at'])

    def test_retry_different_ticket_refuses_without_refresh(self):
        self.services.start(dict(run_id='r1', ticket=SCOPE['ticket_id']))
        self.services.observe_run_context = Mock(side_effect=AssertionError('retry refreshed'))
        with self.assertRaises(ValidationError):
            self.services.start(dict(run_id='r1', ticket='OTHER-1'))

    def test_creation_port_idempotent_and_intake_not_creation(self):
        prepared = self.services.creation.prepare(estimate=estimate(), membership=member(), made_at=START)
        receipt = dict(kind='ticket_created', version=1, creation_id=SCOPE['creation_id'],
            preparation_digest=record_digest(prepared), scope=SCOPE, created_at=START,
            observed_at=START, evidence_id='creation-evidence')
        self.services.observe_creations = lambda: [receipt]
        self.services.creations()
        self.services.creations()
        self.assertEqual(1, len(self.forecasts.snapshot()['forecasts']))
        self.services.observe_creations = lambda: [dict(receipt, kind='intake_assignment')]
        with self.assertRaises(ValidationError):
            self.services.creations()

    def test_forecast_verified_history_else_labelled_generic_else_unavailable(self):
        item = estimate()
        prepared = self.services.creation.preview(estimate=item, membership=member(), made_at=START)
        self.assertEqual('ROUGH', prepared['forecast']['method'])
        self.assertIn('generic', prepared['forecast']['basis'])
        missing = self.services.creation.preview(estimate=dict(item, difficulty=None), membership=member(), made_at=START)
        self.assertEqual('UNAVAILABLE', missing['forecast']['method'])
        history = self.services.creation.preview(estimate=item, membership=member(), made_at=START,
            samples=[sample(i) for i in range(10)])
        self.assertEqual('MEASURED', history['forecast']['method'])

    def test_adapter_observation_authenticated_bounded_retained_disabled_no_request(self):
        ns = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))
        config = _base_config(self.root)
        config['usage'] = {}
        http = FakeHttp()
        build = lambda: ns['build_adapters']({**config, '_http_transport': http, '_runner': FakeRunner(), '_clock': FakeClock(START)})
        adapters = build()
        observe = adapters['observe_usage_assignee']
        self.assertEqual('UNKNOWN', observe(dict(scope=SCOPE, run_id='r1'), jira_enabled=False)['status'])
        self.assertEqual([], http.calls)

    @source_only.skip_unless_source_repo()
    def test_generators_register_closed_contracts_and_optional_refs(self):
        ns = runpy.run_path(str(ROOT / 'scripts/generate_contracts.py'))
        schemas = ns['catalog']()
        for name in ('ticket-estimate', 'token-forecast', 'ticket-attribution-observation', 'run-attribution', 'usage-report'):
            self.assertFalse(schemas[name]['additionalProperties'])
        for name in ('estimate_ref', 'forecast_ref'):
            self.assertIn(name, schemas['ticket-contract']['properties'])
            self.assertNotIn(name, schemas['ticket-contract']['required'])

    @source_only.skip_unless_source_repo()
    def test_controller_prompt_routes_read_only_usage_under_budget(self):
        text = (ROOT / 'scripts/prompt_templates/controller.md').read_text(encoding='utf-8')
        self.assertIn('token-report', text)
        self.assertLessEqual(len(text.split()), 350)

    def test_authenticated_adapter_read_retains_source_and_verifies_exact_bytes(self):
        from agentic.canonical import sha256
        ns = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))
        config = _base_config(self.root)
        config['usage'] = {}
        accepted = json.loads(Path(config['observations']['accepted_project_config']['path']).read_text())
        config['github']['project_id'] = accepted['project']['id']
        scope = dict(SCOPE, project_id=accepted['project']['id'], repository_id='101', tenant_id='cloud-1',
                     issue_id='100', ticket_id='EX-42')
        class AssigneeHttp(FakeHttp):
            def request(self, method, url, **kwargs):
                if url.endswith('?fields=assignee,project,updated'):
                    self.calls.append((method, url, kwargs['headers'], kwargs['body']))
                    return 200, json.dumps(dict(id='100', key='EX-42', fields=dict(
                        project=dict(id='project-1', key='EX'), updated=START,
                        assignee=dict(accountId='private-person', displayName='Jira Person', emailAddress='excluded'))))
                return super().request(method, url, **kwargs)
        http = AssigneeHttp()
        adapters = ns['build_adapters']({**config, '_http_transport': http, '_runner': FakeRunner(), '_clock': FakeClock(START)})
        with patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}):
            source = adapters['observe_usage_assignee'](dict(scope=scope, run_id='r1'))
        self.assertEqual('OBSERVED', source['status'])
        self.assertEqual('Jira Person', source['assignee']['display_name'])
        self.assertNotIn('emailAddress', str(source))
        self.assertEqual(record_digest(source['response']), source['response_digest'])
        self.assertEqual('VERIFIED', adapters['verify_usage_assignee'](source)['status'])
        source['observed_at'] = LATER
        with self.assertRaises(ValidationError):
            adapters['verify_usage_assignee'](source)
        self.assertTrue(all(call[0] == 'GET' for call in http.calls))
        self.assertTrue(any(call[1].endswith('?fields=assignee,project,updated') for call in http.calls))

    def test_assignee_reassignment_is_frozen_per_run_with_source_time_preserved(self):
        self.services.jira_enabled = True
        source_time = '2026-11-01T09:59:59Z'
        source = dict(status='OBSERVED', observed_at=source_time, assignee=member()['assignee'])
        self.services.observe_assignee = lambda request, **kwargs: dict(deepcopy(source), request=deepcopy(request))
        self.services.verify_assignee = verified
        first = self.services.start(dict(run_id='r1', ticket=SCOPE['ticket_id']))
        source['assignee']['person_id'] = 'person-2'
        source['assignee']['display_name'] = 'Later Person'
        second = self.services.start(dict(run_id='r2', ticket=SCOPE['ticket_id']))
        self.assertNotEqual(first['membership']['assignee'], second['membership']['assignee'])
        self.assertEqual(first, self.services.start(dict(run_id='r1', ticket=SCOPE['ticket_id'])))
        retained = self.runs.get('r1')
        self.assertEqual(source_time, retained['sources']['assignee']['observed_at'])
        self.assertNotEqual(source_time, first['started_at'])

    def test_live_snapshot_joins_all_four_stores_without_writes(self):
        from awf316_fixtures import databases, bundle
        from test_awf316_existing_reports import OPERATING
        self.services.ledger, self.services.enrollments = databases(self.root)
        self.services.observe_report_records = bundle
        self.services.start(dict(run_id='r1', ticket=SCOPE['ticket_id']))
        prepared = self.services.creation.prepare(estimate=estimate(), membership=member(), made_at=START)
        self.services.creation.bind(dict(kind='ticket_created', version=1, creation_id=SCOPE['creation_id'],
            preparation_digest=record_digest(prepared), scope=SCOPE, created_at=START,
            observed_at=START, evidence_id='creation-evidence'))
        operating = deepcopy(OPERATING)
        operating['reporting'] = dict(mode='slack', bindings=[dict(project='p1', repository='repo',
            scope_revision='scope', platform='slack', destination='approved-slack', revision='1', secret_ref='env:REPORT_TOKEN')])
        before = {p: p.read_bytes() for p in self.root.iterdir() if p.is_file()}
        snapshot = self.services.snapshot(operating)
        self.assertEqual('AVAILABLE', snapshot['status'])
        self.assertEqual(100, snapshot['report']['projects'][0]['usage']['actual_tokens'])
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.iterdir() if p.is_file()})

    @source_only.skip_unless_source_repo()
    def test_generated_contracts_accept_core_records_and_reject_extra_fields(self):
        from jsonschema import Draft202012Validator
        from test_awf316_usage_metadata import prediction, attribution, report
        from agentic.reporting.usage_assignee import assignee_observation
        schemas = runpy.run_path(str(ROOT / 'scripts/generate_contracts.py'))['catalog']()
        values = {'ticket-estimate': estimate(), 'token-forecast': prediction(), 'run-attribution': attribution(),
                  'usage-report': report(), 'ticket-attribution-observation': dict(assignee_observation(
                      scope=SCOPE, run_id='r1', started_at=START, observed_at=None,
                      jira_enabled=False, provider_project_id=None, project_key=None))}
        for name, value in values.items():
            with self.subTest(name=name):
                validator = Draft202012Validator(schemas[name])
                self.assertEqual([], list(validator.iter_errors(value)))
                self.assertTrue(list(validator.iter_errors(dict(value, untrusted=True))))

    def test_stale_assignee_read_stays_unknown_and_disabled_never_calls_port(self):
        callback = Mock(side_effect=AssertionError('disabled request'))
        self.services.observe_assignee = callback
        self.services.start(dict(run_id='disabled', ticket=SCOPE['ticket_id']))
        callback.assert_not_called()
        self.services.jira_enabled = True
        self.services.verify_assignee = verified
        self.services.observe_assignee = lambda request, **kwargs: dict(status='OBSERVED', request=request,
            observed_at='2026-11-01T09:00:00Z', assignee=member()['assignee'])
        result = self.services.start(dict(run_id='stale', ticket=SCOPE['ticket_id']))
        self.assertEqual('UNKNOWN', result['membership']['assignee']['status'])

    def test_reference_launch_invokes_run_start_port_before_launch(self):
        from test_awf316_existing_reports import OPERATING
        from test_reference_controller_adapter import _dispatch_payload
        config = _base_config(self.root)
        self.context['scope']['ticket_id'] = 'AWF-51'
        self.services.ledger, self.services.enrollments = self.root / 'ledger', self.root / 'enrollments'
        self.services.observe_report_records = lambda: {}
        events = []
        start = self.services.start
        self.services.start = lambda request: (events.append('start'), start(request))[1]
        class Runner(FakeRunner):
            def launch(self, *args, **kwargs):
                events.append('launch')
                return super().launch(*args, **kwargs)
        adapters = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))['build_adapters'](
            {**config, '_runner': Runner(), '_clock': FakeClock(START), '_usage_services': self.services})
        operating = deepcopy(OPERATING)
        operating['reporting'] = dict(mode='slack')
        self.assertIs(self.services, adapters['configure_usage'](operating))
        adapters['dispatch_ticket'](_dispatch_payload('usage-start'))
        self.assertEqual(['start', 'launch'], events)
        self.assertEqual(1, len(self.runs.snapshot()))

    @source_only.skip_unless_source_repo()
    def test_production_cycle_off_never_configures_usage(self):
        from test_continuous_controller import (production_controller_cycle, ticket, NOW,
            INVENTORY_BINDING, REPOSITORY, inventory_observation, dispatch_receipt)
        from test_continuous_controller_planning import planning_fixture_inputs
        from agentic.continuous_controller import ContinuousControllerStore
        store = ContinuousControllerStore(self.root / 'controller.sqlite3', ['A'])
        items = [ticket('EX-1', 1)]
        callback = Mock(side_effect=AssertionError('OFF usage callback'))
        production_controller_cycle(store, **planning_fixture_inputs(items, store, 1,
            binding=INVENTORY_BINDING, now=NOW), now=NOW, host_capacity=1,
            inventory_binding=INVENTORY_BINDING, **REPOSITORY,
            observe_inventory=lambda: inventory_observation(NOW, items),
            dispatch_ticket=lambda payload: dispatch_receipt(payload, NOW),
            observe_dispatch=lambda payload: self.fail('no prior launch'),
            deliver_status=lambda digest: dict(delivery_id=digest['delivery_id'], status='DELIVERED', observed_at=NOW),
            configure_usage=callback)
        callback.assert_not_called()

    @source_only.skip_unless_source_repo()
    def test_release_audit_pins_usage_domain_versions_without_exempting_framework_contracts(self):
        audit = runpy.run_path(str(ROOT / 'scripts/publish_release.py'))['version_problems']
        self.assertEqual([], audit(ROOT))
        fixture = self.root / 'release-source'
        domains = ('run-attribution', 'ticket-attribution-observation', 'ticket-estimate', 'token-forecast')
        paths = ['VERSION', '.agentic/lib/agentic/__init__.py', '.agentic/workflow-version.yaml',
            'README.md', 'CHANGELOG.md', 'global/awf-portable/SKILL.md', 'MANIFEST.json',
            '.agentic/schemas/ticket-contract.schema.json']
        paths += ['.agentic/schemas/' + name + '.schema.json' for name in domains]
        for relative in paths:
            target = fixture / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / relative).read_bytes())
        self.assertEqual([], audit(fixture))
        for name in domains:
            path = fixture / '.agentic/schemas' / (name + '.schema.json')
            original = path.read_bytes()
            for wrong in (2, 3, True, 1.0, '1'):
                value = json.loads(original)
                value['properties']['version']['const'] = wrong
                path.write_text(json.dumps(value), encoding='utf-8', newline='\n')
                with self.subTest(contract=name, revision=repr(wrong)):
                    self.assertIn('schema constant disagreement: .agentic/schemas/' + name
                        + '.schema.json#version', audit(fixture))
            path.write_bytes(original)
        legacy = fixture / '.agentic/schemas/ticket-contract.schema.json'
        value = json.loads(legacy.read_bytes())
        value['properties']['schema_version']['const'] = 2
        legacy.write_text(json.dumps(value), encoding='utf-8', newline='\n')
        self.assertIn('schema constant disagreement: .agentic/schemas/ticket-contract.schema.json#schema_version', audit(fixture))
        unknown = fixture / '.agentic/schemas/unregistered-domain.schema.json'
        unknown.write_text(json.dumps(dict(properties=dict(version=dict(const=1)))), encoding='utf-8', newline='\n')
        self.assertIn('schema constant disagreement: .agentic/schemas/unregistered-domain.schema.json#version', audit(fixture))

    def test_snapshot_off_and_missing_sources_have_no_input_reads(self):
        self.services.observe_report_records = Mock(side_effect=AssertionError('OFF read'))
        self.assertIsNone(self.services.snapshot({'reporting': {'mode': 'off'}}))
        self.assertIsNone(self.services.snapshot({'reporting': {'mode': 'slack'}}))
        self.services.observe_report_records.assert_not_called()
