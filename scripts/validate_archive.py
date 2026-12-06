"""Independent fresh-extraction/CLI/installation smoke validation of a built ZIP."""
from pathlib import Path
from datetime import datetime, timezone
import hashlib
import argparse
import json
import os
import stat
import shutil
import subprocess
import sys
import uuid
import zipfile

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.agentic/lib'))
from agentic import VERSION, ValidationError
from agentic.child_process import child_env, isolated_git_env
from agentic.canonical import loads
from agentic.installer import SOURCE_CONFIG_PATHS, SOURCE_CONFIG_PREFIX, verify_release
from agentic.safeio import Tree
from agentic.runtime_commands import installed_paths
from release_review import add_review_arguments, review_arguments, review_source
from release_modes import FORMAT as RAW_MODES_FORMAT, REGULAR_MODES
from release_self_test import (run_self_test, ShardFailure, reconcile_installed_acceptance,
                               require_reconciled_qualification)
RELEASE_LINE = VERSION.removesuffix('.0')
PREFIX = f'agentic-workflow-template-v{RELEASE_LINE}/'


class ValidationStageFailure(RuntimeError):
    """A stage failed after its partial evidence was retained."""

    def __init__(self, report):
        super().__init__(report['error'])
        self.report = report


def self_test_timeout(value):
    try:
        seconds = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError('Self-test timeout must be an integer from 60 through 3600 seconds') from exc
    if not 60 <= seconds <= 3600:
        raise argparse.ArgumentTypeError('Self-test timeout must be an integer from 60 through 3600 seconds')
    return seconds


def write_report(output, report):
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name('.'+output.name+'.'+uuid.uuid4().hex+'.tmp')
    with temporary.open('xb') as stream:
        stream.write((json.dumps(report,indent=2)+'\n').encode('utf-8'))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, output)


def checked_scratch_root():
    """Return the literal scratch path only when it cannot redirect writes."""
    scratch = ROOT / '.tmp-tests'
    if scratch.exists() or scratch.is_symlink():
        metadata = os.lstat(scratch)
        reparse = getattr(metadata, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
        junction = getattr(scratch, 'is_junction', lambda: False)()
        if stat.S_ISLNK(metadata.st_mode) or reparse or junction or scratch.resolve() != scratch:
            raise ValueError('Refusing linked or reparse-point .tmp-tests scratch directory')
    return scratch


def seed_source_configuration(source):
    """Supply generator fixtures from exact pinned logical ZIP members only."""
    source = Path(source)
    prefix = source / SOURCE_CONFIG_PREFIX.rstrip('/')
    for directory in (source, prefix.parent.parent, prefix.parent):
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
                or directory.resolve(strict=True) != directory):
            raise ValueError('Source configuration fixture needs canonical owned directories')
    try:
        prefix.lstat()
    except FileNotFoundError:
        pass
    else:
        raise ValueError('Closed source already contains the excluded configuration fixture prefix')
    manifest = loads((source / 'MANIFEST.json').read_text(encoding='utf-8'))
    pending = []
    for logical in sorted(SOURCE_CONFIG_PATHS):
        raw = (source / logical).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if manifest.get('files', {}).get(logical) != digest:
            raise ValueError('Source configuration fixture differs from its approved logical member: ' + logical)
        pending.append((logical, raw, digest))
    prefix.mkdir()
    records = []
    for logical, raw, digest in pending:
        target = prefix / Path(logical).name
        with target.open('xb') as stream:
            stream.write(raw)
        records.append({'logical_member': logical, 'fixture': target.relative_to(source).as_posix(),
                        'sha256': digest})
    return records



def example_configuration_fixture(source, destination):
    """Pair the legacy example policy and OP in an owned verified source copy."""
    source, destination = Path(source), Path(destination)
    with Tree(source) as tree:
        _, content = verify_release(tree, allow_source_checkout=True)
        content.update({name: tree.read(name) for name in ('MANIFEST.json', 'MANIFEST.md')})
    destination.mkdir()
    with Tree(destination, mutation_authority='transaction') as tree:
        for name, raw in content.items():
            tree.write(name, raw)
    seed_source_configuration(destination)
    with Tree(destination, mutation_authority='transaction') as tree:
        tree.write('OPERATING_CONFIG.yaml', content['.agentic/examples/OPERATING_CONFIG.yaml'])
    return destination / '.agentic/examples/PROJECT_CONFIG.yaml'


def archive_rebuild_metadata(archive):
    """Recover canonical rebuild inputs from the independently pinned ZIP."""
    if archive.comment:
        raise ValueError('Source ZIP must have an empty archive comment')
    modes, timestamps = {}, set()
    for entry in archive.infolist():
        if not entry.filename.startswith(PREFIX) or entry.is_dir():
            raise ValueError('Source ZIP rebuild metadata needs regular release members')
        mode = format(entry.external_attr >> 16, '06o')
        if (entry.create_system != 3 or mode not in REGULAR_MODES
                or entry.external_attr != (int(mode, 8) << 16)):
            raise ValueError('Source ZIP member lacks a canonical regular raw Git mode: ' + entry.filename)
        if entry.compress_type != zipfile.ZIP_STORED or entry.extra or entry.comment:
            raise ValueError('Source ZIP member has noncanonical compression or metadata: ' + entry.filename)
        relative = entry.filename[len(PREFIX):]
        if relative in modes:
            raise ValueError('Duplicate source ZIP rebuild member: ' + relative)
        modes[relative] = mode
        timestamps.add(entry.date_time)
    if not modes or len(timestamps) != 1:
        raise ValueError('Source ZIP members must share one canonical UTC DOS timestamp')
    timestamp = next(iter(timestamps))
    # DOS timestamps have two-second precision. Use the approved archive value,
    # never host timezone, filesystem timestamps or an invented epoch/mode.
    epoch = int(datetime(*timestamp, tzinfo=timezone.utc).timestamp())
    return {'format': RAW_MODES_FORMAT, 'files': modes}, epoch


def preflight(archive_path, approved_digest, workdir, report_path):
    """Validate paths, pin and complete inventory before creating any outputs."""
    archive_path = Path(archive_path).resolve(strict=True)
    scratch = checked_scratch_root()
    report_path = Path(report_path).resolve()
    workdir = Path(workdir or report_path.parent).resolve()
    work_in_release = workdir.is_relative_to(ROOT) and not workdir.is_relative_to(scratch)
    report_in_release = report_path.is_relative_to(ROOT) and not report_path.is_relative_to(scratch)
    if work_in_release or report_in_release:
        raise ValueError('Validation work directory and report must be outside the source release tree')
    if report_path == archive_path:
        raise ValueError('Validation report must not overwrite the approved archive')
    if report_path.exists() and report_path.is_dir():
        raise ValueError('Validation report must be a file path')
    if report_path.exists():
        raise ValueError('Validation requires a new report path; preserve the prior attempt evidence')
    if workdir.exists() and not workdir.is_dir():
        raise ValueError('Validation work directory must be a directory')
    if hashlib.sha256(archive_path.read_bytes()).hexdigest() != approved_digest:
        raise ValueError('Archive differs from the independently approved ZIP digest')
    with zipfile.ZipFile(archive_path) as archive:
        entries = archive.infolist()
        names = [entry.filename for entry in entries]
        if not names or len(set(name.casefold() for name in names)) != len(names):
            raise ValueError('Empty or duplicate ZIP inventory')
        for entry in entries:
            name = entry.filename
            parts = name.split('/')
            if (entry.orig_filename != name or not name.startswith(PREFIX) or entry.is_dir() or
                    any(part in {'', '.', '..'} for part in parts) or
                    any(char in name for char in (chr(92), ':'))):
                raise ValueError('Unsafe ZIP inventory')
        if PREFIX + 'MANIFEST.json' not in names:
            raise ValueError('ZIP inventory lacks source manifest')
        archive_rebuild_metadata(archive)
        if archive.testzip() is not None:
            raise ValueError('ZIP CRC failed')
    return archive_path, workdir, report_path


def initialize_unborn_fixture(root, environment):
    """Prepare this owned installed fixture, never infer Git from an ancestor."""
    root = Path(root)
    marker = root / '.git'
    try:
        marker.lstat()
    except FileNotFoundError:
        pass
    else:
        raise ValueError('Installed acceptance fixture already has Git metadata')
    executable = shutil.which('git')
    if executable is None:
        raise ValueError('Git is required for the installed acceptance fixture')
    commands = [(['init', '-q', '-b', 'trunk'], 0),
                (['symbolic-ref', '-q', 'HEAD'], 0),
                (['rev-parse', '--verify', '--quiet', 'HEAD'], 1),
                (['show-ref', '--verify', '--quiet', 'refs/heads/trunk'], 1),
                (['status', '--porcelain=v1', '--untracked-files=all'], 0)]
    results = []
    for arguments, expected in commands:
        done = subprocess.run([executable, '--no-replace-objects', '-C', str(root), *arguments],
                              env=child_env(isolated_git_env(environment)), capture_output=True, timeout=180)
        if done.returncode != expected:
            raise RuntimeError('Installed acceptance fixture does not have a verified unborn HEAD')
        results.append(done)
    info = marker.lstat()
    if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
            or results[1].stdout.strip() != b'refs/heads/trunk'):
        raise RuntimeError('Installed acceptance fixture Git identity is invalid')


def quarantine_source_auxiliary(source, run, relative):
    """Retain known test/generator output outside the exact closed source tree."""
    destinations = {'.tmp-tests': 'retained-source-self-test-diagnostics',
                    SOURCE_CONFIG_PREFIX.rstrip('/'): 'retained-source-generator-templates'}
    if relative not in destinations:
        raise ValueError('Only recognized source diagnostic/fixture paths may be retained')
    source, run = Path(source), Path(run)
    candidate, retained = source / relative, run / destinations[relative]
    if source.parent != run or not candidate.is_relative_to(source) or retained.parent != run:
        raise ValueError('Source diagnostic move must stay inside its owned validation run')
    try:
        original = candidate.lstat()
    except FileNotFoundError:
        return None
    directories = [run, source, *reversed(candidate.parents[:len(candidate.relative_to(source).parts) - 1]), candidate]
    for directory in directories:
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
                or directory.resolve(strict=True) != directory):
            raise ValueError('Refusing linked, reparse-point or noncanonical source diagnostic directory')
    try:
        retained.lstat()
    except FileNotFoundError:
        pass
    else:
        raise ValueError('Retained source diagnostic destination already exists')
    # Both literal absolute targets have been checked under the fresh owned RUN.
    # Rename preserves the entire diagnostic tree without following its children.
    os.rename(candidate, retained)
    current = retained.lstat()
    if ((current.st_dev, current.st_ino) != (original.st_dev, original.st_ino)
            or retained.resolve(strict=True) != retained):
        raise ValueError('Retained source diagnostic identity changed during the move')
    return retained


def expected_post_install_commands(destination):
    root, interpreter, entry_point = installed_paths(destination)
    return [[str(interpreter), '-B', '-I', str(entry_point), '--root', str(root), action]
            for action in ('verify-installation', 'validate-config')]


def installed_stage_python(destination):
    """Select only the target installation's canonical interpreter."""
    return installed_paths(destination)[1]


def evaluation_command(workflow, bundle, config, assignment_state, now):
    """Build an evaluator invocation with its mandatory persisted assignment."""
    return [workflow, 'evaluate', bundle, '--config', config,
            '--assignment-state', assignment_state, '--now', now]


def write_evaluation_assignment_state(source, destination, now):
    """Create the local provisional Tier 2 assignment used by archive evaluation."""
    from agentic.intake_assignment import assign_intake

    config = json.loads((source / '.agentic/examples/PROJECT_CONFIG.yaml').read_text(encoding='utf-8'))
    bundle = json.loads((source / '.agentic/examples/evidence-bundle.json').read_text(encoding='utf-8'))
    config['jira'] = dict(config['jira'])
    config['jira']['enabled'] = False
    state = {}
    assign_intake(
        config,
        {'key': bundle['contract']['ticket'], 'summary': 'Moderate archive validation fixture',
         'description': '', 'write_paths': ['src/archive_validation.py'], 'risk_flags': []},
        state,
        None,
        now=now,
        controller_actor_id=config['jira']['controller_actor_id'],
        source='archive-validation',
    )
    destination.write_text(json.dumps(state, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def assert_bootstrap_checks(report, destination, manifest, *, configured):
    """Inspect evidence from both real installed CLI invocations, not copy status."""
    assert report['status'] == ('CONFIGURED' if configured else 'INSTALLED_UNCONFIGURED')
    assert report['installed'] is True and report['active'] is False
    observed = report['post_install_checks']
    assert len(observed) == 2
    expected = expected_post_install_commands(destination)
    for item, command in zip(observed, expected):
        assert item['command'] == command
        assert item.get('execution_status') != 'NOT_RUN'
        assert isinstance(item['output'], dict)
    integrity, configuration = observed
    assert integrity['exit_code'] == 0 and integrity['diagnostic'] is None
    assert integrity['output']['integrity_valid'] is True
    assert integrity['output']['source_manifest_sha256'] == manifest
    actual = configuration['output']
    assert configuration['exit_code'] == (0 if configured else 2)
    assert actual['status'] == ('ACCEPTED' if configured else 'REJECTED')
    assert report['configuration']['observation_source'] == 'installed validate-config subprocess'
    assert report['configuration']['unresolved'] == actual['unresolved']
    assert actual['operating']['status'] == 'ACCEPTED'
    assert len(actual['operating']['hash']) == 64
    assert actual['operating']['hash'] == report['operating']['hash']
    if configured:
        assert configuration['diagnostic'] is None and actual['unresolved'] == []
        assert len(actual['policy_sha256']) == 64
        assert actual['policy_sha256'] == report['pre_install_configuration']['policy_sha256']
    else:
        assert actual['policy_sha256'] is None and actual['unresolved']
        assert all(item['path'].startswith('$.') and item['reason'] and item['flag'] for item in actual['unresolved'])


def validate(argv=None):
    parser = argparse.ArgumentParser(description="Validate an approved source ZIP through extraction, tests, installation, upgrade and deterministic rebuilding. Runs trusted package code; retain the work directory as evidence.")
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--expected-zip-sha256', required=True)
    parser.add_argument('--report', type=Path, required=True, help='New report file path; existing attempt reports are preserved')
    parser.add_argument('--workdir', type=Path)
    parser.add_argument('--runtime-wheelhouse', type=Path,
                        help='Verified offline wheel directory required by installed-runtime acceptance stages')
    add_review_arguments(parser)
    parser.add_argument('--self-test-timeout-seconds', type=self_test_timeout, default=600,
                        help='Deadline for each sequential source/installed self-test shard: 60..3600 seconds (default: 600). Other acceptance-stage deadlines remain unchanged; timed-out runs retain a FAILED partial report and fixture directory.')
    from release_shard_pool import shard_jobs
    parser.add_argument('--self-test-jobs', type=shard_jobs, default=1,
                        help='Optional isolated release shard pool: 1 (sequential), 2 or 3')
    args = parser.parse_args(argv)
    args.reviews = args.reviews.resolve()
    if args.review_required_paths is not None:
        args.review_required_paths = args.review_required_paths.resolve()
    try:
        ARCHIVE, WORK, OUTPUT = preflight(args.archive, args.expected_zip_sha256, args.workdir, args.report)
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError) as exc:
        parser.error(str(exc))
    WORK.mkdir(parents=True, exist_ok=True)
    RUN = WORK / ('extraction-' + uuid.uuid4().hex)
    RUN.mkdir()
    with zipfile.ZipFile(ARCHIVE) as archive:
        rebuild_modes, rebuild_epoch = archive_rebuild_metadata(archive)
        for entry in archive.infolist():
            target = RUN.joinpath(*entry.filename.split('/'))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(entry))
            if os.name != 'nt':
                target.chmod(int(rebuild_modes['files'][entry.filename[len(PREFIX):]], 8) & 0o777)
    rebuild_mode_manifest = RUN / 'rebuild-git-modes.json'
    with rebuild_mode_manifest.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(rebuild_modes, stream, indent=2, sort_keys=True)
        stream.write('\n')
    SOURCE = RUN / PREFIX.rstrip('/')
    MANIFEST = hashlib.sha256((SOURCE / 'MANIFEST.json').read_bytes()).hexdigest()
    env = dict(os.environ)
    env.pop('PYTHONPATH', None)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    env['SOURCE_DATE_EPOCH'] = str(rebuild_epoch)
    checks = [{'check': 'Rebuild modes and UTC timestamp come from the approved ZIP metadata',
               'status': 'PASS', 'source_date_epoch': rebuild_epoch,
               'raw_mode_manifest_sha256': hashlib.sha256(rebuild_mode_manifest.read_bytes()).hexdigest()}]
    seeds = seed_source_configuration(SOURCE)
    checks.append({'check': 'Generator fixtures copy exact approved ZIP configuration bytes',
                   'status': 'PASS', 'configuration_fixture_mapping': seeds})
    try:
        current_review = review_source(SOURCE, MANIFEST, args.reviews, args.expected_reviews_sha256,
                                      args.review_required_paths, args.expected_review_required_paths_sha256)
    except (ValidationError, OSError, ValueError, TypeError, RecursionError) as error:
        parser.error(str(error))
    checks.append({'check':'Current independent review covers verified source bytes','status':'PASS'})
    if args.runtime_wheelhouse is None:
        parser.error('--runtime-wheelhouse is required for complete installed-runtime acceptance')
    try:
        runtime_wheelhouse = args.runtime_wheelhouse.resolve(strict=True)
        if not runtime_wheelhouse.is_dir():
            raise ValueError('Offline runtime wheelhouse is not a directory')
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    review_cli = review_arguments(args)

    def command(args, cwd=SOURCE, code=0, name=None, timeout=180, error_output=False,
                python_executable=None, isolated=False):
        label = name or ' '.join(map(str,args))
        try:
            runtime = str(python_executable or sys.executable)
            done = subprocess.run([runtime, '-B', *(['-I'] if isolated else []),
                                   *map(str,args)], cwd=cwd,
                                  env=child_env(env), capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            def decoded(value):
                return value.decode('utf-8', errors='replace') if isinstance(value, bytes) else value or ''
            log = RUN / 'failure.log'
            log_error = None
            try:
                log.write_text(decoded(exc.stdout)+'\n'+decoded(exc.stderr),encoding='utf-8')
            except OSError as error:
                log_error = type(error).__name__
            error = f'{label}: timed out after {timeout} seconds; acceptance is incomplete'
            partial = {'template_version':VERSION, 'status':'FAILED', 'validation_complete':False,
                       'archive':ARCHIVE.name, 'archive_sha256':args_archive_pin,
                       'manifest_sha256':MANIFEST, 'checks':checks + [{'check':label, 'status':'FAILED', 'reason':'TIMEOUT'}],
                       'stage':label, 'error':error, 'failure_kind':'TIMEOUT', 'timeout_seconds':timeout,
                       'self_test_timeout_seconds':selected_self_test_timeout, 'run_directory':str(RUN),
                       'partial_log':str(log) if log_error is None else None, 'log_write_error':log_error,
                       'report':str(OUTPUT), 'report_written':True,
                       'next_action':'Inspect the retained stage log and fixtures, resolve the timeout, then rerun complete acceptance against the same approved archive.'}
            try:
                write_report(OUTPUT, partial)
            except OSError as error:
                partial.update(report_written=False, report_write_error=type(error).__name__)
            raise ValidationStageFailure(partial) from None
        # Decode synchronously: Windows text-mode reader threads can otherwise lose
        # Unicode output while the child still exits zero and appears to pass.
        stdout, stderr = done.stdout.decode('utf-8'), done.stderr.decode('utf-8')
        if done.returncode != code:
            (RUN / 'failure.log').write_text(stdout+'\n'+stderr,encoding='utf-8')
            raise RuntimeError(f'{label}: expected {code}, got {done.returncode}. See {RUN / "failure.log"}')
        checks.append({'check':label,'status':'PASS','exit_code':done.returncode})
        print(label + ': PASS',flush=True)
        return stderr if error_output and not stdout.strip() else stdout

    def installed_command(args, *, cwd, **kwargs):
        """Run an installed stage only through that target's canonical runtime."""
        interpreter = installed_stage_python(cwd)
        if not interpreter.is_file():
            raise RuntimeError('Canonical installed runtime is unavailable for ' + str(cwd))
        return command(args, cwd=cwd, python_executable=interpreter,
                       isolated=True, **kwargs)

    selected_self_test_timeout = args.self_test_timeout_seconds
    args_archive_pin = args.expected_zip_sha256
    def sequential_self_test(path, label, **kwargs):
        try:
            result = run_self_test(SOURCE, path, timeout=selected_self_test_timeout, env=env,
                                   **({'jobs': args.self_test_jobs} if args.self_test_jobs != 1 else {}), **kwargs)
        except (ShardFailure, subprocess.TimeoutExpired) as exc:
            timeout = isinstance(exc, subprocess.TimeoutExpired) or isinstance(exc.__cause__, subprocess.TimeoutExpired)
            cause = exc.__cause__ or exc
            def encoded(value):
                return value if isinstance(value, bytes) else (value or '').encode('utf-8')
            log = RUN / 'failure.log'
            log_error = None
            try:
                output = encoded(getattr(cause, 'stdout', None))
                stderr = encoded(getattr(cause, 'stderr', None))
                with log.open('xb') as stream:
                    stream.write(output + (b'\n' + stderr if stderr else b''))
            except OSError as error:
                log_error = type(error).__name__
            partial = {'template_version':VERSION, 'status':'FAILED', 'validation_complete':False,
                       'archive':ARCHIVE.name, 'archive_sha256':args_archive_pin, 'manifest_sha256':MANIFEST,
                       'checks':checks + [{'check':label, 'status':'FAILED'}], 'stage':label,
                       'error':str(exc), 'failure_kind':'TIMEOUT' if timeout else 'SHARD_FAILURE',
                       'timeout_seconds':selected_self_test_timeout,
                       'self_test_timeout_seconds':selected_self_test_timeout, 'run_directory':str(RUN),
                       'partial_log':str(log) if log_error is None else None, 'log_write_error':log_error,
                       'failing_shard_log':getattr(exc, 'shard_log', None),
                       'shard_aggregate':str(path), 'report':str(OUTPUT), 'report_written':True}
            try:
                write_report(OUTPUT, partial)
            except OSError as error:
                partial.update(report_written=False, report_write_error=type(error).__name__)
            raise ValidationStageFailure(partial) from exc
        checks.append({'check':label, 'status':'PASS'})
        return result

    sequential_self_test(RUN/'default-self-test.json', 'Fresh ZIP default self-test runs without review pins')
    default_checks = json.loads((RUN/'default-self-test.json').read_text(encoding='utf-8'))
    assert default_checks['status']=='PASS' and default_checks['release_qualified'] is False
    assert default_checks['review']=='NOT_PROVIDED' and default_checks['current_review']=={'status':'NOT_PROVIDED'}
    command(['scripts/self_test.py','--release'],code=1,
            name='Explicit source release check still refuses missing review pins')
    command(['scripts/validate_archive.py','--archive',ARCHIVE,'--expected-zip-sha256',args_archive_pin,
             '--workdir',RUN/'missing-pins','--report',RUN/'missing-pins-report.json',
             '--runtime-wheelhouse',runtime_wheelhouse],code=2,
            name='Archive acceptance still refuses missing review pins')
    assert not (RUN/'missing-pins-report.json').exists()
    sequential_self_test(RUN/'extracted-self-test.json', 'Fresh ZIP extraction self-test',
                  review_args=['--expected-manifest-sha256', MANIFEST, *review_cli])
    workflow = '.agentic/scripts/workflow.py'
    capabilities = json.loads(command([workflow,'capabilities'],name='Capabilities CLI'))
    assert all(capabilities[k] is False for k in ['live_dispatch','live_jira_mutations','live_merge'])
    assert capabilities['separate_host_review_loop']['automatic_by_default_after_enrollment'] is True
    assert capabilities['project_coordination']['routine_authorization_prompts'] is False
    assert capabilities['project_coordination']['proactive_native_stream_agents'] is False
    assert capabilities['project_coordination']['launches_native_agents'] is False
    assert capabilities['project_coordination']['attests_active_writers'] is False
    assert capabilities['project_coordination']['native_streams_enabled_by_default'] is True
    assert capabilities['project_coordination']['default_max_parallel_tickets'] == 12
    assert capabilities['project_coordination']['default_operating_streams'] == 12
    assert capabilities['project_coordination']['requires_separate_concurrency_activation'] is False
    assert capabilities['project_coordination']['requires_reference_controller_or_broker'] is False
    assert capabilities['separate_host_review_loop']['max_active_host_ticks'] == 1
    status_cli = '.agentic/scripts/project_status.py'
    progress = json.loads(command([status_cli,'--format','json','report','.agentic/examples/project-status.json'],name='Project status names next action owner and trigger'))
    assert all(progress['next_step'][key] for key in ['action','owner','trigger'])
    assert progress['next_step']['authorization']['required'] is False
    routine = json.loads(command([status_cli,'--format','json','action','.agentic/examples/routine-action.json'],name='Routine delegation continues without owner prompt'))
    assert routine['decision']=='CONTINUE' and routine['prompt_user'] is False and routine['execution_authority'] is False
    cycle = json.loads(command([status_cli,'--format','json','cycle','.agentic/examples/project-cycle.json','--now','2026-09-11T10:00:00Z'],name='Project cycle continues independent streams and PR review during authorization wait'))
    assert cycle['status']=='RUNNING' and cycle['finish_allowed'] is False
    assert {item['reference'] for item in cycle['continue_actions']} >= {'A','C'}
    assert len(cycle['prs_requiring_review'])==1 and len(cycle['input_drafts'])==1
    assert cycle['input_drafts'][0]['submit'] is False and cycle['execution_authority'] is False
    PLANNED = RUN / 'stream-project'
    PLANNED.mkdir()
    inventory = SOURCE / '.agentic/examples/stream-input.json'
    planner = ['.agentic/scripts/plan_streams.py','--input',inventory,'--expected-input-sha256',hashlib.sha256(inventory.read_bytes()).hexdigest(),'--project-root',PLANNED]
    command(planner,code=2,name='Synthetic inventory cannot enter live planning')
    planned = json.loads(command(planner+['--allow-synthetic','--now','2026-09-11T10:00:00Z'],name='Create complete A B C Markdown and dispatch plan'))
    assert planned['stream_labels']==['A','B','C'] and planned['project_status']=='READY'
    assert planned['prompt_user'] is False and planned['execution_authority'] is False
    assert len(planned['dispatch_packets'])==3 and all(p['live_dispatch_eligible'] is False for p in planned['dispatch_packets'])
    assert planned['capacity']['effective_writer_capacity'] is None
    assert hashlib.sha256((PLANNED/'STREAMS.md').read_bytes()).hexdigest()==planned['markdown_sha256']
    assert hashlib.sha256((PLANNED/'STREAMS.json').read_bytes()).hexdigest()==planned['plan_sha256']
    observed = json.loads(command(planner+['--allow-synthetic','--now','2026-09-11T10:00:00Z','--expected-plan-sha256',planned['plan_sha256'],'--host-writer-capacity','5'],name='Refresh stream plan with pinned history and five total host slots including two reviewer/controller reservations'))
    assert observed['capacity']['effective_writer_capacity']==3 and len(observed['dispatch_packets'])==3
    assert observed['capacity']['host_admission_confirmed'] is False
    command(['.agentic/scripts/review_loop.py','--help'],name='Host review loop CLI entry point')
    command(['.agentic/scripts/review_loop.py','--config','.agentic/review-loop/host-config.example.json','check'],code=2,name='Unqualified host cannot launch')
    command([workflow,'verify-installation'],name='Source integrity CLI')
    command([workflow,'validate-config'],code=2,name='Unconfigured project is rejected')
    example_project = RUN/'example-configuration-project'
    example_config = example_configuration_fixture(SOURCE, example_project)
    command([example_project/workflow,'--root',example_project,'validate-config','--config',example_config],
            name='Fixture configuration CLI with its matching operating policy')
    evaluation_state = RUN / 'evaluation-assignment-state.json'
    write_evaluation_assignment_state(SOURCE, evaluation_state, '2026-09-09T11:00:00Z')
    gate = json.loads(command(evaluation_command(
        workflow, '.agentic/examples/evidence-bundle.json',
        '.agentic/examples/PROJECT_CONFIG.yaml', evaluation_state,
        '2026-09-09T12:00:00Z'), name='Offline evaluator refuses unobserved provenance and posting'))
    assert gate['conclusion']=='NOT_READY' and gate['execution_authority'] is False
    assert {name for name, result in gate['gates'].items()
            if result['result'] not in {'PASS', 'N_A'}} == {'verdict_posting', 'provenance'}
    assert any('Commit provenance runtime inputs are missing' in risk
               for risk in gate['residual_risks'])
    command(evaluation_command(
        workflow, '.agentic/examples/evidence-bundle.json',
        '.agentic/examples/PROJECT_CONFIG.yaml', evaluation_state,
        '2031-01-01T00:00:00Z'), code=2, name='Stale fixture is rejected')
    DEST = RUN / 'project'
    DEST.mkdir()
    (DEST/'README.md').write_bytes(b'Existing project readme\n')
    (DEST/'.github').mkdir()
    (DEST/'.github/EXISTING.md').write_bytes(b'Existing project metadata\n')
    (DEST/'AGENTS.md').write_bytes(b'Existing owner instructions\n')
    bootstrap = ['scripts/bootstrap_project.py','--dest',DEST,'--expected-manifest-sha256',MANIFEST,
                 '--runtime-wheelhouse',runtime_wheelhouse]
    command(bootstrap+['--dry-run'],code=2,name='CLI conflict preflight')
    assert (DEST/'AGENTS.md').read_bytes()==b'Existing owner instructions\n'
    first = json.loads(command(bootstrap+['--on-conflict','backup'],code=1,
        name='Backed-up installation reports exact unconfigured residue after both installed CLI checks'))
    assert_bootstrap_checks(first, DEST, MANIFEST, configured=False)
    expected_residue = {'$.project.name','$.project.short_name','$.github.repository',
                        '$.github.repository_id','$.github.base_branch','$.validation.commands'}
    assert {item['path'] for item in first['configuration']['unresolved']} == expected_residue
    assert first['live_automation_enabled'] is False
    assert first['installer_launches_agents'] is False
    assert first['repository_rules']=='UNOBSERVED' and first['adoption_allowed'] is True
    assert '@maintainer' in (DEST/'.github/CODEOWNERS').read_text(encoding='utf-8')
    assert '.github/CODEOWNERS' not in json.loads((DEST/'.agentic/installed-manifest.json').read_bytes())['immutable_files']
    installed_configuration = json.loads((DEST/'.agentic/PROJECT_CONFIG.yaml').read_text(encoding='utf-8'))
    assert installed_configuration['execution']['max_parallel_tickets'] == 12
    installed_operating = json.loads((DEST/'OPERATING_CONFIG.yaml').read_text(encoding='utf-8'))
    assert installed_operating['streams']['count'] == 12
    assert set(installed_operating['streams']) == {'count', *'ABCDEFGHIJKL'}
    for role in ('worker', 'controller', 'critic', 'specialist'):
        assert installed_configuration['execution']['roles'][role]['model'] == 'gpt-6.1-sol'
        assert installed_configuration['execution']['roles'][role]['reasoning_effort'] == 'high'
    assert installed_operating['simple_worker']['model'] == 'gpt-6-luna'
    assert installed_operating['simple_worker']['reasoning_effort'] == 'high'
    assert installed_configuration['execution']['max_parallel_tickets_per_stream'] == 1
    assert installed_configuration['execution']['native_streams'] == {'enabled': True, 'dispatch_policy': 'ready_independent'}
    assert all(installed_configuration['controller'][key] is False for key in (
        'dispatch_enabled', 'auto_dispatch', 'auto_request_critic',
        'auto_resume_amendments', 'auto_transition_jira'))
    assert installed_configuration['controller']['status_cadence_seconds'] == 600
    assert uuid.UUID(installed_configuration['project']['id']).version == 4
    assert installed_configuration['jira']['enabled'] is True
    assert installed_configuration['jira']['site'] is None and installed_configuration['jira']['project_key'] is None
    assert installed_configuration['validation']['required_ci_checks'] == []
    assert installed_configuration['merge_gate']['trusted_owner_ids'] == []
    assert (DEST/'README.md').read_bytes()==b'Existing project readme\n'
    assert (DEST/'.github/EXISTING.md').read_bytes()==b'Existing project metadata\n'
    assert any(p.read_bytes()==b'Existing owner instructions\n' for p in (DEST/'.agentic-backup').rglob('AGENTS.md'))
    installed_command([workflow,'--root',DEST,'verify-installation'],cwd=DEST,name='Installed integrity CLI')
    unconfigured_status = json.loads(installed_command([workflow,'--root',DEST,'status','--json'],cwd=DEST,
        name='Installed status names unconfigured paths and never claims active'))
    assert unconfigured_status['project_state']=='INSTALLED' and unconfigured_status['integrity_valid'] is True
    assert unconfigured_status['line']==f'AWF {VERSION}: INSTALLED (configuration REJECTED) - streams 12/12'
    assert unconfigured_status['ci_gate']=='NOT_CONFIGURED' and unconfigured_status['accepted_checkout']=='UNOBSERVED'
    assert {item['path'] for item in unconfigured_status['configuration']['unresolved']}==expected_residue
    assert all(path in unconfigured_status['next_action'] for path in expected_residue)
    rules_cli = '.agentic/scripts/repository_rules.py'
    rules_observation = RUN/'synthetic-no-rules.json'
    missing_rules = json.loads(installed_command([rules_cli,'--repository','example/adoption-fixture','--synthetic-none',
        '--default-branch','trunk','--save-observation',rules_observation],cwd=DEST,
        name='Installed controller adoption preflight continues on synthetic missing default-branch rules'))
    assert missing_rules['repository_rules']=='MISSING' and missing_rules['adoption_allowed'] is True
    assert set(missing_rules['decision_codes'])=={'prepare_adoption_pr','report_missing_ruleset'}
    assert missing_rules['execution_authority'] is False
    assert missing_rules['rules_enablement_ready'] is False
    missing_rule_pin = hashlib.sha256(rules_observation.read_bytes()).hexdigest()
    installed_command([rules_cli,'--repository','example/adoption-fixture','--observation',rules_observation,
        '--expected-observation-sha256',missing_rule_pin,'--require-enablement'],cwd=DEST,code=2,
        name='Installed enablement prerequisite refuses missing rules without blocking adoption')
    ADOPTION = RUN/'unprotected-adoption'; ADOPTION.mkdir()
    adopted = json.loads(command(['scripts/bootstrap_project.py','--dest',ADOPTION,
        '--expected-manifest-sha256',MANIFEST,'--runtime-wheelhouse',runtime_wheelhouse,
        '--github-repo','example/adoption-fixture',
        '--repository-id','54321','--project-name','Synthetic adoption fixture','--project-short-name','ADOPT',
        '--test-command','python -m unittest discover',
        '--codeowner','@other','--default-branch','trunk','--rules-observation',rules_observation,
        '--expected-rules-observation-sha256',missing_rule_pin],
        name='Synthetic unprotected project installs and reports missing rules with custom CODEOWNERS'))
    assert_bootstrap_checks(adopted, ADOPTION, MANIFEST, configured=True)
    assert adopted['configuration']['ci_gate']=='NOT_CONFIGURED'
    assert adopted['repository_rules']=='MISSING' and adopted['adoption_allowed'] is True
    assert adopted['live_automation_enabled'] is False
    owner_text = (ADOPTION/'.github/CODEOWNERS').read_text(encoding='utf-8')
    assert '@other' in owner_text and '@maintainer' not in owner_text and 'HUMAN_OWNER' not in owner_text
    installed_command([workflow,'--root',ADOPTION,'verify-installation'],cwd=ADOPTION,name='Custom CODEOWNERS installation verifies')
    configured_status = json.loads(installed_command([workflow,'--root',ADOPTION,'status','--json','--release-source',SOURCE,
        '--expected-manifest-sha256',MANIFEST,'--gh',RUN/'unavailable-gh-for-offline-acceptance'],cwd=ADOPTION,
        name='Configured status remains non-active without remote acceptance observations'))
    assert configured_status['project_state']=='CONFIGURED' and configured_status['integrity_valid'] is True
    assert configured_status['line']==f'AWF {VERSION}: CONFIGURED - streams 12/12'
    assert configured_status['configuration']['status']=='ACCEPTED' and configured_status['configuration']['unresolved']==[]
    assert configured_status['ci_gate']=='NOT_CONFIGURED' and configured_status['accepted_checkout']=='UNOBSERVED'
    assert configured_status['adoption']=='UNOBSERVED' and configured_status['execution_authority'] is False
    assert configured_status['next_action']
    ci_enablement_refusal = json.loads(installed_command([workflow,'--root',ADOPTION,'validate-config','--require-enablement'],cwd=ADOPTION,
        code=2,error_output=True,name='Configured adoption without pinned CI refuses live enablement configuration'))
    assert ci_enablement_refusal['status']=='REJECTED' and ci_enablement_refusal['execution_authority'] is False
    assert '$.validation.required_ci_checks' in ci_enablement_refusal['reason']
    assert 'CI_NOT_CONFIGURED' in ci_enablement_refusal['reason']
    # Component self-tests validate project-owned configuration. Run them on
    # the configured fixture; retain DEST's deliberate residue until mapping it
    # for the separate configuration/ownership/stream preservation upgrade.
    initialize_unborn_fixture(ADOPTION, env)
    checks.append({'check': 'Configured installed acceptance fixture has a verified unborn Git HEAD', 'status': 'PASS'})
    sequential_self_test(RUN/'installed-self-test.json', 'Complete configured installed self-test',
                  installed_root=ADOPTION, interpreter=installed_stage_python(ADOPTION))
    installed_command([status_cli,'report','.agentic/examples/project-status.json'],cwd=DEST,name='Installed project status Markdown CLI')
    cycle_markdown = installed_command([status_cli,'cycle','.agentic/examples/project-cycle.json','--now','2026-09-11T10:00:00Z'],cwd=DEST,name='Installed whole-project continuation and authorization presentation')
    assert 'State: RUNNING' in cycle_markdown and 'Required decision:' in cycle_markdown and '\u2014' in cycle_markdown
    installed_plan = json.loads(installed_command(['.agentic/scripts/plan_streams.py','--input','.agentic/examples/stream-input.json','--expected-input-sha256',hashlib.sha256(inventory.read_bytes()).hexdigest(),'--project-root',DEST,'--allow-synthetic','--now','2026-09-11T10:00:00Z'],cwd=DEST,name='Installed planner writes into project root'))
    assert installed_plan['stream_labels']==['A','B','C'] and (DEST/'STREAMS.md').is_file()
    installed_streams = (DEST/'STREAMS.md').read_bytes(), (DEST/'STREAMS.json').read_bytes()
    custom_config = json.loads((ADOPTION/'.agentic/PROJECT_CONFIG.yaml').read_text(encoding='utf-8'))
    # Configure this fixture before an audited operating write. Keep its own
    # persisted identity and current ceiling until the stream count is reduced.
    custom_config['project']['id'] = installed_configuration['project']['id']
    assert custom_config['execution']['max_parallel_tickets'] == 12
    (DEST/'.agentic/PROJECT_CONFIG.yaml').write_bytes(
        (json.dumps(custom_config,indent=2)+'\n').encode('utf-8'))
    configured_for_operating = json.loads(installed_command(
        [workflow,'--root',DEST,'validate-config'],cwd=DEST,
        name='Configured policy accepted before audited operating reduction'))
    assert configured_for_operating['status'] == 'ACCEPTED'
    installed_command([workflow,'--root',DEST,'operating','set','--instruction','Synthetic acceptance: preserve one operating stream under a lower governance ceiling',
        '--set','streams.count=1'],cwd=DEST,name='Audited operating reduction before lower-ceiling governance fixture')
    preserved_operating = (DEST/'OPERATING_CONFIG.yaml').read_bytes()
    assert json.loads(preserved_operating)['streams']['count'] == 1
    custom_config['execution']['max_parallel_tickets'] = 1
    custom_config_bytes = (json.dumps(custom_config,indent=2)+'\n').encode('utf-8')
    (DEST/'.agentic/PROJECT_CONFIG.yaml').write_bytes(custom_config_bytes)
    custom_owners = b'# Project-owned governance reviewers\n/.agentic/ @other\n'
    (DEST/'.github/CODEOWNERS').write_bytes(custom_owners)
    installed_command([workflow,'--root',DEST,'validate-config'],cwd=DEST,name='Customized installed configuration')
    second = json.loads(command(bootstrap+['--mode','upgrade','--on-conflict','backup'],name=f'Complete v{VERSION} upgrade'))
    assert_bootstrap_checks(second, DEST, MANIFEST, configured=True)
    assert first['install_id']==second['install_id']
    upgraded_receipt = json.loads((DEST/'.agentic/installed-manifest.json').read_bytes())
    assert upgraded_receipt['project_id']==installed_configuration['project']['id']
    assert hashlib.sha256(upgraded_receipt['source_manifest_json'].encode('utf-8')).hexdigest()==MANIFEST
    assert (DEST/'.agentic/PROJECT_CONFIG.yaml').read_bytes()==custom_config_bytes
    assert (DEST/'.github/CODEOWNERS').read_bytes()==custom_owners
    assert (DEST/'OPERATING_CONFIG.yaml').read_bytes()==preserved_operating
    assert installed_streams==((DEST/'STREAMS.md').read_bytes(),(DEST/'STREAMS.json').read_bytes())
    installed_command([workflow,'--root',DEST,'verify-installation'],cwd=DEST,name='Upgraded integrity CLI')
    installed_command([workflow,'--root',DEST,'validate-config'],cwd=DEST,name='Configuration preserved after upgrade')
    limited = json.loads(command(['.agentic/scripts/plan_streams.py','--input',inventory,'--expected-input-sha256',hashlib.sha256(inventory.read_bytes()).hexdigest(),'--project-root',DEST,'--allow-synthetic','--now','2026-09-11T10:00:00Z','--host-writer-capacity','3','--expected-plan-sha256',installed_plan['plan_sha256']],name='External runtime honors the target project\'s explicit lower capacity'))
    assert limited['capacity']['effective_writer_capacity']==1 and len(limited['dispatch_packets'])==1
    assert limited['stream_labels']==['A'] and limited['deferred_dispatch_packets']==[]
    assert limited['prompt_user'] is False and limited['execution_authority'] is False
    assert limited['dispatch_packets'][0]['ticket_id']=='DEMO-11'
    assert limited['dispatch_packets'][0]['live_dispatch_eligible'] is False
    expected_tickets = {'DEMO-11', 'DEMO-12', 'DEMO-21', 'DEMO-31'}
    assert limited['ticket_streams']=={ticket:'A' for ticket in expected_tickets}
    reduced_plan = json.loads((DEST/'STREAMS.json').read_text(encoding='utf-8'))
    assert set(reduced_plan['tickets'])==expected_tickets and len(reduced_plan['streams'])==1
    assert reduced_plan['streams'][0]['ready_ticket_ids']==['DEMO-11', 'DEMO-21', 'DEMO-31']
    assert [(barrier['ticket_id'], barrier['prerequisite'], barrier['cross_stream'])
            for barrier in reduced_plan['dependency_barriers']]==[('DEMO-12', 'DEMO-11', False)]
    assert reduced_plan['tickets']['DEMO-12']['dependencies'][0]['state']=='unresolved'
    before = (SOURCE/'MANIFEST.json').read_bytes()
    command(['scripts/generate_contracts.py'],name='Regenerate complete schemas')
    command(['scripts/generate_prompts.py'],name='Regenerate versioned role prompts')
    command(['scripts/generate_examples.py'],name='Regenerate complete examples/forms/workflow')
    command(['scripts/generate_review_loop.py'],name='Regenerate host loop schemas and default policy')
    command(['scripts/generate_interaction.py'],name='Regenerate complete synthetic interaction examples')
    command([workflow,'verify-installation'],name='Generated files reproduce approved bytes')
    assert before == (SOURCE/'MANIFEST.json').read_bytes()
    REBUILT = RUN/'rebuilt.zip'
    command(['scripts/build_release.py','--output',REBUILT,'--git-mode-manifest',rebuild_mode_manifest],name='Rebuild deterministic ZIP')
    assert ARCHIVE.read_bytes()==REBUILT.read_bytes()
    for relative in ('.tmp-tests', SOURCE_CONFIG_PREFIX.rstrip('/')):
        retained = quarantine_source_auxiliary(SOURCE, RUN, relative)
        if retained is not None:
            checks.append({'check': 'Generated source auxiliary files retained outside the closed source',
                           'status': 'PASS', 'source_relative_path': relative, 'retained_path': str(retained)})
    checks.append({'check':'ZIP byte-for-byte reproducibility','status':'PASS'})
    command(['scripts/validate_git_checkout.py','--source',SOURCE,'--expected-manifest-sha256',MANIFEST,
        '--workdir',RUN/'g','--report',RUN/'git-checkout.json','--runtime-wheelhouse',runtime_wheelhouse],
        name='Windows-compatible Git checkout byte preservation and negative controls',timeout=360)
    git_checkout = json.loads((RUN/'git-checkout.json').read_text(encoding='utf-8'))
    assert git_checkout['status']=='PASS'
    extracted_tests = json.loads((RUN/'extracted-self-test.json').read_text())
    installed_tests = json.loads((RUN/'installed-self-test.json').read_text())
    coverage = reconcile_installed_acceptance(extracted_tests, installed_tests)
    default_coverage = reconcile_installed_acceptance(default_checks, installed_tests)
    report = {'template_version':VERSION,'status':'PASS','archive':ARCHIVE.name,
     'current_review':current_review,
     'coverage_reconciliation':coverage, 'default_coverage_reconciliation':default_coverage,
     'self_test_timeout_seconds':selected_self_test_timeout,
     'archive_sha256':hashlib.sha256(ARCHIVE.read_bytes()).hexdigest(),'manifest_sha256':MANIFEST,
     'checks':checks,'git_checkout':git_checkout,'extracted_tests':extracted_tests,
     'default_development_checks':default_checks,
     'adoption_configuration_acceptance':{'status':'PASS','unconfigured':first,
        'configured':adopted,'upgrade':second,'installed_status':unconfigured_status,
        'configured_status':configured_status,'ci_enablement_refusal':ci_enablement_refusal,
        'remote_acceptance_observed':False,
        'scope':'Actual installed verify-installation, validate-config and status CLIs; explicit synthetic configuration, no live GitHub metadata or project test execution.'},
     'adoption_rules_acceptance':{'status':'PASS','source':'synthetic_fixture','default_branch':'trunk',
        'repository_rules':'MISSING','adoption_allowed':True,'expected_decision_codes':missing_rules['decision_codes'],
        'hosted_adoption_pr_created':False,'rules_enablement_ready':False,'live_ruleset_tested':False,
        'scope':'Real local installer and installed prerequisite CLI with a synthetic rules-none observation; no hosted PR or legacy adapter enforcement claimed.'},
     'installed_tests':installed_tests,
     'external_operator_unit':{'source':extracted_tests['tests'],'installed':installed_tests['tests']},
     'limitations':['Offline evidence, synthetic Jira planning and host review-loop validation; no live Jira mutation, native agent dispatch, model, remote amendment or scheduler qualification tested.','Other operating systems not exercised in this run.']}
    # Keep portable release evidence, excluding transient local paths in test logs.
    for name in ['extracted_tests','installed_tests','default_development_checks']:
        report[name].pop('test_log',None)
        for skip in report[name]['tests']['skipped']:
            if 'WinError 1314' in skip['reason']:
                skip['reason']='Windows symlink creation privilege unavailable (WinError 1314).'
    for fragment in report['external_operator_unit'].values():
        for skip in fragment.get('skipped', []):
            if 'WinError 1314' in skip['reason']:
                skip['reason']='Windows symlink creation privilege unavailable (WinError 1314).'
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    catalog = RUN/'AWF_RELEASES.json'
    # An isolated catalog fixture tests discovery without publishing an incomplete
    # validation report. OUTPUT becomes eligible only after every check below.
    catalog.write_text(json.dumps({'format':'awf-release-catalog-1','latest':{
        'version':VERSION,'source_directory':str(SOURCE),'archive':str(ARCHIVE),
        'archive_sha256':hashlib.sha256(ARCHIVE.read_bytes()).hexdigest(),'manifest_sha256':MANIFEST}},indent=2)+'\n',encoding='utf-8')
    locator = SOURCE/'global/awf/scripts/awf.py'
    located = json.loads(command([locator,'--catalog',catalog,'locate','--version',RELEASE_LINE],name=f'Local skill locates and verifies actual v{RELEASE_LINE} files'))
    assert located['source_verified'] is True and located['archive_verified'] is True
    assert located['adoption_pr_created'] is False and located['release_code_executed'] is False
    inspected = json.loads(command([locator,'--catalog',catalog,'inspect','--project',DEST,'--version',RELEASE_LINE],name='Local skill verifies target installation receipt without changing it'))
    assert inspected['installed']['receipt_verified_against_registered_release'] is True
    assert inspected['installed_by_helper'] is False and inspected['installer_apply_command'] is None
    invalid_report = RUN/'rejected-validation.json'
    bad = dict(report)
    invalid_report.write_text(json.dumps(bad),encoding='utf-8')
    catalog_before = catalog.read_bytes()
    command(['scripts/publish_catalog.py','--source',SOURCE,'--archive',ARCHIVE,'--validation-report',invalid_report,'--catalog',catalog,*review_cli],code=2,name='Provisional PASS report cannot publish a catalog')
    assert catalog.read_bytes()==catalog_before
    bad['validation_complete'] = True
    bad['archive_sha256'] = '0'*64
    invalid_report.write_text(json.dumps(bad),encoding='utf-8')
    command(['scripts/publish_catalog.py','--source',SOURCE,'--archive',ARCHIVE,'--validation-report',invalid_report,'--catalog',catalog,*review_cli],code=2,name='Wrong final archive identity preserves prior catalog')
    assert catalog.read_bytes()==catalog_before
    command([locator,'--catalog',catalog,'locate','--version','99.0'],code=2,name='Version request cannot silently substitute another release')
    if review_source(SOURCE, MANIFEST, args.reviews, args.expected_reviews_sha256,
                     args.review_required_paths, args.expected_review_required_paths_sha256) != current_review:
        raise ValidationError('Current review inputs changed during acceptance')
    require_reconciled_qualification(report, current_review)
    checks.append({'check':'Final review inputs and source remain bound after acceptance','status':'PASS'})
    report['validation_complete'] = True
    write_report(OUTPUT, report)
    print(json.dumps({'status':'PASS','report':str(OUTPUT),'smoke_checks':len(checks),'run_directory':str(RUN)},indent=2))
    return 0


def main(argv=None):
    try:
        return validate(argv)
    except ValidationStageFailure as exc:
        print(json.dumps(exc.report,indent=2))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
