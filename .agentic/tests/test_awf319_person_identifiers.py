"""Person identifiers are discarded before AWF-319 retention and hashing."""
from copy import deepcopy
import contextlib
from hashlib import sha256
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch
import uuid

import test_awf319_readback_hygiene as hygiene
from agentic.jira_plan import canonical_bytes
from agentic.jira_plan_writes import safe_retained, hashed_observation


class PersonIdentifierTests(unittest.TestCase):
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

    def assert_no_people(self, people, documents):
        for person in people:
            forbidden = (person.encode(), sha256(person.encode()).hexdigest().encode(),
                         sha256(canonical_bytes(person)).hexdigest().encode())
            for name, raw in documents:
                for value in forbidden:
                    self.assertNotIn(value, raw, str(name))

    def test_mismatch_discards_updated_by_on_disk_in_reports_digests_and_cli(self):
        from agentic.cli import main
        self.authorize()
        nonce = uuid.uuid4().hex
        people = ('account-' + nonce, 'person-' + nonce + '@example.invalid', 'Person ' + nonce)
        actor = dict(accountId=people[0], emailAddress=people[1], displayName=people[2])
        original = self.http.respond
        def respond(method, url, *, body):
            status, raw = original(method, url, body=body)
            value = json.loads(raw) if raw else {}
            if method == 'GET' and '/rest/api/3/issue/' in url and self.http.posts:
                value['fields'].update(summary='External change', updatedBy=actor,
                                       updated='2026-11-30T01:02:03Z')
                value['fields']['project']['updatedBy'] = actor
            return status, json.dumps(value)
        self.http.respond = respond
        with contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
            report = self.deliver()
            posts = deepcopy(self.http.posts)
            replay = self.deliver()
            with patch('agentic.canonical.now_text', return_value=hygiene.joined.NOW),                     patch('agentic.jira_plan_commands._apply_ports', return_value=self.ports):
                code = main(['--root', str(self.root), 'jira-plan', 'apply',
                             '--plan', 'plan.json', '--approval', 'approval.json'])
        self.assertEqual(1, code)
        self.assertEqual('STOPPED', report['status'])
        self.assertEqual('OBSERVED_MISMATCH', report['stopped'][0]['outcome'])
        self.assertIn('suspected external automation conflict', report['stopped'][0]['reason'])
        self.assertEqual('STOPPED', replay['status'])
        self.assertEqual(posts, self.http.posts)
        documents = self.retained() + [('report', canonical_bytes(report)), ('replay', canonical_bytes(replay)),
            ('digest', canonical_bytes({'report_sha256': sha256(canonical_bytes(report)).hexdigest(), 'report': report})),
            ('stdout', stdout.getvalue().encode()), ('stderr', stderr.getvalue().encode())]
        self.assert_no_people(people, documents)
        self.assert_no_people((canonical_bytes(actor).decode(),), documents)
        stopped = [json.loads(raw) for path, raw in self.retained()
                   if Path(path).name.startswith('plan-write-') and Path(path).suffix == '.json'
                   and json.loads(raw).get('status') == 'STOPPED']
        self.assertTrue(stopped)
        for record in stopped:
            self.assertEqual('unknown', record['actor'])
            self.assertEqual('2026-11-30T01:02:03Z', record['jira_updated_at'])
            self.assertNotIn('updatedBy', record['read_back']['fields'])

    def test_stop_report_does_not_digest_person_bearing_exception_text(self):
        self.authorize()
        person = 'account-' + uuid.uuid4().hex
        def fail(request, **kwargs):
            raise TimeoutError(person)
        with patch.object(self, 'ports', dict(self.ports, ensure_next_sprint=fail)):
            report = self.deliver()
        self.assertEqual('UNKNOWN_OUTCOME', report['stopped'][0]['outcome'])
        self.assert_no_people((person,), self.retained() + [('report', canonical_bytes(report))])
        self.assertEqual([], self.http.posts)

    def test_nested_person_fields_are_discarded_before_retention_or_hashing(self):
        person = 'account-' + uuid.uuid4().hex
        names = ('accountId', 'account_id', 'email', 'emailAddress', 'displayName',
                 'updatedBy', 'creator', 'reporter', 'assignee', 'actor_sha256',
                 'accountIdSha256', 'email_sha256', 'displayNameSha256')
        for name in names:
            with self.subTest(name=name):
                payload = {'fields': {'project': {'id': 'project-1', name: person}, name: person}}
                retained = safe_retained(payload, self.c['jira'])
                hashed = hashed_observation(payload)
                self.assertEqual({'fields': {'project': {'id': 'project-1'}}}, retained)
                self.assertEqual(hashed_observation(retained), hashed)
                self.assert_no_people((person,), [('retained', canonical_bytes(retained)), ('hashed', canonical_bytes(hashed))])
        for actor in (person, {'sha256': sha256(canonical_bytes(person)).hexdigest()}):
            self.assertEqual({'actor': 'unknown'}, safe_retained({'actor': actor}, self.c['jira']))


    def test_closed_schemas_refuse_actor_hashes(self):
        from jsonschema import Draft202012Validator
        from agentic.jira_plan import PlanError, validate_schema
        schema = json.loads((hygiene.writes.ROOT / '.agentic/schemas/jira-plan-review.schema.json').read_bytes())
        actor_schema = schema['properties']['findings']['items']['properties']['resolution']['oneOf'][0]['properties']['actor']
        validator = Draft202012Validator(actor_schema)
        digest = sha256(b'synthetic-person').hexdigest()
        for actor in ({'sha256': digest}, digest, 'sha256:' + digest):
            self.assertFalse(validator.is_valid(actor))
        for actor in ('owner', 'writer', '7'):
            self.assertTrue(validator.is_valid(actor))
        evidence = dict(status='STOPPED', stop_kind='OBSERVED_MISMATCH', actor='unknown',
            observed_at='2026-11-30T01:02:04Z', jira_updated_at='2026-11-30T01:02:03Z',
            read_back={'fields': {'summary': {'sha256': digest}}},
            reason='suspected external automation conflict; observed read-back mismatch; never reissue',
            reason_sha256=digest)
        validate_schema(evidence, 'jira-plan-stop-evidence', 'BOUNDARY')
        for actor in ({'sha256': digest}, digest, 'sha256:' + digest, 'hmac:' + digest):
            with self.assertRaises(PlanError):
                validate_schema(dict(evidence, actor=actor), 'jira-plan-stop-evidence', 'BOUNDARY')
        for bad in (dict(evidence, actor_sha256=digest),
                    dict(evidence, read_back={'fields': {'updatedBy': {'sha256': digest}}})):
            with self.assertRaises(PlanError):
                validate_schema(bad, 'jira-plan-stop-evidence', 'BOUNDARY')
        for value, name in ((self.p, 'jira-plan-proposal'), (self.review, 'jira-plan-review')):
            validate_schema(value, name, 'BOUNDARY')
            with self.assertRaises(PlanError):
                validate_schema(dict(value, actor={'sha256': digest}), name, 'BOUNDARY')

    def test_plan_snapshot_digest_ignores_person_metadata(self):
        from agentic.jira_plan import check_plan
        clean = [dict(key='EX-999', summary='Unrelated item')]
        contaminated = deepcopy(clean)
        contaminated[0]['updatedBy'] = dict(accountId='account-' + uuid.uuid4().hex,
                                           emailAddress='person@example.invalid', displayName='Synthetic person')
        self.assertEqual(check_plan(self.p, self.s, self.c, self.plan, clean),
                         check_plan(self.p, self.s, self.c, self.plan, contaminated))


if __name__ == '__main__':
    unittest.main()
