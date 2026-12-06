"""SEC-1: unapproved provider data never crosses the retention boundary."""
from copy import deepcopy
import contextlib
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import uuid

import test_awf319_join as joined
import test_awf319_jira_write_ports as writes
from agentic import ValidationError
from agentic.jira_plan_writes import safe_retained, value_sha256


class ReadbackHygieneTests(unittest.TestCase):
    setUp = joined.JoinTests.setUp
    write = joined.JoinTests.write
    sha = joined.JoinTests.sha
    request = joined.JoinTests.request
    sign = joined.JoinTests.sign
    approval = joined.JoinTests.approval
    verify = joined.JoinTests.verify
    authorize = joined.JoinTests.authorize
    deliver = joined.JoinTests.deliver

    def markers(self):
        nonce = uuid.uuid4().hex
        return ('gh' + 'p_' + nonce, str(Path(tempfile.gettempdir()) / nonce),
                'provider-' + nonce + '\n' + 'trace-' + uuid.uuid4().hex)

    def retained(self):
        roots = (self.root, Path(self.c['codex']['run_record_directory']),
                 Path(os.environ['AWF_STATE_HOME']))
        return [(p, p.read_bytes()) for root in roots for p in root.rglob('*') if p.is_file()]

    def assert_clean(self, markers, report):
        documents = self.retained() + [('report', json.dumps(report).encode())]
        for name, raw in documents:
            for marker in markers:
                # Cover both raw SQLite text and escaped JSON representations.
                self.assertNotIn(marker.encode(), raw, str(name))
                self.assertNotIn(json.dumps(marker)[1:-1].encode(), raw, str(name))

    def contaminate(self, markers, *, outcome='success', selected=False):
        original = self.http.respond
        payload = '\n'.join(markers)
        def respond(method, url, *, body):
            status, raw = original(method, url, body=body)
            value = json.loads(raw) if raw else {}
            if isinstance(value, dict):
                value['customfield_99999'] = payload
                if 'fields' in value:
                    value['fields']['customfield_99999'] = payload
                    value['fields']['project']['displayName'] = payload
                    if method == 'GET' and self.http.posts and selected:
                        value['fields']['summary'] = payload
                # Also exercise transient CREATED records, nested Sprint
                # memberships, Release bodies and link metadata.
                for member in value.get('fields', {}).get(writes.FIELDS['sprint'], []) or []:
                    member['goal'] = payload
                for link in value.get('fields', {}).get('issuelinks', []):
                    link['outwardIssue']['fields'] = {'description': payload}
                if method == 'GET' and '/issue/' in url and self.http.posts:
                    if outcome == 'mismatch':
                        value['fields']['summary'] = payload
                    elif outcome == 'unknown':
                        # The committed POST succeeded, but its read-back did
                        # not reach the adapter. Never repeat that POST.
                        raise TimeoutError(payload)
            return status, json.dumps(value)
        self.http.respond = respond

    def exercise(self, outcome):
        markers = self.markers()
        self.authorize()
        self.contaminate(markers, outcome=outcome)
        with patch.dict(os.environ, {'AWF_JIRA_TOKEN': markers[0]}):
            report = self.deliver()
            self.assertEqual('APPLIED' if outcome == 'success' else 'STOPPED', report['status'])
            if outcome != 'success':
                self.assertEqual('OBSERVED_MISMATCH' if outcome == 'mismatch' else 'UNKNOWN_OUTCOME',
                                 report['stopped'][0]['outcome'])
            posts = deepcopy(self.http.posts)
            self.assert_clean(markers, report)
            replay = self.deliver()
            self.assertEqual(posts, self.http.posts)
            self.assert_clean(markers, replay)

    def test_joined_success_drops_unapproved_fields_from_every_record_and_report(self):
        self.exercise('success')

    def test_joined_mismatch_hashes_unexpected_values_and_never_reissues(self):
        self.exercise('mismatch')

    def test_joined_unknown_outcome_drops_unapproved_fields_and_never_reissues(self):
        self.exercise('unknown')

    def test_requested_issue_fields_are_explicit_and_operation_specific(self):
        self.authorize()
        requested = []
        original = self.http.respond
        def respond(method, url, *, body):
            if method == 'GET' and '/rest/api/3/issue/' in url:
                fields = parse_qs(urlsplit(url).query).get('fields', [''])[0].split(',')
                self.assertNotIn('*all', fields)
                self.assertNotIn('*', fields)
                self.assertTrue(all(fields))
                requested.append(set(fields))
            return original(method, url, body=body)
        self.http.respond = respond
        self.assertEqual('APPLIED', self.deliver()['status'])
        self.assertTrue(any('issuelinks' in fields and 'summary' not in fields for fields in requested))
        self.assertTrue(any(writes.FIELDS['sprint'] in fields and 'summary' not in fields for fields in requested))
        self.assertTrue(any({writes.FIELDS[k] for k in ('team', 'start_date', 'story_points')} <= fields
                            for fields in requested))

    def test_mismatch_evidence_names_field_and_hashes_raw_value(self):
        markers = self.markers()
        self.authorize()
        self.contaminate(markers, selected=True)
        report = self.deliver()
        self.assertEqual('OBSERVED_MISMATCH', report['stopped'][0]['outcome'])
        digest = sha256(json.dumps('\n'.join(markers), sort_keys=True, separators=(',', ':'),
                                   ensure_ascii=False).encode()).hexdigest()
        records = [json.loads(p.read_bytes()) for p in Path(self.c['codex']['run_record_directory']).glob('plan-write-*.json')]
        stopped = [r for r in records if r['status'] == 'STOPPED']
        self.assertTrue(stopped)
        for record in stopped:
            self.assertEqual(digest, record['read_back']['fields']['summary']['sha256'])
        self.assert_clean(markers, report)

    def test_admission_parsing_errors_disclose_no_provider_values(self):
        from agentic.cli import main
        self.authorize()
        for error_type in (KeyError, TypeError, ValueError, AttributeError, OverflowError, ValidationError):
            with self.subTest(error_type=error_type.__name__):
                markers = self.markers()
                provider_value = '\n'.join(markers)
                issue = self.http.issue('EX-10', 'Epic')
                issue['fields']['summary'] = provider_value
                self.http.issues['EX-10'] = issue
                def prepare(steps, *, capability=None):
                    # A provider read succeeds, but its parser cannot use the
                    # returned value. None of that value may become a reason.
                    _, raw = self.http.respond('GET', '/rest/api/3/issue/EX-10', body=None)
                    raise error_type(json.loads(raw)['fields']['summary'])
                ports = dict(self.ports, prepare_plan_apply=prepare)
                with patch.dict(os.environ, {'AWF_JIRA_TOKEN': markers[0]}), \
                        patch('agentic.canonical.now_text', return_value=joined.NOW), \
                        patch('agentic.jira_plan_commands._apply_ports', return_value=ports), \
                        contextlib.redirect_stderr(io.StringIO()) as stderr, \
                        contextlib.redirect_stdout(io.StringIO()) as stdout:
                    with patch.object(self, 'ports', ports):
                        with self.assertRaises(ValidationError) as caught:
                            self.deliver()
                    code = main(['--root', str(self.root), 'jira-plan', 'apply',
                                 '--plan', 'plan.json', '--approval', 'approval.json'])
                self.assertIs(type(caught.exception), ValidationError)
                self.assertEqual(2, code)
                self.assertEqual('', stdout.getvalue())
                self.assert_clean(markers, stderr.getvalue())
                self.assert_clean(markers, str(caught.exception))
                self.assertIn('PLAN_APPLY_ADMISSION_REFUSED', str(caught.exception))
                self.assertIn('PLAN_APPLY_ADMISSION_REFUSED', stderr.getvalue())
                self.assertEqual([], self.http.posts)

    def test_credential_bearing_keys_are_sanitized_recursively(self):
        markers = self.markers()
        unsafe = '\n'.join(markers)
        with patch.dict(os.environ, {'AWF_JIRA_TOKEN': markers[0]}):
            result = safe_retained({'safe': [{unsafe: 'approved'}]}, self.c['jira'])
            with self.assertRaisesRegex(ValidationError, 'Retained diagnostic key collision'):
                safe_retained({unsafe: 'approved', 'sha256:' + value_sha256(unsafe): 'other'}, self.c['jira'])
        self.assertEqual({'safe': [{'sha256:' + value_sha256(unsafe): 'approved'}]}, result)
        self.assert_clean(markers, result)

    def test_safe_current_reports_and_records_remain_byte_identical(self):
        self.authorize()
        report = self.deliver()
        self.assertEqual('APPLIED', report['status'])
        values = [report] + [json.loads(path.read_bytes()) for path in
                             Path(self.c['codex']['run_record_directory']).glob('plan-write-*.json')]
        for value in values:
            self.assertEqual(json.dumps(value), json.dumps(safe_retained(value, self.c['jira'])))


if __name__ == '__main__':
    unittest.main()
