"""Admission and credential-field regressions from the slice 9 second look."""
import contextlib
import io
import json
from pathlib import Path
import uuid
import unittest
from unittest.mock import patch

import test_awf319_readback_hygiene as hygiene
from agentic import ValidationError
from agentic.jira_plan_writes import safe_retained


class RetentionSecondLookTests(unittest.TestCase):
    setUp = hygiene.ReadbackHygieneTests.setUp
    write = hygiene.ReadbackHygieneTests.write
    sha = hygiene.ReadbackHygieneTests.sha
    request = hygiene.ReadbackHygieneTests.request
    sign = hygiene.ReadbackHygieneTests.sign
    approval = hygiene.ReadbackHygieneTests.approval
    verify = hygiene.ReadbackHygieneTests.verify
    authorize = hygiene.ReadbackHygieneTests.authorize
    deliver = hygiene.ReadbackHygieneTests.deliver
    retained = hygiene.ReadbackHygieneTests.retained
    assert_clean = hygiene.ReadbackHygieneTests.assert_clean

    def test_admission_refusals_are_static_across_provider_values_and_surfaces(self):
        from agentic.cli import main
        from agentic.jira_plan import canonical_bytes
        self.authorize()
        nonce = uuid.uuid4().hex
        markers = ('field-value-' + nonce, 'person-' + nonce + '@example.invalid',
                   'https://example.invalid/provider/' + nonce, 'account-id-' + nonce)
        for error_type in (ValidationError, KeyError, TypeError, ValueError, AttributeError, OverflowError):
            refusals = []
            for marker in markers:
                with self.subTest(error_type=error_type.__name__, marker=marker):
                    def prepare(steps, *, capability=None):
                        raise error_type(marker)
                    ports = dict(self.ports, prepare_plan_apply=prepare)
                    with patch.object(self, 'ports', ports):
                        with self.assertRaises(ValidationError) as caught:
                            self.deliver()
                    refusal = str(caught.exception)
                    refusals.append(refusal)
                    self.assertIn('PLAN_APPLY_ADMISSION_REFUSED', refusal)
                    with patch('agentic.canonical.now_text', return_value=hygiene.joined.NOW), \
                            patch('agentic.jira_plan_commands._apply_ports', return_value=ports), \
                            contextlib.redirect_stderr(io.StringIO()) as stderr, \
                            contextlib.redirect_stdout(io.StringIO()) as stdout:
                        code = main(['--root', str(self.root), 'jira-plan', 'apply',
                                     '--plan', 'plan.json', '--approval', 'approval.json'])
                    self.assertEqual(2, code)
                    self.assertEqual('', stdout.getvalue())
                    self.assertIn(refusal, stderr.getvalue())
                    # Include every retained artifact and the public digest of
                    # the returned refusal, without depending on redaction patterns.
                    digest = canonical_bytes({'refusal': refusal}).decode()
                    self.assert_clean(markers, [refusal, stderr.getvalue(), digest])
                    self.assertEqual([], self.http.posts)
            self.assertEqual([refusals[0]] * len(markers), refusals)

    def test_nested_credential_fields_are_dropped_and_safe_records_keep_their_bytes(self):
        nonce = uuid.uuid4().hex
        names = ('token', 'password', 'Authorization', 'cookie', 'api_key',
                 'API-KEY', 'ApiKey', 'x-api-key', 'access_token', 'client_secret',
                 'bearer', 'refreshToken', 'session_cookie', 'TOKEN_value',
                 'password-hash', 'proxyAuthorization', 'x-client-secret')
        for name in names:
            with self.subTest(name=name):
                marker = 'opaque-' + nonce
                payload = {'safe': [{'nested': {name: marker, 'summary': 'Approved'}},
                                    {name: [{'summary': marker}], 'status': 'OK'}]}
                expected = {'safe': [{'nested': {'summary': 'Approved'}}, {'status': 'OK'}]}
                result = safe_retained(payload, self.c['jira'])
                self.assertEqual(expected, result)
                self.assertNotIn(marker, json.dumps(result))
                self.assertEqual(expected, safe_retained(result, self.c['jira']))
        self.authorize()
        report = self.deliver()
        self.assertEqual('APPLIED', report['status'])
        values = [report] + [json.loads(path.read_bytes()) for path in
                             Path(self.c['codex']['run_record_directory']).glob('plan-write-*.json')]
        for value in values:
            self.assertEqual(json.dumps(value), json.dumps(safe_retained(value, self.c['jira'])))


if __name__ == '__main__':
    unittest.main()
