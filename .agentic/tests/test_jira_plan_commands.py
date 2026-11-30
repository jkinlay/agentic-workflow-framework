"""Offline proposal, approval binding and CLI regressions for AWF-319 slice 2."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from copy import deepcopy
from unittest.mock import patch
import os

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/lib'))
from agentic.jira_plan import canonical_bytes, build_plan, check_plan
from test_jira_plan import fixture
from test_jira_plan_review import record
import source_only

NOW = '2026-11-30T10:00:00Z'
EXPIRES = '2026-11-30T11:00:00Z'


class CommandsTests(unittest.TestCase):
    def setUp(self):
        global propose, approve_request, verify_approval, CommandError
        from agentic.jira_plan_commands import propose, approve_request, verify_approval, CommandError
        self.root = Path(tempfile.gettempdir()) / ('jira-plan-' + uuid.uuid4().hex)
        self.root.mkdir()
        self.state = Path(tempfile.gettempdir()) / ('jira-approval-' + uuid.uuid4().hex)
        self.state.mkdir()
        self.enterContext(patch.dict(os.environ, AWF_STATE_HOME=str(self.state)))
        from agentic.canonical import load, fingerprint
        from agentic.lifecycle import definition
        from shipped_defaults import shipped_routing
        from test_ready_authorization import FakeImmutableCommentProvider
        self.enterContext(shipped_routing())
        self.accepted = load(ROOT / '.agentic/examples/PROJECT_CONFIG.yaml')
        self.accepted['merge_gate']['trusted_owner_ids'] = [7]
        self.accepted['merge_gate']['authorization_ttl_seconds'] = 3600
        self.enterContext(patch('agentic.shared_owner_policy._default_ref', return_value=('refs/remotes/origin/main', 'fixture')))
        self.enterContext(patch('agentic.shared_owner_policy._git', return_value=b'a' * 40))
        def blob(root, commit, path):
            return canonical_bytes(self.accepted if path == '.agentic/PROJECT_CONFIG.yaml' else definition())
        self.enterContext(patch('agentic.shared_owner_policy._blob', side_effect=blob))
        self.provider = FakeImmutableCommentProvider(self.accepted)
        self.provider.observed_at = NOW
        def observe(source, request):
            from agentic.authorization import ready_authorization_config_sha256
            result = self.provider.verify(source, dict(configuration_sha256=ready_authorization_config_sha256(self.accepted)))
            result['configuration_sha256'] = fingerprint('jira-plan-configuration', self.accepted)
            if request['target_kind'] == 'issue':
                result['source_id'] = 'github-issue-comment:' + str(source['comment_id'])
            return result
        self.observe = observe
        self.p, self.s, self.c = fixture()
        self.p['tickets'][2]['dependencies'] = ['PLAN-2']
        self.c['merge_gate'] = {'trusted_owner_ids': [7]}
        self.write('proposal.json', self.p)
        self.write('config.json', self.c)
        (self.root / 'spec.md').write_bytes(self.s)
        self.plan = build_plan(self.p, self.s, self.c)
        self.write('plan.json', self.plan)
        self.write('existing.json', [])
        self.write('mechanical.json', check_plan(self.p, self.s, self.c, self.plan, []))
        self.review = record()
        self.review['plan_sha256'] = self.sha('plan.json')
        self.review['mechanical_sha256'] = self.sha('mechanical.json')
        self.write('review.json', self.review)

    def write(self, name, value):
        (self.root / name).write_bytes(canonical_bytes(value))

    def sha(self, name):
        return hashlib.sha256((self.root / name).read_bytes()).hexdigest()

    def request(self):
        return approve_request(self.root, plan='plan.json', spec='spec.md',
            review='review.json', config='config.json', ticket='AWF-319', number=7, actor=7, now=NOW, expires=EXPIRES)

    def approval(self):
        request = self.request()
        self.write('request.json', request)
        from agentic.canonical import fingerprint
        source = self.provider.create(body=request['approval_text'], actor_id=7, created_at=NOW,
                                      repository_id=self.accepted['github']['repository_id'], pr_number=7)
        source.update(event_id=str(uuid.uuid4()), deleted=False,
                      authentication_evidence=['urn:awf:fixture:provider'])
        self.provider.comments[source['comment_id']] = deepcopy(source)
        approval = dict(format='awf-jira-plan-approval-2', execution_authority=False, source=source,
                        request_sha256=fingerprint('jira-plan-authorization-request', request))
        self.write('approval.json', approval)
        return request, approval

    def verify(self, **kwargs):
        return verify_approval(self.root, request='request.json', approval='approval.json',
            plan='plan.json', spec='spec.md', review='review.json', config='config.json',
            now=kwargs.get('now', NOW), provider_verifier=self.observe)

    def test_proposal_schema_error_names_field(self):
        del self.p['tickets'][0]['estimate']
        self.write('proposal.json', self.p)
        with self.assertRaisesRegex(CommandError, 'tickets/0.*estimate'):
            propose(self.root, spec='spec.md', proposal='proposal.json', config='config.json')
        self.assertFalse((self.root / 'proposal.plan.json').exists())

    def test_preview_and_plan_are_deterministic(self):
        first = propose(self.root, spec='spec.md', proposal='proposal.json', config='config.json')
        raw = (self.root / first['preview']).read_bytes()
        second = propose(self.root, spec='spec.md', proposal='proposal.json', config='config.json',
                         output='other.json', preview='other.md')
        self.assertEqual(raw, (self.root / second['preview']).read_bytes())
        self.assertEqual((self.root / first['plan']).read_bytes(), (self.root / 'other.json').read_bytes())
        for heading in (b'Epics', b'Tickets', b'Critical path', b'Sprint', b'Milestones'):
            self.assertIn(heading, raw)
        self.assertFalse(first['execution_authority'])
        with self.assertRaises(CommandError):
            propose(self.root, spec='spec.md', proposal='proposal.json', config='config.json')

    def test_request_replays_gate_and_binds_all_artifacts(self):
        request = self.request()
        self.assertEqual(self.sha('plan.json'), request['plan_sha256'])
        self.assertEqual(self.sha('spec.md'), request['specification_sha256'])
        self.assertEqual(self.sha('review.json'), request['review_sha256'])
        self.assertEqual(EXPIRES, request['expires_at'])
        self.review['marks'][0]['mark'] = 7
        self.write('review.json', self.review)
        with self.assertRaises(CommandError):
            self.request()

    def test_request_refuses_absent_stale_review_and_third_round_failure(self):
        with self.assertRaises(CommandError):
            approve_request(self.root, plan='plan.json', spec='spec.md', review='missing.json',
                            config='config.json', ticket='AWF-319', number=7, actor=7, now=NOW, expires=EXPIRES)
        self.review['plan_sha256'] = '0' * 64
        self.write('review.json', self.review)
        with self.assertRaises(CommandError):
            self.request()
        prior = None
        for number in (1, 2, 3):
            self.review['plan_sha256'] = self.sha('plan.json')
            self.review.update(round=number, previous_record_sha256=prior)
            self.review['marks'][0]['mark'] = 7
            self.write(f'r{number}.json', self.review)
            prior = self.sha(f'r{number}.json')
        with self.assertRaisesRegex(CommandError, 'OWNER_DECISION_REQUIRED'):
            approve_request(self.root, plan='plan.json', spec='spec.md', review='r3.json',
                previous=['r1.json', 'r2.json'], config='config.json', ticket='AWF-319', number=7, actor=7, now=NOW, expires=EXPIRES)

    def test_verify_consumes_request_once(self):
        self.approval()
        result = self.verify()
        self.assertEqual('BINDING_VALID', result['status'])
        self.assertFalse(result['execution_authority'])
        self.assertEqual('VERIFIED', result['owner_authenticity'])
        with self.assertRaisesRegex(CommandError, 'replay'):
            self.verify()

    def test_changed_plan_spec_review_config_and_request_refused(self):
        for name in ('plan.json', 'spec.md', 'review.json', 'config.json'):
            with self.subTest(name=name):
                self.approval()
                original = (self.root / name).read_bytes()
                (self.root / name).write_bytes(original + b'\n')
                with self.assertRaises(CommandError):
                    self.verify()
                (self.root / name).write_bytes(original)
        request, approval = self.approval()
        request['actor'] = 9
        self.write('request.json', request)
        with self.assertRaises(CommandError):
            self.verify()

    def test_expiry_wrong_actor_edited_body_and_approval_time_refused(self):
        request, approval = self.approval()
        with self.assertRaisesRegex(CommandError, 'expir'):
            self.verify(now=EXPIRES)
        for field, value in [('actor', 8), ('raw_body', request['approval_text'] + ' '),
                             ('approved_at', '2026-11-30T09:00:00Z')]:
            bad = deepcopy(approval)
            bad['source'][{'actor': 'actor_id', 'approved_at': 'created_at'}.get(field, field)] = value
            self.write('approval.json', bad)
            with self.assertRaises(CommandError):
                self.verify()
        self.write('approval.json', approval)
        self.assertEqual('BINDING_VALID', self.verify()['status'])

    def test_untrusted_actor_and_unbounded_expiry_refused(self):
        with self.assertRaises(CommandError):
            approve_request(self.root, plan='plan.json', spec='spec.md', review='review.json',
                config='config.json', ticket='AWF-319', number=7, actor=8, now=NOW, expires=EXPIRES)
        with self.assertRaises(CommandError):
            approve_request(self.root, plan='plan.json', spec='spec.md', review='review.json',
                config='config.json', ticket='AWF-319', number=7, actor=7, now=NOW, expires='2026-12-02T10:00:00Z')

    def test_owner_accepted_finding_actor_reverified(self):
        decision = dict(kind='OWNER_DECISION', plan_sha256=self.sha('plan.json'),
                        finding_id='JF-001', actor='stranger', reason='bounded risk')
        self.write('decision.json', decision)
        self.review['marks'][0]['mark'] = 7
        self.review['findings'] = [dict(id='JF-001', criterion_id='J-01', severity='MAJOR',
            status='OWNER_ACCEPTED', seed_id=None, evidence='/coverage', description='gap',
            resolution=dict(kind='OWNER_DECISION', plan_sha256=self.sha('plan.json'),
                actor='stranger', reason='bounded risk', evidence='decision.json',
                owner_decision=dict(path='decision.json', sha256=self.sha('decision.json'))))]
        self.write('review.json', self.review)
        with self.assertRaisesRegex(CommandError, 'owner decision actor'):
            self.request()
        decision['actor'] = '7'
        self.write('decision.json', decision)
        resolution = self.review['findings'][0]['resolution']
        resolution['actor'] = '7'
        resolution['owner_decision']['sha256'] = self.sha('decision.json')
        self.write('review.json', self.review)
        self.assertEqual(self.sha('review.json'), self.request()['review_sha256'])

    def test_workflow_registration_and_help(self):
        for command in ('propose', 'check', 'approve-request', 'verify-approval'):
            result = subprocess.run([sys.executable, '-B', str(ROOT / '.agentic/scripts/workflow.py'),
                'jira-plan', command, '--help'], capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn(command, result.stdout)

    def test_cli_request_and_verification(self):
        from agentic.cli import main
        common = ['--plan', 'plan.json', '--spec', 'spec.md', '--review', 'review.json',
                  '--config', 'config.json', '--now', NOW]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(['--root', str(self.root), 'jira-plan', 'approve-request', *common,
                '--actor', '7', '--ticket', 'AWF-319', '--number', '7', '--output', 'request.json'])
        self.assertEqual(0, code)
        request = json.loads(out.getvalue())
        self.approval()
        args = ['--root', str(self.root), 'jira-plan', 'verify-approval', *common,
                '--request', 'request.json', '--approval', 'approval.json']
        # The offline CLI cannot invent an authenticated adapter.
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(2, main(args))

    def test_state_inside_worktree_and_alias_outputs_refused(self):
        self.approval()
        with self.assertRaises(TypeError):
            verify_approval(self.root, request='request.json', approval='approval.json',
                plan='plan.json', spec='spec.md', review='review.json', config='config.json',
                state_dir=self.root, now=NOW)
        with self.assertRaises(CommandError):
            propose(self.root, spec='spec.md', proposal='proposal.json', config='config.json',
                    output='proposal.json')

    def test_specification_history_cannot_restart_with_another_ticket_or_copy(self):
        from agentic.jira_plan_commands import record_review
        self.request()
        (self.root / 'spec-copy.md').write_bytes(self.s)
        copied = deepcopy(self.review)
        copied['inputs']['spec'] = 'spec-copy.md'
        self.write('copied-review.json', copied)
        with self.assertRaisesRegex(CommandError, 'ticket'):
            record_review(self.root, review='copied-review.json', ticket='AWF-320')
        # Identical content at another path retains the same plan lineage.
        with self.assertRaisesRegex(CommandError, 'protected ledger'):
            record_review(self.root, review='copied-review.json', ticket='AWF-319')
        self.assertIn('round=1 cap_reached=false', self.request()['approval_text'])

    def test_third_round_cap_is_visible_and_cannot_change_ticket(self):
        from agentic.jira_plan_commands import record_review
        self.failing_rounds()
        record_review(self.root, review='r3.json', previous=['r1.json', 'r2.json'], ticket='AWF-319')
        with self.assertRaisesRegex(CommandError, 'ticket'):
            record_review(self.root, review='r3.json', previous=['r1.json', 'r2.json'], ticket='AWF-320')
        request = approve_request(self.root, plan='plan.json', spec='spec.md', review='r3.json',
            previous=['r1.json', 'r2.json'], config='config.json', ticket='AWF-319', number=7,
            actor=7, now=NOW, action='OPEN_REVIEW')
        self.assertIn('round=3 cap_reached=true', request['approval_text'])

    def test_fourth_round_refused(self):
        with self.assertRaisesRegex(CommandError, 'three review rounds'):
            approve_request(self.root, plan='plan.json', spec='spec.md', review='review.json',
                config='config.json', ticket='AWF-319', number=7, actor=7, now=NOW, expires=EXPIRES, previous=['a', 'b', 'c'])

    def test_poc_restart_after_failed_third_round_refused(self):
        prior = None
        for number in (1, 2, 3):
            self.review.update(round=number, previous_record_sha256=prior)
            self.review['marks'][0]['mark'] = 7
            self.write(f'r{number}.json', self.review)
            prior = self.sha(f'r{number}.json')
        with self.assertRaisesRegex(CommandError, 'OWNER_DECISION_REQUIRED'):
            approve_request(self.root, plan='plan.json', spec='spec.md', review='r3.json',
                previous=['r1.json', 'r2.json'], config='config.json', ticket='AWF-319', number=7, actor=7, now=NOW, expires=EXPIRES)
        self.review.update(round=1, previous_record_sha256=None)
        self.review['marks'][0]['mark'] = 9
        self.write('review.json', self.review)
        with self.assertRaises(CommandError):
            self.request()

    def test_poc_caller_selected_replay_store_refused(self):
        self.approval()
        self.verify()
        fresh = self.state / 'fresh'
        fresh.mkdir()
        with self.assertRaises(TypeError):
            verify_approval(self.root, request='request.json', approval='approval.json',
                plan='plan.json', spec='spec.md', review='review.json', config='config.json',
                state_dir=fresh, now=NOW)
        with self.assertRaisesRegex(CommandError, 'replay'):
            self.verify()

    def test_file_only_approval_is_not_owner_authorization(self):
        request, _ = self.approval()
        self.write('approval.json', dict(format='awf-jira-plan-approval-1', actor=7,
            request_sha256=self.sha('request.json'), approved_at=NOW, raw_body=request['approval_text']))
        with self.assertRaises(CommandError):
            self.verify()

    def failing_rounds(self):
        prior = None
        for number in (1, 2, 3):
            self.review.update(round=number, previous_record_sha256=prior)
            self.review['marks'][0]['mark'] = 7
            self.write(f'r{number}.json', self.review)
            prior = self.sha(f'r{number}.json')

    def sign(self, request):
        from agentic.canonical import fingerprint
        self.write('request.json', request)
        source = self.provider.create(body=request['approval_text'], actor_id=7, created_at=NOW,
            repository_id=self.accepted['github']['repository_id'], pr_number=7)
        source.update(channel=('github_issue_comment' if request['target_kind'] == 'issue' else 'github_pr_comment'),
                      event_id=str(uuid.uuid4()), deleted=False, authentication_evidence=['urn:awf:fixture:provider'])
        self.provider.comments[source['comment_id']] = deepcopy(source)
        self.write('approval.json', dict(format='awf-jira-plan-approval-2', execution_authority=False,
            request_sha256=fingerprint('jira-plan-authorization-request', request), source=source))

    def test_each_review_admission_retains_failure_and_refuses_reset(self):
        from agentic.jira_plan_commands import record_review
        self.review['marks'][0]['mark'] = 7
        self.write('review.json', self.review)
        result, code = record_review(self.root, review='review.json', ticket='AWF-319')
        self.assertEqual(('FAIL', 1), (result['gate'], code))
        self.review['marks'][0]['mark'] = 9
        self.write('review.json', self.review)
        with self.assertRaisesRegex(CommandError, 'ledger'):
            self.request()

    def test_latest_round_and_complete_ledger_required(self):
        from agentic.jira_plan_commands import record_review
        self.failing_rounds()
        record_review(self.root, review='r3.json', ticket='AWF-319', previous=['r1.json', 'r2.json'])
        with self.assertRaisesRegex(CommandError, 'ledger'):
            approve_request(self.root, plan='plan.json', spec='spec.md', review='r1.json',
                config='config.json', ticket='AWF-319', number=7, actor=7, now=NOW)
        self.review.update(round=1, previous_record_sha256=None)
        self.review['marks'][0]['mark'] = 9
        self.write('review.json', self.review)
        with self.assertRaisesRegex(CommandError, 'ledger'):
            self.request()

    def test_only_verified_owner_decision_opens_one_further_review(self):
        self.failing_rounds()
        request = approve_request(self.root, plan='plan.json', spec='spec.md', review='r3.json',
            previous=['r1.json', 'r2.json'], config='config.json', ticket='AWF-319', number=7,
            actor=7, now=NOW, action='OPEN_REVIEW')
        self.assertIn('round=' + str(request['round']) + ' cap_reached=' + str(request['cap_reached']).lower(), request['approval_text'])
        self.sign(request)
        with self.assertRaisesRegex(CommandError, 'adapter'):
            verify_approval(self.root, request='request.json', approval='approval.json', plan='plan.json',
                spec='spec.md', review='r3.json', config='config.json', now=NOW)
        self.assertEqual('BINDING_VALID', verify_approval(self.root, request='request.json', approval='approval.json',
            plan='plan.json', spec='spec.md', review='r3.json', config='config.json', now=NOW,
            provider_verifier=self.observe)['status'])
        self.review.update(round=1, previous_record_sha256=self.sha('r3.json'))
        self.review['marks'][0]['mark'] = 9
        self.write('review.json', self.review)
        self.assertEqual(1, self.request()['generation'])
        self.review.update(round=2, previous_record_sha256=self.sha('review.json'))
        self.write('extra.json', self.review)
        with self.assertRaises(CommandError):
            approve_request(self.root, plan='plan.json', spec='spec.md', review='extra.json',
                previous=['review.json'], config='config.json', ticket='AWF-319', number=7, actor=7, now=NOW)

    def test_caller_config_cannot_name_trusted_owner(self):
        self.c['merge_gate']['trusted_owner_ids'] = [8]
        self.write('config.json', self.c)
        with self.assertRaisesRegex(CommandError, 'trusted owner'):
            approve_request(self.root, plan='plan.json', spec='spec.md', review='review.json',
                config='config.json', ticket='AWF-319', number=7, actor=8, now=NOW)

    def test_configured_ttl_and_existing_authorization_clock(self):
        self.accepted['merge_gate']['authorization_ttl_seconds'] = 120
        with patch('agentic.canonical.now_text', return_value=NOW):
            request = approve_request(self.root, plan='plan.json', spec='spec.md', review='review.json',
                config='config.json', ticket='AWF-319', number=7, actor=7)
        self.assertEqual('2026-11-30T10:02:00Z', request['expires_at'])
        self.assertIn('round=' + str(request['round']) + ' cap_reached=' + str(request['cap_reached']).lower(), request['approval_text'])
        self.sign(request)
        with patch('agentic.canonical.now_text', return_value=request['expires_at']):
            with self.assertRaisesRegex(CommandError, 'expired'):
                verify_approval(self.root, request='request.json', approval='approval.json', plan='plan.json',
                    spec='spec.md', review='review.json', config='config.json', provider_verifier=self.observe)

    def test_issue_comment_supported_and_provider_forgery_refused(self):
        request = approve_request(self.root, plan='plan.json', spec='spec.md', review='review.json',
            config='config.json', ticket='AWF-319', number=7, actor=7, now=NOW, target_kind='issue')
        self.assertIn('round=' + str(request['round']) + ' cap_reached=' + str(request['cap_reached']).lower(), request['approval_text'])
        self.sign(request)
        self.assertEqual('BINDING_VALID', self.verify()['status'])
        request, approval = self.approval()
        approval['source']['comment_id'] += 100
        self.write('approval.json', approval)
        with self.assertRaises(CommandError):
            self.verify()

    def test_provider_source_identity_edit_and_missing_fields_refused(self):
        request, approval = self.approval()
        for field, value in [('repository_id', 999), ('pr_number', 999), ('updated_at', EXPIRES),
                             ('raw_body_sha256', '0' * 64), ('deleted', True)]:
            bad = deepcopy(approval)
            bad['source'][field] = value
            self.write('approval.json', bad)
            with self.subTest(field=field), self.assertRaises(CommandError):
                self.verify()
        bad = deepcopy(approval)
        del bad['source']['comment_id']
        self.write('approval.json', bad)
        with self.assertRaises(CommandError):
            self.verify()

    def test_other_cli_commands_do_not_import_jira_plan(self):
        from agentic.cli import main
        with patch.dict(sys.modules, {'agentic.jira_plan': None, 'agentic.jira_plan_commands': None}), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                main(['verify-installation', '--help'])
        self.assertEqual(0, caught.exception.code)

    def test_plan_record_cannot_replace_merge_authorization(self):
        from agentic.authorization import verify_record
        from agentic.jira_plan_state import accepted_configuration
        from agentic import ValidationError
        request, approval = self.approval()
        cfg, contracts, _ = accepted_configuration(self.root)
        with self.assertRaises(ValidationError):
            verify_record(approval, request, {}, cfg, contracts, NOW, accepted_policy_root=self.root)

    def test_nonmapping_authorization_record_is_validation_error(self):
        from agentic.authorization import verify_record
        from agentic.jira_plan_state import accepted_configuration
        from agentic import ValidationError
        cfg, contracts, _ = accepted_configuration(self.root)
        with self.assertRaises(ValidationError):
            verify_record([], {}, None, cfg, contracts, NOW, accepted_policy_root=self.root)

    def test_default_clock_is_rechecked_after_provider_observation(self):
        self.approval()
        with patch('agentic.canonical.now_text', side_effect=[NOW, EXPIRES]):
            with self.assertRaisesRegex(CommandError, 'expired'):
                verify_approval(self.root, request='request.json', approval='approval.json', plan='plan.json',
                    spec='spec.md', review='review.json', config='config.json', provider_verifier=self.observe)

    def test_owner_continuation_cannot_drop_previous_findings(self):
        self.review['findings'] = [dict(id='JF-001', criterion_id='J-01', severity='MAJOR',
            status='OPEN', seed_id=None, evidence='/coverage', description='gap', resolution=None)]
        self.failing_rounds()
        request = approve_request(self.root, plan='plan.json', spec='spec.md', review='r3.json',
            previous=['r1.json', 'r2.json'], config='config.json', ticket='AWF-319', number=7,
            actor=7, now=NOW, action='OPEN_REVIEW')
        self.assertIn('round=' + str(request['round']) + ' cap_reached=' + str(request['cap_reached']).lower(), request['approval_text'])
        self.sign(request)
        verify_approval(self.root, request='request.json', approval='approval.json', plan='plan.json',
            spec='spec.md', review='r3.json', config='config.json', now=NOW, provider_verifier=self.observe)
        self.review.update(round=1, previous_record_sha256=None, findings=[])
        self.review['marks'][0]['mark'] = 9
        self.write('review.json', self.review)
        with self.assertRaises(CommandError):
            self.request()
        self.review['previous_record_sha256'] = self.sha('r3.json')
        self.write('review.json', self.review)
        with self.assertRaises(CommandError):
            self.request()

    def test_cli_propose_and_check(self):
        from agentic.cli import main
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(['--root', str(self.root), 'jira-plan', 'propose', '--spec', 'spec.md',
                         '--proposal', 'proposal.json', '--config', 'config.json'])
        self.assertEqual(0, code)
        self.assertFalse(json.loads(output.getvalue())['execution_authority'])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(['--root', str(self.root), 'jira-plan', 'check', '--spec', 'spec.md',
                '--proposal', 'proposal.json', '--config', 'config.json', '--plan', 'plan.json',
                '--existing', 'existing.json'])
        self.assertEqual(0, code)
        self.assertEqual('PASS', json.loads(output.getvalue())['status'])


class PromptTests(unittest.TestCase):
    @source_only.skip_unless_source_repo()
    def test_rendered_prompts_and_budgets(self):
        sys.path.insert(0, str(ROOT / 'scripts'))
        from generate_prompts import render_prompts
        from release_hygiene import word_budget
        for name in ('jira-plan-create', 'jira-plan-critic'):
            source = ROOT / 'scripts/prompt_templates' / (name + '.md')
            self.assertTrue(source.is_file())
            rendered = render_prompts()[name + '.md']
            self.assertEqual(rendered, (ROOT / '.agentic/prompts' / (name + '.md')).read_text('utf-8'))
            self.assertNotIn('{{VERSION}}', rendered)
            self.assertLessEqual(len(rendered.split()), word_budget(Path('.agentic/prompts') / (name + '.md'))[0])
