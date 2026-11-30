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
            review='review.json', config='config.json', actor=7, now=NOW, expires=EXPIRES)

    def approval(self):
        request = self.request()
        self.write('request.json', request)
        approval = {'format': 'awf-jira-plan-approval-1', 'actor': 7,
            'request_sha256': self.sha('request.json'), 'approved_at': NOW,
            'raw_body': request['approval_text']}
        self.write('approval.json', approval)
        return request, approval

    def verify(self, **kwargs):
        return verify_approval(self.root, request='request.json', approval='approval.json',
            plan='plan.json', spec='spec.md', review='review.json', config='config.json',
            state_dir=self.state, now=kwargs.get('now', NOW))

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
        with self.assertRaisesRegex(CommandError, 'PASS'):
            self.request()

    def test_request_refuses_absent_stale_review_and_third_round_failure(self):
        with self.assertRaises(CommandError):
            approve_request(self.root, plan='plan.json', spec='spec.md', review='missing.json',
                            config='config.json', actor=7, now=NOW, expires=EXPIRES)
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
                previous=['r1.json', 'r2.json'], config='config.json', actor=7, now=NOW, expires=EXPIRES)

    def test_verify_consumes_request_once(self):
        self.approval()
        result = self.verify()
        self.assertEqual('BINDING_VALID', result['status'])
        self.assertFalse(result['execution_authority'])
        self.assertEqual('UNVERIFIED', result['owner_authenticity'])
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
            bad = dict(approval)
            bad[field] = value
            self.write('approval.json', bad)
            with self.assertRaises(CommandError):
                self.verify()
        self.write('approval.json', approval)
        self.assertEqual('BINDING_VALID', self.verify()['status'])

    def test_untrusted_actor_and_unbounded_expiry_refused(self):
        with self.assertRaises(CommandError):
            approve_request(self.root, plan='plan.json', spec='spec.md', review='review.json',
                config='config.json', actor=8, now=NOW, expires=EXPIRES)
        with self.assertRaises(CommandError):
            approve_request(self.root, plan='plan.json', spec='spec.md', review='review.json',
                config='config.json', actor=7, now=NOW, expires='2026-12-02T10:00:00Z')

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
                '--actor', '7', '--expires', EXPIRES, '--output', 'request.json'])
        self.assertEqual(0, code)
        request = json.loads(out.getvalue())
        self.write('approval.json', dict(format='awf-jira-plan-approval-1', actor=7,
            request_sha256=self.sha('request.json'), approved_at=NOW, raw_body=request['approval_text']))
        args = ['--root', str(self.root), 'jira-plan', 'verify-approval', *common,
                '--request', 'request.json', '--approval', 'approval.json', '--state-dir', str(self.state)]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, main(args))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(2, main(args))

    def test_state_inside_worktree_and_alias_outputs_refused(self):
        self.approval()
        with self.assertRaisesRegex(CommandError, 'outside'):
            verify_approval(self.root, request='request.json', approval='approval.json',
                plan='plan.json', spec='spec.md', review='review.json', config='config.json',
                state_dir=self.root, now=NOW)
        with self.assertRaises(CommandError):
            propose(self.root, spec='spec.md', proposal='proposal.json', config='config.json',
                    output='proposal.json')

    def test_fourth_round_refused(self):
        with self.assertRaisesRegex(CommandError, 'three review rounds'):
            approve_request(self.root, plan='plan.json', spec='spec.md', review='review.json',
                config='config.json', actor=7, now=NOW, expires=EXPIRES, previous=['a', 'b', 'c'])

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
