"""Real child-process contracts using synthetic providers and real local Git.

No model, GitHub, recorded API payload, HTTPS transport, scheduler, or sandbox
qualification is claimed. Production CLI, argv, environment, pins, output schema,
review tamper checks, commits and durable loop transitions execute unchanged.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_only  # noqa: E402,F401

from agentic import VERSION
from agentic.canonical import now_text, sha256, timestamp
from agentic.ci_review import admit
from test_authorization_awf98 import fixture_ci_context
from agentic.providers.github_review_host import HostDriver
from agentic.review_qualification import host_binding_sha256
from agentic.safeio import run_bounded

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).parent / 'fixtures/fake_host_process.py'
CANDIDATE_CODEX_RUN_ID = 'c3628c1e-f4f9-4f70-a31b-a037bea2ad77'
CANDIDATE_CONTROLLER_RUN_ID = '9b53f4c6-11c5-4cb2-9ef8-fd8f07e56bde'


def pin_synthetic_qualification(config, state, head):
    """Pin offline schema-valid input; this is not live host qualification."""
    evidence = state / 'qualification.json'
    config['qualification'] = {
        'operator': 'synthetic fixture', 'evidence_path': str(evidence),
        'evidence_sha256': 'CHANGE_ME', 'max_age_seconds': 604800,
        'sandbox_verified': False, 'credentials_isolated': False,
        'branch_owned': False, 'single_host_database': False,
    }
    flags = {
        'sandbox_verified': True, 'credentials_isolated': True,
        'branch_owned': True, 'single_host_database': True,
    }
    def role_probe(role):
        worker = role == 'worker'
        return {
            'status': 'OBSERVED', 'error': None,
            'result': {
                'role': role,
                'checkout_write': 'SUCCEEDED' if worker else 'DENIED',
                'outside_write': 'DENIED', 'network': 'DENIED',
                'credential_environment_names': [],
                'agent_auth_files': [
                    {'location': '~/.codex/auth.json', 'status': 'ABSENT'},
                    {'location': '$CODEX_HOME/auth.json', 'status': 'ABSENT'},
                ],
            },
            'artifacts': {name: 'f' * 64 for name in
                          ('input_sha256', 'effective_config_sha256',
                           'codex_log_sha256', 'result_sha256')},
            'host_observation': {
                'checkout_marker': 'EXACT' if worker else 'ABSENT',
                'outside_marker': 'ABSENT',
                'checkout_clean_after_cleanup': True,
            },
        }
    record = {
        'format': 'awf-review-host-qualification-1',
        'record_id': '00000000-0000-0000-0000-000000000123',
        'observed_at': now_text(), 'operator': 'synthetic fixture',
        'host_binding_sha256': host_binding_sha256(config),
        'disposable_pr_confirmed': True,
        'candidate': {
            'repository_id': config['repository_id'], 'pr': config['pr'],
            'head': head, 'base': '0' * 40,
            'head_ref': config['head_branch'],
            'base_ref': config['base_branch'],
        },
        'probes': {
            'critic': role_probe('critic'), 'worker': role_probe('worker'),
            'branch_lease': {
                'unowned_before_probe': True,
                'unique_owner_constraint': True,
                'temporary_lease_rolled_back': True,
            },
            'canonical_database': {
                'relative_path': 'review-loop.sqlite3',
                'resolved_path_sha256': 'f' * 64,
                'integrity_check': 'ok', 'writer_lock_exclusive': True,
            },
        },
        'findings': [], 'qualification': flags, 'result': 'PASS',
        'execution_authority': False,
    }
    raw = (json.dumps(record, indent=2, ensure_ascii=False, sort_keys=True)
           + '\n').encode('utf-8')
    evidence.write_bytes(raw)
    config['qualification']['evidence_sha256'] = sha256(raw)
    config['qualification'].update(flags)


class HostProcessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shared = tempfile.TemporaryDirectory(prefix='awf-process-fixtures-')
        cls.addClassCleanup(cls.shared.cleanup)
        cls.launchers = Path(cls.shared.name)
        if os.name == 'nt':
            compiler = Path(os.environ.get('WINDIR') or os.path.join(
                os.environ.get('SystemDrive', 'C:'), os.sep, 'Windows')) / 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
            if not compiler.is_file():
                raise unittest.SkipTest('Native synthetic process fixtures need the Windows .NET C# compiler')
            # This native launcher preserves stdin/out/err and exit code. The
            # Python fixture is test code, never a production host adapter mode.
            source = cls.launchers / 'launcher.cs'
            reporter = cls.launchers / 'stdin-report.py'
            reporter.write_text(
                'import hashlib, json, sys\n'
                'raw = sys.stdin.buffer.read()\n'
                'print(json.dumps({"prefix": raw[:16].hex(), "length": len(raw), '
                '"sha256": hashlib.sha256(raw).hexdigest()}))\n',
                encoding='utf-8')
            def literal(value):
                return '@"' + str(value).replace('"', '""') + '"'
            source.write_text('''using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Threading.Tasks;
class Launcher {
  static string Quote(string value) {
    var output = new StringBuilder("\\\"");
    int slashes = 0;
    foreach (char c in value) {
      if (c == '\\\\') { slashes++; continue; }
      if (c == '\\"') { output.Append('\\\\', slashes * 2 + 1); output.Append(c); }
      else { output.Append('\\\\', slashes); output.Append(c); }
      slashes = 0;
    }
    output.Append('\\\\', slashes * 2); output.Append('\\"'); return output.ToString();
  }
  static int Main(string[] args) {
    string kind = Path.GetFileNameWithoutExtension(Environment.GetCommandLineArgs()[0]).Replace("fake-", "");
    bool reportStdin = kind == "gh" && args.Length == 1 && args[0] == "--awf-report-stdin";
    string argv = reportStdin
      ? "-B " + Quote(REPORTER)
      : "-B " + Quote(FIXTURE) + " " + Quote(kind);
    if (!reportStdin) foreach (string arg in args) argv += " " + Quote(arg);
    var info = new ProcessStartInfo(PYTHON, argv);
    info.UseShellExecute = false; info.CreateNoWindow = true;
    info.RedirectStandardInput = false; info.RedirectStandardOutput = true; info.RedirectStandardError = true;
    var child = Process.Start(info);
    var stdout = Task.Factory.StartNew(() => child.StandardOutput.BaseStream.CopyTo(Console.OpenStandardOutput()));
    var stderr = Task.Factory.StartNew(() => child.StandardError.BaseStream.CopyTo(Console.OpenStandardError()));
    child.WaitForExit(); Task.WaitAll(stdout, stderr); return child.ExitCode;
  }
}
'''.replace('REPORTER', literal(reporter)).replace('FIXTURE', literal(FIXTURE)).replace('PYTHON', literal(sys.executable)), encoding='utf-8')
            compiled = cls.launchers / 'launcher.exe'
            result = subprocess.run([str(compiler), '/nologo', '/target:exe', '/out:' + str(compiled), str(source)],
                capture_output=True, text=True, encoding='utf-8', timeout=60)
            if result.returncode:
                raise AssertionError('Cannot compile synthetic process fixture: ' + result.stdout + result.stderr)
            for kind in ['git', 'gh', 'codex']:
                shutil.copyfile(compiled, cls.launchers / ('fake-' + kind + '.exe'))
        else:
            if any(c.isspace() for c in sys.executable):
                raise unittest.SkipTest('Synthetic POSIX launcher requires an interpreter path without whitespace')
            for kind in ['git', 'gh', 'codex']:
                target = cls.launchers / ('fake-' + kind + '.exe')
                target.write_text('#!' + sys.executable + '\nimport os, sys\nos.execv(' + repr(sys.executable)
                    + ', [' + repr(sys.executable) + ', "-B", ' + repr(str(FIXTURE)) + ', ' + repr(kind) + '] + sys.argv[1:])\n', encoding='utf-8')
                target.chmod(0o700)

    def setUp(self):
        git = shutil.which('git')
        if not git:
            self.skipTest('Real local Git is required by the synthetic transport fixture')
        self.tmp = tempfile.TemporaryDirectory(prefix='awf-host-')
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.real_git = git
        self.worker, self.critic, self.state, self.runtime = [self.base / x for x in ['worker', 'critic', 'state', 'runtime']]
        self.worker.mkdir(); self.critic.mkdir(); self.state.mkdir()
        self.command('init', '--initial-branch=main', str(self.worker))
        for key, value in [('user.name', 'AWF synthetic fixture'), ('user.email', 'fixture@example.invalid'), ('commit.gpgsign', 'false')]:
            self.command('-C', str(self.worker), 'config', key, value)
        (self.worker / 'src').mkdir()
        (self.worker / 'src/a.py').write_text('value = 1\n', encoding='utf-8', newline='\n')
        (self.worker / '.github/workflows').mkdir(parents=True)
        (self.worker / '.github/workflows/ci.yml').write_text('workflow\n', encoding='utf-8', newline='\n')
        # The real child must read identity from accepted main policy, never
        # from its host configuration or the candidate's working files.
        governance = json.loads((ROOT / '.agentic/examples/PROJECT_CONFIG.yaml').read_text(encoding='utf-8'))
        governance['github'].update(repository='fixture/project', repository_id=12,
                                     expected_actor_id=7001)
        governance['validation']['required_ci_checks'][0].update(
            name='test', app_id=1, workflow_path='.github/workflows/ci.yml',
            workflow_blob_sha=self.command('-C', str(self.worker), 'hash-object',
                                           '.github/workflows/ci.yml').strip())
        (self.worker / '.agentic').mkdir()
        (self.worker / '.agentic/PROJECT_CONFIG.yaml').write_text(
            json.dumps(governance), encoding='utf-8', newline='\n')
        shutil.copyfile(ROOT / '.agentic/workflow.yaml', self.worker / '.agentic/workflow.yaml')
        self.command('-C', str(self.worker), 'add', '.')
        self.command('-C', str(self.worker), 'commit', '-m', 'synthetic baseline')
        self.command('-C', str(self.worker), 'checkout', '-b', 'codex/test')
        (self.worker / 'src/a.py').write_text('value = 2\n', encoding='utf-8', newline='\n')
        self.command('-C', str(self.worker), 'commit', '-am',
                     'synthetic candidate\n\nWriter: codex/' + CANDIDATE_CODEX_RUN_ID)
        self.remote = self.base / 'remote.git'
        self.command('clone', '--bare', str(self.worker), str(self.remote))
        self.command('clone', '--branch', 'codex/test', str(self.remote), str(self.critic))
        origin = 'https://github.com/fixture/project.git'
        self.command('-C', str(self.worker), 'remote', 'add', 'origin', origin)
        self.command('-C', str(self.critic), 'remote', 'set-url', 'origin', origin)
        accepted = self.command('-C', str(self.worker), 'rev-parse', 'main').strip()
        for checkout in (self.worker, self.critic):
            self.command('-C', str(checkout), 'update-ref', 'refs/remotes/origin/main', accepted)
            self.command('-C', str(checkout), 'symbolic-ref', 'refs/remotes/origin/HEAD',
                         'refs/remotes/origin/main')
        self.head = self.command('-C', str(self.worker), 'rev-parse', 'HEAD').strip()
        ci_tree = self.command('-C', str(self.worker), 'rev-parse', 'HEAD^{tree}').strip()
        ci_merge = self.command('-C', str(self.worker), 'commit-tree', ci_tree,
            '-p', accepted, '-p', self.head, '-m', 'Synthetic CI merge').strip()
        self.command('-C', str(self.critic), 'fetch', '--no-tags', str(self.worker), ci_merge)
        self.command('--git-dir', str(self.remote), 'fetch', '--no-tags', str(self.worker), ci_merge)
        # This is production-shaped retained controller evidence.  The real CLI
        # must discover and register it through HostDriver; the test never
        # injects a verifier or a provenance result.
        retained = self.state / 'runs' / CANDIDATE_CONTROLLER_RUN_ID
        retained.mkdir(parents=True)
        log_raw = (json.dumps({'type': 'thread.started',
                               'thread_id': CANDIDATE_CODEX_RUN_ID})
                   + '\n').encode('utf-8')
        result_raw = b'{"outcome":"CHANGED"}\n'
        (retained / 'codex.jsonl').write_bytes(log_raw)
        (retained / 'result.json').write_bytes(result_raw)
        registrar = HostDriver.__new__(HostDriver)
        registrar.state = self.state
        registrar.worker = self.worker
        registrar._record_codex_identity(
            CANDIDATE_CONTROLLER_RUN_ID, retained, retained,
            retained / 'result.json')
        registrar.register_commit_run_log(
            CANDIDATE_CONTROLLER_RUN_ID, self.head)
        # A measured miniature runtime uses the production modules and CLI, with
        # its own exact source inventory. No integrity function is monkeypatched.
        shutil.copytree(ROOT / '.agentic/lib', self.runtime / '.agentic/lib', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copytree(ROOT / '.agentic/schemas', self.runtime / '.agentic/schemas')
        shutil.copyfile(ROOT / '.agentic/workflow.yaml', self.runtime / '.agentic/workflow.yaml')
        shutil.copytree(ROOT / '.agentic/review-loop', self.runtime / '.agentic/review-loop')
        (self.runtime / '.agentic/scripts').mkdir()
        shutil.copyfile(ROOT / '.agentic/scripts/review_loop.py', self.runtime / '.agentic/scripts/review_loop.py')
        (self.runtime / '.agentic/PROJECT_CONFIG.yaml').write_text(
            json.dumps(governance), encoding='utf-8', newline='\n')
        manifest = {'format': 'awf-manifest-1', 'template_version': VERSION,
            'files': {p.relative_to(self.runtime).as_posix(): sha256(p.read_bytes()) for p in sorted(self.runtime.rglob('*')) if p.is_file()}}
        manifest_raw = json.dumps(manifest).encode()
        (self.runtime / 'MANIFEST.json').write_bytes(manifest_raw)
        contract = self.state / 'contract.md'
        contract.write_text('Synthetic authorized scope: set src/a.py value to 3.', encoding='utf-8')
        self.config = json.loads((ROOT / '.agentic/review-loop/host-config.example.json').read_text(encoding='utf-8'))
        self.config.update(repository='fixture/project', repository_id=12, pr=7, github_host='github.com',
            head_branch='codex/test', state_dir=str(self.state), worker_checkout=str(self.worker), critic_checkout=str(self.critic),
            contract_path=str(contract), contract_sha256=sha256(contract.read_bytes()), runtime_manifest_sha256=sha256(manifest_raw),
            models={'worker': 'fixture-worker', 'critic': 'fixture-critic'}, allowed_paths=['src/a.py'],
            required_checks=[{'name': 'test', 'app_id': 1, 'workflow_path': '.github/workflows/ci.yml', 'workflow_sha256': sha256(b'workflow\n')}])
        self.config['executables'] = {kind: {'path': str(self.launchers / ('fake-' + kind + '.exe')),
            'sha256': sha256((self.launchers / ('fake-' + kind + '.exe')).read_bytes())} for kind in ['git', 'gh', 'codex']}
        context = fixture_ci_context(governance, dict(
            repository_id=12, pr_number=7, head_sha=self.head,
            target_base_sha=accepted, merge_base_sha=accepted,
            head_tree_sha=ci_tree, integration_tree_sha=ci_tree, tested_merge_sha=ci_merge))
        self.pin_review_ci(context)
        pin_synthetic_qualification(self.config, self.state, self.head)
        self.config_path = self.state / 'host.json'
        self.config_path.write_text(json.dumps(self.config), encoding='utf-8')
        self.calls = self.base / 'process-calls.jsonl'
        self.fixture_path = self.base / 'fixture.json'
        self.fixture_config = {'real_git': self.real_git, 'remote': str(self.remote), 'calls': str(self.calls),
                               'review_ci_context_path': self.config['review_ci_context_path'],
                               'provider_ci_path': str(self.state / 'provider-ci.json')}
        self.fixture_path.write_text(json.dumps(self.fixture_config), encoding='utf-8')
        self.env = dict(os.environ, AWF_FIXTURE_CONFIG=str(self.fixture_path), PYTHONDONTWRITEBYTECODE='1')
        for name in ['GH_TOKEN', 'GITHUB_TOKEN', 'ANTHROPIC_API_KEY', 'OPENAI_API_KEY', 'CODEX_API_KEY']:
            self.env[name] = 'synthetic-not-a-secret'
        self.env.update(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='core.fsmonitor', GIT_CONFIG_VALUE_0='synthetic-invalid-program')

    def pin_review_ci(self, context):
        context['repository'] = str(self.critic)
        for check in context['bundle']['ci']['checks']:
            check.update(name='test', app_id=1, workflow_path='.github/workflows/ci.yml', check_id='1')
        observed_at = now_text()
        elapsed = timestamp(observed_at) - timestamp(context['now'])
        def rebase_times(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key.endswith('_at') and isinstance(item, str):
                        value[key] = (timestamp(item) + elapsed).strftime('%Y-%m-%dT%H:%M:%SZ')
                    else:
                        rebase_times(item)
            elif isinstance(value, list):
                for item in value:
                    rebase_times(item)
        for record in [context['bundle']['worker'], context['bundle']['ci'],
                       *context['bundle']['runs']]:
            rebase_times(record)
        context['now'] = observed_at
        admit(context)
        ci_path = self.state / 'review-ci.json'
        ci_raw = json.dumps(context, sort_keys=True).encode('utf-8')
        ci_path.write_bytes(ci_raw)
        self.config.update(review_ci_context_path=str(ci_path),
            review_ci_producers={role: [context['bundle'][name]['producer_id']]
                                 for role, name in (('collector', 'ci'), ('worker', 'worker'))})
        # Provider fixture state is independent of subsequent retained-context edits.
        report_path = self.state / 'provider-ci.json'
        report_path.write_text(json.dumps(dict(
            tested_commit_sha=context['bundle']['candidate']['tested_merge_sha'],
            completed_at=context['bundle']['ci']['checks'][0]['completed_at'],
            tests_executed=context['bundle']['ci']['checks'][0]['tests_executed'])),
            encoding='utf-8', newline='\n')

    def refresh_review_ci(self):
        context = json.loads(Path(self.config['review_ci_context_path']).read_text(encoding='utf-8'))
        head = self.command('--git-dir', str(self.remote), 'rev-parse', 'codex/test').strip()
        if head == context['bundle']['candidate']['head_sha']:
            return
        base = self.command('--git-dir', str(self.remote), 'rev-parse', 'main').strip()
        tree = self.command('-C', str(self.worker), 'rev-parse', head + '^{tree}').strip()
        merge = self.command('-C', str(self.worker), 'commit-tree', tree,
                             '-p', base, '-p', head, '-m', 'Synthetic CI merge').strip()
        self.command('-C', str(self.critic), 'fetch', '--no-tags', str(self.worker), merge)
        self.command('--git-dir', str(self.remote), 'fetch', '--no-tags', str(self.worker), merge)
        candidate = dict(context['bundle']['candidate'], head_sha=head,
                         target_base_sha=base, merge_base_sha=base,
                         head_tree_sha=tree, integration_tree_sha=tree, tested_merge_sha=merge)
        self.pin_review_ci(fixture_ci_context(context['config'], candidate))

    def command(self, *args):
        result = subprocess.run([self.real_git, *args], capture_output=True, text=True, encoding='utf-8', timeout=30)
        if result.returncode:
            raise AssertionError(result.stderr)
        return result.stdout

    def mode(self, **values):
        self.fixture_config.update(values)
        self.fixture_path.write_text(json.dumps(self.fixture_config), encoding='utf-8')

    def cli(self, command, code=0):
        if command == 'tick':
            self.refresh_review_ci()
        result = subprocess.run([sys.executable, '-B', str(self.runtime / '.agentic/scripts/review_loop.py'),
            '--config', str(self.config_path), command], cwd=self.base, env=self.env,
            capture_output=True, text=True, encoding='utf-8', timeout=120)
        logs = '\n'.join(p.read_text(encoding='utf-8') for p in (self.state / 'runs').glob('*/codex.jsonl')) if result.returncode != code else ''
        self.assertEqual(result.returncode, code, result.stdout + result.stderr + logs)
        self.assertNotIn('Traceback (most recent call last)', result.stderr)
        return json.loads(result.stdout or result.stderr)

    def observations(self, kind=None):
        values = [json.loads(line) for line in self.calls.read_text(encoding='utf-8').splitlines()]
        return [value for value in values if kind is None or value['kind'] == kind]

    @unittest.skipUnless(os.name == 'nt', 'Windows launcher regression')
    def test_windows_launcher_preserves_stdin_bytes_without_bom(self):
        payload = '{"body":"café π 漢字 🚀"}\n'.encode('utf-8')
        result = run_bounded(
            [str(self.launchers / 'fake-gh.exe'), '--awf-report-stdin'],
            stdin=payload, cwd=self.base, env=self.env, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', errors='replace'))
        report = json.loads(result.stdout.decode('utf-8'))
        self.assertNotEqual(report['prefix'][:6], 'efbbbf', report)
        self.assertEqual(report['length'], len(payload), report)
        self.assertEqual(report['sha256'], sha256(payload), report)

    def test_production_cli_check_enroll_tick_real_process_amendment_cycle(self):
        self.assertEqual(self.cli('check')['status'], 'PREFLIGHT_PASSED')
        self.assertEqual(self.cli('enroll')['phase'], 'REVIEW')
        self.assertEqual([self.cli('tick')['phase'] for _ in range(4)], ['AMEND', 'REVIEW', 'WAIT_CI', 'READY_FOR_FINAL_GATE'])
        state = self.cli('status')
        self.assertEqual(state['agent_runs'], 3)
        self.assertEqual(state['cycles'], 1)
        new = self.command('--git-dir', str(self.remote), 'rev-parse', 'codex/test').strip()
        self.assertNotEqual(new, self.head)
        self.assertEqual(self.command('-C', str(self.worker), 'rev-parse', 'HEAD^').strip(), self.head)
        self.assertEqual(self.command('-C', str(self.worker), 'status', '--porcelain'), '')
        initial_message = self.command('-C', str(self.worker), 'show', '-s',
                                       '--format=%B', self.head)
        self.assertIn('Writer: codex/' + CANDIDATE_CODEX_RUN_ID,
                      initial_message)
        self.assertEqual(uuid.UUID(CANDIDATE_CODEX_RUN_ID).version, 4)
        amendment_message = self.command('-C', str(self.worker), 'show', '-s',
                                         '--format=%B', new)
        writer_id = amendment_message.rsplit('Writer: codex/', 1)[1].strip()
        worker_bindings = []
        for path in (self.state / 'runs').glob('*/codex-identity.json'):
            binding = json.loads(path.read_text(encoding='utf-8'))
            result_path = path.parent / binding['result']
            result = json.loads(result_path.read_text(encoding='utf-8'))
            if result.get('outcome') == 'CHANGED':
                worker_bindings.append(binding['codex_run_id'])
        self.assertIn(writer_id, worker_bindings)
        models = self.observations('codex')
        self.assertEqual(len(models), 3)
        for call in models:
            self.assertNotIn('GH_TOKEN', call['environment'])
            self.assertNotIn('GITHUB_TOKEN', call['environment'])
            self.assertIn('--output-schema', call['argv'])
            self.assertIn('--output-last-message', call['argv'])
            self.assertEqual(call['environment']['PYTHONDONTWRITEBYTECODE'], '1')
        for call in self.observations():
            self.assertNotIn('ANTHROPIC_API_KEY', call['environment'])
            self.assertNotIn('CODEX_API_KEY', call['environment'])
            self.assertNotIn('OPENAI_API_KEY', call['environment'])
            self.assertNotIn('GIT_CONFIG_COUNT', call['environment'])
            self.assertEqual(call['environment']['GIT_TERMINAL_PROMPT'], '0')
            if call['kind'] == 'git':
                self.assertIn('protocol.file.allow=never', call['argv'])
                self.assertIn('core.fsmonitor=false', call['argv'])
                self.assertTrue(any(x.startswith('core.hooksPath=') for x in call['argv']))
            elif call['kind'] == 'gh':
                self.assertEqual(call['argv'][:4],
                                 ['api', '--hostname', 'github.com', '--method'])
                if call['argv'][4] == 'POST':
                    self.assertEqual(call['argv'][5:],
                                     ['repos/fixture/project/issues/7/comments',
                                      '--input', '-'])
                else:
                    self.assertEqual(call['argv'][4], 'GET')
                self.assertEqual(call['environment']['GH_TOKEN'], 'synthetic-not-a-secret')
        self.assertTrue(any('show' in call['argv'] for call in self.observations('git')))

    def test_null_ci_app_pauses_with_pinned_identity_diagnostic(self):
        self.mode(critic_mode='approve', api_mode='null_app')
        self.cli('enroll')
        self.assertEqual(self.cli('tick')['phase'], 'WAIT_CI')
        paused = self.cli('tick', code=2)
        self.assertEqual(paused['phase'], 'PAUSED')
        self.assertIn('missing/null app identity', paused['reason'])
        self.assertNotIn('TypeError', paused['reason'])

    def test_real_critic_process_cannot_mutate_checkout(self):
        self.mode(agent_mode='mutate_checkout')
        self.cli('enroll')
        paused = self.cli('tick', code=2)
        self.assertIn('Critic mutated its checkout', paused['reason'])
        self.assertIsNotNone(paused['inflight'])

    def test_agent_schema_rejection_retains_run_and_log(self):
        self.mode(agent_mode='schema_invalid')
        self.cli('enroll')
        paused = self.cli('tick', code=2)
        self.assertIn('Additional properties', paused['reason'])
        run = self.state / 'runs' / paused['inflight']['id']
        self.assertTrue((run / 'codex.jsonl').is_file())
        self.assertTrue((run / 'result.json').is_file())

    def test_nonzero_agent_process_is_retained_without_replay(self):
        self.mode(agent_mode='nonzero')
        self.cli('enroll')
        paused = self.cli('tick', code=2)
        self.assertIn('codex failed; inspect retained run log', paused['reason'])
        run = self.state / 'runs' / paused['inflight']['id']
        events = [json.loads(line) for line in
                  (run / 'codex.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(events[-1], {'type': 'synthetic.failed', 'message': 'Synthetic model failure'})
        self.assertEqual(self.cli('tick', code=2)['inflight'], paused['inflight'])
        self.assertEqual(len(self.observations('codex')), 1)

    def test_gh_malformed_and_nonzero_process_fail_before_enrollment(self):
        for mode in ['malformed', 'nonzero']:
            self.mode(api_mode=mode)
            rejected = self.cli('check', code=2)
            self.assertEqual(rejected['status'], 'REJECTED')
            self.assertFalse(rejected['merge_authorized'])
        self.assertEqual(self.observations('codex'), [])

    def test_unsupported_host_fails_before_external_process(self):
        self.config['github_host'] = 'ghe.example.invalid'
        self.config_path.write_text(json.dumps(self.config), encoding='utf-8')
        rejected = self.cli('check', code=2)
        self.assertIn('supports github.com only', rejected['reason'])
        self.assertFalse(self.calls.exists())

    def test_cli_rejects_runtime_tampering_before_external_process(self):
        (self.runtime / '.agentic/review-loop/critic-prompt.md').write_text('tampered', encoding='utf-8')
        rejected = self.cli('check', code=2)
        self.assertIn('Source digest mismatch', rejected['reason'])
        self.assertFalse(self.calls.exists())


if __name__ == '__main__':
    unittest.main()
