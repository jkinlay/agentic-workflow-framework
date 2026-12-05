"""Sealed whole-repository baseline evidence and fail-closed development admission.

No review, waiver, provider write or adoption action runs implicitly. The host
supplies the independent owner-source verifier, as for intake owner decisions.
"""
from __future__ import annotations

from copy import deepcopy
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path, PurePosixPath
import re
import stat

from . import ValidationError
from .canonical import canonical, fingerprint, load_yaml, loads, sha256, timestamp, fresh
from .child_process import contains_credentials, render_diagnostic
from .contracts import Contracts
from .git_isolation import run_isolated_git

MANAGED_REASON = 'AWF installed governance files; reviewed through AWF release governance'
KINDS = ('baseline-review', 'baseline-waiver', 'no-baseline-required')
MAX_BYTES = 32 * 1024 * 1024


@lru_cache(maxsize=1)
def _contracts():
    return Contracts(Path(__file__).resolve().parents[2] / 'schemas')


def _require(condition, message):
    if not condition:
        raise ValidationError(message)


def _git(root, *args, **options):
    return run_isolated_git(Path(root), list(args), maximum=MAX_BYTES, timeout=60,
                            label='Baseline Git read', **options)


def _oid(value):
    _require(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', value)
             and set(value) != {'0'}, 'Baseline needs a full nonzero Git object ID')
    return value


def _path(value):
    _require(isinstance(value, str) and value and not any(c in value for c in '\\\0\r\n')
             and not value.startswith('/') and ':' not in value
             and str(PurePosixPath(value)) == value
             and not any(p in ('', '.', '..') for p in value.split('/')),
             'Baseline needs canonical repository-relative paths')
    return value


def validate_exclusions(config):
    """Exact paths only: proposals cannot introduce an unreviewed wildcard."""
    exclusions = config.get('scope', {}).get('baseline_owner_exclusions', [])
    _require(isinstance(exclusions, list), 'baseline_owner_exclusions must be an array')
    seen = set()
    for item in exclusions:
        _require(isinstance(item, dict) and set(item) == {'path', 'reason'},
                 'Baseline owner exclusions require path and reason')
        path = _path(item['path'])
        _require(not any(c in path for c in '*?[') and path not in seen,
                 'Baseline owner exclusions require unique exact paths')
        _require(isinstance(item['reason'], str) and item['reason'].strip()
                 and render_diagnostic(item['reason']) == item['reason'],
                 'Baseline owner exclusion reason must be nonempty sanitized text')
        seen.add(path)
    return {item['path']: item['reason'] for item in exclusions}


def accepted_context(root):
    """Resolve policy from fetched default Git objects, never candidate bytes."""
    from .shared_owner_policy import (_default_ref, _blob, _origin_url,
                                     _origin_matches, require_whole_repository)
    from .policy import validate_config
    from .lifecycle import definition
    require_whole_repository(root)
    ref, _ = _default_ref(root)
    _require(ref is not None, 'Baseline default branch is unobserved; refresh origin/HEAD')
    commit = _oid(_git(root, 'rev-parse', '--verify', ref + '^{commit}').decode('ascii').strip())
    raw = _blob(root, commit, '.agentic/PROJECT_CONFIG.yaml')
    _require(raw is not None, 'Baseline needs merged project configuration on the default branch')
    config = load_yaml(raw)
    validate_config(config, definition(), _contracts())
    origin = _origin_url(root)
    _require(isinstance(origin, str) and _origin_matches(origin, config['github']),
             'Baseline repository origin differs from accepted configuration')
    _require(ref == 'refs/remotes/origin/' + config['github']['base_branch'],
             'Baseline configured default branch differs from observed identity')
    validate_exclusions(config)
    _require(_default_ref(root)[0] == ref and _git(root, 'rev-parse', '--verify', ref + '^{commit}').decode('ascii').strip() == commit,
             'Baseline default branch changed during policy read')
    return {'config': config, 'default_ref': ref, 'default_commit': commit}


def identity(config):
    github = config['github']
    return {'project_id': config['project']['id'], 'repository_id': github['repository_id'],
            'repository': github['repository'], 'host': github['host'],
            'default_branch': github['base_branch']}


def _manifest_members(raw):
    receipt = loads(raw.decode('utf-8'))
    members = receipt['immutable_files']
    _require(isinstance(members, dict), 'Baseline installed manifest membership is malformed')
    for path, digest in members.items():
        _path(path)
        _require(isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest),
                 'Baseline installed manifest digest is malformed')
    mutable = receipt.get('mutable_paths', [])
    _require(isinstance(mutable, list), 'Baseline installed mutable membership is malformed')
    for path in mutable:
        _path(path)
    provenance = set()
    if 'source_manifest_json' in receipt:
        from .installer import PROVENANCE, OPERATOR_CONFIG_PATHS
        source_raw = receipt['source_manifest_json'].encode('utf-8')
        _require(sha256(source_raw) == receipt['source_manifest_sha256'],
                 'Baseline installed source manifest digest differs')
        source = loads(source_raw.decode('utf-8'))
        # Installer-owned metadata/operator files are intentionally absent from
        # immutable_files. Their exact membership still comes from the receipt.
        provenance = set(source['files']) & {PROVENANCE, *OPERATOR_CONFIG_PATHS}
    return frozenset(members) | set(mutable) | provenance | {'.agentic/installed-manifest.json'}


def _runtime_members():
    # Compatibility for standalone reconciliation. Admission always supplies
    # membership read from the pinned Git objects instead of the working tree.
    from .safeio import Tree
    with Tree(Path(__file__).resolve().parents[3]) as tree:
        path = '.agentic/installed-manifest.json'
        return _manifest_members(tree.read(path, maximum=MAX_BYTES)) if tree.inspect(path) is not None else frozenset()


def installed_members(root, commit, files):
    path = '.agentic/installed-manifest.json'
    entry = next((f for f in files if f['path'] == path), None)
    if entry is None:
        return frozenset()
    _require(entry['mode'] in ('100644', '100755'), 'Baseline installed manifest must be a regular blob')
    return _manifest_members(_git(root, 'cat-file', 'blob', entry['object_sha']))


def managed(path, members=None):
    return path in (_runtime_members() if members is None else members) or path in ('MANIFEST.json', 'MANIFEST.md')


def inventory(root, commit):
    """Enumerate all tracked entries at the pin, independent of index/worktree."""
    _oid(commit)
    raw = _git(root, 'ls-tree', '-rz', '--full-tree', commit)
    entries = []
    for item in raw.split(b'\0'):
        if not item:
            continue
        try:
            metadata, name = item.split(b'\t', 1)
            mode, kind, oid = metadata.decode('ascii').split(' ')
            path = _path(name.decode('utf-8', 'strict'))
        except (ValueError, UnicodeError) as exc:
            raise ValidationError('Baseline inventory has an unsupported Git entry') from exc
        _require((kind == 'blob' and mode in ('100644', '100755', '120000'))
                 or (kind == 'commit' and mode == '160000'), 'Unsupported baseline Git mode')
        entries.append({'path': path, 'mode': mode, 'object_sha': _oid(oid)})
    _require(len({e['path'] for e in entries}) == len(entries), 'Duplicate baseline inventory path')
    return sorted(entries, key=lambda e: e['path'])


def reconcile(files, coverage, config, *, managed_paths=None):
    owners = validate_exclusions(config)
    paths = [item['path'] for item in files]
    covered = [item['path'] for item in coverage]
    _require(len(paths) == len(set(paths)) and len(covered) == len(set(covered)),
             'Baseline coverage contains duplicated paths or a file reviewed twice')
    _require(set(paths) == set(covered), 'Baseline coverage has omitted or unknown paths')
    for item in coverage:
        path = _path(item['path'])
        category, reason = item['category'], item['reason']
        if managed(path, managed_paths):
            _require(item['status'] == 'excluded' and category == 'generated' and reason == MANAGED_REASON,
                     'AWF installed files need an explicit managed exclusion reason')
        elif item['status'] == 'reviewed':
            _require(category is None and reason == '', 'Reviewed files cannot also be excluded')
        else:
            _require(item['status'] == 'excluded' and category in ('generated', 'vendored', 'binary', 'owner_excluded')
                     and isinstance(reason, str) and reason.strip(), 'Baseline exclusion needs a category and reason')
            if category == 'owner_excluded':
                _require(owners.get(path) == reason, 'Owner exclusion is absent from reviewed configuration')
            if category == 'generated':
                _require(any(fnmatchcase(path, p) for p in config['scope'].get('generated_paths', [])),
                         'Generated exclusion is absent from reviewed configuration')
            if category == 'vendored':
                _require(any(fnmatchcase(path, p) for p in config['scope'].get('vendored_paths', [])),
                         'Vendored exclusion is absent from reviewed configuration')
    return {'inventory_count': len(paths), 'reviewed_count': sum(i['status'] == 'reviewed' for i in coverage),
            'excluded_count': sum(i['status'] == 'excluded' for i in coverage)}


def seal(record):
    result = deepcopy(record)
    result['record_sha256'] = fingerprint('baseline-record', {k: v for k, v in result.items() if k != 'record_sha256'})
    return result


def validate_record(record, config, *, managed_paths=None):
    _require(isinstance(record, dict) and record.get('kind') in KINDS, 'Unknown baseline record kind')
    try:
        _contracts().validate(record['kind'], record)
    except ValidationError:
        raise ValidationError('Baseline record has invalid contract fields') from None
    _require(record == seal(record), 'Baseline record digest mismatch')
    _require(record['repository'] == identity(config), 'Baseline record belongs to another repository')
    for value in (record['commit'], record['tree']):
        _oid(value)
    for item in record['inventory']:
        _path(item['path'])
        _oid(item['object_sha'])
    if record['kind'] == 'baseline-review':
        _require(record['reconciliation'] == reconcile(record['inventory'], record['coverage'], config, managed_paths=managed_paths),
                 'Baseline reconciliation counts differ')
        findings = {f['id']: f for f in record['findings']}
        _require(len(findings) == len(record['findings']), 'Duplicate baseline finding IDs')
        reviewed = {c['path'] for c in record['coverage'] if c['status'] == 'reviewed'}
        for finding in record['findings']:
            _require(finding['file'] in reviewed, 'Baseline finding names a file outside reviewed coverage')
            _require(render_diagnostic(finding['text']) == finding['text'], 'Baseline finding text is not redacted')
        decisions = {d['finding_id']: d for d in record['dispositions']}
        serious = {f['id'] for f in record['findings'] if f['severity'] in ('BLOCKER', 'MAJOR')}
        _require(len(decisions) == len(record['dispositions']) and set(decisions) == serious,
                 'Every BLOCKER/MAJOR needs exactly one owner disposition')
        _require(all(d['notes'].strip() and render_diagnostic(d['notes']) == d['notes'] for d in decisions.values()),
                 'Baseline dispositions need sanitized owner notes')
    elif record['kind'] == 'no-baseline-required':
        _require(all(managed(f['path'], managed_paths) for f in record['inventory']),
                 'Existing project files require a baseline or an owner waiver')
        _require(record['reconciliation'] == reconcile(record['inventory'], record['coverage'], config, managed_paths=managed_paths),
                 'Empty-project coverage differs')
    else:
        _require(record['reason'].strip() and record['reason'] == render_diagnostic(record['reason']),
                 'Baseline waiver needs a sanitized reason')
    return record


def make_record(root, commit, *, kind, now, coverage=None, findings=None, dispositions=None, reason=None):
    context = accepted_context(root)
    config = context['config']
    _require(kind in KINDS, 'Unknown baseline record kind')
    _oid(commit)
    timestamp(now)
    files = inventory(root, commit)
    members = installed_members(root, commit, files)
    record = {'format': 'awf-baseline-1', 'kind': kind, 'repository': identity(config),
              'commit': commit, 'tree': _git(root, 'rev-parse', '--verify', commit + '^{tree}').decode('ascii').strip(),
              'created_at': now, 'inventory': files, 'execution_authority': False}
    if kind != 'baseline-waiver':
        if kind == 'no-baseline-required':
            coverage = [{'path': f['path'], 'status': 'excluded', 'category': 'generated',
                         'reason': MANAGED_REASON} for f in files]
        record.update(coverage=deepcopy(coverage or []))
        record['reconciliation'] = reconcile(files, record['coverage'], config, managed_paths=members)
    if kind == 'baseline-review':
        safe_findings = deepcopy(findings or [])
        by_path = {f['path']: f for f in files}
        for finding in safe_findings:
            file = by_path.get(finding['file'])
            _require(file is not None, 'Finding file is outside baseline inventory')
            # Never retain source text from credential-bearing blobs, even a
            # fragment which would no longer match the finite token grammar.
            raw = _git(root, 'cat-file', 'blob', file['object_sha']) if file['mode'] != '160000' else b''
            finding['text'] = ('<redacted-credential-bearing-file>' if contains_credentials(raw)
                               else render_diagnostic(finding['text']))
        record.update(findings=safe_findings, dispositions=deepcopy(dispositions or []))
    elif kind == 'baseline-waiver':
        record['reason'] = render_diagnostic(reason or '')
    return validate_record(seal(record), config, managed_paths=members)


def owner_text(record):
    """Sign the complete sealed review, including every disposition and note."""
    return ('AWF1.2 BASELINE digest=' + record['record_sha256'] + ' commit=' + record['commit']
            + ' repository=' + str(record['repository']['repository_id']) + ' decision='
            + ('WAIVE' if record['kind'] == 'baseline-waiver' else 'ACCEPT'))


class BaselineGate:
    def __init__(self, root, evidence_path, *, verify_owner_source=None):
        self.root = Path(root).resolve()
        self.evidence_path = Path(evidence_path).absolute()
        _require(not self.evidence_path.resolve().is_relative_to(self.root),
                 'Baseline authority must be outside the candidate worktree')
        self.verify_owner_source = verify_owner_source

    def _evaluate(self, now):
        context = accepted_context(self.root)
        config = context['config']
        metadata = self.evidence_path.lstat()
        _require(stat.S_ISREG(metadata.st_mode) and not self.evidence_path.is_symlink()
                 and metadata.st_size <= MAX_BYTES, 'Baseline evidence is not a bounded regular file')
        with self.evidence_path.open('rb') as stream:
            raw = stream.read(MAX_BYTES + 1)
        _require(len(raw) <= MAX_BYTES, 'Baseline evidence exceeds its byte bound')
        value = loads(raw.decode('utf-8'))
        _require(isinstance(value, dict) and set(value) == {'record', 'owner_source'},
                 'Baseline evidence envelope has unsupported fields')
        pinned_files = inventory(self.root, value['record']['commit'])
        members = installed_members(self.root, value['record']['commit'], pinned_files)
        record = validate_record(value['record'], config, managed_paths=members)
        _require(timestamp(record['created_at']) <= timestamp(now), 'Baseline record is future-dated')
        _require(_git(self.root, 'merge-base', '--is-ancestor', record['commit'], context['default_commit']) is not None,
                 'Baseline commit is outside current default-branch ancestry')
        _require(_git(self.root, 'rev-parse', '--verify', record['commit'] + '^{tree}').decode('ascii').strip() == record['tree'],
                 'Baseline pinned tree differs')
        _require(pinned_files == record['inventory'], 'Baseline pinned inventory differs')
        owner = None
        if record['kind'] == 'no-baseline-required':
            _require(value['owner_source'] is None, 'Empty baseline cannot carry fabricated owner authority')
            current_files = inventory(self.root, context['default_commit'])
            current_members = installed_members(self.root, context['default_commit'], current_files)
            _require(all(managed(f['path'], current_members) for f in current_files),
                     'Current project contains existing files; an old empty commit is not an empty-project exemption')
        else:
            source = value['owner_source']
            _require(isinstance(source, dict) and set(source) == {'actor_id', 'source_id', 'created_at', 'updated_at', 'raw_body'},
                     'Baseline acceptance needs an immutable authenticated owner source')
            owner = source['actor_id']
            _require(type(owner) is int and owner in config['merge_gate']['trusted_owner_ids']
                     and owner != config['github'].get('expected_actor_id'), 'Baseline signer is not a distinct trusted owner')
            _require(source['created_at'] == source['updated_at']
                     and timestamp(record['created_at']) <= timestamp(source['created_at']) <= timestamp(now)
                     and source['raw_body'] == owner_text(record), 'Baseline owner source does not bind the exact record and commit')
            _require(isinstance(source['source_id'], str) and source['source_id'].strip()
                     and callable(self.verify_owner_source), 'Baseline owner-source verifier is unavailable')
            expected = {'actor_id': owner, 'record_sha256': record['record_sha256'], 'commit': record['commit'],
                        'repository': identity(config), 'configuration_sha256': sha256(canonical(config)),
                        'raw_body_sha256': sha256(source['raw_body'].encode()), 'now': now}
            verified = self.verify_owner_source(deepcopy(source), deepcopy(expected))
            _require(isinstance(verified, dict) and verified.get('status') == 'VERIFIED'
                     and all(verified.get(k) == v for k, v in expected.items())
                     and verified.get('source_id') == source['source_id'] and verified.get('immutable') is True,
                     'Baseline owner source is not independently authenticated')
            fresh(verified.get('observed_at'), now, config['validation']['max_evidence_age_seconds'])
        if record['kind'] == 'baseline-review':
            _require(not any(d['decision'] == 'fix_first' for d in record['dispositions']),
                     'Baseline fix_first findings need a new reviewed and accepted record')
            _require(not any(f['severity'] in ('BLOCKER', 'MAJOR') and 'boundary_code' in f['basis']
                             for f in record['findings']), 'Mandatory baseline boundary findings require remediation')
            for finding in record['findings']:
                file = next(f for f in record['inventory'] if f['path'] == finding['file'])
                raw_blob = _git(self.root, 'cat-file', 'blob', file['object_sha']) if file['mode'] != '160000' else b''
                _require(not contains_credentials(raw_blob) or finding['text'] == '<redacted-credential-bearing-file>',
                         'Credential-bearing baseline finding text must be redacted')
            for item in record['coverage']:
                if item['category'] == 'binary':
                    file = next(f for f in record['inventory'] if f['path'] == item['path'])
                    _require(file['mode'] != '160000', 'Gitlinks cannot be classified binary')
                    raw_blob = _git(self.root, 'cat-file', 'blob', file['object_sha'])
                    _require(b'\0' in raw_blob, 'Binary exclusion is not supported by pinned bytes')
        _require(accepted_context(self.root) == context, 'Baseline policy changed during admission')
        status = {'baseline-review': 'ACCEPTED', 'baseline-waiver': 'WAIVED', 'no-baseline-required': 'NOT_REQUIRED'}[record['kind']]
        return {'status': status, 'code': 'BASELINE_' + status, 'record_sha256': record['record_sha256'],
                'commit': record['commit'], 'owner': owner, 'reason': record.get('reason', ''),
                'recorded_at': record['created_at'], 'next_action': 'Proceed within existing development authority'}

    def status(self, now):
        try:
            return self._evaluate(now)
        except FileNotFoundError:
            reason = 'No baseline record exists; legacy projects require an explicit owner choice'
        except (ValidationError, OSError, ValueError, KeyError, TypeError, UnicodeError):
            # Do not echo record/provider/source bytes in status or owner digests.
            reason = 'Baseline evidence is invalid, stale, unauthenticated or outside default ancestry'
        return {'status': 'BLOCKED', 'code': 'BASELINE_REVIEW_REQUIRED', 'reason': reason,
                'next_action': 'Owner: accept a complete baseline review, record an explicit waiver, or record no baseline required for an empty project'}

    def require_worker(self, now):
        result = self.status(now)
        _require(result['status'] != 'BLOCKED', result['code'] + ': ' + result['reason'] + '; ' + result['next_action'])
        return result


def worker_status(gate, root, now):
    valid = isinstance(gate, BaselineGate)
    if valid and gate.root != Path(root).resolve():
        try:
            # A controller may launch into a different worktree of this project.
            # Compare accepted objects/configuration, never the payload's claim.
            valid = accepted_context(gate.root) == accepted_context(Path(root).resolve())
        except (ValidationError, OSError, ValueError, TypeError):
            valid = False
    if not valid:
        return {'status': 'BLOCKED', 'code': 'BASELINE_REVIEW_REQUIRED',
                'reason': 'No authenticated baseline gate is configured for this repository',
                'next_action': 'Owner: accept a baseline review or record a waiver; empty projects record no baseline required'}
    return gate.status(now)


def require_development_dispatch(gate, root, now):
    """Decision-layer admission; launch primitives remain policy-neutral."""
    result = worker_status(gate, root, now)
    _require(result['status'] != 'BLOCKED',
             result['code'] + ': ' + result['reason'] + '; ' + result['next_action'])
    return result
