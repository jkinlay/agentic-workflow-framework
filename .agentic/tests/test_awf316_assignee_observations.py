"""Run-start assignee trust boundary over existing Jira GET record shapes."""
from copy import deepcopy
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch

import source_only  # noqa: F401
from agentic import ValidationError
from agentic.reporting.usage_assignee import assignee_observation, attribution_input
from agentic.reporting.usage_contracts import record_digest
from awf316_fixtures import ISSUE, PROVIDER, SCOPE, START, receipt, member


def observe(**changes):
    values = dict(scope=SCOPE, run_id='r1', started_at=START, observed_at=START,
                  jira_enabled=True, provider=PROVIDER, issue=ISSUE,
                  provider_project_id='project-1', project_key='T', verify=receipt)
    values.update(changes)
    return assignee_observation(**values)


class AssigneeObservationTests(unittest.TestCase):
    """Positive raw-response cases await the adapter slice described in ISSUE."""

    def test_disabled_jira_needs_no_provider_identifiers(self):
        verify = Mock(side_effect=AssertionError('disabled Jira must not verify'))
        result = observe(jira_enabled=False, provider_project_id=None, project_key=None,
                         provider=None, issue=None, verify=verify)
        self.assertEqual(('UNKNOWN', 'JIRA_DISABLED'),
                         (result['assignee']['status'], result['reason']))
        verify.assert_not_called()

    def test_verifier_request_distinguishes_boolean_from_integer(self):
        # Future adapter evidence: today's readers never carry fields.assignee.
        issue = deepcopy(ISSUE)
        issue['fields']['assignee']['active'] = True
        def forged(request):
            result = receipt(request)
            result['request']['issue']['fields']['assignee']['active'] = 1
            return result
        with self.assertRaisesRegex(ValidationError, 'USAGE_ASSIGNEE_VERIFIER_MISMATCH'):
            observe(issue=issue, verify=forged)

    def test_jira_updated_timestamp_accepts_its_native_offset_form(self):
        issue = deepcopy(ISSUE)
        issue['fields']['updated'] = '2026-11-01T10:00:00.000+0000'
        self.assertEqual('KNOWN', observe(issue=issue)['assignee']['status'])

    def test_caller_mutation_during_verification_cannot_change_projection(self):
        issue = deepcopy(ISSUE)
        def verify(request):
            result = receipt(request)
            issue['fields']['assignee']['displayName'] = 'Unverified replacement'
            return result
        self.assertEqual('Jira Display', observe(issue=issue, verify=verify)['assignee']['display_name'])

    def test_existing_get_shapes_bind_response_scope_and_run(self):
        verifier = Mock(side_effect=receipt)
        result = observe(verify=verifier)
        self.assertEqual('KNOWN', result['assignee']['status'])
        self.assertEqual('opaque-person', result['assignee']['person_id'])
        self.assertEqual('Jira Display', result['assignee']['display_name'])
        request = verifier.call_args.args[0]
        self.assertEqual(record_digest(ISSUE), request['response_digest'])
        self.assertEqual(ISSUE, request['issue'])
        self.assertEqual(SCOPE, request['scope'])
        self.assertNotIn('private-account-1', str(result))
        self.assertNotIn('emailAddress', str(result))

    def test_null_assignee_is_distinct_from_missing(self):
        issue = deepcopy(ISSUE)
        issue['fields']['assignee'] = None
        self.assertEqual('UNASSIGNED', observe(issue=issue)['assignee']['status'])
        del issue['fields']['assignee']
        self.assertEqual('UNKNOWN', observe(issue=issue)['assignee']['status'])

    def test_disabled_and_absent_never_call_verifier(self):
        verify = Mock(side_effect=AssertionError('must stay dormant'))
        for changes, reason in ((dict(jira_enabled=False), 'JIRA_DISABLED'),
                                (dict(issue=None), 'JIRA_UNAVAILABLE')):
            result = observe(verify=verify, **changes)
            self.assertEqual(('UNKNOWN', reason), (result['assignee']['status'], result['reason']))
            self.assertIsNone(result['evidence_id'])
        verify.assert_not_called()

    def test_digest_names_and_worker_flags_establish_no_trust(self):
        for verify in (None, lambda request: dict(status='VERIFIED'),
                       lambda request: dict(receipt(request), verified=True)):
            with self.subTest(verify=verify), self.assertRaises(ValidationError):
                observe(verify=verify)

    def test_mismatched_receipt_refuses_every_binding(self):
        for key in ('scope', 'run_id', 'started_at', 'observed_at', 'response_digest', 'provider', 'issue'):
            def forged(request):
                result = receipt(request)
                result['request'][key] = 'different'
                return result
            with self.subTest(key=key), self.assertRaises(ValidationError):
                observe(verify=forged)

    def test_issue_tenant_project_and_key_mismatches_refuse(self):
        cases = []
        for field in ('id', 'key'):
            issue = deepcopy(ISSUE)
            issue[field] = 'other'
            cases.append(dict(issue=issue))
        for field in ('id', 'key'):
            issue = deepcopy(ISSUE)
            issue['fields']['project'][field] = 'other'
            cases.append(dict(issue=issue))
        for field in ('cloud_id', 'project_id', 'project_key'):
            cases.append(dict(provider=dict(PROVIDER, **{field: 'other'})))
        for changes in cases:
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                observe(**changes)

    def test_stale_missing_and_denied_fields_are_unknown_never_unassigned(self):
        for issue in (dict(ISSUE, fields={}), dict(ISSUE, fields=dict(ISSUE['fields'], assignee={})),
                      dict(ISSUE, fields=dict(ISSUE['fields'], assignee={'displayName': 'Name only'}))):
            # Missing project identity cannot be admitted as the requested issue.
            if not issue['fields']:
                with self.assertRaises(ValidationError):
                    observe(issue=issue)
            else:
                self.assertEqual('UNKNOWN', observe(issue=issue)['assignee']['status'])
        old = observe(observed_at='2026-11-01T09:59:00Z')
        self.assertEqual('UNKNOWN', old['assignee']['status'])
        self.assertEqual('NOT_AT_RUN_START', old['reason'])

    def test_future_observation_and_updated_time_refuse(self):
        with self.assertRaises(ValidationError):
            observe(observed_at='2026-11-01T10:01:00Z')
        issue = deepcopy(ISSUE)
        issue['fields']['updated'] = '2026-11-01T10:01:00Z'
        with self.assertRaises(ValidationError):
            observe(issue=issue)

    def test_missing_updated_time_cannot_establish_freshness(self):
        issue = deepcopy(ISSUE)
        del issue['fields']['updated']
        result = observe(issue=issue)
        self.assertEqual(('UNKNOWN', 'JIRA_UPDATE_TIME_MISSING'),
                         (result['assignee']['status'], result['reason']))

    def test_unknown_does_not_reuse_supplied_person_or_memberships(self):
        result = attribution_input(observe(jira_enabled=False), record_id='a1', membership=member())
        self.assertIsNone(result['observed_at'])
        self.assertEqual('UNKNOWN', result['membership']['assignee']['status'])
        self.assertIsNone(result['membership']['epic_id'])

    def test_reassignment_is_a_new_run_start_and_never_mutates_old_input(self):
        first = observe()
        before = deepcopy(first)
        issue = deepcopy(ISSUE)
        issue['fields']['assignee']['displayName'] = 'Later Display'
        second = observe(run_id='retry', issue=issue,
                         verify=lambda request: dict(receipt(request), person_id='opaque-later'))
        a = attribution_input(first, record_id='a1', membership=member())
        b = attribution_input(second, record_id='a2', membership=member())
        self.assertEqual(before, first)
        self.assertEqual(('Jira Display', 'Later Display'),
                         (a['membership']['assignee']['display_name'], b['membership']['assignee']['display_name']))
        self.assertEqual(('r1', 'retry'), (a['run_id'], b['run_id']))

    def test_output_is_closed_and_malformed_observations_refuse(self):
        result = observe()
        for forged in (dict(result, trusted=True), dict(result, response_digest='bad'),
                       dict(result, assignee=dict(status='KNOWN', person_id=None, display_name='Forged'))):
            with self.subTest(forged=forged), self.assertRaises(ValidationError):
                attribution_input(forged, record_id='a1', membership=member())

    def test_verifier_cannot_mutate_retained_sources(self):
        issue = deepcopy(ISSUE)
        def verify(request):
            result = receipt(request)
            request['issue']['fields']['assignee']['displayName'] = 'Changed'
            return result
        result = observe(issue=issue, verify=verify)
        self.assertEqual(ISSUE, issue)
        self.assertEqual('Jira Display', result['assignee']['display_name'])


class AdapterReaderObservationTests(unittest.TestCase):
    """Actual readers over offline transport; never fabricated reader outputs."""

    def setUp(self):
        from test_reference_controller_adapter import _base_config, FakeClock, FakeHttp, FakeRunner, NOW
        self.scratch = tempfile.TemporaryDirectory(prefix='awf316-reader-')
        self.addCleanup(self.scratch.cleanup)
        self.http = FakeHttp()
        config = _base_config(Path(self.scratch.name))
        adapter = Path(__file__).resolve().parents[1] / 'adapters/reference_controller_adapter.py'
        self.ports = runpy.run_path(str(adapter))['build_adapters']({
            **config, '_http_transport': self.http, '_clock': FakeClock(), '_runner': FakeRunner()})
        self.environment = patch.dict(os.environ, AWF_JIRA_TOKEN='synthetic-reader-fixture')
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.scope = dict(SCOPE, tenant_id='cloud-1', issue_id='100', ticket_id='EX-42')
        self.inputs = dict(scope=self.scope, run_id='r1', started_at=NOW, observed_at=NOW,
                           jira_enabled=True, provider_project_id='project-1', project_key='EX',
                           provider=self.ports['observe_provider_identity']())

    def test_real_identity_and_policy_readers_have_unknown_assignee(self):
        verify = Mock(side_effect=AssertionError('no assignee evidence to verify'))
        for reader in ('observe_issue_identity', 'observe_issue_policy'):
            with self.subTest(reader=reader):
                record = self.ports[reader]('EX-42')
                result = assignee_observation(**self.inputs, issue=record, verify=verify)
                self.assertEqual(('UNKNOWN', 'ASSIGNEE_UNAVAILABLE'),
                                 (result['assignee']['status'], result['reason']))
                self.assertIsNone(result['evidence_id'])
                self.assertIsNone(result['observed_at'])
                frozen = attribution_input(result, record_id='a1', membership=member())
                self.assertEqual('UNKNOWN', frozen['membership']['assignee']['status'])
                self.assertIsNone(frozen['membership']['epic_id'])
        verify.assert_not_called()
        issue_requests = [url for method, url, _, _ in self.http.calls if '/issue/' in url]
        self.assertEqual(2, len(issue_requests))
        self.assertTrue(issue_requests[0].endswith('?fields=key'))
        self.assertTrue(issue_requests[1].endswith('?fields=project,parent,labels,components,issuetype,summary'))
        self.assertTrue(all(method == 'GET' for method, _, _, _ in self.http.calls))

    def test_real_reader_identity_mismatches_are_not_unknown(self):
        for reader in ('observe_issue_identity', 'observe_issue_policy'):
            record = self.ports[reader]('EX-42')
            record['issue_key'] = 'EX-99'
            with self.subTest(reader=reader), self.assertRaises(ValidationError):
                assignee_observation(**self.inputs, issue=record)

    def test_real_policy_snapshot_mismatches_are_not_unknown(self):
        for key in ('issue_id', 'project_key'):
            record = self.ports['observe_issue_policy']('EX-42')
            record['snapshot'][key] = 'foreign'
            with self.subTest(key=key), self.assertRaises(ValidationError):
                assignee_observation(**self.inputs, issue=record)
