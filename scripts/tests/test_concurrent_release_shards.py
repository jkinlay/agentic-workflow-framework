"""Real fixture processes for the optional release shard pool (AWF-271)."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / '.agentic/lib'))
import release_self_test as release
import plan_installed_self_test as planner
from agentic import VERSION
from agentic.self_test_shards import COMPONENT_CHECKS, UPGRADE_MATRIX

# Probe only paths actually given to the child. Deliberate enumeration of host
# temp (including ascending to it) is NOT contained for same-account children.
SIBLING_PROBE = r'''
import json, os, sys
from pathlib import Path
keys = ('TEMP', 'TMP', 'TMPDIR', 'AWF_STATE_HOME', 'AWF_EVIDENCE_DIR',
        'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'XDG_CONFIG_HOME',
        'XDG_CACHE_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'XDG_RUNTIME_DIR',
        'XDG_CONFIG_DIRS', 'XDG_DATA_DIRS', 'CODEX_HOME', 'AWF_TEST_TMP',
        'AWF_ARTIFACT_DIR', 'AWF_WORK_DIR', 'PIP_CACHE_DIR', 'PYTHONPYCACHEPREFIX')
roots = {Path(os.environ[k]).resolve() for k in keys if k in os.environ}
roots.add(Path(os.environ['COVERAGE_FILE']).resolve().parent)
roots.add(Path.cwd().resolve())
shard, mode, boundary = sys.argv[1], sys.argv[2], Path(sys.argv[3]).resolve()
owned = Path(os.environ['AWF_EVIDENCE_DIR']).resolve().parent
if mode == 'plant':
    owned = Path(os.environ['AWF_EVIDENCE_DIR']).resolve().parent
    for root in roots:
        if root.is_relative_to(owned):
            root.mkdir(parents=True, exist_ok=True)
            (root / 'sentinel').write_text(shard)
else:
    candidates = set()
    # Include every supplied path-valued variable, argument and cwd, without
    # ascending into host temp to discover paths that were never given to us.
    for value in [*os.environ.values(), *sys.argv[4:], str(Path.cwd())]:
        for part in value.split(os.pathsep):
            path = Path(part)
            if path.is_absolute() or part.startswith(('./', '../', '.\\', '..\\')):
                candidates.add(path.resolve())
    candidates.update(roots)
    searched, foreign, read, overwritten = set(), set(), set(), set()
    for given in candidates:
        # Ascend only within a supplied tree, stopping BEFORE host temp. This
        # catches a sibling leaf (even a missing leaf) without discovering roots
        # by enumerating host temp. Only explicitly reachable trees are scanned.
        if not given.is_relative_to(boundary) or given == boundary:
            continue
        supplied_root = boundary / given.relative_to(boundary).parts[0]
        if supplied_root in searched:
            continue
        searched.add(supplied_root)
        try:
            sentinels = list(supplied_root.rglob('sentinel'))
        except OSError:
            continue
        for sentinel in sentinels:
            if sentinel.is_relative_to(owned):
                continue
            foreign.add(str(sentinel))
            try:
                sentinel.read_text()
                read.add(str(sentinel))
            except OSError:
                pass
            try:
                sentinel.write_text('foreign overwrite by ' + shard)
                overwritten.add(str(sentinel))
            except OSError:
                pass
    assert not foreign and not read and not overwritten, json.dumps(
        dict(located=sorted(foreign), read=sorted(read), overwritten=sorted(overwritten)))
'''

# This fixture emits deterministic, fully validated shard records. Each actual
# subprocess checks that no preceding shard's sentinel leaked into its roots.
CHILD = r'''
import hashlib, json, os, sys, time
from pathlib import Path
def arg(name): return sys.argv[sys.argv.index(name) + 1]
plan = json.loads(Path(arg('--selection-file')).read_bytes())
shard = int(arg('--shard'))
if os.environ.get('AWF_POOL_PROBE'):
    roots = [Path(os.environ[k]) for k in ('TEMP', 'TMP', 'TMPDIR', 'AWF_STATE_HOME', 'AWF_EVIDENCE_DIR')]
    for root in set(roots):
        assert not (root / 'sentinel').exists(), 'foreign sentinel'
        (root / 'sentinel').write_text(str(shard))
    (Path(os.environ['AWF_EVIDENCE_DIR']) / 'roots.json').write_text(json.dumps(dict(cwd=str(Path.cwd()), prefix=sys.prefix, executable=sys.executable)))
    assert Path.cwd() != Path(os.environ['TEMP'])
    assert Path.cwd().is_relative_to(Path(os.environ['AWF_EVIDENCE_DIR']).parent)
selected = plan['shards'][str(shard)]
split, all_cases = {}, {}
for path, spec in plan['split'].items():
    names = sorted(spec['first_half']) + ['test_second']
    prefix = Path(path).stem + '.Case.'
    if shard in spec['shards']:
        split[path] = sorted(prefix+n for n in names if (n in spec['first_half']) == (shard == spec['shards'][0]))
        all_cases[path] = sorted(prefix+n for n in names)
checks = json.loads(COMPONENTS)
record = dict(scope=plan['scope']+'-shard', status='SHARD_PASS', suite_complete=False,
 release_qualified=False, shard=shard, shard_count=plan['shard_count'],
 source_manifest_sha256=plan['source_manifest_sha256'], selection_sha256=arg('--expected-selection-sha256'),
 selected_modules=selected, discovered_modules=selected, completed_modules=selected,
 component_phases={p:dict(count=1, results=[dict(status='PASS', checks={k:dict(status='PASS', result='PASS') for k in keys})]) for p,keys in checks.items()} if shard == 0 else {},
 checks=dict(integrity='PASS'), isolation='PASS', tests=dict(run=1, failures=0, errors=0, successful=True, skipped=[]),
 split_cases=split, split_all_cases=all_cases, zero_test_modules={})
if os.environ.get('AWF_POOL_BAD_SHARD') == str(shard):
    record['completed_modules'] = ['foreign']
with Path(arg('--report')).open('x', encoding='utf-8') as stream:
    stream.write(json.dumps(record, sort_keys=True))
'''.replace('COMPONENTS', repr(json.dumps(COMPONENT_CHECKS)))


class ConcurrentReleaseTests(unittest.TestCase):
    def setUp(self):
        # Inherit the user's permissions; retain evidence for inspection.
        self.work = Path(tempfile.gettempdir()) / ('awf271-fixture-' + uuid.uuid4().hex[:8])
        self.work.mkdir()
        self.source = self.work / 'source'
        files = {UPGRADE_MATRIX: 'import unittest\nclass Case(unittest.TestCase):\n' + ''.join(
            '    def '+n+'(self): pass\n' for n in sorted(planner.source.UPGRADE_MATRIX_FIRST_HALF) + ['test_second']),
            '.agentic/tests/test_adoption_status.py': 'import unittest\nclass Case(unittest.TestCase):\n    def test_ok(self): pass\n',
            '.agentic/scripts/self_test.py': CHILD}
        for name, body in files.items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding='utf-8', newline='\n')
        (self.source / 'MANIFEST.json').write_text(json.dumps(dict(format='awf-manifest-1', template_version=VERSION,
            files={p:hashlib.sha256((self.source/p).read_bytes()).hexdigest() for p in files})), encoding='utf-8')
        self.addCleanup(lambda: sys.modules.pop('test_upgrade_matrix', None))

    def run_mode(self, jobs, **kwargs):
        path = self.work / ('aggregate-' + uuid.uuid4().hex + '.json')
        prepare = release.prepare_child
        roots = {}
        def observed(*args):
            result = prepare(*args)
            roots[args[3]] = result[0]
            return result
        with mock.patch.object(release, 'prepare_child', side_effect=observed):
            result = release.run_self_test(self.source, path, timeout=60, jobs=jobs, **kwargs)
        self.child_roots = [roots[index] for index in sorted(roots)]
        return result, path

    def test_same_fixture_aggregate_bytes_except_child_wall_seconds(self):
        sequential, _ = self.run_mode(1)
        for jobs in (2, 3):
            with self.subTest(jobs=jobs):
                concurrent, path = self.run_mode(jobs)
                for record in (sequential, concurrent):
                    for shard in record['shard_reports']:
                        shard.pop('wall_seconds', None)
                self.assertEqual(planner.encode(sequential), planner.encode(concurrent))
                self.assertEqual(list(range(9)), [r['shard'] for r in concurrent['shard_reports']])
                self.assertEqual(9, len(list(path.with_name(path.name+'.shards').glob('shard-*.json'))))

    def test_sentinels_do_not_cross_temp_state_evidence_or_source_roots(self):
        result, path = self.run_mode(2, env={**os.environ, 'AWF_POOL_PROBE':'1'})
        self.assertEqual('PASS', result['status'])
        roots = self.child_roots
        self.assertEqual(9, len(roots))
        for index, root in enumerate(roots):
            for name in ('t', 'state', 'evidence'):
                self.assertEqual(str(index), (root / name / 'sentinel').read_text())
            self.assertTrue((root / 'source/.agentic/scripts/self_test.py').is_file())

    def test_each_child_probes_given_paths_and_rejects_sibling_leaks(self):
        import threading
        from release_shard_pool import prepare_child
        from agentic.safeio import run_bounded
        evidence = self.work / 'probe-evidence'
        evidence.mkdir()
        prepared = [prepare_child(self.source, self.source, evidence, index,
                    {**os.environ, 'COVERAGE_FILE': str(evidence/'shared.coverage'),
                     'PIP_CACHE_DIR': str(evidence/'shared-pip'),
                     'PYTHONPYCACHEPREFIX': str(evidence/'shared-pycache')},
                    threading.Event(), sys.executable) for index in range(3)]
        for mode in ('plant', 'probe'):
            for index, (_, _, target, environment, interpreter) in enumerate(prepared):
                done = run_bounded([str(interpreter), '-B', '-c', SIBLING_PROBE,
                    str(index), mode, tempfile.gettempdir()], cwd=target,
                    env=environment, timeout=30)
                self.assertEqual(0, done.returncode, done.stderr.decode())
        for index, (home, source, target, environment, _) in enumerate(prepared):
            for key in ('TEMP', 'TMP', 'TMPDIR', 'AWF_STATE_HOME', 'AWF_EVIDENCE_DIR',
                        'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
                        'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME',
                        'XDG_STATE_HOME', 'XDG_RUNTIME_DIR',
                        'XDG_CONFIG_DIRS', 'XDG_DATA_DIRS', 'CODEX_HOME', 'AWF_TEST_TMP',
                        'AWF_ARTIFACT_DIR', 'AWF_WORK_DIR', 'PIP_CACHE_DIR',
                        'PYTHONPYCACHEPREFIX'):
                root = Path(environment[key]).resolve()
                self.assertTrue(root.is_relative_to(home.resolve()), key)
                self.assertEqual(str(index), (root / 'sentinel').read_text())
            from release_shard_pool import WRITABLE_LOCATIONS
            writable = set(WRITABLE_LOCATIONS) | {'PYTHONPYCACHEPREFIX'}
            for key in writable:
                self.assertTrue(Path(environment[key]).is_relative_to(home), key)
                for other in prepared:
                    if other[0] != home:
                        self.assertNotEqual(environment[key], other[3][key], key)
            self.assertTrue(Path(environment['COVERAGE_FILE']).parent.is_dir())
            self.assertLessEqual(len(environment['TEMP']) - len(tempfile.gettempdir()), 17)
            self.assertEqual(str(index), (target / 'sentinel').read_text())
            for sibling, *_ in prepared:
                if sibling != home:
                    self.assertTrue(all(str(sibling) not in value for value in environment.values()))
            if os.name == 'nt':
                self.assertEqual(Path(environment['USERPROFILE']),
                    Path(environment['HOMEDRIVE'] + environment['HOMEPATH']))

    def test_probe_fails_when_a_given_path_or_variable_reaches_a_sibling(self):
        import threading
        from release_shard_pool import prepare_child
        from agentic.safeio import run_bounded
        prepared = [prepare_child(self.source, self.source, None, index, os.environ,
                    threading.Event(), sys.executable) for index in range(2)]
        for index, (_, _, target, environment, interpreter) in enumerate(prepared):
            done = run_bounded([str(interpreter), '-B', '-c', SIBLING_PROBE,
                str(index), 'plant', tempfile.gettempdir()], cwd=target,
                env=environment, timeout=30)
            self.assertEqual(0, done.returncode, done.stderr.decode())
        home, _, target, environment, interpreter = prepared[0]
        sibling = prepared[1][0]
        for route in ('argument', 'variable'):
            for path in (sibling, sibling / 't', sibling / 't/sentinel',
                         sibling / 'source/.agentic/scripts/self_test.py',
                         sibling / 'missing-leaf'):
                for given in (str(path), os.path.relpath(path, target)):
                    supplied = dict(environment)
                    arguments = []
                    if route == 'variable':
                        supplied['AWF_POOL_LEAK'] = given
                    else:
                        arguments.append(given)
                    done = run_bounded([str(interpreter), '-B', '-c', SIBLING_PROBE,
                        '0', 'probe', tempfile.gettempdir(), *arguments], cwd=target,
                        env=supplied, timeout=30)
                    self.assertNotEqual(0, done.returncode, (route, given))
                    self.assertIn(b'AssertionError', done.stderr)
        self.assertTrue(home.is_dir())

    def test_private_parent_is_random_exclusive_and_owner_only_at_creation(self):
        import stat
        from release_shard_pool import _private_parent
        first, second = _private_parent(), _private_parent()
        self.assertNotEqual(first, second)
        self.assertRegex(first.name, r'^[0-9a-f]{8}$')
        self.assertRegex(second.name, r'^[0-9a-f]{8}$')
        self.assertEqual(Path(tempfile.gettempdir()).resolve(), first.parent.resolve())
        self.assertFalse(first.is_symlink())
        self.assertEqual(first.parent, second.parent)
        with mock.patch('release_shard_pool.secrets.token_hex', return_value=first.name):
            with self.assertRaises(OSError):
                _private_parent()
        if os.name != 'nt':
            self.assertEqual(0o700, stat.S_IMODE(first.stat().st_mode))
        else:
            from agentic import safeio
            ctypes, wintypes = safeio.ctypes, safeio.wintypes
            needed = wintypes.DWORD()
            safeio.advapi.GetFileSecurityW(str(first), 4, None, 0, ctypes.byref(needed))
            self.assertGreater(needed.value, 0)
            raw = ctypes.create_string_buffer(needed.value)
            self.assertTrue(safeio.advapi.GetFileSecurityW(
                str(first), 4, raw, needed.value, ctypes.byref(needed)))
            convert = safeio.advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW
            convert.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                ctypes.POINTER(wintypes.LPWSTR), ctypes.c_void_p]
            convert.restype = wintypes.BOOL
            rendered = wintypes.LPWSTR()
            self.assertTrue(convert(raw, 1, 4, ctypes.byref(rendered), None))
            try:
                self.assertEqual('D:P(A;OICI;FA;;;OW)', rendered.value)
            finally:
                safeio.kernel.LocalFree(rendered)

    def test_invalid_report_fails_closed_and_cannot_reuse_evidence(self):
        path = self.work / 'failed.json'
        with self.assertRaises(release.ShardFailure):
            release.run_self_test(self.source, path, timeout=60, jobs=2,
                env={**os.environ, 'AWF_POOL_BAD_SHARD':'1'})
        failed = json.loads(path.read_bytes())
        self.assertEqual(('FAILED', False, False), (failed['status'], failed['suite_complete'], failed['release_qualified']))
        before = path.read_bytes()
        with self.assertRaises(FileExistsError):
            release.run_self_test(self.source, path, timeout=60, jobs=2)
        self.assertEqual(before, path.read_bytes())

    def test_failed_pool_retains_every_completed_child_report_and_log(self):
        import threading
        script = self.source / '.agentic/scripts/self_test.py'
        script.write_bytes(b"print('retained child output', flush=True)\n" + script.read_bytes())
        manifest_path = self.source / 'MANIFEST.json'
        manifest = json.loads(manifest_path.read_bytes())
        manifest['files']['.agentic/scripts/self_test.py'] = hashlib.sha256(script.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        for jobs in (2, 3):
            with self.subTest(jobs=jobs):
                path = self.work / f'retained-{jobs}.json'
                barrier = threading.Barrier(jobs)
                completed = {}
                lock = threading.Lock()
                run_child = release.run_child

                def observed(command, **options):
                    done = run_child(command, **options)
                    index = int(command[command.index('--shard') + 1])
                    report = Path(command[command.index('--report') + 1])
                    log = Path(options['log_path'])
                    with lock:
                        completed[index] = (report.read_bytes(), log.read_bytes())
                    # Complete both passing and failing children before validation.
                    if index < jobs:
                        barrier.wait(timeout=10)
                    return done

                with mock.patch.object(release, 'run_child', side_effect=observed):
                    with self.assertRaises(release.ShardFailure) as failure:
                        release.run_self_test(self.source, path, timeout=60, jobs=jobs,
                            env={**os.environ, 'AWF_POOL_BAD_SHARD': str(jobs - 1)})
                failed = json.loads(path.read_bytes())
                self.assertEqual('FAILED', failed['status'])
                self.assertEqual(jobs - 1, failed['failing_shard'])
                self.assertTrue(set(range(jobs)) <= set(completed))
                evidence = path.resolve().with_name(path.name + '.shards')
                for index, (report_bytes, log_bytes) in completed.items():
                    self.assertIn(b'retained child output', log_bytes)
                    self.assertEqual(report_bytes, (evidence / f'shard-{index}.json').read_bytes())
                    self.assertEqual(log_bytes, (evidence / f'shard-{index}.log').read_bytes())
                retained = failed['failing_shard_log']
                log = Path(retained['path'])
                self.assertEqual(evidence / f'shard-{jobs - 1}.log', log)
                self.assertTrue(log.is_file())
                self.assertEqual(hashlib.sha256(log.read_bytes()).hexdigest(), retained['sha256'])
                self.assertEqual(hashlib.sha256(completed[jobs - 1][1]).hexdigest(), retained['sha256'])
                self.assertEqual(retained, failure.exception.shard_log)

    def test_installed_children_have_private_projects_and_runtimes(self):
        import shutil
        import venv
        target = self.work / 'installed'
        shutil.copytree(self.source / '.agentic', target / '.agentic')
        paths = [p for p in planner.build_release_plan(self.source)['inventory'] if p.startswith('.agentic/tests/')]
        (target / '.agentic/installed-manifest.json').write_text(json.dumps(dict(immutable_files=dict.fromkeys(paths))), encoding='utf-8')
        venv.EnvBuilder(with_pip=False, symlinks=False).create(target / '.agentic/.venv')
        interpreter = target / ('.agentic/.venv/Scripts/python.exe' if os.name == 'nt' else '.agentic/.venv/bin/python')
        result, path = self.run_mode(2, installed_root=target, interpreter=interpreter,
                                     env={**os.environ, 'AWF_POOL_PROBE':'1'})
        self.assertEqual('PASS', result['status'])
        self.assertEqual('installed-suite', result['scope'])
        for root in self.child_roots:
            observed = json.loads((root/'evidence/roots.json').read_bytes())
            self.assertEqual((root/'project').resolve(), Path(observed['cwd']).resolve())
            self.assertEqual((root/'project/.agentic/.venv').resolve(), Path(observed['prefix']).resolve())
            self.assertTrue(Path(observed['executable']).resolve().is_relative_to((root/'project/.agentic/.venv').resolve()))
            self.assertFalse((target/'sentinel').exists())

    def test_component_pool_keeps_review_pins_and_never_qualifies(self):
        from types import SimpleNamespace
        from release_shard_pool import component_pool
        report = self.work / 'component.json'
        args = SimpleNamespace(report=report, self_test_jobs=2, expected_manifest_sha256='a'*64,
                               reviews=self.work/'review.json', expected_reviews_sha256='b'*64,
                               review_required_paths=None, expected_review_required_paths_sha256=None)
        with mock.patch.object(release, 'run_self_test', return_value={'status':'PASS'}) as run:
            self.assertEqual(0, component_pool(self.source, args))
        self.assertTrue(run.call_args.kwargs['component_only'])
        self.assertEqual(['--expected-manifest-sha256', 'a'*64, '--reviews', str(args.reviews),
                          '--expected-reviews-sha256', 'b'*64], run.call_args.kwargs['review_args'])
        args.expected_manifest_sha256 = None
        args.reviews = None
        args.expected_reviews_sha256 = None
        self.assertEqual(1, component_pool(self.source, args))
        failed = json.loads(report.read_bytes())
        self.assertEqual(('FAILED', False), (failed['status'], failed['release_qualified']))
        self.assertEqual([], failed['shard_reports'])

    def test_private_git_metadata_and_index_cannot_use_an_inherited_index(self):
        import threading
        from release_shard_pool import prepare_child
        from agentic.safeio import run_bounded
        evidence = self.work / 'git-evidence'
        evidence.mkdir()
        external_index = self.work / 'must-not-exist.index'
        _, source, target, environment, _ = prepare_child(ROOT, ROOT, evidence, 0,
            {**os.environ, 'GIT_INDEX_FILE': str(external_index)}, threading.Event(), sys.executable)
        self.assertFalse(external_index.exists())
        self.assertNotIn('GIT_INDEX_FILE', environment)
        self.assertEqual(source, target)
        done = run_bounded(['git', '-C', str(source), 'rev-parse', '--absolute-git-dir'],
                           cwd=source, env=environment, timeout=60)
        self.assertEqual(0, done.returncode)
        self.assertEqual((source/'.git').resolve(), Path(done.stdout.decode().strip()).resolve())
        self.assertTrue((source/'.git/index').is_file())
        self.assertFalse((source/'.git/objects/info/alternates').exists())
        objects = [p for p in (source/'.git/objects').rglob('*') if p.is_file()]
        self.assertTrue(objects)
        self.assertTrue(all(p.stat().st_nlink == 1 for p in objects))
        self.assertEqual((ROOT/'.agentic/scripts/self_test.py').read_bytes(),
                         (source/'.agentic/scripts/self_test.py').read_bytes())

    def test_invalid_bounds_and_uncancellable_runner_refused(self):
        for jobs in (0, 4, True, 1.5):
            with self.subTest(jobs=jobs), self.assertRaises(ValueError):
                self.run_mode(jobs)
        with self.assertRaises(ValueError):
            self.run_mode(2, runner=mock.Mock())


if __name__ == '__main__':
    unittest.main()
