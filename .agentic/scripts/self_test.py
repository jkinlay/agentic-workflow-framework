#!/usr/bin/env python3
"""Run complete source or installed-package validation without live effects."""
from __future__ import annotations
import argparse
import hashlib
from datetime import datetime, timezone
import importlib.metadata
import io
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
import threading
import time
import unittest
from urllib.parse import unquote
sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/lib'))
sys.path.insert(0, str(ROOT / '.agentic/tests'))
from agentic import VERSION
from agentic.operating import filesystem_reader, is_awf_source_repository

HEARTBEAT_SECONDS = 15.0
SOURCE_REPOSITORY = is_awf_source_repository(filesystem_reader(ROOT))
PHASES = ('discovery', 'syntax', 'documentation', 'release_hygiene', 'test_suite')
NONDETERMINISTIC_REPORT_FIELDS = ('created_at', 'elapsed_seconds', 'phase_timings_seconds')
NON_FORM_SCHEMA_NAMES = frozenset({'candidate', 'project-config', 'evidence-bundle', 'ticket-plan'})


def unfilled_form_schema_names(schema_names, operating_schema_names):
    """Return schemas that require checked-in unfilled evidence forms."""
    return set(schema_names) - NON_FORM_SCHEMA_NAMES - set(operating_schema_names)


class SelfTestProgress:
    """Thread-safe JSON-lines progress for a potentially long full self-test."""
    def __init__(self, stream=None, interval=HEARTBEAT_SECONDS, clock=time.monotonic):
        self.stream = stream or sys.stderr
        self.interval = interval
        self.clock = clock
        self.started = self.clock()
        self.phase_started = None
        self.current_phase = None
        self.last_completed_phase = None
        self.current_test = None
        self.last_test = None
        self.timings = {}
        self.component_checks = None
        self.component_check_names = {}
        self.component_phases = {}
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = None

    def emit(self, event, **fields):
        with self._lock:
            value = {'event': event, 'elapsed_seconds': round(self.clock() - self.started, 3), **fields}
            self.stream.write(json.dumps(value, sort_keys=True, ensure_ascii=True) + '\n')
            self.stream.flush()

    def start(self):
        self.emit('self_test_start', heartbeat_interval_seconds=self.interval, phases=list(PHASES))
        self._thread = threading.Thread(target=self._heartbeat, name='awf-self-test-heartbeat', daemon=True)
        self._thread.start()

    def _heartbeat(self):
        while not self._stop.wait(self.interval):
            self.emit('self_test_heartbeat', phase=self.current_phase,
                      last_completed_phase=self.last_completed_phase, current_test=self.current_test)

    def begin_phase(self, name):
        if self.component_checks is not None and name in self.component_check_names:
            phase = self.component_phases.setdefault(name, {'count': 0, 'results': []})
            phase['count'] += 1
            phase['results'].append({'status': 'FAILED', 'checks': {}})
        self.current_phase = name
        self.phase_started = self.clock()
        self.emit('self_test_phase_start', phase=name, last_completed_phase=self.last_completed_phase)

    def complete_phase(self, name):
        if self.component_checks is not None and name in self.component_check_names:
            from copy import deepcopy
            result = self.component_phases[name]['results'][-1]
            result['checks'] = {key: {'status': 'PASS', 'result': deepcopy(self.component_checks[key])}
                                for key in self.component_check_names[name]}
            result['status'] = 'PASS'
        elapsed = round(self.clock() - self.phase_started, 3)
        self.timings[name] = elapsed
        self.last_completed_phase = name
        self.current_phase = None
        self.phase_started = None
        self.emit('self_test_phase_complete', phase=name, phase_elapsed_seconds=elapsed)

    def test_started(self, test):
        self.current_test = test.id()
        self.last_test = self.current_test
        self.emit('self_test_case_start', phase='test_suite', current_test=self.current_test)

    def test_stopped(self, test):
        if self.current_test == test.id():
            self.current_test = None

    def interruption(self, kind):
        self.emit('self_test_interrupted', interruption=kind, phase=self.current_phase,
                  last_completed_phase=self.last_completed_phase,
                  current_test=self.current_test or self.last_test)

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.interval * 2))


class ProgressTestResult(unittest.TextTestResult):
    def __init__(self, stream, descriptions, verbosity, progress, method_inventory=()):
        super().__init__(stream, descriptions, verbosity)
        self.progress = progress
        self.started_tests = []
        self.method_skips = []
        self.subtest_skips = []
        self.setup_skips = []
        self.unsupported_results = []
        self.method_inventory = list(method_inventory)
        self._current_method = None

    def startTest(self, test):
        self._current_method = test
        self.started_tests.append(str(test))
        self.progress.test_started(test)
        super().startTest(test)

    def stopTest(self, test):
        try:
            super().stopTest(test)
        finally:
            self.progress.test_stopped(test)
            self._current_method = None

    def addSkip(self, test, reason):
        # Only real subtests have a running parent. Fixture holders never do.
        if test is self._current_method:
            self.method_skips.append((test, reason))
        elif isinstance(test, unittest.case._SubTest) and test.test_case is self._current_method:
            self.subtest_skips.append((test, reason, self._current_method))
        elif isinstance(test, unittest.suite._ErrorHolder) and self._current_method is None:
            match = re.fullmatch(r'(setUpClass|setUpModule) \((.+)\)', str(test))
            if match is not None:
                scope = 'class' if match[1] == 'setUpClass' else 'module'
                methods = [row['test'] for row in self.method_inventory if row[scope] == match[2]]
                self.setup_skips.append({'test': str(test), 'reason': reason, 'scope': scope,
                                         'identity': match[2], 'methods': methods or None,
                                         'method_count': len(methods) if methods else None})
            else:
                self.unsupported_results.append({'event': 'skip', 'test': str(test), 'reason': reason})
        else:
            self.unsupported_results.append({'event': 'skip', 'test': str(test), 'reason': reason})
        super().addSkip(test, reason)

    def addError(self, test, err):
        if isinstance(err, tuple) and len(err) == 3 and issubclass(err[0], TimeoutError):
            raise err[1].with_traceback(err[2])
        if test is not self._current_method and not (
                isinstance(test, unittest.case._SubTest) and test.test_case is self._current_method):
            self.unsupported_results.append({'event': 'error', 'test': str(test), 'reason': str(err[1])})
        super().addError(test, err)


class ProgressTestRunner(unittest.TextTestRunner):
    def __init__(self, *args, progress, method_inventory=(), **kwargs):
        self.progress = progress
        self.method_inventory = method_inventory
        super().__init__(*args, **kwargs)

    def _makeResult(self):
        return ProgressTestResult(self.stream, self.descriptions, self.verbosity, self.progress,
                                  self.method_inventory)


def execute_test_suite(suite, progress):
    output = io.StringIO()
    # Snapshot before unittest removes executed cases from its suites.
    def methods(tests):
        for test in tests:
            if isinstance(test, unittest.TestSuite):
                yield from methods(test)
            else:
                cls = type(test)
                yield {'test': str(test), 'class': cls.__module__ + '.' + cls.__qualname__,
                       'module': cls.__module__}
    inventory = list(methods(suite))
    result = ProgressTestRunner(stream=output, verbosity=2, progress=progress,
                                method_inventory=inventory).run(suite)
    deterministic_log = re.sub(r'Ran (\d+) tests? in [0-9.]+s', r'Ran \1 tests', output.getvalue())
    return result, deterministic_log


def ac42_execution_inventory(result):
    """Separate methods, subtests, setup coverage and refused fixture outcomes."""
    method_skips = [{'test': str(test), 'reason': reason} for test, reason in result.method_skips]
    skipped_ids = {row['test'] for row in method_skips}
    inventory = {'method_skips': method_skips,
            'subtest_skips': [{'test': str(test), 'reason': reason,
                               'method': str(method) if method is not None else ''}
                              for test, reason, method in result.subtest_skips],
            'executed': [test for test in result.started_tests if test not in skipped_ids]}
    # Ordinary method/subtest reports retain their existing shape.
    if result.setup_skips:
        inventory.update(setup_skips=result.setup_skips, method_inventory=result.method_inventory)
    if result.unsupported_results:
        inventory['unsupported_results'] = result.unsupported_results
    return inventory


def ac42_report_identity(root, run_id):
    """Observe the installed project and committed candidate for an AC42 invocation."""
    from agentic.canonical import load_yaml
    from agentic.child_process import child_env, isolated_git_env
    config = (root / '.agentic/PROJECT_CONFIG.yaml').read_bytes()
    project_id = load_yaml(config)['project']['id']
    if not isinstance(run_id, str) or not run_id or not isinstance(project_id, str) or not project_id:
        raise ValueError('Missing AC42 run or project identity')

    def resolve(ref):
        done = subprocess.run(['git', '--no-replace-objects', '-C', str(root), 'rev-parse', '--verify', ref],
                              capture_output=True, text=True, encoding='utf-8', errors='strict',
                              timeout=60, check=True, stdin=subprocess.DEVNULL,
                              env=child_env(isolated_git_env(dict(os.environ))))
        value = done.stdout.strip()
        if re.fullmatch('[0-9a-f]{40}', value) is None:
            raise ValueError('Invalid AC42 candidate identity')
        return value

    return {'run_id': run_id, 'project_id': project_id,
            'project_sha256': hashlib.sha256(config).hexdigest(),
            'candidate_head': resolve('HEAD'), 'candidate_tree': resolve('HEAD^{tree}')}


def render_final_report(report, *, include_details=False):
    """Render deterministic JSON ordering; only named timing fields may vary."""
    omitted = set() if include_details else {'test_log', 'code_sha256'}
    value = {key: item for key, item in report.items() if key not in omitted}
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + '\n'


def deterministic_report_bytes(report, *, include_details=False):
    """Project out the documented timing fields for byte-for-byte comparisons."""
    value = {key: item for key, item in report.items()
             if key not in NONDETERMINISTIC_REPORT_FIELDS}
    return render_final_report(value, include_details=include_details).encode('ascii')


def documentation_command_problems(root):
    """Reject command text damaged by path concatenation, escaping or Markdown links."""
    roots = [root / '.agentic/docs', root / '.agentic/prompts', root / '.agentic/templates']
    problems = []
    checked = 0
    for folder in roots:
        for path in sorted(folder.rglob('*')):
            if not path.is_file() or path.suffix.lower() not in {'.md', '.txt', '.yaml', '.yml', '.json'}:
                continue
            checked += 1
            content = path.read_text(encoding='utf-8')
            for line_number, line in enumerate(content.splitlines(), 1):
                for message in documentation_command_line_problems(line):
                    problems.append(f'{path.relative_to(root).as_posix()}:{line_number}: {message}')
    return checked, problems


def documentation_command_line_problems(line):
    bad_join = '.agentic' + '.venv'
    escaped_script = 'workflow' + '\\' + '.py'
    markdown_command = re.compile(r'\[[^\]\r\n]*(?:workflow[.]py|python(?:[.]exe)?)[^\]\r\n]*\]\([^)]+\)', re.I)
    problems = []
    if bad_join in line:
        problems.append('missing .agentic/.venv separator')
    if escaped_script in line:
        problems.append('escaped workflow.py filename')
    if markdown_command.search(line):
        problems.append('Markdown-linked command')
    return problems


def complete_form(value, schema, schemas, root=None):
    root = schema if root is None else root
    if '$ref' in schema:
        # Resolve "urn:...:name", "urn:...:name#/$defs/x" and local "#/$defs/x" references.
        base, _, pointer = schema['$ref'].partition('#')
        if base:
            root = schemas[base.split(':')[-1]]
        target = root
        for part in filter(None, pointer.split('/')):
            target = target[part]
        return complete_form(value, target, schemas, root)
    if 'oneOf' in schema:
        if value is None:
            return
        return complete_form(value, next(s for s in schema['oneOf'] if s.get('type') != 'null'), schemas, root)
    if schema.get('type') == 'object':
        if 'properties' not in schema:
            # Open objects (e.g. the rules-activation decision) have no field list to complete.
            if not isinstance(value, dict):
                raise ValueError('Draft form is missing fields or contains stale fields')
            return
        if not isinstance(value, dict) or set(value) != set(schema['properties']):
            raise ValueError('Draft form is missing fields or contains stale fields')
        for key, child in value.items():
            complete_form(child, schema['properties'][key], schemas, root)
    if schema.get('type') == 'array':
        if not isinstance(value, list) or len(value) < schema.get('minItems', 0):
            raise ValueError('Draft form is missing required example items')
        for child in value:
            complete_form(child, schema['items'], schemas, root)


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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--checks-only', action='store_true', help='Explicit default: component checks without release qualification; review remains NOT_PROVIDED')
    mode.add_argument('--release', action='store_true', help='Run component checks and require pinned current independent reviews; never qualifies a release. Qualification requires sharded scripts/release_self_test.py with current review pins and source/installed deferral reconciliation, as scripts/validate_archive.py uses it. scripts/publish_release.py default validations supply no review arguments and cannot qualify')
    parser.add_argument('--expected-manifest-sha256')
    parser.add_argument('--reviews', type=Path)
    parser.add_argument('--expected-reviews-sha256')
    parser.add_argument('--review-required-paths', type=Path)
    parser.add_argument('--expected-review-required-paths-sha256')
    parser.add_argument('--ac42-run-id', help='Bind an AC42 report to this run and independently observed project/candidate')
    parser.add_argument('--shard', type=int)
    parser.add_argument('--selection-file', type=Path)
    parser.add_argument('--expected-selection-sha256')
    args = parser.parse_args(argv)
    sharded = args.shard is not None
    release_selection = False
    if args.selection_file:
        try:
            release_selection = json.loads(args.selection_file.read_bytes()).get('format') == 'awf-release-selection-1'
        except (OSError, ValueError, AttributeError):
            pass  # The authoritative selection validator reports malformed bytes.
    selection_arguments = args.selection_file is not None or args.expected_selection_sha256 is not None
    review_arguments = (args.expected_manifest_sha256, args.reviews, args.expected_reviews_sha256,
                        args.review_required_paths, args.expected_review_required_paths_sha256)
    if sharded or selection_arguments:
        if SOURCE_REPOSITORY and not release_selection:
            parser.error('Installed shards cannot run in the source repository')
        if not sharded or not args.selection_file or not args.expected_selection_sha256:
            parser.error('Use --shard, --selection-file and --expected-selection-sha256 together')
        if not release_selection and (args.release or any(value is not None for value in review_arguments)):
            parser.error('Installed shards cannot use release-qualification arguments')
    report_in_temp = False
    if args.report:
        try:
            scratch = checked_scratch_root()
        except ValueError as exc:
            parser.error(str(exc))
        resolved_report = args.report.resolve()
        if resolved_report.is_relative_to(ROOT):
            relative_report = resolved_report.relative_to(ROOT)
            report_in_temp = (len(relative_report.parts) == 2 and relative_report.parts[0] == scratch.name)
            if not report_in_temp:
                parser.error('Write validation reports outside the source/installed root or directly under .tmp-tests')
    if args.report and args.report.exists():
        parser.error('Use a new report path; preserve existing reports and review inputs')
    started = time.monotonic()
    progress = SelfTestProgress()
    progress.start()
    report = {'template_version': VERSION, 'profile': 'manual_reference', 'execution_authority': False,
        'tested_components': ['offline_evidence', 'review_tiers_and_cap_dispositions', 'jira_lifecycle_mirroring',
            'closeout_git_binding', 'evidence_digests', 'host_preflight', 'named_resource_leases',
            'synthetic_host_review_loop', 'local_git_amendment',
            'routine_autonomy_and_progress', 'synthetic_jira_stream_planning',
            'native_writer_capacity', 'project_continuation', 'unsent_draft_adapter',
            'balanced_model_routing', 'routing_budget_ledger', 'shadow_routing_evidence'],
        'created_at': datetime.now(timezone.utc).isoformat(), 'python': sys.version,
        'platform': platform.platform(), 'checks': {}, 'dependencies': {}, 'status': 'FAILED',
        'release_qualified': False,
        'release_qualification_reason': 'Component checks never qualify a release, even with valid review pins. Qualification requires sharded scripts/release_self_test.py with current review pins and source/installed deferral reconciliation, as scripts/validate_archive.py uses it. scripts/publish_release.py default validations supply no review arguments and cannot qualify.',
        'current_review': {'status': 'NOT_PROVIDED'}}
    if sharded:
        report.update(scope='source-shard' if SOURCE_REPOSITORY else 'installed-shard', suite_complete=False, shard=args.shard, shard_count=9,
                      selection_sha256=args.expected_selection_sha256, isolation='FAILED',
                      selected_modules=[], discovered_modules=[], completed_modules=[], component_phases={},
                      tested_components=['installed_selected_tests'])
    try:
        if sharded:
            from agentic.self_test_shards import (assert_isolation, installed_inventory,
                                                 validate_selection, InstalledLoader, COMPONENT_CHECKS)
            if not SOURCE_REPOSITORY:
                report['isolation'] = assert_isolation(ROOT)
            progress.component_checks = report['checks']
            progress.component_check_names = COMPONENT_CHECKS
        if not sharded or args.shard == 0:
            progress.begin_phase('discovery')
        from agentic import ValidationError
        from agentic.canonical import load, sha256
        from agentic.contracts import Contracts
        from agentic.installer import verify_installed
        from agentic.lifecycle import validate_workflow
        for package in ['PyYAML', 'jsonschema', 'attrs', 'jsonschema-specifications', 'referencing', 'rpds-py', 'typing-extensions', 'tzdata']:
            report['dependencies'][package] = importlib.metadata.version(package)
        report['source_manifest_sha256'] = verify_installed(ROOT)
        report['checks']['integrity'] = 'PASS'
        if args.ac42_run_id is not None:
            report.update(ac42_report_identity(ROOT, args.ac42_run_id))
        if report_in_temp:
            args.report.parent.mkdir(parents=True, exist_ok=True)
        review_values = (args.expected_manifest_sha256, args.reviews, args.expected_reviews_sha256,
                         args.review_required_paths, args.expected_review_required_paths_sha256)
        has_review_arguments = any(value is not None for value in review_values)
        if args.checks_only and has_review_arguments:
            raise ValueError('Do not combine --checks-only with current-review arguments')
        release_mode = args.release or has_review_arguments
        if SOURCE_REPOSITORY:
            sys.path.insert(0, str(ROOT / 'scripts'))
            if release_mode:
                from release_review import review_source
                report['current_review'] = review_source(ROOT, args.expected_manifest_sha256,
                    args.reviews, args.expected_reviews_sha256, args.review_required_paths,
                    args.expected_review_required_paths_sha256,
                    allow_source_checkout=(ROOT / '.git').exists())
        else:
            if release_mode:
                raise ValueError('Source release qualification does not apply to installed component checks')
            report['current_review'] = {'status': 'NOT_APPLICABLE', 'reason': 'Installed component check; source release review is established separately by archive acceptance'}
        if sharded:
            if release_selection:
                from agentic.self_test_shards import validate_release_selection, source_inventory
                plan = validate_release_selection(args.selection_file.read_bytes(), args.expected_selection_sha256,
                    source_inventory(ROOT) if SOURCE_REPOSITORY else installed_inventory(ROOT),
                    report['source_manifest_sha256'], 'source' if SOURCE_REPOSITORY else 'installed')
            else:
                plan = validate_selection(args.selection_file.read_bytes(), args.expected_selection_sha256,
                                          installed_inventory(ROOT), report['source_manifest_sha256'])
            report['shard_count'] = plan.get('shard_count', 9)
            if args.shard not in range(report['shard_count']):
                raise ValueError('shard outside selection plan')
            loader = InstalledLoader(ROOT, plan, args.shard)
            report['selected_modules'] = loader.selected
        if not sharded or args.shard == 0:
            schema_dir = ROOT / '.agentic/schemas'
            contracts = Contracts(schema_dir)
            operating_schemas = {'operating-config', 'operating-change', 'operating-recommendation', 'operating-epics'}
            from agentic.contracts import schema_inventory
            generated_schema_names = schema_inventory(schema_dir)
            if set(contracts.schemas) != generated_schema_names or not operating_schemas <= generated_schema_names:
                raise ValueError('Generated schema catalog differs from the loaded schemas')
            validate_workflow(load(ROOT / '.agentic/workflow.yaml'))
            contracts.validate('project-config', load(ROOT / '.agentic/PROJECT_CONFIG.yaml'))
            report['checks']['schema_catalog_and_workflow'] = 'PASS'
            from jsonschema import Draft202012Validator
            for name in ['critic','worker']:
                Draft202012Validator.check_schema(load(ROOT / f'.agentic/review-loop/{name}-result.schema.json'))
            host_default = load(ROOT / '.agentic/review-loop/host-config.example.json')
            if host_default['automation_default'] is not True or host_default['qualification']['sandbox_verified'] is not False:
                raise ValueError('Host loop must default to automation with explicit incomplete qualification')
            report['checks']['host_loop_output_schemas'] = 2
            report['checks']['default_automatic_policy_unqualified_until_enrolled'] = 'PASS'
            from agentic.providers.github import validate_ruleset_template
            validate_ruleset_template(load(ROOT / '.agentic/templates/awf-main-ruleset.json'))
            report['checks']['repository_ruleset_template'] = 'PASS'
            forms = list((ROOT / '.agentic/templates').glob('*.yaml')) + [
                path for path in (ROOT / '.agentic/templates').glob('*.json')
                # Not contract-catalog forms: the ruleset template and the heavy
                # validation records, which agentic.heavy_validation validates in code.
                if path.name not in {'awf-main-ruleset.json', 'heavy-validation-capacity.json',
                                     'heavy-validation-plan.json', 'heavy-validation-review.json'}]
            covered = set()
            for path in forms:
                value = load(path)
                if value.get('status') != 'UNFILLED' or value.get('template_for') not in contracts.schemas:
                    raise ValueError(f'Unmarked or unknown draft form: {path.name}')
                name = value['template_for']
                if name in covered:
                    raise ValueError('Duplicate record form')
                covered.add(name)
                complete_form(value['record'], contracts.schemas[name], contracts.schemas)
                try:
                    contracts.validate(name, value)
                except ValidationError:
                    pass
                else:
                    raise ValueError('Unfilled wrapper accepted as runtime evidence')
            # Operating records are emitted by their commands, and ticket-plan is
            # emitted by the planner; none are unfilled evidence-form wrappers.
            if covered != unfilled_form_schema_names(contracts.schemas, operating_schemas):
                raise ValueError('Incomplete form catalog')
            report['checks']['complete_unfilled_forms'] = len(forms)
            if sharded:
                suite = loader.discover_selected() if release_selection else loader.discover(str(ROOT / '.agentic/tests'), top_level_dir=str(ROOT / '.agentic/tests'))
            else:
                suite = unittest.defaultTestLoader.discover(str(ROOT / '.agentic/tests'))
            if not sharded and SOURCE_REPOSITORY and (ROOT / 'global/awf/tests').is_dir():
                suite.addTests(unittest.TestLoader().discover(str(ROOT / 'global/awf/tests')))
                report['tested_components'].append('local_release_discovery')
            if not sharded and SOURCE_REPOSITORY and (ROOT / 'scripts/tests').is_dir():
                suite.addTests(unittest.TestLoader().discover(str(ROOT / 'scripts/tests')))
                report['tested_components'].append('local_catalog_publication')
            progress.complete_phase('discovery')

            progress.begin_phase('syntax')
            roots = [ROOT / '.agentic']
            if SOURCE_REPOSITORY:
                roots.append(ROOT / 'scripts')
                roots.append(ROOT / 'global')
            code = sorted(p for root in roots for p in root.rglob('*.py'))
            for path in code:
                compile(path.read_bytes(), str(path), 'exec')
            report['checks']['python_syntax_files'] = len(code)
            from agentic.configuration import load_project_launch_surfaces
            from agentic.launch_surfaces import validate_repository_launch_surfaces
            project_scripts = load_project_launch_surfaces(ROOT)
            report['checks']['launch_surfaces'] = validate_repository_launch_surfaces(
                ROOT, project_scripts=project_scripts)
            report['code_sha256'] = {p.relative_to(ROOT).as_posix(): sha256(p.read_bytes()) for p in code}
            progress.complete_phase('syntax')

            progress.begin_phase('documentation')
            markdown = list((ROOT / '.agentic').rglob('*.md')) + [ROOT / 'AGENTS.md', ROOT / '.github/PULL_REQUEST_TEMPLATE.md']
            if SOURCE_REPOSITORY:
                markdown += list(ROOT.glob('*.md')) + list((ROOT / 'global').rglob('*.md'))
            links = 0
            for path in set(markdown):
                content = path.read_text(encoding='utf-8')
                for target in re.findall(r'(?<!!)\[[^\]]+\]\(([^\s)]+)\)', content):
                    target = unquote(target.strip('<>').split('#', 1)[0])
                    if not target or re.match(r'[A-Za-z][A-Za-z0-9+.-]*:', target):
                        continue
                    relative = path.relative_to(ROOT).as_posix()
                    generated_portable_asset = (relative == 'global/awf-portable/SKILL.md'
                        and target in {f'assets/agentic-workflow-template-v{VERSION}.zip', 'assets/release.json'})
                    if not (path.parent / target).exists() and not generated_portable_asset:
                        raise ValueError(f'Broken document link: {path.relative_to(ROOT)} -> {target}')
                    links += 1
            report['checks']['local_markdown_links'] = links
            command_documents, command_problems = documentation_command_problems(ROOT)
            if command_problems:
                raise ValueError('Unsafe documented command form: ' + '; '.join(command_problems))
            report['checks']['windows_command_document_lint'] = {'files': command_documents, 'problems': 0}
            progress.complete_phase('documentation')

            progress.begin_phase('release_hygiene')
            if SOURCE_REPOSITORY:
                sys.path.insert(0, str(ROOT / 'scripts'))
                from release_hygiene import check_release
                report['checks']['source_release_hygiene'] = check_release(ROOT)
                report['tested_components'].append('real_source_release_hygiene')
            else:
                report['checks']['source_release_hygiene'] = 'NOT_APPLICABLE: installed runtime has no source generators'
            progress.complete_phase('release_hygiene')

        else:
            suite = loader.discover_selected() if release_selection else loader.discover(str(ROOT / '.agentic/tests'), top_level_dir=str(ROOT / '.agentic/tests'))

        if sharded and not SOURCE_REPOSITORY:
            report['isolation'] = assert_isolation(ROOT)
        progress.begin_phase('test_suite')
        result, test_log = execute_test_suite(suite, progress)
        report['tests'] = {'run': result.testsRun, 'failures': len(result.failures), 'errors': len(result.errors),
            'skipped': [{'test': str(test), 'reason': reason} for test, reason in result.skipped],
            'successful': result.wasSuccessful()}
        if args.ac42_run_id is not None:
            report['tests'].update(ac42_execution_inventory(result))
            identity = ac42_report_identity(ROOT, args.ac42_run_id)
            if any(report[key] != value for key, value in identity.items()):
                raise ValueError('AC42 project or candidate changed during self-test')
        report['test_log'] = test_log
        report['status'] = 'PASS' if result.wasSuccessful() else 'FAILED'
        progress.complete_phase('test_suite')
        if sharded:
            loader.reconcile()
            if not SOURCE_REPOSITORY:
                report['isolation'] = assert_isolation(ROOT)
            if verify_installed(ROOT) != report['source_manifest_sha256']:
                raise ValueError('Installed manifest changed during execution')
            if any(not item['test'] or not item['reason'].strip() for item in report['tests']['skipped']):
                raise ValueError('Skip missing a test or reason')
            report['status'] = 'SHARD_PASS' if result.wasSuccessful() else 'FAILED'
        if report['current_review'].get('release_qualified') is True:
            final_review = review_source(ROOT, args.expected_manifest_sha256,
                args.reviews, args.expected_reviews_sha256, args.review_required_paths,
                args.expected_review_required_paths_sha256,
                allow_source_checkout=(ROOT / '.git').exists())
            if final_review != report['current_review']:
                raise ValueError('Current review inputs changed during source validation')
    except (KeyboardInterrupt, TimeoutError) as exc:
        report['status'] = 'INTERRUPTED'
        report['release_qualified'] = False
        report['interruption'] = {'kind': type(exc).__name__,
                                  'last_completed_phase': progress.last_completed_phase,
                                  'current_phase': progress.current_phase,
                                  'current_test': progress.current_test or progress.last_test}
        report['error'] = f'{type(exc).__name__}: self-test did not complete'
        progress.interruption(type(exc).__name__)
    except Exception as exc:
        report['status'] = 'FAILED'
        report['release_qualified'] = False
        report['error'] = f'{type(exc).__name__}: {exc}'
        print(report['error'], file=sys.stderr)
    if sharded:
        if 'loader' in locals():
            report.update(discovered_modules=loader.discovered, completed_modules=loader.completed,
                          split_cases=loader.split_cases, split_all_cases=loader.split_all_cases,
                          zero_test_modules=loader.zero_test_modules)
        if report['status'] not in {'SHARD_PASS', 'FAILED'}:
            report['status'] = 'FAILED'
        report['component_phases'] = progress.component_phases
        if report['component_phases']:
            report['tested_components'].append('installed_component_checks')
    report['review'] = report['current_review']['status']
    report['elapsed_seconds'] = round(time.monotonic() - started, 3)
    report['phase_timings_seconds'] = {name: progress.timings[name] for name in PHASES if name in progress.timings}
    report['nondeterministic_fields'] = list(NONDETERMINISTIC_REPORT_FIELDS)
    if args.report:
        try:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            with args.report.open('x', encoding='utf-8', newline='\n') as stream:
                stream.write(render_final_report(report, include_details=True))
        except OSError as error:
            report.update(status='FAILED', release_qualified=False, report_written=False,
                          report_write_error=type(error).__name__,
                          error='Could not create the new report; existing evidence was not overwritten')
    progress.stop()
    print(render_final_report(report), end='')
    if report['status'] == 'INTERRUPTED':
        return 130
    return 0 if report['status'] in {'PASS', 'SHARD_PASS'} else 1


if __name__ == '__main__':
    raise SystemExit(main())
