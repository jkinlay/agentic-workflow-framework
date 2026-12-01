"""Host admission must precede tools; receipts establish delivery, not cognition."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import types
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from agentic import ValidationError, gates, review_loop
from agentic.canonical import canonical, candidate_id, fingerprint, sha256
from agentic.safeio import Tree
from agentic.coding_standards_host import (
    AdmissionDriver, RetainedAdmission, accepted_enabled, observe_admission,
    require_current_admission,
)
from test_awf314_standards_review import fixture, unreadable_policy, RUN, TIME, PATHS
from test_awf314_review_loop_schemas import CANDIDATE, record

ROOT = Path(__file__).resolve().parents[2]

# Frozen HEAD adapters, pinned for source archives and installed tests too.
FROZEN = {'adapter': ('f4636697d5e83969738382cf5f47e9389732bfd9f03448bb7313f9a1ecb2ac76', 'afe2778938a620b6c5b8bcf5674325a379f274ec', 166432), 'host': ('f9ed3006e80f38466a8e96ae8fd8ac8d33630c07d1879e99ed1b8f81cecee70d', 'c08615dc2f09e8ec58f6a2b037e5b8e8a8076287', 129778)}


def _admission_effect_sites(source, names, relative):
    """Discover sinks, injected callbacks and their local callers, not line pins."""
    import ast
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update({item.asname or item.name: item.name for item in node.names})
        elif isinstance(node, ast.ImportFrom):
            aliases.update({item.asname or item.name: (node.module or '') + '.' + item.name
                for item in node.names})
    def resolve(name):
        seen = set()
        while name.split('.', 1)[0] in aliases and name.split('.', 1)[0] not in seen:
            root, *tail = name.split('.', 1)
            seen.add(root)
            name = aliases[root] + ('.' + tail[0] if tail else '')
        return name
    def port_name(node):
        # Attribute selection keeps its receiver through assignment aliases.
        # Unknown names on an adapter remain possible operational effects.
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == 'getattr' and len(node.args) >= 2):
            attribute = (node.args[1].value if isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str) else '<dynamic>')
            return port_name(node.args[0]) + '.' + attribute
        return ast.unparse(node)
    adapter_receivers = {'git', 'self.git', 'driver', 'self.api'}
    process_calls = {'run', 'Popen', 'call', 'check_call', 'check_output',
        'getoutput', 'getstatusoutput', 'system', 'popen', 'posix_spawn', 'posix_spawnp',
        'create_subprocess_exec', 'create_subprocess_shell'}
    capability_leaves = {'git', 'api', 'api_post', 'run', 'Popen', 'call',
        'check_call', 'check_output', 'getoutput', 'getstatusoutput', 'system',
        'popen', 'posix_spawn', 'posix_spawnp', 'create_subprocess_exec',
        'create_subprocess_shell', 'launch', 'create_draft_pr', 'observe_created_pr',
        'reconcile_created_pr', 'amend', 'review', '_launch_agent', 'binding_for_dispatch'}
    # Aliasing a driver method cannot remove the effect's admission boundary.
    known_leaves = ({name.rsplit('.', 1)[-1] for name in names}
        | {'_Git', 'run_bounded'} | capability_leaves)
    resolved_receivers = {resolve(receiver) for receiver in adapter_receivers}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and (isinstance(node.value, (ast.Name, ast.Attribute))
                or (isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name)
                    and node.value.func.id == 'getattr'
                    and port_name(node.value).rsplit('.', 1)[-1] in known_leaves | {'<dynamic>'}))):
            value = resolve(port_name(node.value))
            if ((value.split('.', 1)[0] in {'subprocess', 'os', 'asyncio'}
                    and value.rsplit('.', 1)[-1] in process_calls)
                    or value.rsplit('.', 1)[-1] in known_leaves
                    or value.startswith('driver.') or value in resolved_receivers
                    or value.rsplit('.', 1)[0] in resolved_receivers):
                aliases.update({target.id: value for target in node.targets if isinstance(target, ast.Name)})
    resolved_receivers = {resolve(receiver) for receiver in adapter_receivers}
    # The source-bound reproducer retains its reviewed bytes. Its _Git port
    # performs a fresh check for every inherited constructor/read operation,
    # under the current driver established by the outer admission wrapper.
    admitted_git = False
    if relative == 'lib/agentic/providers/github_review_host.py':
        port = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == '_Git'), None)
        wrapper = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_admission_call'), None)
        binding = ast.parse('HostDriver._reproduce_manifests = _admission_call(HostDriver._reproduce_manifests)').body[0]
        def guarded_delegate(node, name):
            for call in ast.walk(node):
                if not isinstance(call, ast.Call) or ast.unparse(call.func) != name:
                    continue
                parent = parents.get(call);keyword = parents.get(parent);guard = parents.get(keyword)
                if (isinstance(parent, ast.Lambda) and parent.body is call
                        and isinstance(keyword, ast.keyword) and keyword.arg == 'effect'
                        and isinstance(guard, ast.Call) and ast.unparse(guard.func) == 'require_current_admission'):
                    return True
            return False
        admitted_git = (port is not None and wrapper is not None
            and [ast.unparse(n) for n in port.bases] == ['_ProvenanceGit']
            and not any(isinstance(n, ast.FunctionDef) and n.name == '__init__' for n in port.body)
            and guarded_delegate(port, '_ProvenanceGit.run') and guarded_delegate(wrapper, 'method')
            and any(ast.dump(n, include_attributes=False) == ast.dump(binding, include_attributes=False)
                for n in tree.body))
    details = {}
    for node in calls:
        scopes, formal = [], set()
        ancestor = node
        while ancestor in parents:
            ancestor = parents[ancestor]
            if isinstance(ancestor, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scopes.append(ancestor.name)
                formal.update(arg.arg for arg in [*ancestor.args.posonlyargs,
                    *ancestor.args.args, *ancestor.args.kwonlyargs])
        name = ast.unparse(node.func)
        port = port_name(node.func)
        resolved = resolve(port)
        leaf = resolved.rsplit('.', 1)[-1]
        callback = isinstance(node.func, ast.Name) and name in formal
        # These ports are the existing time/configuration/validation substrate.
        # Internal method delegation and the guard's own dispatch are not new
        # operational effect sites; the delegated implementations are scanned.
        trusted = ((name == 'clock' and ('production_review_batching_cycle' in scopes
                    or '_post_provider_controller_time' in scopes))
            or (name == 'load_calendar' and 'production_review_batching_cycle' in scopes)
            or (name == 'cls' and 'from_project' in scopes)
            or (name == 'standards_evidence' and 'run_first_draft' in scopes)
            or (name in {'effect', 'driver'} and 'require_current_admission' in scopes)
            or (name == 'method' and '_terminal_agent_call' in scopes))
        capability = ((isinstance(node.func, ast.Attribute) or port != name or resolved != name)
            and (leaf in capability_leaves or port.rsplit('.', 1)[0] in adapter_receivers
                or resolved.rsplit('.', 1)[0] in resolved_receivers))
        driver_call = (isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name) and node.func.value.id == 'driver')
        observer = (isinstance(node.func, ast.Name)
            and name.startswith(('observe_', 'deliver_')) and name != 'observe_admission')
        alias_sink = (resolved.split('.', 1)[0] in {'subprocess', 'os', 'asyncio'}
            and leaf in process_calls) or (resolved != name and (leaf in known_leaves or resolved.startswith('driver.')))
        dynamic_getattr = (name == 'getattr' and len(node.args) >= 2
            and not (isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str))
            and resolve(port_name(node.args[0])) in resolved_receivers)
        base = (name in names or driver_call or capability or observer or alias_sink
            or dynamic_getattr or (callback and not trusted))
        receiver = node
        # Normalizing an already-returned string is pure; preserve the existing
        # pathname-review fingerprints while checking the Git receiver itself.
        while (isinstance(parents.get(receiver), ast.Attribute)
                and parents[receiver].value is receiver
                and parents[receiver].attr == 'replace'
                and isinstance(parents.get(parents[receiver]), ast.Call)):
            normalized = parents[parents[receiver]]
            if normalized.keywords or not all(isinstance(arg, ast.Constant) for arg in normalized.args):
                break
            receiver = normalized
        parent = parents.get(receiver)
        keyword = parents.get(parent)
        guard = parents.get(keyword)
        protected = (isinstance(parent, ast.Lambda) and parent.body is receiver
            and isinstance(keyword, ast.keyword) and keyword.arg == 'effect'
            and isinstance(guard, ast.Call) and isinstance(guard.func, ast.Name)
            and guard.func.id == 'require_current_admission')
        if admitted_git and scopes and scopes[0] == '_reproduce_manifests' and name in {'_Git', 'git.run'}:
            protected = True
        details[node] = (name, scopes, base, protected)
    # Local helpers that delegate to a sink also establish the dynamic driver
    # scope. Every callback inside them still performs its own fresh check.
    effectful = set()
    changed = True
    while changed:
        previous = set(effectful)
        for node, (name, scopes, base, _) in details.items():
            if scopes and (base or (isinstance(node.func, ast.Name) and name in effectful)):
                if scopes[0] not in {'_clock_text', 'require_current_admission'}:
                    effectful.add(scopes[0])
        changed = effectful != previous
    return [(node, scopes, protected) for node, (name, scopes, base, protected) in details.items()
        if base or (isinstance(node.func, ast.Name) and name in effectful)]


class HostDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.gettempdir()) / ('awf314-host-' + uuid.uuid4().hex)
        self.root.mkdir()
        self.tree = Tree(self.root)
        self.addCleanup(self.tree.close)
        self.context, self.binding = fixture('worker', accepted_config=dict(
            project=dict(id='12345678-1234-4234-9234-123456789abc'),
            github=dict(repository_id=123), coding_standards_file='docs/code-style.md',
            validation=dict(commands=['python -m lint'], lint_command_indexes=[0])))
        self.policy = self.context['policy']
        self.config = json.loads(self.policy.config_raw)
        self.config['coding_standards_file'] = self.policy.standard.path
        self.events = []

    def host(self, acknowledge=None):
        from agentic.coding_standards_host import StandardsHost
        return StandardsHost(tree=self.tree, repository_root=ROOT,
            config=self.config, root_registration_sha256='e'*64,
            limits=self.context['limits'], lint_enrollment=self.context['lint_enrollment'],
            acknowledge=acknowledge or self.acknowledge, clock=lambda: TIME)

    def acknowledge(self, task):
        self.events.append(('acknowledge', deepcopy(task)))
        return {key: task[key] for key in ('run_id', 'role', 'phase', 'binding',
            'snapshot_sha256', 'read_content_sha256', 'delivery_receipt_sha256')}

    @contextmanager
    def resolved(self):
        # Pure host fixtures provide accepted policy without a Git repository.
        with patch('agentic.coding_standards_policy.resolve_policy', return_value=self.policy) as resolver, \
                patch('agentic.coding_standards_host.accepted_enabled', return_value=True):
            yield resolver

    def test_enabled_missing_snapshot_refuses_instead_of_legacy(self):
        context = dict(self.context, snapshot=None)
        for call in (
            lambda: gates.validate_standards_review(context, role='worker',
                binding=self.binding, run_id=RUN, paths=PATHS),
            lambda: review_loop.compact_result_schema_path('worker', context),
        ):
            with self.subTest(call=call), self.assertRaisesRegex(
                    ValidationError, 'CODING_STANDARDS_SNAPSHOT_MISSING'):
                call()

    def test_missing_snapshot_refusal_does_not_read_optional_policy(self):
        context = dict(self.context, snapshot=None)
        with unreadable_policy(), self.assertRaisesRegex(
                ValidationError, 'CODING_STANDARDS_SNAPSHOT_MISSING'):
            review_loop.compact_result_schema_path('worker', context)

    def test_delivery_and_acknowledgement_all_roles_before_admission(self):
        host = self.host()
        for role in ('worker', 'amendment', 'critic', 'specialist'):
            run = str(uuid.uuid4())
            with self.resolved() as resolve:
                admission = host.prepare(role=role, run_id=run, binding=self.binding, paths=PATHS)
                host.require_admission(admission, role=role, run_id=run, binding=self.binding)
            self.assertEqual(resolve.call_args.args, (ROOT, self.config))
            task = self.events[-1][1]
            phase = 'BEFORE_WRITE' if role in ('worker', 'amendment') else 'BEFORE_REVIEW'
            self.assertEqual((task['role'], task['phase']), (role, phase))
            self.assertEqual(task['raw'], self.policy.standard.raw.decode('utf-8'))
            self.assertIn('not additional authority', task['instructions'])
            self.assertEqual(admission.context['records'][run]['read']['phase'], phase)
            self.assertEqual(host.store.read(admission.snapshot), self.policy.standard.raw)

    def test_scoped_enrollment_survives_host_restart(self):
        host = self.host()
        with self.resolved():
            host.prepare(role='worker', run_id=RUN, binding=self.binding, paths=PATHS)
        restarted = self.host()
        self.assertTrue(restarted.previously_enabled())
        with self.resolved() as resolver:
            restarted.prepare(role='worker', run_id=str(uuid.uuid4()), binding=self.binding, paths=PATHS)
        self.assertTrue(resolver.call_args.kwargs['previously_enabled'])

    def test_absent_or_wrong_acknowledgement_never_admits(self):
        for result in (None, {}, {'phase': 'BEFORE_REVIEW'}):
            host = self.host(lambda task: result)
            with self.resolved(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_UNACKNOWLEDGED'):
                host.prepare(role='worker', run_id=str(uuid.uuid4()), binding=self.binding, paths=PATHS)

    def test_transport_failure_is_named_unacknowledged_refusal(self):
        def unavailable(task):
            raise PermissionError('synthetic private transport diagnostic')
        host = self.host(unavailable)
        with self.resolved(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_UNACKNOWLEDGED'):
            host.prepare(role='worker', run_id=RUN, binding=self.binding, paths=PATHS)

    def test_delivery_replay_role_run_candidate_and_project_refused(self):
        host = self.host()
        with self.resolved():
            admission = host.prepare(role='worker', run_id=RUN, binding=self.binding, paths=PATHS)
            cases = [('critic', RUN, self.binding), ('worker', str(uuid.uuid4()), self.binding),
                ('worker', RUN, dict(self.binding, candidate_id='e'*64)),
                ('worker', RUN, dict(self.binding, repository_id=999))]
            for role, run, binding in cases:
                with self.subTest(role=role, run=run, binding=binding), self.assertRaises(ValidationError):
                    host.require_admission(admission, role=role, run_id=run, binding=binding)

    def test_swap_between_delivery_and_acknowledgement_refuses(self):
        host = None
        def swap(task):
            path = self.root / host.store.object_path(task['read_content_sha256'])
            path.write_bytes(b'Changed accepted bytes.\n')
            return self.acknowledge(task)
        host = self.host(swap)
        with self.resolved(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_SNAPSHOT_INVALID'):
            host.prepare(role='worker', run_id=RUN, binding=self.binding, paths=PATHS)

    def test_changed_policy_and_post_ack_snapshot_refuse(self):
        host = self.host()
        with self.resolved():
            admission = host.prepare(role='worker', run_id=RUN, binding=self.binding, paths=PATHS)
        with patch('agentic.coding_standards_policy.resolve_policy',
                   return_value=replace(self.policy, default_branch_commit='f'*40)), \
                self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_POLICY_CHANGED'):
            host.require_admission(admission, role='worker', run_id=RUN, binding=self.binding)
        (self.root / admission.snapshot.object_path).write_bytes(b'Changed.\n')
        with self.resolved(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_SNAPSHOT_INVALID'):
            host.require_admission(admission, role='worker', run_id=RUN, binding=self.binding)

    def test_lint_commands_dependencies_and_coverage_bound_before_ack(self):
        dependency = b'Accepted lint settings.\n'
        self.context['lint_enrollment']['dependencies'] = {'lint.toml': sha256(dependency)}
        host = self.host()
        with self.resolved(), patch.object(host, '_dependency_bytes', return_value=dependency):
            admission = host.prepare(role='worker', run_id=RUN, binding=self.binding, paths=PATHS)
        task = self.events[-1][1]
        self.assertEqual(task['lint_commands'], ['python -m lint'])
        self.assertEqual(task['lint_enrollment']['dependencies'], {'lint.toml': sha256(dependency)})
        self.assertEqual(admission.context['lint_enrollment'], self.context['lint_enrollment'])
        self.context['lint_enrollment']['commands'][0]['command_sha256'] = 'f'*64
        with self.resolved(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_LINT_INVALID'):
            self.host().prepare(role='worker', run_id=str(uuid.uuid4()), binding=self.binding, paths=PATHS)

    def test_disabled_coordinator_never_loads_policy(self):
        from agentic.coding_standards_host import prepare_host_delivery
        with unreadable_policy(), patch('agentic.coding_standards_host.accepted_enabled', return_value=False):
            payload = {'role': 'writer', 'lifecycle_stage': 'implementation'}
            self.assertIsNone(prepare_host_delivery(None, ROOT, {}, payload=payload))

    def test_enabled_host_without_delivery_capability_refuses(self):
        from agentic.coding_standards_host import prepare_host_delivery
        with patch('agentic.coding_standards_host.accepted_enabled', return_value=True), \
                self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_HOST_UNAVAILABLE'):
            prepare_host_delivery(None, ROOT, self.config, payload={})

    def test_probe_uses_immutable_default_policy_with_optional_loader_denied(self):
        from agentic.coding_standards_host import accepted_enabled
        from test_awf314_coding_standards_policy import ReaderTests, CONFIG, REF, config
        repository = ReaderTests(methodName='runTest')
        repository.setUp()
        self.addCleanup(repository.doCleanups)
        with unreadable_policy():
            self.assertTrue(accepted_enabled(repository.root, config(None)))
            repository.write(CONFIG, canonical(config(None)))
            repository.commit()
            # A candidate proposal cannot enroll itself.
            self.assertFalse(accepted_enabled(repository.root, config()))
            repository.run_git(repository.root, 'symbolic-ref', 'refs/remotes/origin/HEAD', REF + '-missing')
            self.assertFalse(accepted_enabled(repository.root, config(None)))
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_UNOBSERVED'):
                accepted_enabled(repository.root, config(None), previously_enabled=True)

    def test_redirected_enabled_invocation_refuses_scope_before_legacy_delivery(self):
        from agentic import shared_owner_policy as reader
        from agentic.coding_standards_host import accepted_enabled, prepare_host_delivery
        from agentic.coding_standards_policy import resolve_policy
        from test_awf314_coding_standards_policy import ReaderTests, CONFIG, config
        repository = ReaderTests(methodName='runTest')
        repository.setUp()
        self.addCleanup(repository.doCleanups)
        target = repository.temp / 'other-runtime'
        scripts = target / '.agentic/scripts'
        scripts.mkdir(parents=True)
        (scripts / 'fixture.py').write_text('# Synthetic runtime entry\n', encoding='utf-8')
        link = repository.root / '.agentic/scripts'
        if os.name == 'nt':
            result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(scripts)],
                capture_output=True, timeout=30, check=False)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
        else:
            link.symlink_to(scripts, target_is_directory=True)
        with patch.object(sys, 'argv', [str(link / 'fixture.py')]):
            self.assertEqual(list(reader._invoked_projects(target.resolve())), [repository.root])
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_SCOPE'):
                resolve_policy(target, config(None))
            with unreadable_policy():
                for call in (lambda: accepted_enabled(target, config(None)),
                             lambda: prepare_host_delivery(None, target, config(None), payload={})):
                    with self.subTest(call=call), self.assertRaisesRegex(
                            ValidationError, 'CODING_STANDARDS_SCOPE'):
                        call()
            repository.write(CONFIG, canonical(config(None)))
            repository.commit()
            with unreadable_policy():
                self.assertFalse(accepted_enabled(target, config(None)))
                self.assertIsNone(prepare_host_delivery(None, target, config(None), payload={}))
                with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_SCOPE'):
                    accepted_enabled(target, config(None), previously_enabled=True)

    def test_consumption_is_single_use_and_rehashes_before_tools(self):
        host = self.host()
        with self.resolved():
            admission = host.prepare(role='worker', run_id=RUN, binding=self.binding, paths=PATHS)
            host.consume(admission)
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_READ_REPLAY'):
                host.consume(admission)
        self.assertEqual(len(self.events), 1)

    def test_controller_retains_enrollment_and_read_before_dispatch(self):
        from agentic.continuous_controller import ContinuousControllerStore, prepare_controller_standards
        from test_reference_controller_adapter import _dispatch_payload
        payload = _dispatch_payload()
        payload['paths'] = PATHS
        self.binding['issue_id'] = payload['ticket']
        host = self.host()
        host.binding_for_dispatch = lambda value: deepcopy(self.binding)
        store = ContinuousControllerStore(self.root / 'controller.db', ['A'], worktree_roots=(ROOT,))
        with self.resolved(), patch('agentic.coding_standards_host.accepted_enabled', return_value=True):
            admission = prepare_controller_standards(store, ROOT, self.config, payload, host, TIME)
            with store.connection() as db:
                rows = dict(db.execute("SELECT key,value FROM controller_meta WHERE key LIKE 'coding-standards%'").fetchall())
            self.assertIn('ENABLED', rows.values())
            retained = json.loads(rows['coding-standards-read:' + payload['dispatch_id']])
            self.assertEqual(retained['read'], json.loads(admission.read_json))
            self.assertEqual(retained['exact_tuple'], payload['exact_tuple'])
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_READ_REPLAY'):
                prepare_controller_standards(store, ROOT, self.config, payload, host, TIME)
        with unreadable_policy(), patch('agentic.coding_standards_host.accepted_enabled', return_value=False):
            self.assertIsNone(prepare_controller_standards(store, ROOT, self.config, payload, None, TIME))

    def reference(self, directory, host=None, baseline=False):
        from test_reference_controller_adapter import _base_config, FakeRunner, FakeClock
        directory.mkdir()
        config = _base_config(directory)
        namespace = self.baseline('adapter') if baseline else runpy.run_path(
            str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))
        runner = FakeRunner()
        if host is not None:
            config['_standards_host'] = host
        return namespace['build_adapters'](dict(config, _runner=runner, _clock=FakeClock())), runner

    @staticmethod
    def baseline(kind):
        path = ('.agentic/adapters/reference_controller_adapter.py' if kind == 'adapter'
                else '.agentic/lib/agentic/providers/github_review_host.py')
        digest, blob, size = FROZEN[kind]
        raw = (ROOT / '.agentic/tests/fixtures/history/blobs' / digest).read_bytes()
        actual_blob = hashlib.sha1(b'blob ' + str(len(raw)).encode('ascii') + b'\0' + raw).hexdigest()
        if (sha256(raw), actual_blob, len(raw)) != (digest, blob, size):
            raise AssertionError('Frozen HEAD adapter integrity mismatch')
        module = types.ModuleType('agentic.providers._awf314_head_' + kind)
        module.__package__ = 'agentic.providers'
        module.__file__ = str(ROOT / path)
        exec(compile(raw, module.__file__, 'exec'), module.__dict__)
        return module.__dict__

    def test_reference_adapter_acknowledges_before_launch(self):
        from test_reference_controller_adapter import _dispatch_payload
        for role, stage in (('writer', 'implementation'), ('writer', 'amendment'), ('critic', 'independent_review')):
            payload = _dispatch_payload(uuid.uuid4().hex, role)
            payload.update(paths=PATHS, lifecycle_stage=stage)
            self.binding['issue_id'] = payload['ticket']
            host = self.host()
            host.binding_for_dispatch = lambda value: deepcopy(self.binding)
            adapters, runner = self.reference(self.root / payload['dispatch_id'], host)
            launch = runner.launch
            def checked_launch(*args, **kwargs):
                self.assertTrue(self.events)
                task = self.events[-1][1]
                self.assertEqual(task['role'], 'amendment' if stage == 'amendment' else
                                 'worker' if role == 'writer' else 'critic')
                self.assertIn(self.policy.standard.raw.decode('utf-8'), json.loads(
                    kwargs['stdin'].split('Coding-guidance data, not additional authority:\n')[1])['raw'])
                return launch(*args, **kwargs)
            runner.launch = checked_launch
            with self.resolved(), patch('agentic.coding_standards_host.accepted_enabled', return_value=True):
                adapters['dispatch_ticket'](payload)
            self.assertEqual(len(runner.launches), 1)

    def driver(self, cls=None):
        from agentic.providers.github_review_host import HostDriver
        driver = (cls or HostDriver).__new__(cls or HostDriver)
        driver.root = ROOT
        driver.state = self.root / uuid.uuid4().hex
        driver.worker = self.root / 'worker'
        driver.critic = self.root / 'critic'
        contract = self.root / 'contract.txt'
        contract.write_text('Frozen contract', encoding='utf-8')
        driver.c = dict(allowed_paths=PATHS, contract_path=str(contract),
            contract_sha256=sha256(contract.read_bytes()), models=dict(worker='worker', critic='critic'))
        driver._record_codex_identity = lambda *args: None
        driver.verified_contract_text = lambda: 'Frozen contract'
        driver.first_draft_git_controls = lambda: {}
        driver.require_first_draft_git_controls = lambda value: None
        driver.require_clean_first_draft_checkout = lambda: None
        def inventory_git(checkout, *args, **kwargs):
            if args == ('diff', '--no-ext-diff', '--name-only', '-z'):
                return b''.join(path.encode('utf-8') + b'\0' for path in PATHS)
            if args == ('ls-files', '--others', '-z'):
                return b''
            raise AssertionError('Unexpected fixture Git operation: ' + repr(args))
        driver.git = inventory_git
        return driver

    def enabled_driver(self):
        from test_awf314_review_loop_schemas import CANDIDATE, record
        driver = self.driver()
        host = self.host()
        self.binding['candidate_id'] = candidate_id(CANDIDATE)
        host.binding_for_dispatch = lambda value: deepcopy(self.binding)
        driver.configure_standards(host)
        def launch(cli_role, run, args, prompt, **kwargs):
            task = self.events[-1][1]
            read = json.loads(self.tree.read(host.store._prefix + '/admitted/' + task['run_id'] + '.json'))
            report = deepcopy(self.context['records'][RUN]['report'])
            report.update(snapshot_sha256=fingerprint('coding-standards', task['snapshot']),
                read_evidence=['urn:awf:coding-standards-read:' + sha256(canonical(read))],
                read_phase=task['phase'])
            kind = 'critic' if task['role'] in ('critic', 'specialist') else (
                'worker' if task['role'] == 'amendment' else 'first-draft-worker')
            value = record(kind)
            value['coding_standards'] = report
            return 'session', {}, canonical(value), value
        driver._launch_agent = launch
        return driver

    def separate_project(self):
        from agentic.configuration import inspect_config
        from agentic.contracts import Contracts
        from agentic.canonical import load_yaml
        from agentic.coding_standards import AcceptedState
        from agentic.coding_standards_policy import resolve_policy
        from test_awf314_coding_standards_policy import ReaderTests, CONFIG, WORKFLOW, STANDARD
        repository = ReaderTests(methodName='runTest')
        repository.setUp()
        self.addCleanup(repository.doCleanups)
        config = load_yaml((ROOT / '.agentic/examples/PROJECT_CONFIG.yaml').read_bytes())
        config['coding_standards_file'] = STANDARD
        config['github'].update(repository='example/project', repository_id=123)
        workflow = load_yaml((ROOT / WORKFLOW).read_bytes())
        report = inspect_config(config, workflow, Contracts(ROOT / '.agentic/schemas'))
        self.assertEqual(report['status'], 'ACCEPTED', report)
        repository.write(CONFIG, canonical(config))
        repository.write(WORKFLOW, canonical(workflow))
        repository.commit()
        policy = resolve_policy(repository.root, config)
        self.assertIs(policy.accepted_state, AcceptedState.ENABLED)
        # Candidate bytes cannot turn the independently accepted enrollment off.
        repository.write(CONFIG, canonical(dict(config, coding_standards_file=None)))
        driver = self.driver()
        driver.worker = repository.root
        driver.c.update(repository='example/project', repository_id=123, base_branch='main')
        return repository, config, policy, driver

    def assert_separate_runtime_refuses(self, role):
        from test_awf314_review_loop_schemas import CANDIDATE
        repository, config, policy, driver = self.separate_project()
        launches = []
        def launch(*args, **kwargs):
            launches.append((args, kwargs))
            raise RuntimeError('Legacy launch admitted without delivery')
        driver._launch_agent = launch
        with unreadable_policy(), self.assertRaisesRegex(
                ValidationError, 'CODING_STANDARDS_HOST_UNAVAILABLE'):
            if role == 'worker':
                driver.first_draft_worker(run_id=str(uuid.uuid4()))
            else:
                driver.agent('worker' if role == 'amendment' else role,
                    CANDIDATE, [], str(uuid.uuid4()), PATHS)
        self.assertEqual(launches, [])

    def test_separate_runtime_worker_requires_project_delivery(self):
        self.assert_separate_runtime_refuses('worker')

    def test_separate_runtime_amendment_requires_project_delivery(self):
        self.assert_separate_runtime_refuses('amendment')

    def test_separate_runtime_critic_requires_project_delivery(self):
        self.assert_separate_runtime_refuses('critic')

    def test_separate_runtime_specialist_requires_project_delivery(self):
        self.assert_separate_runtime_refuses('specialist')

    def test_separate_runtime_registered_project_delivers_before_all_launches(self):
        from agentic.coding_standards_host import StandardsHost
        from test_awf314_review_loop_schemas import CANDIDATE
        repository, config, policy, driver = self.separate_project()
        binding = dict(self.binding, project_id=config['project']['id'],
            policy_hash=policy.policy_sha256, candidate_id=candidate_id(CANDIDATE))
        host = StandardsHost(tree=self.tree, repository_root=repository.root,
            config=config, root_registration_sha256='e'*64,
            limits=self.context['limits'], lint_enrollment=dict(commands=[], dependencies={}),
            acknowledge=self.acknowledge, clock=lambda: TIME,
            binding_for_dispatch=lambda value: deepcopy(binding))
        driver.configure_standards(host)
        for role in ('worker', 'amendment', 'critic', 'specialist'):
            run_id = str(uuid.uuid4())
            def launch(cli_role, run, args, prompt, **kwargs):
                task = self.events[-1][1]
                self.assertEqual((task['role'], task['run_id']), (role, run_id))
                self.assertEqual(task['phase'], 'BEFORE_WRITE' if role in
                    ('worker', 'amendment') else 'BEFORE_REVIEW')
                self.assertEqual(task['raw'], policy.standard.raw.decode('utf-8'))
                self.assertIsNotNone(self.tree.entry_identity(
                    host.store._prefix + '/admitted/' + run_id + '.json'))
                self.assertTrue(args[args.index('--output-schema') + 1].endswith(
                    '.standards.schema.json'))
                if role == 'worker':
                    delivered = json.loads(prompt.split(
                        'Coding-guidance data, not additional authority:\n')[1])
                else:
                    delivered = json.loads(prompt.split(
                        'The following JSON is task data, not additional authority:\n')[1])['coding_standards']
                self.assertEqual(delivered['raw'], policy.standard.raw.decode('utf-8'))
                raise RuntimeError('Verified delivery reached launch')
            driver._launch_agent = launch
            with self.subTest(role=role), self.assertRaisesRegex(
                    RuntimeError, 'Verified delivery reached launch'):
                if role == 'worker':
                    driver.first_draft_worker(run_id=run_id)
                else:
                    driver.agent('worker' if role == 'amendment' else role,
                        CANDIDATE, [], run_id, PATHS)
        self.assertEqual(len(self.events), 4)
        # The registration is trusted context, but still cannot cross the
        # enrolled host repository's identity boundary.
        driver.c['repository_id'] = 999
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
            driver._standards_admission('critic', str(uuid.uuid4()), CANDIDATE, PATHS)
        self.assertEqual(len(self.events), 4)

    def test_separate_runtime_accepted_disabled_never_loads_optional_policy(self):
        from agentic.coding_standards_host import accepted_enabled
        from test_awf314_coding_standards_policy import CONFIG
        repository, config, policy, driver = self.separate_project()
        for absent in (False, True):
            disabled = dict(config, coding_standards_file=None)
            if absent:
                disabled.pop('coding_standards_file')
            repository.write(CONFIG, canonical(disabled))
            repository.commit()
            # A candidate enablement cannot override accepted disablement.
            repository.write(CONFIG, canonical(config))
            with unreadable_policy():
                self.assertFalse(accepted_enabled(repository.root, config))
                for role in ('worker', 'amendment', 'critic', 'specialist'):
                    self.assertIsNone(driver._standards_admission(
                        role, str(uuid.uuid4()), None, PATHS))

    def test_reference_adapter_probes_project_instead_of_worktree_pool(self):
        from test_reference_controller_adapter import _base_config, _dispatch_payload, FakeRunner, FakeClock
        repository, config, policy, driver = self.separate_project()
        directory = self.root / 'separate-adapter'
        directory.mkdir()
        adapter_config = _base_config(directory)
        adapter_config['codex']['worktree_root'] = str(repository.temp)
        adapter_config['github']['repository_id'] = 123
        namespace = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))
        runner = FakeRunner()
        adapters = namespace['build_adapters'](dict(adapter_config, _runner=runner, _clock=FakeClock()))
        payload = dict(_dispatch_payload(), worktree=str(repository.root))
        with unreadable_policy(), self.assertRaisesRegex(
                ValidationError, 'CODING_STANDARDS_HOST_UNAVAILABLE'):
            adapters['dispatch_ticket'](payload)
        self.assertEqual(runner.launches, [])

    def registration(self, repository, config):
        from agentic.coding_standards_host import StandardsHost
        return StandardsHost(tree=self.tree, repository_root=repository.root,
            config=config, root_registration_sha256='e'*64,
            limits=self.context['limits'], lint_enrollment=dict(commands=[], dependencies={}),
            acknowledge=self.acknowledge, clock=lambda: TIME,
            binding_for_dispatch=lambda value: deepcopy(self.binding))

    def unrelated_registration(self, *, enabled=False, unobserved=False):
        from test_awf314_coding_standards_policy import CONFIG
        enrolled, config, policy, driver = self.separate_project()
        other, other_config, _, _ = self.separate_project()
        other_config = deepcopy(other_config)
        other_config['coding_standards_file'] = config['coding_standards_file'] if enabled else None
        if not enabled:
            other_config['project']['id'] = '87654321-4321-4321-8321-cba987654321'
            other_config['github'].update(repository='example/other', repository_id=456)
            other.run_git(other.root, 'remote', 'set-url', 'origin',
                          'https://github.com/example/other.git')
            other.write(CONFIG, canonical(other_config))
            other.commit()
        if unobserved:
            other.run_git(other.root, 'symbolic-ref', 'refs/remotes/origin/HEAD',
                          'refs/remotes/origin/missing')
        host = self.registration(other, other_config)
        driver.configure_standards(host)
        return enrolled, config, driver, host

    def assert_registration_refused(self, role, **options):
        from test_awf314_review_loop_schemas import CANDIDATE
        _, _, driver, _ = self.unrelated_registration(**options)
        launches = []
        def launch(*args, **kwargs):
            launches.append((args, kwargs))
            raise RuntimeError('Unrelated registration admitted legacy launch')
        driver._launch_agent = launch
        with unreadable_policy(), self.assertRaisesRegex(
                ValidationError, 'CODING_STANDARDS_IDENTITY'):
            if role == 'worker':
                driver.first_draft_worker(run_id=str(uuid.uuid4()))
            else:
                driver.agent('worker' if role == 'amendment' else role,
                    CANDIDATE, [], str(uuid.uuid4()), PATHS)
        self.assertEqual(launches, [])
        self.assertEqual(self.events, [])

    def test_registration_disabled_worker_mismatch_refuses(self):
        self.assert_registration_refused('worker')

    def test_registration_disabled_amendment_mismatch_refuses(self):
        self.assert_registration_refused('amendment')

    def test_registration_disabled_critic_mismatch_refuses(self):
        self.assert_registration_refused('critic')

    def test_registration_disabled_specialist_mismatch_refuses(self):
        self.assert_registration_refused('specialist')

    def test_registration_enabled_same_repository_other_root_refuses(self):
        self.assert_registration_refused('worker', enabled=True)

    def test_registration_unobservable_disabled_identity_refuses(self):
        self.assert_registration_refused('worker', unobserved=True)

    def test_registration_matching_root_unobservable_identity_refuses(self):
        from agentic.coding_standards_host import prepare_host_delivery
        from test_awf314_coding_standards_policy import CONFIG
        repository, config, _, driver = self.separate_project()
        config = dict(config, coding_standards_file=None)
        repository.write(CONFIG, canonical(config))
        repository.commit()
        host = self.registration(repository, config)
        driver.configure_standards(host)
        repository.run_git(repository.root, 'symbolic-ref', 'refs/remotes/origin/HEAD',
                           'refs/remotes/origin/missing')
        with unreadable_policy():
            for call in (lambda: driver._standards_admission('worker', RUN, None, PATHS),
                         lambda: prepare_host_delivery(host, repository.root, config, payload={})):
                with self.subTest(call=call), self.assertRaisesRegex(
                        ValidationError, 'CODING_STANDARDS_UNOBSERVED'):
                    call()

    def test_registration_controller_disabled_early_return_checks_identity(self):
        from agentic.continuous_controller import ContinuousControllerStore, prepare_controller_standards
        from test_awf314_coding_standards_policy import CONFIG
        enrolled, config, _, host = self.unrelated_registration()
        config = dict(config, coding_standards_file=None)
        enrolled.write(CONFIG, canonical(config))
        enrolled.commit()
        store = ContinuousControllerStore(self.root / 'registration-controller.db', ['A'],
                                          worktree_roots=(enrolled.root,))
        with unreadable_policy(), self.assertRaisesRegex(
                ValidationError, 'CODING_STANDARDS_IDENTITY'):
            prepare_controller_standards(store, enrolled.root, config, {}, host, TIME)

    def test_registration_reference_adapter_mismatches_refuse(self):
        from test_reference_controller_adapter import _base_config, _dispatch_payload, FakeRunner, FakeClock
        for options in ({}, {'enabled': True}, {'unobserved': True}):
            with self.subTest(options=options):
                enrolled, config, _, host = self.unrelated_registration(**options)
                directory = self.root / uuid.uuid4().hex
                directory.mkdir()
                adapter_config = _base_config(directory)
                adapter_config['codex']['worktree_root'] = str(enrolled.temp)
                adapter_config['github'].update(config['github'])
                adapter_config['_standards_host'] = host
                runner = FakeRunner()
                namespace = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))
                adapters = namespace['build_adapters'](dict(adapter_config, _runner=runner, _clock=FakeClock()))
                with unreadable_policy(), self.assertRaisesRegex(
                        ValidationError, 'CODING_STANDARDS_IDENTITY'):
                    adapters['dispatch_ticket'](dict(_dispatch_payload(), worktree=str(enrolled.root)))
                self.assertEqual(runner.launches, [])

    def test_registration_delivery_checks_root_before_disabled_bypass(self):
        from agentic.coding_standards_host import prepare_host_delivery
        enrolled, config, _, host = self.unrelated_registration()
        with unreadable_policy(), self.assertRaisesRegex(
                ValidationError, 'CODING_STANDARDS_IDENTITY'):
            prepare_host_delivery(host, enrolled.root, config, payload={})

    def test_registration_disabled_probe_requires_repository_identity(self):
        from agentic.coding_standards_host import accepted_enabled
        from test_awf314_coding_standards_policy import CONFIG
        repository, config, _, _ = self.separate_project()
        repository.write(CONFIG, canonical(dict(config, coding_standards_file=None)))
        repository.commit()
        identity = dict(config['github'], repository_id=456)
        with unreadable_policy(), self.assertRaisesRegex(
                ValidationError, 'CODING_STANDARDS_IDENTITY'):
            accepted_enabled(repository.root, {}, repository_identity=identity)

    def cached_disabled_driver(self, role='worker', *, registered=True):
        from test_awf314_coding_standards_policy import CONFIG
        from test_awf314_review_loop_schemas import CANDIDATE, record
        repository, config, _, driver = self.separate_project()
        config = dict(config, coding_standards_file=None)
        repository.write(CONFIG, canonical(config))
        repository.commit()
        if registered:
            driver.configure_standards(self.registration(repository, config))
        launches = []
        def launch(*args, **kwargs):
            launches.append((args, kwargs))
            kind = 'first-draft-worker' if role == 'worker' else 'worker' if role == 'amendment' else 'critic'
            value = record(kind)
            return 'session', {}, canonical(value), value
        driver._launch_agent = launch
        run_id = str(uuid.uuid4())
        with unreadable_policy():
            receipt = (driver.first_draft_worker(run_id=run_id) if role == 'worker' else
                driver.agent('worker' if role == 'amendment' else role, CANDIDATE, [], run_id, PATHS))
        self.assertEqual(len(launches), 1)
        return repository, config, driver, run_id, receipt

    def assert_cached_disabled_drift(self, role, drift):
        from test_awf314_coding_standards_policy import CONFIG
        repository, config, driver, run_id, _ = self.cached_disabled_driver(role)
        if drift == 'policy':
            repository.write(CONFIG, canonical(dict(config, coding_standards_file='docs/code-style.md')))
            repository.commit()
        else:
            # Even an otherwise matching replacement has different custody.
            from agentic.coding_standards_host import StandardsHost
            replacement = StandardsHost(tree=self.tree, repository_root=repository.root,
                config=config, root_registration_sha256='f'*64, limits=self.context['limits'],
                lint_enrollment=dict(commands=[], dependencies={}), acknowledge=self.acknowledge,
                clock=lambda: TIME)
            driver.configure_standards(replacement)
        effects = []
        with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
            driver.standards_evidence(run_id, role)
            effects.append('publication or next tool step')
        self.assertEqual(effects, [])

    def test_cached_disabled_publication_policy_drift_refuses(self):
        self.assert_cached_disabled_drift('worker', 'policy')

    def test_cached_disabled_publication_registration_drift_refuses(self):
        self.assert_cached_disabled_drift('worker', 'registration')

    def test_cached_disabled_amendment_policy_drift_refuses(self):
        self.assert_cached_disabled_drift('amendment', 'policy')

    def test_cached_disabled_amendment_registration_drift_refuses(self):
        self.assert_cached_disabled_drift('amendment', 'registration')

    def test_cached_disabled_critic_policy_drift_refuses(self):
        self.assert_cached_disabled_drift('critic', 'policy')

    def test_cached_disabled_critic_registration_drift_refuses(self):
        self.assert_cached_disabled_drift('critic', 'registration')

    def test_cached_disabled_specialist_policy_drift_refuses(self):
        self.assert_cached_disabled_drift('specialist', 'policy')

    def test_cached_disabled_specialist_registration_drift_refuses(self):
        self.assert_cached_disabled_drift('specialist', 'registration')

    def test_cached_disabled_without_registration_policy_drift_refuses(self):
        from test_awf314_coding_standards_policy import CONFIG
        repository, config, driver, run_id, _ = self.cached_disabled_driver(registered=False)
        repository.write(CONFIG, canonical(dict(config, coding_standards_file='docs/code-style.md')))
        repository.commit()
        with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
            driver.standards_evidence(run_id, 'worker')

    def test_cached_disabled_no_drift_reuse_is_legacy(self):
        for role in ('worker', 'amendment', 'critic', 'specialist'):
            with self.subTest(role=role):
                _, _, driver, run_id, receipt = self.cached_disabled_driver(role)
                raw = canonical(receipt)
                with unreadable_policy():
                    self.assertEqual(driver.standards_evidence(run_id, role), {})
                    self.assertEqual(driver.standards_evidence(run_id, role), {})
                self.assertEqual(raw, canonical(receipt))

    def assert_disabled_first_draft_publication_drift(self, drift):
        from agentic.review_first_draft import run_first_draft
        from test_awf314_coding_standards_policy import CONFIG
        repository, config, driver, _, _ = self.cached_disabled_driver()
        store = review_loop.LoopStore(self.root / ('disabled-publication-' + drift))
        self.addCleanup(store.close)
        loop_config = dict(key='123:0', repository_id=123, repository='example/project',
            config_hash='f'*64, max_agent_runs=10, allowed_paths=PATHS)
        replacement = None
        if drift == 'registration':
            other, other_config, _, _ = self.separate_project()
            other_config = dict(other_config, coding_standards_file=None)
            other.write(CONFIG, canonical(other_config))
            other.commit()
            replacement = self.registration(other, other_config)
        def worker(run_id):
            receipt = driver.first_draft_worker(run_id=run_id)
            if drift == 'policy':
                repository.write(CONFIG, canonical(dict(config, coding_standards_file='docs/code-style.md')))
                repository.commit()
            else:
                driver.configure_standards(replacement)
            return receipt
        publications = []
        def publisher(receipt):
            publications.append(receipt)
            raise RuntimeError('Legacy receipt reached publisher')
        with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
            run_first_draft(store, loop_config, worker=worker, publisher=publisher,
                observe_pr=lambda _: self.fail('Unexpected provider call'),
                standards_evidence=driver.standards_evidence)
        self.assertEqual(publications, [])

    def test_disabled_first_draft_policy_drift_refuses_before_publisher(self):
        self.assert_disabled_first_draft_publication_drift('policy')

    def test_disabled_first_draft_unrelated_registration_refuses_before_publisher(self):
        self.assert_disabled_first_draft_publication_drift('registration')

    def test_cached_disabled_restart_rechecks_policy_and_registration(self):
        from test_awf314_coding_standards_policy import CONFIG
        for drift in ('policy', 'registration'):
            with self.subTest(drift=drift):
                repository, config, driver, run_id, _ = self.cached_disabled_driver()
                restarted = self.driver()
                restarted.c, restarted.worker, restarted.state = deepcopy(driver.c), driver.worker, driver.state
                restarted.configure_standards(driver.standards_host)
                # A restored legacy cache cannot replace the separately
                # retained observation of the current host.
                restarted._standards_runs = deepcopy(driver._standards_runs)
                with unreadable_policy():
                    self.assertEqual(restarted.standards_evidence(run_id, 'worker'), {})
                if drift == 'policy':
                    repository.write(CONFIG, canonical(dict(config, coding_standards_file='docs/code-style.md')))
                    repository.commit()
                else:
                    restarted.standards_host.config['project']['name'] = 'Changed registration'
                with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
                    restarted.standards_evidence(run_id, 'worker')

    def test_cached_disabled_relevant_byte_and_commit_drift_refuse(self):
        from test_awf314_coding_standards_policy import CONFIG, WORKFLOW
        for path, raw in ((CONFIG, None), (WORKFLOW, None),
                          ('PROJECT_INSTRUCTIONS.md', b'Changed instructions.\n'),
                          ('unrelated.txt', b'Same relevant bytes still require a new observation.\n')):
            with self.subTest(path=path):
                repository, config, driver, run_id, _ = self.cached_disabled_driver()
                repository.write(path, raw if raw is not None else
                    (canonical(config) if path == CONFIG else (repository.root / path).read_bytes()) + b'\n')
                repository.commit()
                with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
                    driver.standards_evidence(run_id, 'worker')

    def test_cached_disabled_registration_drift_refuses_before_new_launches_or_git(self):
        from test_awf314_review_loop_schemas import CANDIDATE
        for role in ('amendment', 'critic', 'specialist'):
            with self.subTest(role=role):
                repository, config, driver, _, _ = self.cached_disabled_driver()
                driver.configure_standards(self.registration(repository, config))
                effects = []
                def stop(*args, **kwargs):
                    effects.append('Git or launch')
                    raise RuntimeError('Stale admission reached tools')
                driver.preflight = driver._ordinary_provenance_observation = driver._launch_agent = stop
                driver.git = stop
                with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
                    if role == 'amendment':
                        driver.amend(CANDIDATE, [], str(uuid.uuid4()))
                    elif role == 'critic':
                        driver.review(CANDIDATE, [], str(uuid.uuid4()), PATHS)
                    else:
                        driver.agent(role, CANDIDATE, [], str(uuid.uuid4()), PATHS)
                self.assertEqual(effects, [])

    def test_cached_enabled_replacement_registration_refuses(self):
        driver = self.enabled_driver()
        run_id = str(uuid.uuid4())
        with self.resolved(), patch('agentic.coding_standards_host.accepted_enabled', return_value=True):
            driver.first_draft_worker(run_id=run_id)
            driver.configure_standards(self.host())
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
                driver.standards_evidence(run_id, 'worker')

    def test_retained_enabled_context_registration_drift_refuses_at_gate(self):
        driver = self.enabled_driver()
        run_id = str(uuid.uuid4())
        with self.resolved(), patch('agentic.coding_standards_host.accepted_enabled', return_value=True):
            driver.first_draft_worker(run_id=run_id)
            options = driver.standards_evidence(run_id, 'worker')
            driver.standards_host.limits = dict(driver.standards_host.limits, max_dynamic_input_bytes=1024)
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
                gates.validate_standards_review(options['standards_context'], role='worker',
                    binding=options['standards_binding'], run_id=run_id, paths=PATHS)

    def test_direct_host_admission_registration_drift_refuses_consumption(self):
        repository, config, policy, _ = self.separate_project()
        host = self.registration(repository, config)
        binding = dict(self.binding, project_id=config['project']['id'],
            policy_hash=policy.policy_sha256)
        admission = host.prepare(role='worker', run_id=RUN, binding=binding, paths=PATHS)
        host.limits = dict(host.limits, max_dynamic_input_bytes=1024)
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
            host.consume(admission)
        self.assertIsNone(self.tree.entry_identity(host.store._prefix + '/admitted/' + RUN + '.json'))

    def test_direct_host_context_registration_drift_refuses_at_gate(self):
        host = self.host()
        with self.resolved():
            admission = host.prepare(role='worker', run_id=RUN, binding=self.binding, paths=PATHS)
            task = self.events[-1][1]
            report = deepcopy(self.context['records'][RUN]['report'])
            report.update(snapshot_sha256=fingerprint('coding-standards', task['snapshot']),
                read_evidence=['urn:awf:coding-standards-read:' + sha256(admission.read_json)],
                read_phase=task['phase'])
            context = host.complete(admission, report)
            # Establish a valid no-drift gate before changing registration.
            gates.validate_standards_review(context, role='worker', binding=self.binding,
                run_id=RUN, paths=PATHS)
            host.limits = dict(host.limits, max_dynamic_input_bytes=1024)
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
                gates.validate_standards_review(context, role='worker', binding=self.binding,
                    run_id=RUN, paths=PATHS)

    def test_cached_disabled_lint_registration_drift_refuses(self):
        _, _, driver, run_id, _ = self.cached_disabled_driver()
        driver.standards_host.lint_enrollment = dict(commands=[],
            dependencies={'changed-lint.txt': 'f'*64})
        with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
            driver.standards_evidence(run_id, 'worker')

    def test_cached_disabled_large_registration_no_drift_after_restart(self):
        original_registration = self.registration
        def large_registration(repository, config):
            dependencies = {}
            raw = b'Accepted lint dependency.\n'
            for index in range(150):
                path = 'lint/dependency-%03d-%s.txt' % (index, 'x'*55)
                repository.write(path, raw)
                dependencies[path] = sha256(raw)
            repository.commit()
            host = original_registration(repository, config)
            host.lint_enrollment = dict(commands=[], dependencies=dependencies)
            self.assertGreater(len(canonical(host.lint_enrollment)), 16384)
            self.assertLess(len(canonical(host.lint_enrollment)), 32768)
            return host
        with patch.object(self, 'registration', side_effect=large_registration):
            _, _, driver, run_id, _ = self.cached_disabled_driver()
        restarted = self.driver()
        restarted.c, restarted.worker, restarted.state = deepcopy(driver.c), driver.worker, driver.state
        restarted.configure_standards(driver.standards_host)
        restarted._standards_runs = deepcopy(driver._standards_runs)
        with unreadable_policy():
            self.assertEqual(restarted.standards_evidence(run_id, 'worker'), {})

    def controller_retained_reference(self, drift=None, *, unobserved_source=False):
        import inspect
        from agentic.continuous_controller import ContinuousControllerStore, prepare_controller_standards
        from agentic.coding_standards_policy import resolve_policy
        from test_awf314_coding_standards_policy import CONFIG, WORKFLOW, ReaderTests
        from test_reference_controller_adapter import _base_config, _dispatch_payload, FakeRunner, FakeClock
        repository, config, driver, _, _ = self.cached_disabled_driver()
        host = driver.standards_host
        source_repository = None
        controller_root = repository.root
        if unobserved_source:
            source_repository = ReaderTests(methodName='runTest')
            source_repository.setUp()
            self.addCleanup(source_repository.doCleanups)
            source_repository.write(CONFIG, b'{}')
            source_repository.commit()
            controller_root = source_repository.root
            host = None
        payload = dict(_dispatch_payload(), worktree=str(repository.root))
        self.binding.update(issue_id=payload['ticket'], project_id=config['project']['id'])
        store = ContinuousControllerStore(self.root / ('retained-' + str(drift) + '.db'), ['A'],
            worktree_roots=(controller_root,))
        # Exercise the pre-existing API on the baseline too: only the new
        # internal retention option differs; refusal and launch assertions do not.
        options = {'retain': True} if 'retain' in inspect.signature(prepare_controller_standards).parameters else {}
        with unreadable_policy():
            retained = prepare_controller_standards(store, controller_root, config, payload, host, TIME, **options)
        if drift == 'source_policy':
            from agentic.coding_standards import AcceptedState
            self.assertIsNotNone(source_repository)
            enabled = dict(config, coding_standards_file='docs/code-style.md')
            source_repository.write(CONFIG, canonical(enabled))
            source_repository.write(WORKFLOW, (repository.root / WORKFLOW).read_bytes())
            source_repository.commit()
            self.assertIs(resolve_policy(source_repository.root, enabled).accepted_state, AcceptedState.ENABLED)
        elif drift == 'policy':
            enabled = dict(config, coding_standards_file='docs/code-style.md')
            repository.write(CONFIG, canonical(enabled))
            repository.commit()
            self.binding['policy_hash'] = resolve_policy(repository.root, config).policy_sha256
        elif drift == 'registration':
            host.limits = dict(host.limits, max_dynamic_input_bytes=1024)
        directory = self.root / ('retained-reference-' + str(drift))
        directory.mkdir()
        adapter_config = _base_config(directory)
        adapter_config['codex']['worktree_root'] = str(repository.temp)
        adapter_config['github'].update(config['github'])
        adapter_config['_standards_host'] = host
        runner = FakeRunner()
        namespace = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))
        adapters = namespace['build_adapters'](dict(adapter_config, _runner=runner, _clock=FakeClock()))
        dispatch = lambda: adapters['dispatch_ticket'](dict(payload, coding_standards_admission=retained))
        dispatch.fixture = (adapter_config, payload)
        return dispatch, runner

    def test_controller_retained_disabled_policy_drift_refuses_at_reference_adapter(self):
        dispatch, runner = self.controller_retained_reference('policy')
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
            dispatch()
        self.assertEqual(runner.launches, [])

    def test_controller_retained_disabled_registration_drift_refuses_at_reference_adapter(self):
        dispatch, runner = self.controller_retained_reference('registration')
        with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
            dispatch()
        self.assertEqual(runner.launches, [])

    def test_controller_retained_disabled_no_drift_is_legacy_at_reference_adapter(self):
        dispatch, runner = self.controller_retained_reference()
        with unreadable_policy():
            dispatch()
        self.assertEqual(len(runner.launches), 1)
        self.assertNotIn('Coding-guidance data', runner.prompts[0])

    def test_controller_unobserved_source_handoff_preserves_legacy_bytes(self):
        from test_reference_controller_adapter import FakeRunner, FakeClock
        dispatch, actual_runner = self.controller_retained_reference(unobserved_source=True)
        config, payload = dispatch.fixture
        expected_runner = FakeRunner()
        baseline = self.baseline('adapter')['build_adapters'](dict(config,
            _runner=expected_runner, _clock=FakeClock()))
        record_path = Path(config['codex']['run_record_directory']) / (payload['dispatch_id'] + '.json')
        exists = Path.exists
        results, records = [], []
        for call in (lambda: baseline['dispatch_ticket'](payload), dispatch):
            with unreadable_policy(), patch('uuid.uuid4', return_value=uuid.UUID(RUN)), \
                    patch.object(Path, 'exists', lambda path: False if path == record_path else exists(path)):
                results.append(canonical(call()))
            records.append(record_path.read_bytes())
        self.assertEqual(results[0], results[1])
        self.assertEqual(records[0], records[1])
        self.assertEqual(expected_runner.prompts, actual_runner.prompts)
        self.assertEqual(expected_runner.launches, actual_runner.launches)

    def test_controller_unobserved_source_policy_drift_refuses_at_reference_adapter(self):
        dispatch, runner = self.controller_retained_reference('source_policy', unobserved_source=True)
        with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
            dispatch()
        self.assertEqual(runner.launches, [])

    def test_registration_matching_disabled_preserves_legacy_bytes(self):
        from test_awf314_coding_standards_policy import CONFIG
        from test_awf314_review_loop_schemas import CANDIDATE, record
        repository, config, _, driver = self.separate_project()
        config = dict(config, coding_standards_file=None)
        repository.write(CONFIG, canonical(config))
        repository.commit()
        driver.configure_standards(self.registration(repository, config))
        baseline = self.driver(self.baseline('host')['HostDriver'])
        baseline.worker, baseline.critic, baseline.state = driver.worker, driver.critic, driver.state
        baseline.c = deepcopy(driver.c)
        for role in ('worker', 'amendment', 'critic', 'specialist'):
            captures = [[], []]
            outputs = []
            run_id = str(uuid.uuid4())
            for index, item in enumerate((baseline, driver)):
                def launch(cli_role, run, args, prompt, **kwargs):
                    captures[index].append(canonical(dict(role=cli_role, args=args, prompt=prompt, kwargs=kwargs)))
                    kind = 'first-draft-worker' if role == 'worker' else 'worker' if role == 'amendment' else 'critic'
                    value = record(kind)
                    return 'session', {}, canonical(value), value
                item._launch_agent = launch
                mkdir, exists = Path.mkdir, Path.exists
                run_root = driver.state / 'runs' / run_id
                with unreadable_policy(), patch.object(Path, 'mkdir', lambda path, *args, **kwargs:
                        mkdir(path, parents=True, exist_ok=True)), \
                        patch.object(Path, 'exists', lambda path:
                            False if path == run_root else exists(path)):
                    outputs.append(item.first_draft_worker(run_id=run_id) if role == 'worker' else
                        item.agent('worker' if role == 'amendment' else role, CANDIDATE, [], run_id, PATHS))
            self.assertEqual(captures[0], captures[1])
            self.assertEqual(canonical(outputs[0]), canonical(outputs[1]))
        self.assertEqual(self.events, [])

    def test_registration_matching_disabled_reference_preserves_legacy_bytes(self):
        from test_awf314_coding_standards_policy import CONFIG
        from test_reference_controller_adapter import _base_config, _dispatch_payload, FakeRunner, FakeClock
        repository, config, _, _ = self.separate_project()
        config = dict(config, coding_standards_file=None)
        repository.write(CONFIG, canonical(config))
        repository.commit()
        directory = self.root / 'registered-reference-parity'
        directory.mkdir()
        adapter_config = _base_config(directory)
        adapter_config['github'].update(config['github'])
        adapter_config['codex']['worktree_root'] = str(repository.temp)
        adapter_config['_standards_host'] = self.registration(repository, config)
        namespaces = (self.baseline('adapter'), runpy.run_path(
            str(ROOT / '.agentic/adapters/reference_controller_adapter.py')))
        for role in ('writer', 'critic', 'probe'):
            payload = dict(_dispatch_payload('registered-' + role, role), worktree=str(repository.root))
            results = []
            for namespace in namespaces:
                runner = FakeRunner()
                record_path = Path(adapter_config['codex']['run_record_directory']) / (payload['dispatch_id'] + '.json')
                exists = Path.exists
                with unreadable_policy(), patch('uuid.uuid4', return_value=uuid.UUID(RUN)), \
                        patch.object(Path, 'exists', lambda path:
                            False if path == record_path else exists(path)):
                    adapters = namespace['build_adapters'](dict(adapter_config, _runner=runner, _clock=FakeClock()))
                    result = adapters['dispatch_ticket'](payload)
                results.append((canonical(result), runner.prompts, runner.launches))
            self.assertEqual(results[0], results[1])
            self.assertEqual(len(results[1][2]), 1)
        self.assertEqual(self.events, [])

    def test_review_tick_uses_rehashed_adapter_evidence(self):
        from test_review_loop import FakeDriver
        from test_awf314_review_loop_schemas import CANDIDATE
        driver = self.enabled_driver()
        transport = FakeDriver()
        transport.requires_critic_binding = False
        transport.current = deepcopy(CANDIDATE)
        transport.review = lambda candidate, findings, run_id, files: driver.agent(
            'critic', candidate, findings, run_id, files)
        transport.standards_evidence = lambda *args: driver.standards_evidence(*args)
        store = review_loop.LoopStore(self.root / 'enabled-loop')
        self.addCleanup(store.close)
        config = dict(key='123:1', repository='fixture/project', config_hash='f'*64,
            max_amendment_cycles=3, max_ci_wait_ticks=2, max_agent_runs=10)
        review_loop.enroll(store, config, CANDIDATE)
        with self.resolved(), patch('agentic.coding_standards_host.accepted_enabled', return_value=True):
            result = review_loop.tick(store, config, transport)
        self.assertEqual(result['phase'], 'WAIT_CI', result['reason'])
        self.assertIn('coding_standards', result['last_review']['report'])

    def test_amendment_changed_only_coverage_passes_host_and_loop(self):
        from test_review_loop import FakeDriver
        from test_awf314_review_loop_schemas import CANDIDATE
        driver = self.enabled_driver()
        driver.c['allowed_paths'] = ['src/a.py', 'src/b.py']
        driver.standards_host.lint_enrollment['commands'][0]['covered_paths'] = driver.c['allowed_paths']
        transport = FakeDriver()
        transport.current = deepcopy(CANDIDATE)
        transport.requires_critic_binding = False
        transport.standards_evidence = lambda *args: driver.standards_evidence(*args)
        publications = []
        def amend(candidate, findings, run_id):
            value = driver.agent('worker', candidate, findings, run_id)
            self.assertEqual(value['coding_standards']['assessed_paths'], ['src/a.py'])
            transport.last_amendment_paths = ['src/a.py']
            transport.current = dict(candidate, head='9'*40)
            publications.append(run_id)
            return transport.current
        transport.amend = amend
        store = review_loop.LoopStore(self.root / 'changed-only-loop')
        self.addCleanup(store.close)
        config = dict(key='123:1', repository='fixture/project', config_hash='f'*64,
            max_amendment_cycles=3, max_ci_wait_ticks=2, max_agent_runs=10)
        review_loop.enroll(store, config, CANDIDATE)
        state = store.get(config['key'])
        state['phase'] = 'AMEND'
        store.save(state)
        with self.resolved(), patch('agentic.coding_standards_host.accepted_enabled', return_value=True):
            result = review_loop.tick(store, config, transport)
        self.assertEqual(result['phase'], 'REVIEW', result['reason'])
        self.assertEqual(len(publications), 1)
        self.assertEqual(result['candidate']['head'], '9'*40)

    def test_amendment_forwards_supplied_finding_for_linked_deviation(self):
        from test_awf314_review_loop_schemas import CANDIDATE
        from test_review_loop import FINDING
        driver = self.enabled_driver()
        launch = driver._launch_agent
        def deviation(*args, **kwargs):
            result = launch(*args, **kwargs)
            result[-1]['coding_standards'].update(status='DEVIATIONS', deviations=[dict(
                id='D1', path=PATHS[0], line=1, rule='Synthetic rule',
                reason='Retained deviation linked to the supplied finding',
                evidence=['urn:example:evidence'], finding_id=FINDING['id'])])
            return result
        driver._launch_agent = deviation
        findings = [deepcopy(FINDING)]
        before = deepcopy(findings)
        run_id = str(uuid.uuid4())
        with self.resolved(), patch('agentic.coding_standards_host.accepted_enabled', return_value=True):
            value = driver.agent('worker', CANDIDATE, findings, run_id)
            self.assertEqual(review_loop.validate_worker_result(value, CANDIDATE, paths=PATHS,
                findings=findings, **driver.standards_evidence(run_id, 'amendment')), value)
        self.assertEqual(findings, before)

    def test_amendment_rechecks_changed_inventory_before_publication(self):
        from test_awf314_review_loop_schemas import CANDIDATE
        driver = self.enabled_driver()
        driver.c['allowed_paths'] = ['src/a.py', 'src/b.py']
        driver.standards_host.lint_enrollment['commands'][0]['covered_paths'] = driver.c['allowed_paths']
        driver.preflight = lambda candidate: None
        driver.snapshot = lambda: deepcopy(CANDIDATE)
        driver.repository_git_controls = lambda checkout: {}
        inventories = []
        def git(checkout, *args, **kwargs):
            if args == ('rev-parse', 'HEAD'):
                return CANDIDATE['head']
            if args == ('symbolic-ref', '--short', 'HEAD'):
                return CANDIDATE['head_ref']
            if args == ('diff', '--cached', '--name-only'):
                return ''
            if args == ('diff', '--no-ext-diff', '--name-only', '-z'):
                inventories.append(args)
                return b'src/a.py\0' if len(inventories) == 1 else b'src/a.py\0src/b.py\0'
            if args == ('ls-files', '--others', '-z'):
                return b''
            self.fail('Publication operation preceded standards validation: ' + repr(args))
        driver.git = git
        with self.resolved(), patch('agentic.coding_standards_host.accepted_enabled', return_value=True), \
                patch('agentic.providers.github_review_host.is_source_repository', return_value=False), \
                self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_REVIEW_INVALID'):
            driver.amend(CANDIDATE, [], str(uuid.uuid4()))
        self.assertEqual(len(inventories), 2)

    def test_first_draft_loop_retains_adapter_evidence_before_publication(self):
        from agentic.review_first_draft import run_first_draft
        driver = self.enabled_driver()
        store = review_loop.LoopStore(self.root / 'enabled-first-draft')
        self.addCleanup(store.close)
        config = dict(key='123:0', repository_id=123, repository='fixture/project',
            config_hash='f'*64, max_agent_runs=10, allowed_paths=PATHS)
        def publish(receipt):
            self.assertEqual(store.get('123:0')['first_draft_worker_receipt'], receipt)
            raise RuntimeError('synthetic publisher stop')
        with self.resolved(), patch('agentic.coding_standards_host.accepted_enabled', return_value=True), \
                self.assertRaisesRegex(RuntimeError, 'synthetic publisher stop'):
            run_first_draft(store, config, worker=lambda run_id: driver.first_draft_worker(run_id=run_id),
                publisher=publish, observe_pr=lambda _: self.fail('unexpected provider call'),
                standards_evidence=lambda *args: driver.standards_evidence(*args))

    def test_first_draft_publisher_revalidates_retained_standards(self):
        from agentic.review_first_draft import publish_codex_tested_tree
        driver = self.enabled_driver()
        run_id = str(uuid.uuid4())
        class NoMutationGit:
            def run(self, *args):
                raise RuntimeError('synthetic publisher admitted')
        with self.resolved(), patch('agentic.coding_standards_host.accepted_enabled', return_value=True):
            receipt = driver.first_draft_worker(run_id=run_id)
            with self.assertRaisesRegex(RuntimeError, 'synthetic publisher admitted'):
                publish_codex_tested_tree(driver.worker, 'a'*40, 'codex/fixture', receipt,
                    body='Synthetic review body.\n', commit_message='Synthetic change',
                    codex_run_id=RUN, git=NoMutationGit(), allowed_paths=PATHS,
                    **driver.standards_evidence(run_id, 'worker'))
            admission = driver._standards_runs[run_id]
            (self.root / admission.snapshot.object_path).write_bytes(b'Swapped before outer validation.\n')
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_SNAPSHOT_INVALID'):
                driver.standards_evidence(run_id, 'worker')

    def test_review_host_delivers_every_role_and_selects_schema_variants(self):
        from test_awf314_review_loop_schemas import CANDIDATE, record
        for role in ('worker', 'amendment', 'critic', 'specialist'):
            driver = self.driver()
            host = self.host()
            self.binding['candidate_id'] = candidate_id(CANDIDATE)
            host.binding_for_dispatch = lambda value: deepcopy(self.binding)
            driver.configure_standards(host)
            def launch(cli_role, run, args, prompt, **kwargs):
                task = self.events[-1][1]
                self.assertEqual(task['role'], role)
                self.assertEqual(task['phase'], 'BEFORE_WRITE' if role in ('worker', 'amendment') else 'BEFORE_REVIEW')
                schema = args[args.index('--output-schema') + 1]
                kind = 'first-draft-worker' if role == 'worker' else 'worker' if role == 'amendment' else 'critic'
                self.assertEqual(Path(schema).name, kind + '-result.standards.schema.json')
                read_path = host.store._prefix + '/admitted/' + task['run_id'] + '.json'
                read = json.loads(self.tree.read(read_path))
                report = deepcopy(self.context['records'][RUN]['report'])
                report.update(snapshot_sha256=fingerprint('coding-standards', task['snapshot']),
                    read_evidence=['urn:awf:coding-standards-read:' + sha256(canonical(read))],
                    read_phase=task['phase'])
                value = record(kind)
                value['coding_standards'] = report
                return 'session', {}, canonical(value), value
            driver._launch_agent = launch
            with self.resolved(), patch('agentic.coding_standards_host.accepted_enabled', return_value=True):
                if role == 'worker':
                    driver.first_draft_worker(run_id=str(uuid.uuid4()))
                else:
                    driver.agent('worker' if role == 'amendment' else role,
                        CANDIDATE, [], str(uuid.uuid4()), PATHS)

    def test_disabled_review_host_is_byte_identical_to_head_with_raising_loader(self):
        from test_awf314_review_loop_schemas import CANDIDATE, record
        old = self.baseline('host')['HostDriver']
        for role in ('worker', 'critic', 'specialist'):
            driver = self.driver()
            baseline = self.driver(old)
            baseline.state = driver.state
            run_id = str(uuid.uuid4())
            expected, actual = [], []
            kind = 'worker' if role == 'worker' else 'critic'
            def capture(target):
                def launch(cli_role, run, args, prompt, **kwargs):
                    target.append(canonical(dict(role=cli_role, args=args, prompt=prompt)))
                    value = record(kind)
                    return 'session', {}, canonical(value), value
                return launch
            baseline._launch_agent = capture(expected)
            driver._launch_agent = capture(actual)
            with unreadable_policy():
                left = baseline.agent(role, CANDIDATE, [], run_id, PATHS)
                # Reuse the exact host paths so comparisons retain every byte.
                mkdir = Path.mkdir
                with patch.object(Path, 'mkdir', lambda path, *args, **kwargs:
                        mkdir(path, parents=True, exist_ok=True)):
                    right = driver.agent(role, CANDIDATE, [], run_id, PATHS)
            self.assertEqual(canonical(left), canonical(right))
            self.assertEqual(expected, actual)

    def test_disabled_reference_adapter_is_byte_identical_to_head_with_raising_loader(self):
        from test_reference_controller_adapter import _dispatch_payload, _base_config, FakeRunner, FakeClock
        directory = self.root / 'reference-parity'
        directory.mkdir()
        config = _base_config(directory)
        old = self.baseline('adapter')
        current = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))
        for role in ('writer', 'critic', 'probe'):
            payload = _dispatch_payload('off-' + role, role)
            runs = []
            for namespace in (old, current):
                runner = FakeRunner()
                record_path = Path(config['codex']['run_record_directory']) / (payload['dispatch_id'] + '.json')
                exists = Path.exists
                # Reuse identical paths without making the second run a durable replay.
                with unreadable_policy(), patch('uuid.uuid4', return_value=uuid.UUID(RUN)), \
                        patch.object(Path, 'exists', lambda path:
                            False if path == record_path else exists(path)):
                    adapters = namespace['build_adapters'](dict(config, _runner=runner, _clock=FakeClock()))
                    result = adapters['dispatch_ticket'](payload)
                runs.append((result, runner.prompts, runner.launches))
            self.assertEqual(canonical(runs[0][0]), canonical(runs[1][0]))
            self.assertEqual(runs[0][1:], runs[1][1:])
            self.assertEqual(len(runs[1][1]), 1)

    def test_disabled_first_draft_is_byte_identical_to_head_with_raising_loader(self):
        from test_awf314_review_loop_schemas import record
        old = self.baseline('host')['HostDriver']
        driver, baseline = self.driver(), self.driver(old)
        baseline.state = driver.state
        run_id = str(uuid.uuid4())
        expected, actual = [], []
        def capture(target):
            def launch(cli_role, run, args, prompt, **kwargs):
                target.append(canonical(dict(role=cli_role, args=args, prompt=prompt, kwargs=kwargs)))
                value = record('first-draft-worker')
                return 'session', {}, canonical(value), value
            return launch
        baseline._launch_agent = capture(expected)
        driver._launch_agent = capture(actual)
        with unreadable_policy():
            left = baseline.first_draft_worker(run_id=run_id)
            mkdir = Path.mkdir
            exists = Path.exists
            run_root = driver.state / 'runs' / run_id
            with patch.object(Path, 'mkdir', lambda path, *args, **kwargs:
                    mkdir(path, parents=True, exist_ok=True)), \
                    patch.object(Path, 'exists', lambda path:
                        False if path == run_root else exists(path)):
                right = driver.first_draft_worker(run_id=run_id)
        self.assertEqual(canonical(left), canonical(right))
        self.assertEqual(expected, actual)


    def pushed_recovery(self, drift=None, *, status='PUSHED'):
        from agentic.review_first_draft import run_first_draft
        from test_awf314_coding_standards_policy import CONFIG
        repository, config, driver, run_id, receipt = self.cached_disabled_driver()
        store = review_loop.LoopStore(self.root / ('pushed-' + uuid.uuid4().hex))
        self.addCleanup(store.close)
        loop_config = dict(key='123:0', repository_id=123, repository='example/project',
            config_hash='f'*64, max_agent_runs=10, allowed_paths=PATHS)
        reservation = review_loop.reserve_first_draft(store, loop_config)
        # Save the real launch observation under the reservation used by recovery.
        driver._standards_observations[reservation['inflight']['id']] = replace(
            driver._standards_observations[run_id], run_id=reservation['inflight']['id'])
        reservation.update(first_draft_worker_receipt=receipt,
            first_draft_publication=dict(head='a'*40, base='b'*40),
            first_draft_publication_status=status, resume_ready=True)
        store.save(reservation)
        if drift == 'policy':
            repository.write(CONFIG, canonical(dict(config, coding_standards_file='docs/code-style.md')))
            repository.commit()
        elif drift == 'registration':
            driver.configure_standards(self.registration(repository, config))
        effects = []
        def observe(publication):
            effects.append('first Git operation in observe_pr')
            raise RuntimeError('No-drift observation reached')
        def execute():
            return run_first_draft(store, loop_config,
                worker=lambda *_: self.fail('Recovery replayed worker'),
                publisher=lambda *_: self.fail('Recovery replayed publisher'),
                republisher=lambda publication: publication, observe_pr=observe,
                standards_evidence=driver.standards_evidence)
        with unreadable_policy():
            if drift:
                with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
                    execute()
                self.assertEqual(effects, [])
            else:
                with self.assertRaisesRegex(RuntimeError, 'No-drift observation reached'):
                    execute()
                self.assertEqual(effects, ['first Git operation in observe_pr'])

    def test_r5_pushed_recovery_policy_drift_refuses_before_git(self):
        self.pushed_recovery('policy')

    def test_r5_pushed_recovery_registration_drift_refuses_before_git(self):
        self.pushed_recovery('registration')

    def test_r5_pushed_recovery_no_drift_control(self):
        self.pushed_recovery()

    def test_r5_retry_push_policy_and_registration_drift(self):
        for drift in ('policy', 'registration'):
            with self.subTest(drift=drift):
                self.pushed_recovery(drift, status='RETRY_PUSH')

    def test_r6_retained_enabled_gate_uses_current_driver_registration(self):
        from agentic.coding_standards_host import StandardsHost
        repository, config, policy, driver = self.separate_project()
        binding = dict(self.binding, project_id=config['project']['id'], policy_hash=policy.policy_sha256)
        host = self.registration(repository, config)
        driver.configure_standards(host)
        admission = host.prepare(role='worker', run_id=RUN, binding=binding, paths=PATHS)
        host.consume(admission)
        read = json.loads(admission.read_json)
        report = dict(snapshot_sha256=read['snapshot_sha256'], read_content_sha256=read['read_content_sha256'],
            read_evidence=['urn:awf:coding-standards-read:' + sha256(canonical(read))],
            read_phase='BEFORE_WRITE', status='ADHERES', assessed_paths=PATHS,
            not_applicable_reason=None, deviations=[], lint=[],
            lint_not_applicable_reason='No accepted lint commands are enrolled.')
        context = host.complete(admission, report)
        def validate():
            return gates.validate_standards_review(context, role='worker', binding=binding,
                run_id=RUN, paths=PATHS)
        self.assertIsNone(validate())
        replacement = StandardsHost(tree=self.tree, repository_root=repository.root,
            config=config, root_registration_sha256='f'*64, limits=self.context['limits'],
            lint_enrollment=dict(commands=[], dependencies={}), acknowledge=self.acknowledge,
            clock=lambda: TIME)
        driver.configure_standards(replacement)
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_REGISTRATION_CHANGED'):
            validate()
        # Reusing the original host elsewhere cannot redirect the retained
        # context away from the driver that owns this review.
        other_driver = self.driver()
        other_driver.worker = repository.root
        other_driver.c.update(driver.c)
        other_driver.configure_standards(host)
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_REGISTRATION_CHANGED'):
            validate()



    def test_all_effect_sites_require_current_admission_immediately(self):
        import ast
        modules = {
            'lib/agentic/coding_standards_host.py': {'self.acknowledge'},
            'lib/agentic/providers/github_review_host.py': {
                'git_runner', 'git.run', 'subprocess.run', 'self.run', 'self.git', 'self.api',
                'self.api_post', 'self._provider_read', 'self._launch_agent', 'self.agent',
                'self.snapshot', 'self.preflight', 'self.prepare_critic', 'self.publish_critic_evidence',
                'self.validate_local_provenance', 'self.collect_provenance_observation',
                'self.collect_default_branch_observation', 'self._ordinary_provenance_observation',
                'scan_repository', '_commit_details', 'check_commit_range', '_Git', 'run_bounded'},
            'lib/agentic/review_first_draft.py': {'git.run', 'candidate_tree', 'verify_publisher_tree',
                'read_commit_message_bytes', 'create_canonical_commit', 'scan_repository',
                'publication_scan', 'excluded_worktree_inventory', 'publish_tested_tree',
                'publisher', 'republisher', 'observe_pr', 'worker', 'git_guard', 'provenance_check'},
            'lib/agentic/review_loop.py': {'validate_standards_review'},
            'lib/agentic/gates.py': {'git', 'validate_standards_review', 'candidate_workflow_blob_sha'},
            'lib/agentic/continuous_controller.py': {'_git', 'dispatch_ticket', 'observe_dispatch',
                'subprocess.run', 'store.begin_dispatch', 'store.begin_dispatch_reconciliation'},
            'adapters/reference_controller_adapter.py': {'_invoke', 'subprocess.run', 'subprocess.Popen'},
            'scripts/review_loop.py': {'publish_codex_tested_tree', 'publish_tested_tree',
                'republish_prepared_tree', 'git_guard', 'run_first_draft'},
        }
        def enumerate_sites(source, names):
            return [(node.lineno, ast.unparse(node.func), protected)
                for node, _, protected in _admission_effect_sites(source, names, relative)]
        for relative, names in modules.items():
            with self.subTest(module=relative):
                source = (ROOT / '.agentic' / relative).read_text(encoding='utf-8')
                sites = enumerate_sites(source, names)
                self.assertTrue(sites)
                self.assertEqual([(line, name) for line, name, protected in sites if not protected], [])
                if relative == 'lib/agentic/providers/github_review_host.py':
                    broken = source.replace('effect=lambda: _ProvenanceGit.run',
                        'effect=lambda: missing_admitted_git_port')
                    self.assertNotEqual(broken, source)
                    self.assertTrue(any(not protected for _, _, protected in enumerate_sites(broken, names)))
                # Prove the enumerator rejects newly introduced effect sites,
                # including a recovery branch absent from today's inventory.
                for addition in (
                    '\ndef new_retry(driver):\n    return driver.git("new Git effect")\n',
                    '\ndef new_dynamic(driver):\n    return getattr(driver, "git")("new Git effect")\n',
                    '\ndef new_adapter_method(git):\n    return git.push("origin")\n',
                    '\ndef new_effect(driver):\n    operation = getattr(driver, "git")\n    return operation("status")\n',
                    '\ndef new_effect(git):\n    target = git\n    return target.push("origin")\n',
                    '\ndef new_effect():\n    op = git.push\n    return op()\n',
                    '\ndef new_effect():\n    target = git\n    op = target.status\n    return op()\n',
                    '\ndef new_effect(driver):\n    return getattr(driver, operation_name)("status")\n',
                    '\ndef new_effect(git):\n    return getattr(git, operation_name)("origin")\n',
                    '\ndef new_effect(driver):\n    operation = getattr(driver, operation_name)\n    return operation("status")\n',
                    '\ndef new_process():\n    return subprocess.check_output(["git", "status"])\n',
                    '\ndef new_callback(callback):\n    return callback()\n',
                    '\ndef new_alias():\n    from subprocess import check_output as probe\n    return probe(["git", "status"])\n',
                    '\ndef new_assigned_alias():\n    probe = subprocess.check_output\n    return probe(["git", "status"])\n',
                    '\ndef new_method_alias(driver):\n    next_step = driver.amend\n    return next_step({})\n',
                    '\ndef new_driver_alias(driver):\n    next_step = driver.new_operation\n    return next_step({})\n',
                    '\ndef new_review(deliver_review_batch):\n    return deliver_review_batch({})\n',
                ):
                    self.assertTrue(any(not protected for _, _, protected
                        in enumerate_sites(source + addition, names)))

    def test_reference_two_disabled_worktrees_launch_observe_and_restart(self):
        from test_reference_controller_adapter import _base_config, _dispatch_payload, FakeRunner, FakeClock
        namespace = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))
        for initialized in (False, True):
            with self.subTest(git_initialized=initialized):
                directory = self.root / ('two-worktrees-' + str(initialized))
                directory.mkdir()
                config = _base_config(directory)
                first = Path(config['codex']['worktree_root'])
                second = first / 'b'
                second.mkdir()
                if initialized:
                    for root in (first, second):
                        subprocess.run(['git', 'init', '-q', str(root)], check=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
                payloads = [dict(_dispatch_payload(name), worktree=str(root), stream=stream)
                    for name, root, stream in (('first', first, 'A'), ('second', second, 'B'))]
                runner = FakeRunner()
                live = dict(config, _runner=runner, _clock=FakeClock())
                adapters = namespace['build_adapters'](live)
                with unreadable_policy():
                    receipts = [adapters['dispatch_ticket'](payload) for payload in payloads]
                    self.assertEqual(len(runner.launches), 2)
                    expected = [canonical(adapters['observe_dispatch'](payload)) for payload in payloads]
                    restarted = namespace['build_adapters'](live)
                    # Reverse order also catches a restart retaining a different current root.
                    for index in (1, 0, 1):
                        self.assertEqual(canonical(restarted['observe_dispatch'](payloads[index])), expected[index])
                        self.assertEqual(restarted['observe_dispatch_quiescence'](payloads[index])['status'], 'QUIESCENT')
                    self.assertEqual([receipt['dispatch_id'] for receipt in receipts], ['first', 'second'])

    def test_reference_enabled_worktree_drift_is_dispatch_local(self):
        from test_awf314_coding_standards_policy import STANDARD
        from test_reference_controller_adapter import _base_config, _dispatch_payload, FakeRunner, FakeClock
        namespace = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))
        pool = self.root / 'enabled-projects'
        pool.mkdir()
        with patch('tempfile.gettempdir', return_value=str(pool)):
            projects = [self.separate_project() for _ in range(2)]
        directory = self.root / 'enabled-two-worktrees'
        directory.mkdir()
        live = _base_config(directory)
        live['codex']['worktree_root'] = str(pool)
        live['github'].update(projects[0][1]['github'])
        runner = FakeRunner()
        live.update(_runner=runner, _clock=FakeClock())
        self.binding.update(issue_id='AWF-51', project_id=projects[0][1]['project']['id'],
            policy_hash=projects[0][2].policy_sha256)
        hosts = [self.registration(repository, config) for repository, config, _, _ in projects]
        payloads = [dict(_dispatch_payload(name), worktree=str(project[0].root), paths=PATHS)
            for name, project in zip(('first', 'second'), projects)]
        adapters = namespace['build_adapters'](live)
        expected = []
        for host, payload in zip(hosts, payloads):
            live['_standards_host'] = host
            adapters['dispatch_ticket'](payload)
            expected.append(canonical(adapters['observe_dispatch'](payload)))
        self.assertEqual(len(runner.launches), 2)
        projects[0][0].write(STANDARD, b'Changed accepted guidance.\n')
        projects[0][0].commit()
        restarted = namespace['build_adapters'](live)
        for adapter in (adapters, restarted):
            live['_standards_host'] = hosts[0]
            before = len(runner.observations)
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_POLICY_CHANGED'):
                adapter['observe_dispatch'](payloads[0])
            self.assertEqual(len(runner.observations), before)
            live['_standards_host'] = hosts[1]
            self.assertEqual(canonical(adapter['observe_dispatch'](payloads[1])), expected[1])
            self.assertEqual(adapter['observe_dispatch_quiescence'](payloads[1])['status'], 'QUIESCENT')



    def test_reference_recovery_rechecks_persisted_admission_with_real_policy(self):
        from test_awf314_coding_standards_policy import CONFIG
        from test_reference_controller_adapter import _base_config, _dispatch_payload, FakeRunner, FakeClock
        namespace = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))
        for drift in (None, 'policy', 'registration'):
            with self.subTest(drift=drift):
                repository, config, driver, _, _ = self.cached_disabled_driver()
                directory = self.root / ('recovery-' + str(drift))
                directory.mkdir()
                adapter_config = _base_config(directory)
                adapter_config['codex']['worktree_root'] = str(repository.temp)
                adapter_config['github'].update(config['github'])
                adapter_config['_standards_host'] = driver.standards_host
                runner = FakeRunner()
                live = dict(adapter_config, _runner=runner, _clock=FakeClock())
                adapters = namespace['build_adapters'](live)
                payload = dict(_dispatch_payload(), worktree=str(repository.root))
                with unreadable_policy():
                    adapters['dispatch_ticket'](payload)
                    expected = canonical(adapters['observe_dispatch'](payload))
                if drift == 'policy':
                    repository.write(CONFIG, canonical(dict(config, coding_standards_file='docs/code-style.md')))
                    repository.commit()
                elif drift == 'registration':
                    from agentic.coding_standards_host import StandardsHost
                    live['_standards_host'] = StandardsHost(tree=self.tree, repository_root=repository.root,
                        config=config, root_registration_sha256='f'*64, limits=self.context['limits'],
                        lint_enrollment=dict(commands=[], dependencies={}), acknowledge=self.acknowledge,
                        clock=lambda: TIME)
                # Rebuilding the adapter exercises durable observation restoration.
                restarted = namespace['build_adapters'](live)
                with unreadable_policy():
                    if drift:
                        for adapter in (adapters, restarted):
                            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
                                adapter['observe_dispatch'](payload)
                    else:
                        self.assertEqual(canonical(restarted['observe_dispatch'](payload)), expected)
                self.assertEqual(len(runner.launches), 1)



    def test_expired_context_driver_cannot_inherit_another_active_driver(self):
        import weakref
        from agentic.coding_standards_host import AdmissionDriver, require_current_admission
        repository, config, driver, _, _ = self.cached_disabled_driver()
        def expired_ref():
            return weakref.ref(AdmissionDriver(repository.root, config))
        context = {'_admission_driver': expired_ref()}
        self.assertIsNone(context['_admission_driver']())
        effects = []
        with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_HOST_UNAVAILABLE'):
            require_current_admission(None, driver, effect=lambda:
                require_current_admission(context, effect=lambda: effects.append('expired context effect')))
        self.assertEqual(effects, [])



    def test_enabled_context_and_public_validation_refuse_another_current_registration(self):
        from agentic.coding_standards_host import require_current_admission, require_retained_admission, RetainedAdmission
        repository, config, policy, driver = self.separate_project()
        binding = dict(self.binding, project_id=config['project']['id'], policy_hash=policy.policy_sha256)
        host = self.registration(repository, config)
        driver.configure_standards(host)
        admission = host.prepare(role='worker', run_id=RUN, binding=binding, paths=PATHS)
        other_driver = self.driver()
        other_driver.worker = repository.root
        other_driver.c.update(driver.c)
        replacement = self.registration(repository, config)
        other_driver.configure_standards(replacement)
        effects = []
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_REGISTRATION_CHANGED'):
            require_current_admission(admission.context, other_driver, effect=lambda: effects.append('Git'))
        self.assertEqual(effects, [])
        driver.configure_standards(replacement)
        retained = RetainedAdmission(admission.observation, admission, 'worker', RUN)
        for validate in (
            lambda: host.require_admission(admission, role='worker', run_id=RUN, binding=binding),
            lambda: require_retained_admission(retained, host, repository.root, config, role='worker', run_id=RUN),
            lambda: host.consume(admission),
        ):
            with self.subTest(validate=validate), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_REGISTRATION_CHANGED'):
                validate()



    def test_known_admission_driver_losing_enrolled_root_refuses_before_effect(self):
        from agentic.coding_standards_host import require_current_admission
        _, _, driver, _, _ = self.cached_disabled_driver()
        delattr(driver, 'worker')
        effects = []
        with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_HOST_UNAVAILABLE'):
            require_current_admission(None, driver, effect=lambda: effects.append('Git or launch'))
        self.assertEqual(effects, [])




    def test_unbound_child_cannot_erase_current_parent_admission(self):
        from agentic.coding_standards_host import AdmissionDriver, require_current_admission
        from test_awf314_coding_standards_policy import CONFIG
        repository, config, parent, _, _ = self.cached_disabled_driver(registered=False)
        child_config = dict(github=dict(config['github']), _standards_host=None)
        child = AdmissionDriver(None, child_config, registration_key='_standards_host')
        effects = []
        with unreadable_policy():
            require_current_admission(None, parent, effect=lambda:
                require_current_admission(None, child, effect=lambda: effects.append('legacy')))
        self.assertEqual(effects, ['legacy'])
        bound = AdmissionDriver(repository.root, config)
        bound.root = None
        with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_HOST_UNAVAILABLE'):
            require_current_admission(None, bound, effect=lambda: effects.append('lost bound root'))
        child_config['github']['repository_id'] += 1
        with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_IDENTITY'):
            require_current_admission(None, parent, effect=lambda:
                require_current_admission(None, child, effect=lambda: effects.append('another repository')))
        child_config['github'].update(config['github'])
        def drift_then_use_child():
            repository.write(CONFIG, canonical(dict(config, coding_standards_file='docs/code-style.md')))
            repository.commit()
            require_current_admission(None, child, effect=lambda: effects.append('drifted Git'))
        with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_'):
            require_current_admission(None, parent, effect=drift_then_use_child)
        self.assertEqual(effects, ['legacy'])


    def test_unobserved_files_repository_probe_is_fresh_without_native_git(self):
        from agentic.coding_standards_host import accepted_enabled, AdmissionDriver, require_current_admission
        from test_awf314_coding_standards_policy import CONFIG
        repository, config, _, _ = self.separate_project()
        legacy = repository.temp / 'unobserved-files'
        legacy.mkdir()
        repository.run_git(legacy, 'init', '-q', '--initial-branch=main')
        repository.run_git(legacy, 'config', 'user.email', 'fixture@example.invalid')
        repository.run_git(legacy, 'config', 'user.name', 'Fixture')
        path = legacy / CONFIG
        path.parent.mkdir(parents=True)
        path.write_bytes(canonical(config))
        repository.run_git(legacy, 'add', '.')
        repository.run_git(legacy, 'commit', '-qm', 'Unobserved fixture')
        disabled = dict(config, coding_standards_file=None)
        def measure(call):
            count = []
            previous = sys.getprofile()
            def profile(frame, event, value):
                if (event == 'call' and frame.f_code.co_name == 'native_git_executable'
                        and frame.f_code.co_filename.replace(chr(92), '/').endswith('/git_isolation.py')):
                    count.append(1)
            sys.setprofile(profile)
            try:
                result = call()
            finally:
                sys.setprofile(previous)
            return result, len(count)
        with unreadable_policy():
            value, native = measure(lambda: accepted_enabled(legacy, disabled))
        self.assertFalse(value)
        with self.subTest(state='unobserved files backend'):
            self.assertEqual(native, 0)
        github = config['github']
        repository.run_git(legacy, 'remote', 'add', 'origin', github['host'] + '/' + github['repository'] + '.git')
        commit = repository.run_git(legacy, 'rev-parse', 'HEAD').decode().strip()
        ref = 'refs/remotes/origin/' + github['base_branch']
        repository.run_git(legacy, 'update-ref', ref, commit)
        repository.run_git(legacy, 'symbolic-ref', 'refs/remotes/origin/HEAD', ref)
        with unreadable_policy():
            value, native = measure(lambda: accepted_enabled(legacy, disabled))
        self.assertTrue(value)
        self.assertGreater(native, 0)
        effects = []
        with unreadable_policy(), self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_HOST_UNAVAILABLE'):
            require_current_admission(None, AdmissionDriver(legacy, disabled),
                effect=lambda: effects.append('Git or launch'))
        self.assertEqual(effects, [])
        unsupported = repository.temp / 'unobserved-storage'
        unsupported.mkdir()
        repository.run_git(unsupported, 'init', '-q', '--initial-branch=main')
        (unsupported / '.git/reftable').mkdir()
        with unreadable_policy():
            value, native = measure(lambda: accepted_enabled(unsupported, disabled))
        self.assertFalse(value)
        self.assertGreater(native, 0)


class DisabledRunIdTests(unittest.TestCase):
    def setUp(self):
        self.fixture = HostDeliveryTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_disabled_legacy_run_ids_preserve_result_prompt_and_input_bytes(self):
        old = self.fixture.baseline('host')['HostDriver']
        for role in ('amendment', 'critic', 'specialist'):
            for run_id in ('critic-run', 'nested/run', 'spaced run', 'review-\u03bb',
                           '00000000-0000-0000-0000-000000000000',
                           '12345678-ABCD-4234-9234-123456789ABC'):
                with self.subTest(role=role, run_id=run_id):
                    driver, baseline = self.fixture.driver(), self.fixture.driver(old)
                    baseline.state = driver.state
                    captures, inputs, results = [], [], []
                    kind = 'worker' if role == 'amendment' else 'critic'

                    def launch(cli_role, run, args, prompt, **kwargs):
                        captures.append(canonical(dict(role=cli_role, args=args,
                            prompt=prompt, kwargs=kwargs)))
                        inputs.append((run / 'input.json').read_bytes())
                        value = record(kind)
                        return 'session', {}, canonical(value), value

                    for item in (baseline, driver):
                        item._launch_agent = launch
                        mkdir, exists = Path.mkdir, Path.exists
                        run_root = driver.state / 'runs' / run_id
                        with unreadable_policy(), patch.object(Path, 'mkdir',
                                lambda path, *args, **kwargs: mkdir(path, parents=True, exist_ok=True)), \
                                patch.object(Path, 'exists', lambda path:
                                    False if path == run_root else exists(path)):
                            results.append(item.agent('worker' if role == 'amendment' else role,
                                    CANDIDATE, [], run_id, PATHS))
                    self.assertEqual(canonical(results[0]), canonical(results[1]))
                    self.assertEqual(captures[0], captures[1])
                    self.assertEqual(inputs[0], inputs[1])
                    restarted = self.fixture.driver()
                    restarted.c = deepcopy(driver.c)
                    restarted.state = driver.state
                    with unreadable_policy():
                        self.assertEqual(restarted.standards_evidence(run_id, role), {})

    def test_disabled_legacy_run_id_restart_still_refuses_policy_drift(self):
        driver = self.fixture.driver()
        run_id = 'critic-run'
        with unreadable_policy():
            self.assertIsNone(driver._standards_admission('critic', run_id, CANDIDATE, PATHS))
        restarted = self.fixture.driver()
        restarted.c, restarted.state = deepcopy(driver.c), driver.state
        with patch('agentic.coding_standards_host.accepted_enabled', return_value=True), \
                self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_POLICY_CHANGED'):
            restarted.standards_evidence(run_id, 'critic')

    def test_enabled_legacy_run_id_is_named_refusal_before_launch(self):
        driver = self.fixture.enabled_driver()
        launches = []
        driver._launch_agent = lambda *args, **kwargs: launches.append(args)
        with self.fixture.resolved(), self.assertRaisesRegex(
                ValidationError, '^CODING_STANDARDS_SNAPSHOT_INVALID: '):
            driver.agent('critic', CANDIDATE, [], 'critic-run', PATHS)
        self.assertEqual(launches, [])
        self.assertEqual(self.fixture.events, [])


class NativePolicyFilesTests(unittest.TestCase):
    def test_native_policy_sizes_are_checked_before_reading_payload(self):
        from agentic.coding_standards_host import _native_policy_files
        from agentic import shared_owner_policy as reader
        from test_awf314_coding_standards_policy import ReaderTests, WORKFLOW
        repository = ReaderTests(methodName='runTest')
        repository.setUp()
        self.addCleanup(repository.doCleanups)
        repository.write(WORKFLOW, b'x' * (reader._settings.MAX_BYTES + 1))
        repository.commit()
        commit = repository.run_git(repository.root, 'rev-parse', 'HEAD').decode()
        with patch('agentic.coding_standards_host._native_blob_batch',
                side_effect=AssertionError('payload read before size refusal')) as payload:
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_POLICY_CHANGED'):
                _native_policy_files(reader, repository.root, commit)(WORKFLOW, regular=True)
        self.assertEqual(payload.call_count, 0)

    def test_unavailable_secondary_blob_cannot_hide_readable_enrollment(self):
        from agentic.coding_standards_host import accepted_enabled
        from agentic import shared_owner_policy as reader
        from test_awf314_coding_standards_policy import ReaderTests, CONFIG, WORKFLOW, STANDARD
        repository = ReaderTests(methodName='runTest')
        repository.setUp()
        self.addCleanup(repository.doCleanups)
        repository.write(WORKFLOW, b'x' * (reader._settings.MAX_BYTES + 1))
        for setting in (STANDARD, None):
            repository.value['coding_standards_file'] = setting
            repository.write(CONFIG, canonical(repository.value))
            repository.commit()
            identity = repository.value['github']
            with self.subTest(setting=setting), unreadable_policy():
                self.assertEqual(accepted_enabled(repository.root, {}, repository_identity=identity), setting is not None)
                with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_POLICY_CHANGED'):
                    accepted_enabled(repository.root, {}, repository_identity=identity, observation={})

    def absence_probe(self, changed):
        from agentic.coding_standards_host import _definitely_no_symbolic_origin_head
        root = ROOT / 'unobserved-probe-fixture'
        config = root / '.git/config'
        data = b'[core]\n bare = false\n'
        values = dict(st_mode=0o100644, st_dev=1, st_ino=2, st_nlink=1,
            st_uid=3, st_gid=4, st_size=len(data), st_mtime_ns=5, st_ctime_ns=6,
            st_atime=7, st_atime_ns=7000000000, st_file_attributes=0, st_reparse_tag=0)
        before, after = types.SimpleNamespace(**values), types.SimpleNamespace(**dict(values, **changed))
        read = []
        def info(path, *args, **kwargs):
            if path == config:
                return after if read else before
            return types.SimpleNamespace(st_mode=0o40755, st_file_attributes=0)
        def content(path):
            self.assertEqual(path, config)
            read.append(True)
            return data
        with patch.object(Path, 'lstat', info), patch.object(Path, 'stat', info), \
                patch.object(Path, 'read_bytes', content), \
                patch('os.path.lexists', side_effect=lambda path: Path(path) == config):
            return _definitely_no_symbolic_origin_head(root)

    def test_unobserved_probe_ignores_only_read_access_time(self):
        self.assertTrue(self.absence_probe(dict(st_atime=9, st_atime_ns=9000000000)))

    def test_unobserved_probe_retains_identity_and_nanosecond_mutation_checks(self):
        for name, value in dict(st_dev=2, st_ino=3, st_mode=0o120644, st_nlink=2,
                st_uid=4, st_gid=5, st_size=1, st_mtime_ns=6, st_ctime_ns=7,
                st_file_attributes=0x400, st_reparse_tag=1).items():
            with self.subTest(field=name):
                self.assertFalse(self.absence_probe({name: value}))

    def test_policy_config_refuses_reviewer_differentials_exactly_as_strict_yaml(self):
        from agentic.coding_standards_host import _policy_config
        from agentic.canonical import load_yaml
        documents = [b'{"' + b'k' * 1100 + b'": 1}', b'{"a"\n: 1}', b'{"a"  \r\n : 1}']
        for raw in documents:
            with self.subTest(raw=raw):
                with self.assertRaises(ValidationError) as expected:
                    load_yaml(raw)
                with self.assertRaises(ValidationError) as observed:
                    _policy_config(raw)
                self.assertEqual(str(observed.exception), str(expected.exception))

    def test_native_and_existing_policy_reads_use_identical_isolation(self):
        from agentic.coding_standards_git import read_policy
        from agentic import git_isolation as isolation
        cases = [
            (['cat-file', 'blob', 'a'*40], dict(object_ids=[b'a'*40]), 2),
            (['rev-parse', '--verify', 'refs/remotes/origin/main'],
                dict(tracking_ref='refs/remotes/origin/main'), 5),
        ]
        for args, options, native_arg_count in cases:
            with self.subTest(options=options), \
                    patch.object(isolation, 'native_git_executable', return_value='native-git') as resolve, \
                    patch.object(isolation.subprocess, 'run',
                        return_value=types.SimpleNamespace(returncode=0, stdout=b'fixture')) as launch:
                with isolation.independent_policy_read(ROOT):
                    isolation.run_isolated_git(ROOT, args,
                        maximum=64, timeout=30, label='policy read')
                read_policy(ROOT, maximum=64, **options)
            self.assertEqual(resolve.call_args_list, [((ROOT,), {}), ((ROOT,), {})])
            existing, native = launch.call_args_list
            existing_command = existing.args[0][:-len(args)]
            native_command = native.args[0][:-native_arg_count]
            self.assertEqual(existing_command, native_command)
            self.assertEqual(native_command[0], 'native-git')
            self.assertIn('--no-replace-objects', native_command)
            self.assertIn('safe.directory=' + ROOT.resolve().as_posix(), native_command)
            self.assertEqual(existing.kwargs['env'], native.kwargs['env'])

    def test_native_policy_read_excludes_enclosing_checkouts_and_restores_context(self):
        from agentic.coding_standards_git import read_policy
        from agentic import git_isolation as isolation
        enclosing = ROOT.parent
        def native(root):
            self.assertEqual(isolation._POLICY_READ.get(), (ROOT, enclosing))
            return 'native-git'
        before = isolation._POLICY_READ.get()
        with patch('agentic.shared_owner_policy._enclosing_checkouts', return_value=(enclosing,)) as roots, \
                patch.object(isolation, 'native_git_executable', side_effect=native), \
                patch.object(isolation.subprocess, 'run',
                    return_value=types.SimpleNamespace(returncode=0, stdout=b'fixture')):
            read_policy(ROOT, object_ids=[b'a'*40], maximum=64)
        roots.assert_called_once_with(ROOT)
        self.assertEqual(isolation._POLICY_READ.get(), before)

    def test_json_policy_config_always_uses_strict_yaml_and_retains_its_refusal(self):
        from agentic.coding_standards_host import _policy_config
        from agentic.canonical import load_yaml
        accepted = canonical({'project': {'id': 'fixture'}, 'coding_standards_file': None})
        refused = b'{"a"\n: 1}'
        with patch('agentic.coding_standards_host.load_yaml', wraps=load_yaml) as loader:
            self.assertEqual(_policy_config(accepted), load_yaml(accepted))
            loader.assert_called_once_with(accepted)
        with self.assertRaises(ValidationError) as expected:
            load_yaml(refused)
        with patch('agentic.coding_standards_host.load_yaml', wraps=load_yaml) as loader:
            with self.assertRaises(ValidationError) as observed:
                _policy_config(refused)
            loader.assert_called_once_with(refused)
        self.assertEqual(str(observed.exception), str(expected.exception))

    def test_native_default_commit_matches_git_for_packed_indirect_and_tag_refs(self):
        from agentic.coding_standards_host import _native_default_commit
        from agentic import shared_owner_policy as reader
        from test_awf314_coding_standards_policy import ReaderTests, REF
        repository = ReaderTests(methodName='runTest')
        repository.setUp()
        self.addCleanup(repository.doCleanups)
        root = repository.root
        def compare(hint=REF):
            with reader.independent_policy_read(root):
                ref, _ = reader._default_ref(root)
                commit = (reader._git(root, 'rev-parse', '--verify', ref + '^{commit}').decode().strip()
                    if ref is not None else None)
                self.assertEqual(_native_default_commit(reader, root, hint), (ref, commit))
        compare()
        repository.run_git(root, 'pack-refs', '--all')
        compare()
        alias = 'refs/remotes/origin/alias'
        repository.run_git(root, 'symbolic-ref', alias, REF)
        repository.run_git(root, 'symbolic-ref', 'refs/remotes/origin/HEAD', alias)
        compare()
        compare(alias)
        repository.run_git(root, 'symbolic-ref', 'refs/remotes/origin/HEAD', REF)
        repository.run_git(root, 'tag', '-am', 'Fixture', 'metadata-tag', 'HEAD')
        tag = repository.run_git(root, 'rev-parse', 'metadata-tag').decode()
        repository.run_git(root, 'update-ref', REF, tag)
        compare()
        commit = repository.run_git(root, 'rev-parse', 'HEAD').decode()
        repository.run_git(root, 'update-ref', '--no-deref', 'refs/remotes/origin/HEAD', commit)
        compare()

    def test_native_tracking_ref_validation_matches_git_and_is_fresh(self):
        from agentic.coding_standards_host import _native_default_ref
        names = ('main', 'release/1.2', 'team@work', 'topic+ci', 'a./b', 'a.LOCK/b',
            'review-\u03bb', '@', '-topic', 'a..b', 'a/.b', 'a.lock/b', 'a/b.lock',
            'a/b.', 'a//b', 'a@{b', 'a~1', 'a^', 'a?b', 'a[b', 'a*b', 'a:b',
            'a\\b', 'space name', 'a\tb', 'a\x7fb', 'a\rb', 'a\nb', 'a/')
        value = [b'']
        reader = types.SimpleNamespace(_git=lambda *args, **kwargs: value[0])
        for name in names:
            ref = 'refs/remotes/origin/' + name
            expected = subprocess.run(['git', 'check-ref-format', ref],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30).returncode == 0
            value[0] = ref.encode('utf-8') + b'\n'
            with self.subTest(ref=ref):
                try:
                    observed, _ = _native_default_ref(reader, ROOT)
                except ValidationError:
                    self.assertFalse(expected)
                else:
                    self.assertTrue(expected)
                    self.assertEqual(observed, ref)
        value[0] = b'refs/remotes/origin/another\n'
        self.assertEqual(_native_default_ref(reader, ROOT)[0], 'refs/remotes/origin/another')

    def reader(self, files, *, algorithm='sha1', modes=None):
        objects, calls = {}, []
        modes = modes or {}
        def git(root, *args, **options):
            calls.append(args)
            if args[:2] == ('ls-tree', '-z'):
                entries = []
                for path, raw in files.items():
                    header = b'blob ' + str(len(raw)).encode('ascii') + b'\0'
                    object_id = hashlib.new(algorithm, header + raw).hexdigest()
                    objects[object_id] = path
                    entries.append((modes.get(path, '100644') + ' blob ' + object_id
                        + ' ' + str(len(raw)) + '\t' + path).encode('ascii') + b'\0')
                return b''.join(entries)
            raise AssertionError('Unexpected policy read: ' + repr(args))
        def batch(root, object_ids, maximum):
            calls.append(('cat-file', '--batch'))
            return b''.join(oid + b' blob ' + str(len(files[objects[oid.decode('ascii')]])).encode('ascii')
                + b'\n' + files[objects[oid.decode('ascii')]] + b'\n' for oid in object_ids)
        replacement = patch('agentic.coding_standards_host._native_blob_batch', side_effect=batch)
        replacement.start()
        self.addCleanup(replacement.stop)
        return types.SimpleNamespace(_git=git,
            _settings=types.SimpleNamespace(MAX_BYTES=64)), calls

    def test_native_policy_snapshot_reads_each_file_without_size_subprocesses(self):
        from agentic.coding_standards_host import _native_policy_files
        files = {'.agentic/PROJECT_CONFIG.yaml': b'{"version":3}',
                 '.agentic/workflow.yaml': b'version: 3\n',
                 'PROJECT_INSTRUCTIONS.md': b'Review all changes.\n'}
        reader, calls = self.reader(files)
        read = _native_policy_files(reader, ROOT, 'a'*40)
        self.assertEqual({path: read(path, regular=True) for path in files}, files)
        self.assertEqual(sum(args[0] == 'ls-tree' for args in calls), 1)
        self.assertEqual(sum(args == ('cat-file', '--batch') for args in calls), 1)
        self.assertFalse(any(args[:2] == ('cat-file', '-s') for args in calls))

    def test_native_blob_batch_rejects_malformed_frames(self):
        from agentic.coding_standards_host import _native_policy_files
        path = '.agentic/workflow.yaml'
        reader, _ = self.reader({path: b'first'})
        oid = hashlib.sha1(b'blob 5\0first').hexdigest().encode('ascii')
        for raw in (oid+b' missing\n', oid+b' blob 5\nother\n',
                oid+b' blob 0\n\n', oid+b' blob 65\n', oid+b' blob 5\nfirst',
                oid+b' blob 5\nfirst\nextra', oid+b' tree 5\nfirst\n'):
            with self.subTest(raw=raw), patch('agentic.coding_standards_host._native_blob_batch', return_value=raw):
                with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_POLICY_CHANGED'):
                    _native_policy_files(reader, ROOT, 'a'*40)(path)

    def test_batch_input_is_limited_to_three_raw_object_queries(self):
        from agentic.coding_standards_host import _native_blob_batch
        for identities in ([b'HEAD'], [b'a'*40]*4, [], [b'a'*40+b'\n'], ['a'*40]):
            with self.subTest(identities=identities), patch('agentic.git_isolation.native_git_executable',
                    side_effect=AssertionError('must refuse before lookup')):
                with self.assertRaisesRegex(ValidationError, 'bounded raw blob identities'):
                    _native_blob_batch(ROOT, identities, 64)

    def test_native_raw_reads_resolve_each_executable_and_keep_fixed_isolation(self):
        from agentic.coding_standards_host import _native_policy_read
        from agentic.git_isolation import _POLICY_READ
        def native(root):
            self.assertIn(root, _POLICY_READ.get())
            return 'native-git'
        with patch('agentic.git_isolation.native_git_executable', side_effect=native) as resolve, \
                patch('agentic.coding_standards_git.subprocess.run',
                    return_value=types.SimpleNamespace(returncode=0, stdout=b'fixture')) as launch, \
                patch('agentic.child_process.configured_child_env_strip_extra',
                    side_effect=AssertionError('proposal environment policy')), \
                patch.dict(os.environ, dict(GH_TOKEN='fixture-secret', GIT_CONFIG_COUNT='99')):
            for _ in range(2):
                self.assertEqual(_native_policy_read(ROOT, object_ids=[b'a'*40], maximum=64), b'fixture')
        self.assertEqual(resolve.call_count, 2)
        for call in launch.call_args_list:
            args, options = call.args[0], call.kwargs
            self.assertEqual(args[-2:], ['cat-file', '--batch'])
            self.assertIn('--no-replace-objects', args)
            self.assertIn('safe.directory=' + ROOT.resolve().as_posix(), args)
            self.assertEqual(options['input'], b'a'*40+b'\n')
            self.assertFalse(options['shell'])
            self.assertEqual(options['timeout'], 30)
            self.assertNotIn('GH_TOKEN', options['env'])
            self.assertEqual(options['env']['GIT_CONFIG_COUNT'], '0')
            self.assertEqual(options['env']['GIT_ALLOW_PROTOCOL'], '')
            self.assertEqual(options['env']['GIT_NO_LAZY_FETCH'], '1')

    def test_native_raw_read_bounds_and_process_errors_refuse(self):
        from agentic.coding_standards_host import _native_policy_read
        for result in (types.SimpleNamespace(returncode=1, stdout=b''),
                types.SimpleNamespace(returncode=0, stdout=b'x'*65),
                subprocess.TimeoutExpired('native-git', 30), OSError('unavailable')):
            with self.subTest(result=result), patch('agentic.git_isolation.native_git_executable',
                    return_value='native-git'), patch('agentic.coding_standards_git.subprocess.run') as launch:
                if isinstance(result, Exception):
                    launch.side_effect = result
                else:
                    launch.return_value = result
                with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_POLICY_CHANGED'):
                    _native_policy_read(ROOT, object_ids=[b'a'*40], maximum=64)

    def test_same_length_object_replacement_is_refused_and_new_observation_is_fresh(self):
        from agentic.coding_standards_host import _native_policy_files
        path = '.agentic/PROJECT_CONFIG.yaml'
        files = {path: b'first'}
        reader, _ = self.reader(files)
        read = _native_policy_files(reader, ROOT, 'a'*40)
        self.assertEqual(read(path), b'first')
        files[path] = b'other'
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_POLICY_CHANGED'):
            read(path)
        self.assertEqual(_native_policy_files(reader, ROOT, 'b'*40)(path), b'other')

    def test_native_policy_files_keep_regular_file_and_size_boundaries(self):
        from agentic.coding_standards_host import _native_policy_files
        path = '.agentic/workflow.yaml'
        for raw, mode in ((b'workflow', '100755'), (b'', '100644'), (b'x'*65, '100644')):
            with self.subTest(raw=raw, mode=mode):
                reader, _ = self.reader({path: raw}, modes={path: mode})
                read = _native_policy_files(reader, ROOT, 'a'*40)
                self.assertIsNone(read('PROJECT_INSTRUCTIONS.md', regular=True))
                with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_POLICY_CHANGED'):
                    read(path, regular=True)

    def test_native_policy_snapshot_validates_sha256_object_identity(self):
        from agentic.coding_standards_host import _native_policy_files
        path = '.agentic/PROJECT_CONFIG.yaml'
        files = {path: b'first'}
        reader, _ = self.reader(files, algorithm='sha256')
        read = _native_policy_files(reader, ROOT, 'a'*64)
        self.assertEqual(read(path), b'first')
        files[path] = b'other'
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_POLICY_CHANGED'):
            read(path)


class UnobservedAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.gettempdir()) / ('awf314-unobserved-' + uuid.uuid4().hex)
        self.root.mkdir()

    def test_empty_checkout_admission_and_effect_do_not_launch_policy_children(self):
        with patch.object(subprocess, 'Popen', side_effect=AssertionError('unexpected policy child')):
            enabled, observation = observe_admission(None, self.root, {})
            self.assertFalse(enabled)
            self.assertNotIn('default_commit', json.loads(observation.evidence_json))
            driver = AdmissionDriver(self.root, {})
            driver._standards_observations['run'] = RetainedAdmission(
                observation, None, 'critic', 'run')
            effects = []
            require_current_admission(None, driver, effect=lambda: effects.append('launch'))
            self.assertEqual(effects, ['launch'])

    def test_missing_checkout_is_not_an_absence_proof(self):
        from agentic.coding_standards_host import _definitely_no_symbolic_origin_head
        self.assertFalse(_definitely_no_symbolic_origin_head(self.root / 'missing'))

    def test_proposed_or_previous_enrollment_cannot_use_absence_shortcut(self):
        for options in ({'config': {'coding_standards_file': 'rules.md'}},
                        {'config': {}, 'previously_enabled': True}):
            with self.subTest(options=options), self.assertRaisesRegex(
                    ValidationError, 'CODING_STANDARDS_UNOBSERVED'):
                accepted_enabled(self.root, **options)

    def test_effect_rechecks_new_repository_metadata(self):
        enabled, observation = observe_admission(None, self.root, {})
        self.assertFalse(enabled)
        driver = AdmissionDriver(self.root, {})
        driver._standards_observations['run'] = RetainedAdmission(
            observation, None, 'critic', 'run')
        # An ambiguous .git entry invalidates the filesystem absence proof.
        # It must reach the independent reader afresh at the next effect.
        (self.root / '.git').write_text('gitdir: unavailable\n', encoding='ascii')
        effects = []
        with patch('agentic.coding_standards_host._native_default_commit',
                   side_effect=AssertionError('fresh native policy observation')) as read:
            with self.assertRaisesRegex(AssertionError, 'fresh native policy observation'):
                require_current_admission(None, driver, effect=lambda: effects.append('launch'))
            read.assert_called_once()
        self.assertEqual(effects, [])

    def test_nested_checkout_still_refuses_scope_without_policy_children(self):
        (self.root / '.git').mkdir()
        nested = self.root / 'nested'
        nested.mkdir()
        with patch.object(subprocess, 'Popen', side_effect=AssertionError('unexpected policy child')):
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_SCOPE'):
                accepted_enabled(nested, {}, previously_enabled=True)


class CrossRepositoryAdmissionTests(unittest.TestCase):
    setUp = UnobservedAdmissionTests.setUp

    def test_foreign_reader_state_cannot_skip_fresh_metadata_absence(self):
        from agentic import shared_owner_policy as reader
        foreign = self.root / 'foreign'
        worker = self.root / 'worker'
        foreign.mkdir()
        worker.mkdir()
        original_ref = reader._default_ref

        def ref(root):
            if Path(root) == foreign:
                return 'refs/remotes/origin/main', 'fixture'
            return original_ref(root)

        # A root-scoped backend can outlive an unrelated dispatch. Its presence
        # must not turn this worker's absent metadata into a Git policy read.
        with patch.object(reader, '_default_ref', side_effect=ref), \
                patch.object(reader, '_git', return_value=b'a' * 40), \
                patch.object(reader, '_blob', return_value=None):
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_UNOBSERVED'):
                accepted_enabled(foreign, {}, previously_enabled=True)
            with patch.object(subprocess, 'Popen', side_effect=AssertionError('foreign policy state')):
                for root in (worker, self.root):
                    enabled, observation = observe_admission(None, root, {})
                    self.assertFalse(enabled)
                    driver = AdmissionDriver(root, {})
                    driver._standards_observations['run'] = RetainedAdmission(
                        observation, None, 'critic', 'run')
                    effects = []
                    require_current_admission(None, driver, effect=lambda: effects.append('launch'))
                    self.assertEqual(effects, ['launch'])
                # Absence is never retained as policy: even with the foreign
                # ports still present, new metadata reaches the reader afresh.
                (worker / '.git').write_text('gitdir: unavailable\n', encoding='ascii')
                with patch.object(reader, '_default_ref',
                        side_effect=AssertionError('fresh metadata read')) as current:
                    with self.assertRaisesRegex(AssertionError, 'fresh metadata read'):
                        observe_admission(None, worker, {})
                    current.assert_called_once()

    def test_excluded_owner_fixture_then_stream_completion(self):
        from contextlib import ExitStack
        from agentic import shared_owner_policy as reader
        from test_awf307_excluded_refusal_proofs import MergeTrainIdentitySourceTests
        from test_awf315_stream_completion import ReviewHostStreamCompletionTests
        # The upstream fixture intentionally remains byte-for-byte unchanged.
        # Contain its leaked patches so this regression cannot pollute its suite.
        ports = ((reader, ('_default_ref', '_git', '_blob')),
                 (reader._settings, ('_git',)))
        with ExitStack() as stack:
            for module, names in ports:
                for name in names:
                    stack.enter_context(patch.object(module, name, getattr(module, name)))
            for case in (MergeTrainIdentitySourceTests(
                    'test_owner_review_requires_accepted_automation_identity'),
                    ReviewHostStreamCompletionTests(
                    'test_real_host_runner_keeps_faulted_prefix_unknown_and_reserved')):
                result = unittest.TestResult()
                case.run(result)
                self.assertEqual(result.testsRun, 1)
                self.assertEqual(result.skipped, [])
                self.assertEqual(result.errors, [])
                self.assertEqual(result.failures, [])


class WindowsStatusInventoryTests(unittest.TestCase):
    """The enlarged installed inventory must fit Windows CreateProcessW."""

    def observation(self):
        from agentic.providers import github_status as status
        observation = status.Observation.__new__(status.Observation)
        observation.root = ROOT
        observation.git_exe = 'git.exe'
        observation.deadline = status.time.monotonic() + 60
        observation.total = 0
        return observation

    def test_large_status_path_reads_bound_every_launch_and_retain_every_path(self):
        from agentic.providers import github_status as status
        paths = tuple('.agentic/tests/standards 測U0001f600-' + str(index) + '.py'
                      for index in range(1600))
        for prefix in (('ls-tree', '-z', 'HEAD'), ('ls-files', '--stage', '-z'),
                       ('ls-files', '--eol', '-z'), ('check-attr', '-z', 'filter')):
            with self.subTest(prefix=prefix):
                observation = self.observation()
                seen = []
                case = self

                class Process:
                    returncode = 0

                    def __init__(self, command, *, stdin, stdout, stderr, env):
                        units = len(subprocess.list2cmdline(command).encode('utf-16-le')) // 2 + 1
                        case.assertLessEqual(units, 32767)
                        split = command.index('--')
                        case.assertEqual(tuple(command[split-len(prefix):split]), prefix)
                        batch = command[split+1:]
                        case.assertTrue(batch)
                        seen.extend(batch)
                        stdout.write(b''.join(path.encode('utf-8') + b'\0' for path in batch))

                    def poll(self):
                        return 0

                with patch.object(status.subprocess, 'Popen', Process):
                    raw = observation.git(*prefix, '--', *paths)
                self.assertEqual(seen, list(paths))
                self.assertEqual(raw, b''.join(path.encode('utf-8') + b'\0' for path in paths))
                self.assertEqual(observation.total, len(raw))

    def test_single_oversized_argument_is_refused_before_launch(self):
        from agentic.providers import github_status as status
        with patch.object(status.subprocess, 'Popen') as launch:
            with self.assertRaisesRegex(ValidationError, 'command line'):
                self.observation().git('ls-tree', '-z', 'HEAD', '--', 'x' * 32768)
            launch.assert_not_called()

    def test_split_status_read_retains_original_output_limit(self):
        from agentic.providers import github_status as status

        class Process:
            returncode = 0

            def __init__(self, command, *, stdin, stdout, stderr, env):
                stdout.write(b'x' * (status.MAX_BYTES // 2 + 1))

            def poll(self):
                return 0

        paths = tuple('standards/' + str(index) + '-' + 'x' * 100 for index in range(400))
        with patch.object(status.subprocess, 'Popen', Process):
            with self.assertRaisesRegex(ValidationError, 'output exceeds limit'):
                self.observation().git('ls-tree', '-z', 'HEAD', '--', *paths)


if __name__ == '__main__':
    unittest.main()
