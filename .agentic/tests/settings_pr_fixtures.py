"""Scoped local Git facts and sealed baseline setup for synthetic host fixtures."""
from dataclasses import replace
from pathlib import Path
import shutil
import subprocess

from agentic.canonical import canonical
from agentic.child_process import isolated_git_env


def publish_fixture_settings(case, root, governance, value, *, preserve_checkout=False):
    root = Path(root)
    if case is not None:
        baseline_fixture(case, root.parent)
    root.mkdir(parents=True, exist_ok=True)
    def git(*args, check=True):
        return subprocess.run([shutil.which('git'), '-C', str(root), *args],
            env=isolated_git_env(), check=check, capture_output=True)
    if not (root / '.git').exists():
        git('init', '-q', '-b', governance['github']['base_branch'])
    prior = git('rev-parse', '--verify', 'HEAD', check=False)
    prior_head = prior.stdout.strip().decode() if prior.returncode == 0 else None
    from agentic.operating import _json
    (root / 'OPERATING_CONFIG.yaml').write_bytes(_json(value))
    (root / '.agentic').mkdir(exist_ok=True)
    (root / '.agentic/PROJECT_CONFIG.yaml').write_bytes(_json(governance))
    git('add', 'OPERATING_CONFIG.yaml', '.agentic/PROJECT_CONFIG.yaml')
    git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
        '-c', 'commit.gpgsign=false', 'commit', '-qm', 'Fixture operating settings', '--allow-empty')
    git('update-ref', 'refs/remotes/origin/' + governance['github']['base_branch'], 'HEAD')
    git('symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/' + governance['github']['base_branch'])
    if prior_head:
        # A fetched policy merge need not move the controller checkout's HEAD.
        git('update-ref', 'HEAD', prior_head)


def accepted_fixture_snapshot(case, root, value, governance):
    from agentic.operating import validate_operating
    publish_fixture_settings(case, root, governance, value)
    return replace(validate_operating(value, governance),
        _provenance_json=canonical({'path': str(Path(root) / 'OPERATING_CONFIG.yaml')}))


def fixture_repository(root):
    """Observe the real disposable repository tuple, independent of source index."""
    from test_continuous_controller import REPOSITORY
    root = Path(root)
    def git(*args):
        return subprocess.run([shutil.which('git'), '-C', str(root), *args],
            env=isolated_git_env(), check=True, capture_output=True).stdout.decode().strip()
    return dict(REPOSITORY, repository_root=root, repository_head_sha=git('rev-parse', 'HEAD'),
                repository_tree_sha=git('rev-parse', 'HEAD^{tree}'))


def fixture_reservations(root, request):
    """Observe actual disposable worktree changes, retaining reservation validation."""
    from agentic.canonical import fingerprint
    root = Path(root)
    def git(*args):
        return subprocess.run([shutil.which('git'), '-C', str(root), *args],
            env=isolated_git_env(), check=True, capture_output=True).stdout.decode().split('\0')
    paths = sorted(set(p for p in [*git('diff', '--name-only', '-z', 'HEAD', '--'),
        *git('ls-files', '--others', '--exclude-standard', '-z')] if p))
    sources = []
    if paths:
        value = dict(schema_version=1, kind='worktree_diff', source='git',
            repository_id=request['repository_id'], head_sha=request['head_sha'],
            tree_sha=request['tree_sha'], observed_at=request['observed_at'],
            authenticated=True, complete=True, paths=paths,
            artifact_id=fingerprint('fixture-worktree-paths', paths))
        value['evidence_sha256'] = fingerprint('controller-reservation-source', value)
        sources.append(value)
    envelope = dict(schema_version=1, source='host_observation', repository_id=request['repository_id'],
        head_sha=request['head_sha'], tree_sha=request['tree_sha'], inventory_sha256=request['inventory_sha256'],
        observed_at=request['observed_at'], authenticated=True, complete=True, sources=sources)
    envelope['observation_sha256'] = fingerprint('controller-reservation-observation', envelope)
    return envelope


from copy import deepcopy
from unittest.mock import patch
from agentic import baseline_review as baseline
from agentic.canonical import load, sha256

COMMIT, TREE = 'b' * 40, 'c' * 40
CREATED = '2000-01-01T00:00:00Z'


def baseline_fixture(case, directory, *, driver=None):
    """Give legacy fake repositories sealed waivers and an independent fixture owner."""
    directory = Path(directory).resolve()
    registry = getattr(case, '_baseline_fixture_registry', None)
    if registry is None:
        registry = case._baseline_fixture_registry = {'directories': [], 'evidence': {}, 'roots': {}, 'records': {}}
        initialize = baseline.BaselineGate.__init__
        accepted, inventory, git = baseline.accepted_context, baseline.inventory, baseline._git

        def context(root):
            value = registry['roots'].get(Path(root).resolve())
            return deepcopy(value) if value is not None else accepted(root)

        def files(root, commit):
            return [] if Path(root).resolve() in registry['roots'] else inventory(root, commit)

        def read(root, *args, **options):
            if Path(root).resolve() not in registry['roots']:
                return git(root, *args, **options)
            if args[0] == 'merge-base':
                return b''
            if args[0] == 'rev-parse':
                return TREE.encode()
            raise AssertionError('Unexpected baseline fixture Git read: ' + repr(args))

        def initialize_fixture(gate, root, evidence_path, **options):
            initialize(gate, root, evidence_path, **options)
            if not getattr(case, 'baseline_fixture_enabled', True):
                return
            path = gate.evidence_path.resolve()
            if not any(path.is_relative_to(folder) for folder in registry['directories']):
                return
            first_record = path not in registry['evidence']
            if first_record:
                if path.exists():
                    return
                config = load(Path(__file__).resolve().parents[2] / '.agentic/examples/PROJECT_CONFIG.yaml')
                registry['evidence'][path] = {'config': config,
                    'default_ref': 'refs/remotes/origin/main', 'default_commit': COMMIT}
            registry['roots'][gate.root] = registry['evidence'][path]
            if first_record:
                record = baseline.make_record(gate.root, COMMIT,
                    kind='baseline-waiver', now=CREATED,
                    reason='Synthetic owner fixture waives baseline review for this unrelated development test')
                source = {'actor_id': 1001, 'source_id': 'fixture-baseline-' + record['record_sha256'],
                    'created_at': CREATED, 'updated_at': CREATED, 'raw_body': baseline.owner_text(record)}
                registry['records'][path] = {'record': deepcopy(record), 'owner_source': deepcopy(source)}
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(canonical(registry['records'][path]))

            def verify_owner(source, expected):
                authenticated = registry['records'][path]
                record, owner = authenticated['record'], authenticated['owner_source']
                config = registry['evidence'][path]['config']
                binding = {'actor_id': owner['actor_id'], 'record_sha256': record['record_sha256'],
                    'commit': record['commit'], 'repository': baseline.identity(config),
                    'configuration_sha256': sha256(canonical(config)),
                    'raw_body_sha256': sha256(owner['raw_body'].encode('utf-8'))}
                if source != owner or any(expected.get(key) != value for key, value in binding.items()):
                    return {}
                return {'status': 'VERIFIED', **deepcopy(expected), 'source_id': owner['source_id'],
                        'observed_at': expected['now'], 'immutable': True}
            gate.verify_owner_source = verify_owner

        for name, replacement in (('accepted_context', context), ('inventory', files),
                                  ('_git', read)):
            case.enterContext(patch.object(baseline, name, replacement))
        case.enterContext(patch.object(baseline.BaselineGate, '__init__', initialize_fixture))
    if directory not in registry['directories']:
        registry['directories'].append(directory)
    if driver is not None:
        driver.root = getattr(driver, 'root', None) or directory / 'baseline-project'
        driver.baseline_gate = baseline.BaselineGate(driver.root, directory / 'baseline.json')


def real_runtime_baseline(runtime, evidence_path, config):
    """A real code-free Git project for tests that launch a separate interpreter."""
    import json
    import shutil
    import subprocess
    from agentic.child_process import isolated_git_env
    from agentic.canonical import now_text, sha256
    from agentic import VERSION
    from agentic.installer import managed, CONFIG, PROVENANCE, CODEOWNERS, ROUTING
    runtime, evidence_path = Path(runtime), Path(evidence_path)
    source = Path(__file__).resolve().parents[2]
    (runtime / '.agentic/PROJECT_CONFIG.yaml').write_bytes(canonical(config))
    (runtime / '.agentic/routing.yaml').write_bytes((source / '.agentic/defaults/routing.yaml').read_bytes())
    manifest = load(runtime / 'MANIFEST.json')
    for relative in ('.agentic/PROJECT_CONFIG.yaml', '.agentic/routing.yaml'):
        manifest['files'][relative] = sha256((runtime / relative).read_bytes())
    raw = json.dumps(manifest).encode('utf-8')
    (runtime / 'MANIFEST.json').write_bytes(raw)
    install_id = '00000000-0000-0000-0000-000000000326'
    receipt = {'template_version': VERSION, 'source_manifest_sha256': sha256(raw),
        'source_manifest_json': raw.decode('utf-8'), 'install_id': install_id,
        'immutable_files': {path: digest for path, digest in manifest['files'].items()
            if managed(path) and path not in {CONFIG, PROVENANCE, CODEOWNERS}},
        'mutable_paths': [CONFIG, ROUTING], 'initial_config_sha256': sha256(canonical(config))}
    def git(*args):
        return subprocess.run([shutil.which('git'), '-C', str(runtime), *args],
            check=True, capture_output=True, env=isolated_git_env()).stdout.strip().decode('ascii')
    github = config['github']
    git('init', '-q', '-b', github['base_branch'])
    git('remote', 'add', 'origin', github['host'] + '/' + github['repository'] + '.git')
    git('-c', 'core.autocrlf=false', 'add', '.agentic', 'MANIFEST.json')
    # Retain exact AWF membership as a pinned fixture receipt only. The working
    # runtime must keep exercising source-release integrity, not installed-mode
    # integrity; no working installed receipt or source file is substituted.
    blob = subprocess.run([shutil.which('git'), '-C', str(runtime), 'hash-object', '-w', '--stdin'],
        input=canonical(receipt), check=True, capture_output=True, env=isolated_git_env()).stdout.strip().decode('ascii')
    git('update-index', '--add', '--cacheinfo', '100644,' + blob + ',.agentic/installed-manifest.json')
    git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
        '-c', 'commit.gpgsign=false', 'commit', '-qm', 'Fixture governance runtime')
    ref = 'refs/remotes/origin/' + github['base_branch']
    commit = git('rev-parse', 'HEAD')
    git('update-ref', ref, commit)
    git('symbolic-ref', 'refs/remotes/origin/HEAD', ref)
    record = baseline.make_record(runtime, commit, kind='no-baseline-required', now=now_text())
    evidence_path.write_bytes(canonical({'record': record, 'owner_source': None}))
    return raw


def baseline_adapter_fixture(source, directory):
    """Carry explicit baseline setup into a disposable CLI adapter process."""
    tests = Path(__file__).resolve().parent
    setup = ('import sys as _awf326_sys\n'
        'from pathlib import Path as _awf326_Path\n'
        'from unittest import TestCase as _awf326_TestCase\n'
        '_awf326_sys.path.insert(0, ' + repr(str(tests)) + ')\n'
        'from settings_pr_fixtures import baseline_fixture as _awf326_baseline_fixture\n'
        '_awf326_case = _awf326_TestCase()\n'
        '_awf326_baseline_fixture(_awf326_case, _awf326_Path(' + repr(str(directory)) + '))\n')
    return setup + source
